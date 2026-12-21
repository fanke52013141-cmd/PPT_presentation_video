"""Project-owned motion sources and generation-input freshness."""
from __future__ import annotations

import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path
import uuid

from artifact_fingerprint import sha256_bytes, sha256_file
from scripts.media_tools import probe_video_metadata
from pipeline_lifecycle import read_json_file, write_json_atomic


def project_avatars(run_dir: str | Path) -> dict:
    value = read_json_file(Path(run_dir) / "planning/digital_human/avatar_sources.json")
    return value if isinstance(value, dict) else {}


def register_project_avatar(run_dir: str | Path, avatar_id: str, digest: str) -> None:
    registry = project_avatars(run_dir)
    if registry.get(avatar_id) != digest:
        registry[avatar_id] = digest
        write_json_atomic(Path(run_dir) / "planning/digital_human/avatar_sources.json", registry)


def motion_path(run_dir: str | Path, source: str) -> Path:
    if source == "default":
        from repository_paths import DEFAULT_PORTRAIT_MOTION_VIDEO
        return Path(DEFAULT_PORTRAIT_MOTION_VIDEO)
    if source != "custom":
        raise ValueError("动作来源必须为 default 或 custom")
    return Path(run_dir) / "planning/digital_human/motion_reference.mp4"


def motion_summary(run_dir: str | Path, source: str) -> dict:
    path = motion_path(run_dir, source)
    metadata = probe_video_metadata(path) if path.is_file() else None
    return {"source": source, "exists": bool(metadata), "metadata": metadata}


def save_motion_video(run_dir: str | Path, content: bytes) -> bool:
    """Caller holds the project artifact lock; identical uploads are no-ops."""
    if not content:
        raise ValueError("动作视频为空")
    destination = motion_path(run_dir, "custom")
    if sha256_file(destination) == sha256_bytes(content):
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name("motion-" + uuid.uuid4().hex + ".mp4")
    try:
        temporary.write_bytes(content)
        if not probe_video_metadata(temporary):
            raise ValueError("动作视频无法解码或缺少有效画面")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def generation_source_fingerprint(run_dir: str | Path, config: dict, *, slide_id: str = "full") -> str:
    if config.get("mode") != "latentsync":
        return ""
    from digital_human_contracts import normalize_engine

    avatar = config.get("avatar_id")
    digest = project_avatars(run_dir).get(avatar)
    engine = normalize_engine(config.get("engine"))
    payload = ["lipsync-v2", engine, avatar, digest, config.get("sync_mode"), footage_offset(run_dir, slide_id)]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def presenter_source_stale(run_dir: str | Path, config: dict, entry: dict, *, pending: bool = False, slide_id: str = "full") -> bool:
    binding = entry if pending else (entry.get("published") or {})
    if config.get("mode") != "latentsync":
        return False
    try:
        return binding.get("source_sha256") != generation_source_fingerprint(run_dir, config, slide_id=slide_id)
    except ValueError:
        return True


def published_audio_hash(entry: dict) -> str:
    published = entry.get("published") or {}
    return str(published.get("audio_sha256") or (
        entry.get("audio_sha256") if entry.get("status") == "done" and not entry.get("pending_request") else ""
    ) or "")


def presenter_audio_stale(run_dir: str | Path, entry: dict, slide_id: str) -> bool:
    stored = published_audio_hash(entry)
    if not stored:
        return True
    if slide_id == "full":
        from digital_human_audio_service import full_audio_current
        path = Path(run_dir) / "planning/digital_human/audio_full.mp3"
        return not full_audio_current(run_dir, require_timeline=True) or stored != sha256_file(path)
    return stored != sha256_file(Path(run_dir) / "slides" / slide_id / "voice.mp3")


PRESENTER_END_TOLERANCE_SEC = 0.5

PRESENTER_ISSUE_MESSAGES = {
    "presenter_config_invalid": "讲师配置损坏，请返回第 7 步重新保存，再生成 MP4。",
    "upload_video_missing": "已启用数字人讲解，但未找到上传的成品视频；请返回第 7 步重新上传。",
    "upload_video_invalid": "无法读取已上传讲师视频的时长，请重新上传可播放的文件并检查 FFprobe。",
    "upload_start_invalid": "讲师视频的起始时间必须为非负秒数，且早于视频结束时间。",
    "upload_video_too_short": "讲师视频短于课程，请换一段视频、调早起点，或明确启用循环播放。",
    "presenter_video_missing": "讲师视频尚未生成；请先在第 7 步生成讲师视频后再渲染。",
    "footage_missing": "请返回第 7 步上传并选择真人实拍底片。",
    "presenter_source_stale": "实拍底片或口型档位已变化，请在第 7 步重新生成讲师视频。",
    "presenter_audio_stale": "课程旁白音频已变化，请在第 7 步重新生成讲师视频。",
}


def presenter_blocking_message(readiness: dict) -> str:
    issues = readiness.get("issues") or []
    return PRESENTER_ISSUE_MESSAGES.get(
        issues[0] if issues else None, "数字人讲师素材未就绪，请返回第 7 步检查。",
    )


