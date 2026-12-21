# -*- coding: utf-8 -*-
"""主系统数字人对接路由：项目级配置 + 代理数字人服务。

项目配置存储于 <run_dir>/planning/digital_human.json；
每页数字人视频存储于 <run_dir>/planning/digital_human/digi_<slide_id>.mp4。
音频取自第 7 步产物 <run_dir>/slides/<slide_id>/voice.mp3。
"""

from __future__ import annotations

import logging
import httpx
import hashlib
import os
from contextlib import contextmanager
import re
import shutil
import subprocess
import uuid
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from database import get_db, Project
from scripts.media_tools import probe_video_metadata
from artifact_fingerprint import sha256_bytes, sha256_file
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_impact_service import resolve_impacts, snapshot_impacts

REPO_ROOT = Path(__file__).resolve().parent
from digital_human_client import (
    DigitalHumanSubmissionRejected,
    DigitalHumanUnavailable,
    get_digital_human_client,
)
from digital_human_job_submission import should_poll_presenter
from digital_human_geometry import normalize_circle, normalize_video_crop
from visual_contract_service import read_contract_slide_ids

logger = logging.getLogger("PPTStudio.DigitalHumanRoutes")

router = APIRouter()

DIGI_DIRNAME = "digital_human"
CONFIG_FILENAME = "digital_human.json"
from digital_human_contracts import (
    DEFAULT_CIRCLE,
    DIGITAL_HUMAN_ENGINES,
    DIGITAL_HUMAN_MODES,
    InvalidPresenterConfig,
    MATTING_MODES,
    SHORT_VIDEO_POLICIES,
    SYNC_MODES,
    WINDOW_SHAPES,
    default_config,
    digital_human_render_config,
    load_config,
    normalize_engine,
    normalize_matting_blend,
    normalize_matting_color,
    normalize_matting_mode,
    normalize_matting_similarity,
)
from digital_human_source_service import (
    generation_source_fingerprint, presenter_source_stale, presenter_audio_stale, published_audio_hash,
    presenter_blocking_message, presenter_readiness,
    project_avatars, register_project_avatar,
)

# ---- 上传安全限制 ----
MAX_UPLOAD_VIDEO_BYTES = int(
    os.environ.get("PPT_MAX_UPLOAD_VIDEO_BYTES", str(2 * 1024 * 1024 * 1024))  # 2GB
)
MAX_AVATAR_UPLOAD_BYTES = int(
    os.environ.get("PPT_MAX_AVATAR_UPLOAD_BYTES", str(200 * 1024 * 1024))  # 200MB，与 digital_human_service.MAX_AVATAR_BYTES 保持一致
)
MAX_WORKFLOW_BYTES = int(
    os.environ.get("PPT_MAX_WORKFLOW_BYTES", str(1024 * 1024))  # 1MB
)
MAX_WORKFLOW_NODES = int(
    os.environ.get("PPT_MAX_WORKFLOW_NODES", "500")
)
ALLOWED_VIDEO_MIMES = {
    "video/mp4", "video/quicktime", "video/x-msvideo",
    "video/x-matroska", "application/octet-stream",  # 部分浏览器不发送正确 MIME
}
ALLOWED_AVATAR_MIMES = ALLOWED_VIDEO_MIMES | {
    "image/png", "image/jpeg", "image/webp", "image/bmp",
}
ALLOWED_WORKFLOW_MIMES = {
    "application/json", "text/plain", "application/octet-stream",
}


def _validate_upload(
    content: bytes,
    file: UploadFile,
    max_bytes: int,
    allowed_mimes: set[str],
) -> None:
    """统一的文件上传校验：大小 + MIME 类型。"""
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"文件过大：{len(content) // 1048576}MB，"
                f"上限 {max_bytes // 1048576}MB"
            ),
        )
    _validate_upload_type(file, allowed_mimes)


def _validate_upload_type(file: UploadFile, allowed_mimes: set[str]) -> None:
    mime = (file.content_type or "").lower()
    if mime and mime not in allowed_mimes:
        raise HTTPException(
            status_code=415,
            detail=f"不支持的文件类型：{mime}，允许：{', '.join(sorted(allowed_mimes))}",
        )


# 视频/头像上传的扩展名白名单（octet-stream 通融时的第二道校验，审查 L-03）
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
AVATAR_EXTENSIONS = VIDEO_EXTENSIONS | {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def _validate_video_extension(filename: str | None) -> None:
    ext = Path(str(filename or "")).suffix.lower()
    if ext and ext not in VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=(
                f"不支持的文件扩展名：{ext}，"
                f"允许：{', '.join(sorted(VIDEO_EXTENSIONS))}"
            ),
        )


from project_path_service import project_or_404 as _project_or_404


def _planning_dir(project: Project) -> Path:
    return Path(str(project.run_dir)).resolve() / "planning"


def _digi_dir(project: Project) -> Path:
    return _planning_dir(project) / DIGI_DIRNAME


def _config_path(project: Project) -> Path:
    return _planning_dir(project) / CONFIG_FILENAME


def _default_config() -> Dict[str, Any]:
    return default_config()


def _load_config(project: Project) -> Dict[str, Any]:
    return load_config(project.run_dir)


def _save_config(project: Project, cfg: Dict[str, Any]) -> None:
    write_json_atomic(_config_path(project), cfg)


def digital_human_render_config_changed(
    previous: Dict[str, Any],
    current: Dict[str, Any],
) -> bool:
    """Whether a config save changes the inputs of the final MP4."""
    return digital_human_render_config(previous) != digital_human_render_config(current)


