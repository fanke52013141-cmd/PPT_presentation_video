"""One-click execution of optional digital-human presenter stage (internal Step 9)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from digital_human_contracts import default_config, load_config
from digital_human_source_service import (
    presenter_blocking_message,
    presenter_readiness,
    register_project_avatar,
)
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_config_runtime import get_config_value

logger = logging.getLogger("PPTStudio.OneClick")

_DH_POLL_INTERVAL_SEC = 2.0
_DH_POLL_TIMEOUT_SEC = 3600.0
_DH_POLL_TRANSIENT_503_MAX = 5
_DH_SUBMIT_MAX_WAIT_SEC = 1800.0
_DH_SUBMIT_RETRY_BASE_SEC = 5.0
_DH_SUBMIT_RETRY_MAX_SEC = 30.0


def _config_file(run_dir: str | Path) -> Path:
    return Path(str(run_dir)).resolve() / "planning" / "digital_human.json"


def digital_human_stage_enabled(project: Any) -> bool:
    """Return True when the one-click run should prepare the digital-human presenter.

    Project-level `planning/digital_human.json` takes precedence over the creation
    package flag `automation.digital_human_generation`, matching the annotation
    stage's per-project override semantics.
    """
    run_dir = getattr(project, "run_dir", None)
    if run_dir:
        cfg_path = _config_file(run_dir)
        if cfg_path.is_file():
            try:
                cfg = load_config(run_dir)
                return bool(cfg.get("enabled"))
            except Exception:
                return True  # Corrupt config must surface in preflight/stage instead of silent skip.
    return get_config_value(project, "automation.digital_human_generation", False) is True


def _maybe_init_digital_human_config(project: Any) -> dict[str, Any]:
    """Initialize planning/digital_human.json from creation package when opt-in is set."""
    run_dir = Path(str(project.run_dir)).resolve()
    cfg_path = _config_file(run_dir)
    if cfg_path.is_file():
        return load_config(run_dir)

    cfg = default_config()
    cfg["enabled"] = True
    cfg["mode"] = "latentsync"

    pkg_dh = get_config_value(project, "digital_human", None)
    if isinstance(pkg_dh, dict):
        if pkg_dh.get("mode") in {"latentsync", "upload"}:
            cfg["mode"] = pkg_dh["mode"]
        if pkg_dh.get("engine") in {"auto", "musetalk", "latentsync"}:
            cfg["engine"] = pkg_dh["engine"]
        sync_aliases = {
            "fast": "fast",
            "accurate": "accurate",
            "detailed": "detailed",
            "standard": "accurate",
            "high": "detailed",
        }
        mapped_sync = sync_aliases.get(str(pkg_dh.get("sync_mode") or "").strip().lower())
        if mapped_sync:
            cfg["sync_mode"] = mapped_sync
        if pkg_dh.get("shape") in {"circle", "rect", "cutout"}:
            cfg["shape"] = pkg_dh["shape"]
        if pkg_dh.get("matting_mode") in {"auto", "chromakey", "ai"}:
            cfg["matting_mode"] = pkg_dh["matting_mode"]
        avatar_id = str(pkg_dh.get("avatar_id") or "").strip()
        if avatar_id:
            cfg["avatar_id"] = avatar_id
            # Register avatar digest when the backing footage file is present locally.
            from artifact_fingerprint import sha256_file
            from repository_paths import REPO_ROOT

            avatars_dir = REPO_ROOT / "data" / "digital_human" / "avatars"
            if avatars_dir.is_dir():
                for candidate in avatars_dir.glob(f"{avatar_id}.*"):
                    if candidate.is_file():
                        digest = sha256_file(candidate)
                        if digest:
                            register_project_avatar(run_dir, avatar_id, f"footage-v2:{digest}")
                        break

    with project_artifact_lock(run_dir):
        if not cfg_path.is_file():
            write_json_atomic(cfg_path, cfg)
    return load_config(run_dir)


def _http_error_detail(exc: HTTPException) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("detail") or detail)
    return str(detail or exc)


def _run_digital_human_stage(
    project: Any,
    db: Any,
    project_id: str,
    *,
    pause_requested: Callable[[], bool] | None = None,
    on_progress: Callable[[float, str], None] | None = None,
) -> str:
    """Execute optional digital-human presenter generation for one-click runs."""
    if not digital_human_stage_enabled(project):
        return "已跳过数字人讲解（未启用）"

    cfg = _maybe_init_digital_human_config(project)
    if not cfg.get("enabled"):
        return "已跳过数字人讲解（项目已关闭）"

    readiness = presenter_readiness(project.run_dir)
    if readiness.get("ready"):
        return "数字人讲师视频已就绪（复用现有产物）"

    mode = str(cfg.get("mode") or "latentsync")
    issues = list(readiness.get("issues") or [])
    if mode == "upload":
        raise RuntimeError(presenter_blocking_message(readiness))

    blocking_non_generatable = {
        issue for issue in issues
        if issue not in {"presenter_video_missing", "presenter_audio_stale", "presenter_source_stale"}
    }
    if blocking_non_generatable:
        raise RuntimeError(presenter_blocking_message(readiness))

    import digital_human_routes as dh_routes

    def report(progress: float, message: str) -> None:
        if on_progress is not None:
            try:
                on_progress(progress, message)
            except Exception:
                logger.debug("digital_human progress callback failed", exc_info=True)

    report(0.10, "正在拼接整课旁白音频（用于数字人口型同步）")
    try:
        dh_routes.export_full_audio(project_id, {"align_to_video": True}, db=db)
    except HTTPException as exc:
        raise RuntimeError(f"导出整课音频失败：{_http_error_detail(exc)}") from exc

    if pause_requested is not None and pause_requested():
        raise RuntimeError("用户已请求暂停，数字人生成将在下次继续时执行")

    report(0.25, "正在提交整课数字人生成任务")
    submit_deadline = time.monotonic() + _DH_SUBMIT_MAX_WAIT_SEC
    submit_attempt = 0
    while True:
        if pause_requested is not None and pause_requested():
            raise RuntimeError("用户已请求暂停，数字人生成将在下次继续时执行")
        try:
            submitted = dh_routes.generate_dh_full(project_id, {}, db=db)
            break
        except HTTPException as exc:
            if exc.status_code in {429, 503} and time.monotonic() < submit_deadline:
                submit_attempt += 1
                delay = min(_DH_SUBMIT_RETRY_MAX_SEC, _DH_SUBMIT_RETRY_BASE_SEC * submit_attempt)
                report(
                    0.25,
                    f"数字人服务繁忙（HTTP {exc.status_code}），{int(delay)} 秒后自动排队重试（第 {submit_attempt} 次）",
                )
                remaining = max(0.0, submit_deadline - time.monotonic())
                sleep_total = min(delay, remaining)
                slept = 0.0
                while slept < sleep_total:
                    if pause_requested is not None and pause_requested():
                        raise RuntimeError("用户已请求暂停，数字人生成将在下次继续时执行")
                    step = min(0.5, sleep_total - slept)
                    time.sleep(step)
                    slept += step
                continue
            raise RuntimeError(f"提交数字人生成任务失败：{_http_error_detail(exc)}") from exc

    job_id = str(
        submitted.get("job_id")
        or (submitted.get("job") or {}).get("job_id")
        or ""
    ).strip()
    initial_status = str(
        submitted.get("status")
        or (submitted.get("job") or {}).get("status")
        or ""
    ).strip().lower()

    if initial_status != "done":
        if not job_id:
            raise RuntimeError("数字人服务未返回有效任务编号（job_id）")
        deadline = time.monotonic() + _DH_POLL_TIMEOUT_SEC
        consecutive_503 = 0
        while True:
            if pause_requested is not None and pause_requested():
                raise RuntimeError("用户已请求暂停，数字人任务仍在后台运行，可稍后智能继续")
            try:
                res = dh_routes.get_dh_job(project_id, job_id, db=db)
                consecutive_503 = 0
            except HTTPException as exc:
                if exc.status_code == 503 and consecutive_503 < _DH_POLL_TRANSIENT_503_MAX:
                    consecutive_503 += 1
                    time.sleep(_DH_POLL_INTERVAL_SEC)
                    continue
                raise RuntimeError(f"查询数字人任务失败：{_http_error_detail(exc)}") from exc

            job = res.get("job") if isinstance(res, dict) and isinstance(res.get("job"), dict) else res
            state = str((job or {}).get("status") or "").strip().lower()
            if state == "done":
                break
            if state in {
                "failed",
                "error",
                "cancelled",
                "submission_rejected",
                "awaiting_retry",
                "stale_source",
                "stale_audio",
            }:
                detail = str((job or {}).get("error") or (job or {}).get("detail") or state)
                raise RuntimeError(f"数字人生成失败：{detail}")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"数字人生成超时（>{int(_DH_POLL_TIMEOUT_SEC)}s），请在第 7 步检查任务状态")

            raw_prog = (job or {}).get("progress")
            try:
                num = float(raw_prog) if raw_prog is not None else 0.0
                frac = max(0.0, min(1.0, num / 100.0 if num > 1.0 else num))
            except (TypeError, ValueError):
                frac = 0.0
            detail_text = str((job or {}).get("progress_detail") or "").strip()
            stage_label = "数字人排队中" if state in {"queued", "pending", "submitting"} else "数字人口型合成中"
            suffix = f" · {detail_text}" if detail_text else f"（{int(round(frac * 100))}%）"
            report(0.25 + 0.70 * frac, f"{stage_label}{suffix}")
            time.sleep(_DH_POLL_INTERVAL_SEC)

    final_readiness = presenter_readiness(project.run_dir)
    if not final_readiness.get("ready"):
        raise RuntimeError(presenter_blocking_message(final_readiness))
    report(1.0, "数字人讲师视频已生成并就绪")
    return "数字人讲师视频已生成并就绪"