def upload_timing_issue(start, duration: float, policy: str, lesson_duration: float | None = None) -> str | None:
    try:
        value = float(start)
    except (TypeError, ValueError):
        return "upload_start_invalid"
    if not math.isfinite(value) or value < 0 or value >= duration:
        return "upload_start_invalid"
    if policy == "reject" and lesson_duration is not None and duration - value + PRESENTER_END_TOLERANCE_SEC < lesson_duration:
        return "upload_video_too_short"
    return None


@lru_cache(maxsize=32)
def _inspect_uploaded_media(path: str, _revision: tuple[int, ...]) -> dict | None:
    return probe_video_metadata(path)


def _upload_metadata(path: Path) -> dict | None:
    try:
        observed = path.stat()
        key = (observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns, observed.st_ino)
    except OSError:
        return None
    # Do not cache persistent failures: FFprobe may become available later.
    result = _inspect_uploaded_media(str(path), key)
    if result is None:
        _inspect_uploaded_media.cache_clear()
    return result


def _estimate_lesson_duration(run_dir: Path) -> float | None:
    """Use the same planned page duration as Remotion, without preparing video."""
    from scripts.build_remotion_props import compute_slide_presentation_duration
    from visual_contract_service import read_contract_slide_ids
    from project_storage import slide_file

    durations = []
    for slide_id in read_contract_slide_ids(run_dir):
        timeline = read_json_file(slide_file(run_dir, slide_id, "audio_timeline.json"))
        animation = read_json_file(slide_file(run_dir, slide_id, "animation_timeline.json"))
        if not isinstance(timeline, dict):
            return None
        duration = compute_slide_presentation_duration(timeline, animation if isinstance(animation, dict) else {})
        if not math.isfinite(duration) or duration <= 0:
            return None
        durations.append(duration)
    if not durations:
        return None
    from render_frame_plan import RENDER_FPS, total_frames
    return total_frames(round(sum(durations), 3)) / RENDER_FPS


def presenter_readiness(run_dir: str | Path, config: dict | None = None) -> dict:
    """Read-only local preflight shared by Web output and Agent observation."""
    from digital_human_contracts import DIGITAL_HUMAN_DEFAULT_MODE, InvalidPresenterConfig, load_config

    root = Path(run_dir)
    checks: dict[str, list[str]] = {"motion": [], "presenter": [], "audio": []}
    config_error = False
    try:
        cfg = config if isinstance(config, dict) else load_config(root, strict=True)
    except InvalidPresenterConfig:
        config_error = True
        cfg = {}

    enabled = config_error or bool(cfg.get("enabled"))
    mode = str(cfg.get("mode") or DIGITAL_HUMAN_DEFAULT_MODE)
    motion = {"source": str(cfg.get("motion_source") or "default"), "exists": False}
    source_stale = audio_stale = video_exists = False
    duration = expected = None

    if config_error:
        checks["presenter"].append("presenter_config_invalid")
    elif enabled:
        digi_dir = root / "planning" / "digital_human"
        video = digi_dir / ("digi_upload.mp4" if mode == "upload" else "digi_full.mp4")
        try:
            video_exists = video.is_file() and video.stat().st_size > 0
        except OSError:
            video_exists = False
        if mode == "upload":
            if video_exists:
                info = _upload_metadata(video)
                duration = (info or {}).get("duration_sec")
                if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
                    checks["presenter"].append("upload_video_invalid")
                else:
                    policy = str(cfg.get("upload_short_video_policy") or "reject")
                    expected = _estimate_lesson_duration(root) if policy == "reject" else None
                    issue = upload_timing_issue(cfg.get("upload_start_sec", 0), duration, policy, expected)
                    if issue:
                        checks["presenter"].append(issue)
        else:
            if not str(project_avatars(root).get(cfg.get("avatar_id"), "")).startswith(("footage-v1:", "footage-v2:")):
                checks["presenter"].append("footage_missing")
            entry = (cfg.get("slides") or {}).get("full") or {}
            source_stale = video_exists and presenter_source_stale(root, cfg, entry)
            audio_stale = video_exists and presenter_audio_stale(root, entry, "full")
        if not video_exists:
            checks["presenter"].append("upload_video_missing" if mode == "upload" else "presenter_video_missing")
        if source_stale:
            checks["presenter"].append("presenter_source_stale")
        if audio_stale:
            checks["audio"].append("presenter_audio_stale")

    issues = [issue for reasons in checks.values() for issue in reasons]
    return {
        "enabled": enabled, "mode": mode, "required": enabled, "ready": not issues,
        "motion": motion,
        "presenter": {
            "video_exists": video_exists, "source_stale": source_stale, "audio_stale": audio_stale,
            "duration_sec": duration, "expected_duration_sec": expected,
        },
        "checks": checks, "issues": issues,
    }


def footage_offset(run_dir: str | Path, slide_id: str) -> float:
    if slide_id == "full":
        return 0.0
    from digital_human_audio_service import presenter_slide_timing
    from render_frame_plan import RENDER_FPS, frame_index
    from visual_contract_service import read_contract_slide_ids

    ids = read_contract_slide_ids(run_dir)
    if slide_id not in ids:
        raise ValueError("当前页不在分镜中")
    index = ids.index(slide_id)
    if not index:
        return 0.0
    # The selected footage position follows the start of the rendered lesson
    # page, including earlier reveal time and narration padding.
    elapsed = sum(presenter_slide_timing(run_dir, candidate)[0] for candidate in ids[:index])
    return frame_index(round(elapsed, 3)) / RENDER_FPS