def _mark_digital_human_output_changed(project: Project, db: Session) -> None:
    """Record a recoverable output-only impact and persist its step state."""
    from invalidation_service import digital_human_changed

    digital_human_changed(project)
    db.commit()


def update_digital_human_config(project: Project, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apply the supported digital-human config patch and persist it atomically.

    Shared by the web UI and Agent API so both use identical defaults,
    field whitelisting, nested-field normalization, and file writes.
    """
    try:
        previous = load_config(project.run_dir, strict=True)
        repair = False
    except InvalidPresenterConfig:
        previous = _default_config()
        repair = True
    cfg = {**previous}
    if "sync_mode" in payload and payload["sync_mode"] not in SYNC_MODES:
        raise HTTPException(status_code=422, detail="请选择有效的口型质量档位")
    if "mode" in payload and payload["mode"] not in DIGITAL_HUMAN_MODES:
        raise HTTPException(status_code=400, detail="不支持的数字人模式")
    if "engine" in payload and payload["engine"] not in DIGITAL_HUMAN_ENGINES:
        raise HTTPException(status_code=422, detail="请选择有效的对口型引擎（auto / musetalk / latentsync）")
    if "matting_mode" in payload and payload["matting_mode"] not in MATTING_MODES:
        raise HTTPException(status_code=422, detail="请选择有效的抠像方式（auto / chromakey / ai）")
    if "upload_short_video_policy" in payload and payload["upload_short_video_policy"] not in SHORT_VIDEO_POLICIES:
        raise HTTPException(status_code=400, detail="短视频处理必须为 reject 或 loop")
    if "upload_start_sec" in payload:
        import math
        try:
            start = float(payload["upload_start_sec"])
            if not math.isfinite(start) or start < 0:
                raise ValueError()
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="视频起点必须为非负秒数") from exc
        payload = {**payload, "upload_start_sec": start}
    for key in (
        "enabled", "mode", "engine", "upload_start_sec", "upload_short_video_policy",
        "shape", "matting_mode", "matting_color", "matting_similarity", "matting_blend",
        "avatar_id", "sync_mode", "position", "border",
    ):
        if key in payload:
            cfg[key] = payload[key]
    if cfg.get("shape") not in WINDOW_SHAPES:
        cfg["shape"] = "circle"
    cfg["engine"] = normalize_engine(cfg.get("engine"))
    cfg["matting_mode"] = normalize_matting_mode(cfg.get("matting_mode"))
    cfg["matting_color"] = normalize_matting_color(cfg.get("matting_color"))
    cfg["matting_similarity"] = normalize_matting_similarity(cfg.get("matting_similarity"))
    cfg["matting_blend"] = normalize_matting_blend(cfg.get("matting_blend"))
    if isinstance(payload.get("circle"), dict):
        circle = dict(cfg.get("circle") or DEFAULT_CIRCLE)
        circle.update({k: v for k, v in payload["circle"].items() if k in ("cx", "cy", "r")})
        cfg["circle"] = normalize_circle(circle, DEFAULT_CIRCLE)
    if isinstance(payload.get("video"), dict):
        video = dict(cfg.get("video") or {"ox": 0.5, "oy": 0.5, "zoom": 1.0})
        video.update({k: v for k, v in payload["video"].items() if k in ("ox", "oy", "zoom")})
        cfg["video"] = normalize_video_crop(video)
    # Repeating an identical save must not rewrite the artifact.  Callers use
    # the pre/post configs to decide whether the final MP4 needs review.
    if cfg != previous or repair:
        _save_config(project, cfg)
    return cfg


def update_digital_human_config_with_impact(
    project: Project, payload: Dict[str, Any], db: Session,
) -> Dict[str, Any]:
    """Use the same impact decision for web and Agent configuration writes."""
    with project_artifact_lock(project.run_dir):
        previous = _load_config(project)
        cfg = update_digital_human_config(project, payload)
        if (cfg.get("enabled") and cfg.get("mode") == "latentsync" and
                generation_source_fingerprint(project.run_dir, previous) != generation_source_fingerprint(project.run_dir, cfg)):
            from invalidation_service import digital_human_source_changed
            digital_human_source_changed(project)
            db.commit()
        elif digital_human_render_config_changed(previous, cfg):
            _mark_digital_human_output_changed(project, db)
        return cfg


_SLIDE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _assert_safe_slide_id(slide_id: str) -> None:
    if not _SLIDE_ID_RE.match(slide_id or ""):
        raise HTTPException(status_code=400, detail="slide_id 无效")


def _slide_audio_path(project: Project, slide_id: str) -> Path:
    _assert_safe_slide_id(slide_id)
    return Path(str(project.run_dir)).resolve() / "slides" / slide_id / "voice.mp3"


def _slide_digi_path(project: Project, slide_id: str) -> Path:
    _assert_safe_slide_id(slide_id)
    return _digi_dir(project) / f"digi_{slide_id}.mp4"


def _digi_audio_hash(project: Project, slide_id: str) -> str:
    if slide_id == "full":
        from digital_human_audio_service import full_audio_current
        if not full_audio_current(project.run_dir, require_timeline=True):
            return ""
    audio_path = (
        _full_audio_path(project) if slide_id == "full"
        else _slide_audio_path(project, slide_id)
    )
    return sha256_file(audio_path) or ""


# ---------------- 配置 ----------------


def _upload_digi_path(project: Project) -> Path:
    """上传模式：已生成数字人视频（整个讲解视频）。"""
    return _digi_dir(project) / "digi_upload.mp4"


def _course_audio_status(project: Project, ids: list[str]) -> tuple[dict[str, bool], str | None]:
    """Project the same per-page checks as the narration editor; never count files alone."""
    from tts_service import inspect_tts_audio_tracks

    if not ids:
        return {}, "请先在第 5 步准备旁白并生成音频。"
    tracks, active, voice_verified = inspect_tts_audio_tracks(project, ids)
    ready = {row["slide_id"]: bool(row["complete"] and voice_verified and row["slide_id"] not in active)
             for row in tracks}
    running = [str(i) for i, sid in enumerate(ids, 1) if sid in active]
    if running:
        return ready, f"第 {'、'.join(running)} 页正在生成音频，请等待完成后再导出。"
    outdated = [str(i) for i, row in enumerate(tracks, 1) if not row["complete"]]
    if outdated:
        if any(row.get("voice_config_stale") for row in tracks):
            reason = "音频缺失或与当前旁白、语音配置不符"
        else:
            reason = "音频缺失或与当前旁白不符"
        return ready, f"第 {'、'.join(outdated)} 页{reason}。请到第 5 步点击「补齐音频」。"
    if not voice_verified:
        return ready, "无法核对当前语音配置，请检查语音模型连接后再导出。"
    return ready, None


def _require_course_audio(project: Project, ids: list[str]) -> None:
    from digital_human_audio_service import FullAudioConflict

    if read_contract_slide_ids(project.run_dir) != ids:
        raise FullAudioConflict("分镜已变化，请在第 5 步核对音频后重新导出。")
    _, issue = _course_audio_status(project, ids)
    if issue:
        raise FullAudioConflict(issue)


@router.get("/api/projects/{project_id}/digital-human/config")
def get_dh_config(project_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    cfg = _load_config(project)
    # 从 Visual Contract 获取全部 slide ID（不局限于已生成过的）
    contract_ids = read_contract_slide_ids(project.run_dir)
    # 附带每页音频是否就绪、生成状态
    audio_ready, audio_export_issue = _course_audio_status(project, contract_ids)
    slides_info = {}
    for slide_id in contract_ids:
        item = cfg.get("slides", {}).get(slide_id, {})
        audio_ok = audio_ready[slide_id]
        video_exists = _slide_digi_path(project, slide_id).exists()
        stored_hash = published_audio_hash(item)
        slides_info[slide_id] = {
            "job_id": item.get("job_id"),
            "status": "publishing" if item.get("status") == "done" and should_poll_presenter(item) else item.get("status"),
            "video_exists": video_exists,
            "audio_ready": audio_ok,
            "video_stale": bool(
                (video_exists and presenter_source_stale(project.run_dir, cfg, item, slide_id=slide_id))
                or item.get("status") == "stale_audio"
                or (video_exists and stored_hash
                    and stored_hash != _digi_audio_hash(project, slide_id))
            ),
        }
    audio_ready_count = sum(1 for s in slides_info.values() if s["audio_ready"])
    # 附带整段数字人生成状态（如有）
    full_item = cfg.get("slides", {}).get("full", {})
    if full_item:
        full_exists = _slide_digi_path(project, "full").exists()
        full_stored = published_audio_hash(full_item)
        from digital_human_audio_service import full_audio_current
        full_ready = not audio_export_issue and full_audio_current(project.run_dir, require_timeline=True)
        slides_info["full"] = {
            "job_id": full_item.get("job_id"),
            "status": "publishing" if full_item.get("status") == "done" and should_poll_presenter(full_item) else full_item.get("status"),
            "video_exists": full_exists,
            "audio_ready": full_ready,
            "video_stale": bool(
                (full_exists and (not full_ready or presenter_source_stale(project.run_dir, cfg, full_item)))
                or full_item.get("status") == "stale_audio"
                or (full_exists and full_stored
                    and full_stored != sha256_file(_full_audio_path(project)))
            ),
        }
    readiness = presenter_readiness(project.run_dir)
    output_readiness = {
        "enabled": readiness["enabled"], "ready": readiness["ready"], "issues": readiness["issues"],
        "message": None if readiness["ready"] else presenter_blocking_message(readiness),
        "duration_sec": readiness["presenter"]["duration_sec"],
        "expected_duration_sec": readiness["presenter"]["expected_duration_sec"],
    }
    return {
        "success": True,
        "config": {
            "enabled": cfg.get("enabled"),
            "mode": cfg.get("mode"),
            "engine": cfg.get("engine"),
            "upload_start_sec": cfg.get("upload_start_sec"),
            "upload_short_video_policy": cfg.get("upload_short_video_policy"),
            "shape": cfg.get("shape"),
            "matting_mode": cfg.get("matting_mode"),
            "matting_color": cfg.get("matting_color"),
            "matting_similarity": cfg.get("matting_similarity"),
            "matting_blend": cfg.get("matting_blend"),
            "avatar_id": cfg.get("avatar_id"),
            "sync_mode": cfg.get("sync_mode"),
            "circle": cfg.get("circle"),
            "video": cfg.get("video"),
            "position": cfg.get("position"),
            "border": cfg.get("border"),
        },
        "slides": slides_info,
        "audio_ready": {
            slide_id: info["audio_ready"]
            for slide_id, info in slides_info.items()
        },
        "audio_ready_count": audio_ready_count,
        "audio_export_issue": audio_export_issue,
        "total_slides": len(contract_ids),
        "upload_video_exists": _upload_digi_path(project).exists(),
        "output_readiness": output_readiness,
    }


@router.put("/api/projects/{project_id}/digital-human/config")
def put_dh_config(
    project_id: str,
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    cfg = update_digital_human_config_with_impact(project, payload, db)
    return {"success": True, "config": cfg}


# ---------------- 上传已生成数字人视频（upload 模式） ----------------


@router.post("/api/projects/{project_id}/digital-human/upload")
async def upload_dh_video(
    project_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    _validate_upload_type(file, ALLOWED_VIDEO_MIMES)
    _validate_video_extension(file.filename)
    dest = _upload_digi_path(project)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with project_artifact_lock(project.run_dir):
        original_digest = sha256_file(dest)
        original = _load_config(project)
        original_selection = (original.get("enabled"), original.get("mode"))

    tmp = dest.with_name(f".{dest.stem}-{uuid.uuid4().hex}.tmp.mp4")
    size = 0
    digest = hashlib.sha256()
    try:
        # Stream the spooled upload into same-volume staging instead of
        # holding the entire file (up to 2 GB) in process memory.
        with tmp.open("wb") as target:
            while chunk := await file.read(min(1024 * 1024, MAX_UPLOAD_VIDEO_BYTES + 1 - size)):
                size += len(chunk)
                if size > MAX_UPLOAD_VIDEO_BYTES:
                    raise HTTPException(status_code=413, detail=f"视频超过 {MAX_UPLOAD_VIDEO_BYTES // 1048576} MB 上传上限")
                digest.update(chunk)
                target.write(chunk)
        if not size:
            raise HTTPException(status_code=400, detail="上传文件为空")
        incoming = digest.hexdigest()
        if incoming != original_digest and probe_video_metadata(tmp, repo_root=REPO_ROOT) is None:
            raise HTTPException(status_code=400, detail="视频无法解码或缺少有效画面，请上传有效视频")

        with project_artifact_lock(project.run_dir):
            current_digest = sha256_file(dest)
            previous = _load_config(project)
            cfg = {**previous, "mode": "upload", "enabled": True}
            if (current_digest not in {original_digest, incoming} or (
                (previous.get("enabled"), previous.get("mode")) != original_selection and cfg != previous
            )):
                raise HTTPException(status_code=409, detail="上传期间讲师视频或模式已经变化，请刷新后重试。")
            changed = current_digest != incoming
            if changed:
                tmp.replace(dest)
            if cfg != previous:
                _save_config(project, cfg)
            if changed or digital_human_render_config_changed(previous, cfg):
                _mark_digital_human_output_changed(project, db)
    finally:
        tmp.unlink(missing_ok=True)
    return {
        "success": True,
        "mode": "upload",
        "filename": file.filename or dest.name,
        "bytes": size,
        "url": f"/api/projects/{project_id}/digital-human/upload/video",
    }


@router.get("/api/projects/{project_id}/digital-human/upload/video")
def get_dh_upload_video(
    project_id: str,
    db: Session = Depends(get_db),
) -> FileResponse:
    project = _project_or_404(db, project_id)
    path = _upload_digi_path(project)
    if not path.exists():
        raise HTTPException(status_code=404, detail="尚未上传数字人视频")
    return FileResponse(str(path), media_type="video/mp4")


# ---------------- 数字人服务状态 ----------------


@router.get("/api/projects/{project_id}/digital-human/health")
def dh_health(project_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    _project_or_404(db, project_id)
    client = get_digital_human_client()
    try:
        return client.health()
    except DigitalHumanUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ---------------- 形象（参考视频） ----------------


@router.post("/api/projects/{project_id}/digital-human/avatars")
async def upload_dh_avatar(
    project_id: str,
    name: str = "数字人形象",
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    client = get_digital_human_client()
    content = await file.read(MAX_AVATAR_UPLOAD_BYTES + 1)
    _validate_upload(content, file, MAX_AVATAR_UPLOAD_BYTES, ALLOWED_VIDEO_MIMES)
    if Path(file.filename or "").suffix.lower() not in {".mp4", ".mov"}:
        raise HTTPException(status_code=422, detail="请上传 MP4 或 MOV 实拍底片")
    digest = sha256_bytes(content)
    with project_artifact_lock(project.run_dir):
        reusable = next((avatar for avatar, saved_hash in project_avatars(project.run_dir).items()
                         if saved_hash == "footage-v2:" + digest), None)
    if reusable:
        return {"success": True, "avatar_id": reusable, "name": name, "reused": True}
    import tempfile

    with tempfile.NamedTemporaryFile(
        suffix=Path(file.filename or "avatar.mp4").suffix or ".mp4",
        delete=False,
    ) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        result = client.upload_avatar(name, tmp_path)
        if result.get("avatar_id"):
            with project_artifact_lock(project.run_dir):
                register_project_avatar(project.run_dir, result["avatar_id"], "footage-v2:" + digest)
        return result
    except DigitalHumanUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = exc.response.json().get("detail", "实拍底片上传失败")
        raise HTTPException(status_code=status, detail=detail) from exc
    except Exception as exc:
        logger.exception("upload_avatar 内部错误")
        raise HTTPException(status_code=500, detail=f"内部错误: {exc}")
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


@router.get("/api/projects/{project_id}/digital-human/avatars")
def list_dh_avatars(project_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    client = get_digital_human_client()
    try:
        owned = project_avatars(project.run_dir)
        return {"success": True, "avatars": [avatar for avatar in client.list_avatars()
                                             if str(owned.get(avatar.get("avatar_id"), "")).startswith(("footage-v1:", "footage-v2:"))]}
    except DigitalHumanUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ---------------- ComfyUI 工作流模板上传 ----------------


# ---------------- 生成任务（手动触发） ----------------


def _submit_dh(project: Project, slide_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    from digital_human_job_submission import PresenterSubmissionDependencies, submit_presenter_job

    def build(cfg):
        if cfg.get("mode") == "upload":
            raise HTTPException(status_code=409, detail="成品视频模式无需模型生成，请直接上传视频")
        avatar = str(payload.get("avatar_id") or cfg.get("avatar_id") or "").strip()
        if not avatar:
            raise HTTPException(status_code=400, detail="请先上传并选择真人实拍底片")
        if not str(project_avatars(project.run_dir).get(avatar, "")).startswith(("footage-v1:", "footage-v2:")):
            raise HTTPException(status_code=403, detail="实拍底片不属于当前项目")
        if avatar != cfg.get("avatar_id"):
            raise HTTPException(status_code=409, detail="请先保存实拍底片选择，再生成视频")
        audio = _full_audio_path(project) if slide_id == "full" else _slide_audio_path(project, slide_id)
        if slide_id == "full":
            from digital_human_audio_service import full_audio_current
            if not full_audio_current(project.run_dir, require_timeline=True):
                raise HTTPException(status_code=409, detail="整段语音缺失或视频时间线已变化，请重新导出与视频对齐的整段语音")
        if not audio.is_file():
            raise HTTPException(status_code=400, detail="旁白音频未生成")
        from tts_artifacts import is_audio_confirmed
        from digital_human_source_service import footage_offset

        if not is_audio_confirmed(project.run_dir, read_contract_slide_ids(project.run_dir)):
            raise HTTPException(status_code=409, detail="请先在第 5 步确认课程旁白音频")
        profile = str(payload.get("sync_mode") or cfg["sync_mode"])
        if profile != cfg["sync_mode"]:
            raise HTTPException(status_code=409, detail="请先保存口型质量档位")
        engine = normalize_engine(payload.get("engine") or cfg.get("engine"))
        if engine != normalize_engine(cfg.get("engine")):
            raise HTTPException(status_code=409, detail="请先保存对口型引擎选择")
        windows = []
        page_audio_hashes = []
        if slide_id == "full":
            from pipeline_lifecycle import read_json_file
            record = read_json_file(audio.with_suffix(".source.json")) or {}
            from digital_human_audio_service import PRESENTER_RENDER_FPS
            inputs_by_id = {
                item.get("slide_id"): str(item.get("sha256") or "")
                for item in record.get("inputs", [])
                if isinstance(item, dict)
            }
            for item in record.get("timeline", []):
                windows.append((item["end_frame"] - item["start_frame"]) / PRESENTER_RENDER_FPS)
                sid = item.get("slide_id")
                src_hash = inputs_by_id.get(sid, "")
                page_audio_hashes.append(
                    f"{src_hash}:{item.get('audio_offset_frames', 0)}:{item['end_frame'] - item['start_frame']}"
                    if src_hash else ""
                )
        window_radius = float((cfg.get("circle") or DEFAULT_CIRCLE).get("r", DEFAULT_CIRCLE["r"]))
        return {"avatar_id": avatar, "audio_path": str(audio), "slide_id": slide_id,
                "page_windows": windows, "page_audio_hashes": page_audio_hashes,
                "backend": engine, "window_radius": window_radius,
                "offset_sec": footage_offset(project.run_dir, slide_id),
                "sync_mode": profile}
    try:
        result = submit_presenter_job(project.run_dir, slide_id, PresenterSubmissionDependencies(
            read_config=lambda: _load_config(project), write_config=lambda cfg: _save_config(project, cfg),
            build_payload=build, create_job=lambda body: get_digital_human_client().create_job(payload=body),
            impact_snapshot=lambda: snapshot_impacts(project.run_dir,
                affected=("digital human media",), slide_ids=(slide_id,)),
        ))
    except DigitalHumanSubmissionRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except DigitalHumanUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"提交数字人任务未确认，请核对同一任务状态：{exc}") from exc
    return {"success": True, "job_id": result.get("job_id"), "status": result.get("status")}


@router.post("/api/projects/{project_id}/digital-human/generate/{slide_id}")
def generate_dh(project_id: str, slide_id: str, payload: Optional[Dict[str, Any]] = None,
                db: Session = Depends(get_db)) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    _assert_safe_slide_id(slide_id)
    return _submit_dh(project, slide_id, payload or {})


@router.post("/api/projects/{project_id}/digital-human/generate-full")
def generate_dh_full(project_id: str, payload: Optional[Dict[str, Any]] = None,
                     db: Session = Depends(get_db)) -> Dict[str, Any]:
    return _submit_dh(_project_or_404(db, project_id), "full", payload or {})


_publishing_jobs: set[tuple[str, str]] = set()
_publication_guard = threading.Lock()
_SUBMISSION_VISIBILITY_GRACE_SEC = 90


@contextmanager
def _claim_presenter_download(run_dir: str, job_id: str):
    key = (str(run_dir), job_id)
    with _publication_guard:
        claimed = key not in _publishing_jobs
        if claimed:
            _publishing_jobs.add(key)
    try:
        yield claimed
    finally:
        if claimed:
            with _publication_guard:
                _publishing_jobs.discard(key)


def _presenter_inputs_changed(project: Project, cfg: dict, item: dict, slide_id: str) -> str | None:
    if presenter_source_stale(project.run_dir, cfg, item, pending=True, slide_id=slide_id):
        return "stale_source"
    if str(item.get("audio_sha256") or "") != _digi_audio_hash(project, slide_id):
        return "stale_audio"
    return None


def _presenter_not_visible(project: Project, slide_id: str, job_id: str) -> dict:
    """A definitive 404 is not an indefinite retry loop or a license to resubmit."""
    with project_artifact_lock(project.run_dir):
        cfg = _load_config(project)
        item = (cfg.get("slides") or {}).get(slide_id) or {}
        if item.get("job_id") != job_id:
            return {"stale": True, "status": "stale_source"}
        if item.get("status") == "submission_rejected":
            return {"status": "submission_rejected", "error": "服务已拒绝提交，请检查输入或稍后重试。"}
        try:
            recent = time.time() - float(item.get("submitted_at") or 0) < _SUBMISSION_VISIBILITY_GRACE_SEC
        except (TypeError, ValueError):
            recent = False
        if item.get("status") in {"submitting", "submission_unknown"} and recent:
            return {"status": "submission_unknown", "retry_after_sec": 5, "video_exists": False}
        if item.get("status") != "awaiting_retry":
            item["status"] = "awaiting_retry"
            _save_config(project, cfg)
        return {
            "status": "awaiting_retry", "video_exists": False,
            "error": "服务未找到原任务。可以重试同一生成请求，系统不会分配新的任务标识。",
        }


def _bind_presenter_result(project: Project, cfg: dict, item: dict, job_id: str,
                           staged: Path, destination: Path) -> None:
    """Publish the file and its input binding, retaining the old file on error."""
    backup = staged.with_suffix(".rollback.mp4")
    had_previous = destination.is_file()
    if had_previous:
        try:
            os.link(destination, backup)
        except OSError:
            shutil.copy2(destination, backup)
    installed = False
    keep_backup = False
    try:
        os.replace(staged, destination)
        installed = True
        item["status"] = "done"
        item["published"] = {
            "job_id": job_id, "audio_sha256": item.get("audio_sha256"),
            "source_sha256": item.get("source_sha256"),
        }
        item.pop("pending_request", None)
        _save_config(project, cfg)
    except Exception:
        if installed:
            if had_previous:
                keep_backup = True
                os.replace(backup, destination)
                keep_backup = False
            else:
                destination.unlink(missing_ok=True)
        raise
    finally:
        if not keep_backup:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not clean presenter backup", exc_info=True)


@router.get("/api/projects/{project_id}/digital-human/jobs/{job_id}")
def get_dh_job(
    project_id: str,
    job_id: str,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    owned = next(((sid, entry) for sid, entry in (_load_config(project).get("slides") or {}).items()
                  if isinstance(entry, dict) and entry.get("job_id") == job_id), None)
    if not owned:
        raise HTTPException(status_code=404, detail="当前项目不存在此数字人任务")
    slide_id, owned_item = owned
    _assert_safe_slide_id(slide_id)
    destination = _slide_digi_path(project, slide_id)
    if (owned_item.get("status") == "done" and (owned_item.get("published") or {}).get("job_id") == job_id
            and destination.is_file()):
        cfg = _load_config(project)
        stale = presenter_source_stale(project.run_dir, cfg, owned_item, slide_id=slide_id)
        stale = stale or presenter_audio_stale(project.run_dir, owned_item, slide_id)
        return {"success": True, "job": {
            "job_id": job_id, "slide_id": slide_id, "status": "done",
            "video_exists": not stale, "stale": stale,
        }}

    client = get_digital_human_client()
    try:
        job = client.get_job(job_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return {"success": True, "job": {"job_id": job_id, "slide_id": slide_id, **_presenter_not_visible(project, slide_id, job_id)}}
        raise HTTPException(status_code=503, detail="暂时无法查询数字人任务，请稍后重试") from exc
    except (DigitalHumanUnavailable, httpx.RequestError) as exc:
        raise HTTPException(status_code=503, detail="暂时无法查询数字人任务，请稍后重试") from exc
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="数字人服务结果格式无效") from exc

    if not isinstance(job, dict) or job.get("slide_id") != slide_id:
        raise HTTPException(status_code=502, detail="数字人服务返回了与当前页面不匹配的结果")
    status = job.get("status")
    if status not in {"done", "failed"}:
        return {"success": True, "job": job}
    with project_artifact_lock(project.run_dir):
        cfg = _load_config(project)
        item = (cfg.get("slides") or {}).get(slide_id) or {}
        if item.get("job_id") != job_id:
            return {"success": True, "job": {**job, "stale": True}}
        stale = _presenter_inputs_changed(project, cfg, item, slide_id)
        if stale:
            item["status"] = stale
            _save_config(project, cfg)
            return {"success": True, "job": {**job, "stale": True, "video_exists": False}}
        if (item.get("published") or {}).get("job_id") == job_id and destination.is_file():
            return {"success": True, "job": {**job, "status": "done", "video_exists": True}}
        next_state = "failed" if status == "failed" else "publishing"
        if item.get("status") != next_state:
            item["status"] = next_state
            _save_config(project, cfg)
    if status == "failed":
        return {"success": True, "job": job}

    with _claim_presenter_download(project.run_dir, job_id) as claimed:
        if not claimed:
            return {"success": True, "job": {**job, "status": "publishing", "video_exists": False, "publication_pending": True}}
        temporary = destination.with_name(f".{destination.stem}-{uuid.uuid4().hex}.tmp.mp4")
        alpha_temporary = destination.with_name(f".{destination.stem}-{uuid.uuid4().hex}.tmp.alpha.mp4")
        has_alpha = False
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            client.download_result(job_id, temporary)
            if not probe_video_metadata(temporary, repo_root=REPO_ROOT):
                raise ValueError("数字人服务返回的视频无法解码")
            if job.get("alpha_url") and hasattr(client, "download_alpha"):
                try:
                    if client.download_alpha(job_id, alpha_temporary) and probe_video_metadata(alpha_temporary, repo_root=REPO_ROOT):
                        has_alpha = True
                except Exception:
                    logger.warning("Optional alpha matte download failed for job %s", job_id, exc_info=True)
            with project_artifact_lock(project.run_dir):
                cfg = _load_config(project)
                item = (cfg.get("slides") or {}).get(slide_id) or {}
                if item.get("job_id") != job_id:
                    return {"success": True, "job": {**job, "stale": True, "video_exists": False}}
                stale = _presenter_inputs_changed(project, cfg, item, slide_id)
                if stale:
                    item["status"] = stale
                    _save_config(project, cfg)
                    return {"success": True, "job": {**job, "stale": True, "video_exists": False}}
                if (item.get("published") or {}).get("job_id") != job_id or not destination.is_file():
                    _bind_presenter_result(project, cfg, item, job_id, temporary, destination)
                    from digital_human_matting import alpha_matte_path_for, alpha_matte_seal_path, seal_alpha_matte
                    alpha_dest = alpha_matte_path_for(destination)
                    if has_alpha and alpha_temporary.is_file():
                        os.replace(alpha_temporary, alpha_dest)
                        seal_alpha_matte(destination, alpha_dest, backend="paired_avatar_matte")
                    else:
                        alpha_dest.unlink(missing_ok=True)
                        alpha_matte_seal_path(destination).unlink(missing_ok=True)
                    try:
                        resolve_impacts(
                            project.run_dir, affected=("digital human media",), slide_ids=(slide_id,),
                            snapshot=item.get("impact_snapshot") or [],
                        )
                        if slide_id == "full" and cfg.get("enabled") and cfg.get("mode") == "latentsync":
                            _mark_digital_human_output_changed(project, db)
                    except Exception:
                        logger.exception("Published presenter exists; downstream review update failed")
        except Exception:
            logger.exception("Could not publish presenter job %s", job_id)
            return {"success": True, "job": {
                **job, "status": "publication_failed", "video_exists": False, "publication_pending": True,
                "publication_error": "数字人视频保存失败，请检查磁盘空间和权限，系统将继续尝试。",
            }}
        finally:
            for cleanup in (temporary, alpha_temporary):
                try:
                    cleanup.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not clean presenter staging file for job %s", job_id, exc_info=True)
    return {"success": True, "job": {**job, "status": "done", "video_exists": True, "publication_pending": False}}


@router.on_event("startup")
def start_presenter_result_monitor() -> None:
    from digital_human_result_monitor import start_monitor
    start_monitor()


@router.get("/api/projects/{project_id}/digital-human/slides/{slide_id}/video")
def get_dh_slide_video(
    project_id: str,
    slide_id: str,
    db: Session = Depends(get_db),
) -> FileResponse:
    project = _project_or_404(db, project_id)
    path = _slide_digi_path(project, slide_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="数字人视频尚未生成")
    return FileResponse(str(path), media_type="video/mp4")


# ---------------- 圆形窗口合成（导出） ----------------


@router.post("/api/projects/{project_id}/digital-human/composite/{slide_id}")
def compose_dh_slide(
    project_id: str,
    slide_id: str,
    payload: Optional[Dict[str, Any]] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    project = _project_or_404(db, project_id)
    cfg = _load_config(project)
    # 上传模式优先用已上传的讲解视频；否则用按页生成的数字人视频
    upload_video = _upload_digi_path(project)
    use_upload = cfg.get("mode") == "upload" and upload_video.exists()
    digi = upload_video if use_upload else _slide_digi_path(project, slide_id)
    if not digi.exists():
        raise HTTPException(status_code=400, detail="数字人视频未就绪：请先上传已生成的讲解视频")
    if not use_upload:
        if presenter_source_stale(project.run_dir, cfg, cfg.get("slides", {}).get(slide_id) or {}, slide_id=slide_id):
            raise HTTPException(status_code=409, detail="讲师照片或动作视频已变化，请重新生成讲师视频")
        entry = cfg.get("slides", {}).get(slide_id) or {}
        if presenter_audio_stale(project.run_dir, entry, slide_id):
            raise HTTPException(
                status_code=409,
                detail="该页旁白音频已更新，旧数字人视频与口型不再匹配；请重新生成该页数字人视频后再合成。",
            )

    body = payload or {}
    circle = body.get("circle") if isinstance(body.get("circle"), dict) else cfg.get("circle")
    video = body.get("video") if isinstance(body.get("video"), dict) else cfg.get("video")
    shape = str(body.get("shape") or cfg.get("shape") or "circle")
    position = body.get("position") if isinstance(body.get("position"), dict) else cfg.get("position")
    border = body.get("border") if isinstance(body.get("border"), dict) else cfg.get("border")
    _assert_safe_slide_id(slide_id)
    default_output = (_digi_dir(project) / f"composite_{slide_id}.mp4").resolve()
    requested_output = str(body.get("output") or "").strip()
    if requested_output and Path(requested_output).resolve() != default_output:
        raise HTTPException(status_code=400, detail="合成视频必须保存到当前项目的默认输出路径")
    if not default_output.is_relative_to(Path(project.run_dir).resolve()):
        raise HTTPException(status_code=400, detail="合成输出路径超出当前项目")
    output = str(default_output)
    base_video = str(body.get("base_video") or "").strip() or None
    if base_video:
        base_path = Path(base_video)
        if not base_path.is_absolute():
            base_path = Path(project.run_dir) / base_path
        base_path = base_path.resolve()
        if not base_path.is_relative_to(Path(project.run_dir).resolve()):
            raise HTTPException(status_code=400, detail="底层视频必须属于当前项目")
        if not base_path.is_file() or base_path.suffix.lower() != ".mp4":
            raise HTTPException(status_code=400, detail="底层视频必须是已存在的 MP4 文件")
        if base_path == default_output:
            raise HTTPException(status_code=400, detail="输入视频与输出视频不能相同")
        base_video = str(base_path)

    client = get_digital_human_client()
    try:
        result = client.composite(
            digi_video=digi,
            base_video=base_video,
            output=output,
            circle=circle or DEFAULT_CIRCLE,
            video=video,
            position=position,
            border=border,
            shape=shape,
            start_sec=cfg.get("upload_start_sec", 0) if use_upload else 0,
            short_video_policy=cfg.get("upload_short_video_policy", "reject") if use_upload else "hold",
            matting_mode=body.get("matting_mode") or cfg.get("matting_mode"),
            matting_color=body.get("matting_color") or cfg.get("matting_color"),
            matting_similarity=body.get("matting_similarity", cfg.get("matting_similarity")),
            matting_blend=body.get("matting_blend", cfg.get("matting_blend")),
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    result["output_url"] = (
        f"/api/projects/{project_id}/digital-human/composite/{slide_id}/video"
    )
    return result


@router.get(
    "/api/projects/{project_id}/digital-human/composite/{slide_id}/video"
)
def get_dh_composite_video(
    project_id: str,
    slide_id: str,
    db: Session = Depends(get_db),
) -> FileResponse:
    project = _project_or_404(db, project_id)
    path = _digi_dir(project) / f"composite_{slide_id}.mp4"
    if not path.exists():
        raise HTTPException(status_code=404, detail="合成视频不存在")
    return FileResponse(str(path), media_type="video/mp4")


# ---------------- 整段语音导出（供离线生成数字人视频） ----------------


def _full_audio_path(project: Project) -> Path:
    return _digi_dir(project) / "audio_full.mp3"


def _find_ffmpeg() -> str:
    from scripts.media_tools import resolve_media_tool

    found = resolve_media_tool("ffmpeg", REPO_ROOT)
    if not found:
        raise HTTPException(status_code=503, detail="未找到 ffmpeg，无法导出整段语音")
    return found


def _find_ffprobe() -> str:
    from scripts.media_tools import resolve_media_tool

    found = resolve_media_tool("ffprobe", REPO_ROOT)
    if not found:
        raise HTTPException(status_code=503, detail="未找到 ffprobe")
    return found


@router.post("/api/projects/{project_id}/digital-human/export-audio")
def export_full_audio(
    project_id: str,
    payload: Optional[Dict[str, Any]] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """按页面顺序拼接全部 voice.mp3（页间加 0.6s 静音）为一段完整课程语音。"""
    project = _project_or_404(db, project_id)
    from digital_human_audio_service import export_full_audio as export_audio, FullAudioConflict
    from scripts.media_tools import probe_media_duration_sec

    previous_audio_hash = sha256_file(_full_audio_path(project))
    ids = read_contract_slide_ids(project.run_dir)
    gap = (payload or {}).get("gap_sec", 0.6)
    try:
        align_to_video = (payload or {}).get("align_to_video", True)
        if not isinstance(align_to_video, bool):
            raise ValueError("align_to_video 必须为布尔值")
        result = export_audio(project.run_dir, ids, [_slide_audio_path(project, sid) for sid in ids],
            _full_audio_path(project), gap=0.6 if gap is None else gap, ffmpeg=_find_ffmpeg(),
            run_command=subprocess.run, probe=lambda path: probe_media_duration_sec(path, repo_root=REPO_ROOT),
            align_to_video=align_to_video, validate_inputs=lambda: _require_course_audio(project, ids))
    except FullAudioConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if previous_audio_hash != sha256_file(_full_audio_path(project)):
        from invalidation_service import digital_human_full_audio_changed
        report = digital_human_full_audio_changed(project)
        if report.affected_steps:
            db.commit()
    result["url"] = f"/api/projects/{project_id}/digital-human/export-audio/file"
    return result


@router.get("/api/projects/{project_id}/digital-human/export-audio/file")
def get_full_audio(
    project_id: str,
    db: Session = Depends(get_db),
) -> FileResponse:
    project = _project_or_404(db, project_id)
    path = _full_audio_path(project)
    from digital_human_audio_service import FullAudioConflict, full_audio_current

    with project_artifact_lock(project.run_dir):
        if not path.is_file():
            raise HTTPException(status_code=404, detail="整段语音尚未导出")
        try:
            _require_course_audio(project, read_contract_slide_ids(project.run_dir))
        except FullAudioConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not full_audio_current(project.run_dir):
            raise HTTPException(status_code=409, detail="旁白音频或时间线已变化，请重新导出整段语音。")
        return FileResponse(str(path), media_type="audio/mpeg", filename="course_audio_full.mp3",
                            headers={"Cache-Control": "no-store"})
