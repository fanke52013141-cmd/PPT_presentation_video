"""One-click generation orchestrator v2.

The orchestrator uses the same in-process production service facade as the web
routes. It does not create an HTTP client or route requests back into the app.

Scope:
- start a single in-process job per project;
- write resumable status to planning/one_click_status.json;
- execute existing steps in order;
- pause/fail with a blocking error when an existing step fails.

This is not a durable distributed queue. It is a local-app convenience layer that
keeps the user-facing workflow simple while preserving manual recovery paths.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass
import json
import logging
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from one_click_resume_policy import (
    STAGE_INTERNAL_STEP,
    automatic_ai_mask_enabled,
    build_resume_plan,
    has_article as _has_article,
    has_fresh_narration as _has_fresh_narration,
    storyboard_script_resume_action,
    run_dir as _run_dir,
    slide_ids as _slide_ids,
    slides_requiring_images as _slides_requiring_images,
    slides_requiring_image_review,
    storyboard_rebuild_reasons as _storyboard_rebuild_reasons,
)
from project_profile_store import DEFAULT_QUALITY_GATES, load_profile  # noqa: F401  (source guard asserts the gate wiring import)
from pipeline_lifecycle import project_artifact_lock
from pipeline_state import current_step_after_completion
from one_click_run_store import run_path as _run_status_path, read_run as _read_run, list_run_ids as _list_run_ids
from tts_provider_service import normalize_tts_provider
from video_render_service import RENDER_STAGE_PROGRESS
from one_click_annotation_stage import (
    AnnotationPausedByUser,
    _run_auto_annotation_stage,
)
from one_click_digital_human_stage import (
    _run_digital_human_stage,
    digital_human_stage_enabled as _digital_human_stage_enabled,
)
from project_config_runtime import get_config_value
from project_execution_guard import project_execution_guard
from project_storage import safe_child, safe_identifier
from artifact_fingerprint import sha256_file, sha256_json
from sqlalchemy import inspect as inspect_orm
from sqlalchemy.exc import InvalidRequestError
from account_context import get_current_account_id, reset_current_account_id, set_current_account_id
from agent_idempotency_service import AgentIdempotencyService, IdempotencyConflictError
import generation_control
import generation_governor

STATUS_FILENAME = "one_click_status.json"
STATUS_VERSION = "one_click_orchestrator_v2"

# Agent/UI review checkpoints pause *between* existing stages.  This keeps the
# production stage implementations unchanged while making review decisions
# durable and resumable.
_REVIEW_CHECKPOINT_AFTER_STAGE = {
    "storyboard": "storyboard_review",
    "images": "image_review",
    "ai_mask": "mask_review",
    "narration": "narration_review",
    "tts": "audio_review",
    "render": "video_review",
}

logger = logging.getLogger(__name__)


# Map a review_policy to the first checkpoint where the pipeline should pause.
# The orchestrator re-evaluates the policy after each checkpoint so that
# policies with multiple gates (e.g. all_stages) pause at every boundary.
_POLICY_CHECKPOINTS: dict[str, list[str]] = {
    "none": [],
    "images_and_video": ["image_review", "video_review"],
    "all_stages": [
        "storyboard_review",
        "image_review",
        "mask_review",
        "narration_review",
        "audio_review",
        "video_review",
    ],
}


def _stop_at_from_policy(policy: str) -> str:
    """Return the first pending review checkpoint for *policy*.

    Returns an empty string when the policy requires no review gates.
    """
    checkpoints = _POLICY_CHECKPOINTS.get((policy or "none").strip().lower(), [])
    return checkpoints[0] if checkpoints else ""


def _next_stop_at_from_policy(policy: str, after_checkpoint: str) -> str:
    """Return the next checkpoint after *after_checkpoint* for *policy*."""
    checkpoints = _POLICY_CHECKPOINTS.get((policy or "none").strip().lower(), [])
    try:
        idx = checkpoints.index(after_checkpoint)
    except ValueError:
        return ""
    if idx + 1 < len(checkpoints):
        return checkpoints[idx + 1]
    return ""


_STAGE_TO_STEP = {stage_id: str(step) for stage_id, step in STAGE_INTERNAL_STEP.items()}
STAGES = [
    ("preflight", "预检查"),
    ("storyboard", "生成分镜"),
    ("images", "生成全部图片"),
    ("confirm_images", "确认整页图片并准备场景"),
    ("ai_mask", "AI Mask 标注"),
    ("narration", "生成演讲稿"),
    ("tts", "合成并确认音频"),
    ("annotation", "勾画标注"),
    ("digital_human", "生成数字人讲解"),
    ("render", "渲染视频"),
]

_RUNNING_LOCK = threading.RLock()
_STATUS_IO_LOCK = threading.RLock()
_RUNNING: dict[str, threading.Thread] = {}
_PAUSE_REQUESTS: set[str] = set()

DEFAULT_ONE_CLICK_MAX_CONCURRENT_PROJECTS = 2
_MIN_ONE_CLICK_MAX_CONCURRENT_PROJECTS = 1
_MAX_ONE_CLICK_MAX_CONCURRENT_PROJECTS = 8


def one_click_max_concurrent_projects() -> int:
    """Return max concurrent one-click projects (default 2, bounded 1..8)."""
    raw: Any = None
    if _DEPENDENCIES is not None:
        try:
            raw = _DEPENDENCIES.get_setting("one_click_max_concurrent_projects", None)
        except Exception:
            raw = None
    if raw is None or str(raw).strip() == "":
        raw = os.environ.get("PPT_STUDIO_ONE_CLICK_MAX_CONCURRENT_PROJECTS")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ONE_CLICK_MAX_CONCURRENT_PROJECTS
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return DEFAULT_ONE_CLICK_MAX_CONCURRENT_PROJECTS
    return max(
        _MIN_ONE_CLICK_MAX_CONCURRENT_PROJECTS,
        min(_MAX_ONE_CLICK_MAX_CONCURRENT_PROJECTS, value),
    )


class _OneClickProjectGate:
    """FIFO multi-project execution gate so parallel one-click runs queue and wait."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.RLock())
        self._active: list[str] = []
        self._waiters: list[str] = []

    def max_concurrent(self) -> int:
        return one_click_max_concurrent_projects()

    def acquire(
        self,
        project_id: str,
        *,
        on_queued: Callable[[int, int], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        last_reported: tuple[int, int] | None = None
        with self._cond:
            if project_id in self._active:
                return True
            if project_id not in self._waiters:
                self._waiters.append(project_id)
        while True:
            notify_payload: tuple[int, int] | None = None
            with self._cond:
                if is_cancelled is not None and is_cancelled():
                    if project_id in self._waiters:
                        self._waiters.remove(project_id)
                    self._cond.notify_all()
                    return False
                limit = self.max_concurrent()
                if (
                    len(self._active) < limit
                    and self._waiters
                    and self._waiters[0] == project_id
                ):
                    self._waiters.pop(0)
                    self._active.append(project_id)
                    self._cond.notify_all()
                    return True
                if project_id not in self._waiters:
                    self._waiters.append(project_id)
                pos = self._waiters.index(project_id) + 1
                if (pos, limit) != last_reported:
                    last_reported = (pos, limit)
                    notify_payload = (pos, limit)
            if notify_payload is not None and on_queued is not None:
                try:
                    on_queued(notify_payload[0], notify_payload[1])
                except Exception:
                    logger.debug("on_queued callback failed for %s", project_id, exc_info=True)
            with self._cond:
                if is_cancelled is not None and is_cancelled():
                    continue
                limit = self.max_concurrent()
                if (
                    len(self._active) < limit
                    and self._waiters
                    and self._waiters[0] == project_id
                ):
                    continue
                self._cond.wait(timeout=0.5)

    def release(self, project_id: str) -> None:
        with self._cond:
            if project_id in self._active:
                self._active.remove(project_id)
            if project_id in self._waiters:
                self._waiters.remove(project_id)
            self._cond.notify_all()

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {
                "active": list(self._active),
                "queued": list(self._waiters),
                "max_concurrent": self.max_concurrent(),
            }

    def position(self, project_id: str) -> int | None:
        with self._cond:
            if project_id in self._waiters:
                return self._waiters.index(project_id) + 1
            return None

    def reset(self) -> None:
        with self._cond:
            self._active.clear()
            self._waiters.clear()
            self._cond.notify_all()


_ONE_CLICK_RUN_GATE = _OneClickProjectGate()


@dataclass(frozen=True)
class OneClickDependencies:
    session_factory: Callable[[], Any]
    project_model: Any
    get_setting: Callable[..., Any]
    resolve_media_tool: Callable[[str], Any]
    repo_root: Path
    read_project_article_source: Callable[..., Any]
    write_project_log: Callable[..., None]
    inspect_tts_preflight: Callable[[dict[str, Any]], dict[str, Any]]
    pipeline_service_factory: Callable[[Any, str], Any]


_DEPENDENCIES: OneClickDependencies | None = None


def configure_one_click_dependencies(
    dependencies: OneClickDependencies,
) -> OneClickDependencies:
    global _DEPENDENCIES
    _DEPENDENCIES = dependencies
    return dependencies


def get_one_click_dependencies() -> OneClickDependencies:
    if _DEPENDENCIES is None:
        raise RuntimeError("One-click dependencies have not been configured")
    return _DEPENDENCIES


class QualityGateFailure(RuntimeError):
    def __init__(self, message: str, *, pause: bool) -> None:
        super().__init__(message)
        self.pause = pause


class ManualModeOneClickError(ValueError):
    """Raised when a manual project is sent to the unattended pipeline."""


class ReviewConflictError(ValueError):
    """The requested decision no longer matches the active checkpoint."""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


_TERMINAL_RUN_STATES = {
    "completed",
    "paused",
    "failed",
    "cancelled",
    "waiting_for_review",
    "waiting_for_user",
}


def _run_elapsed_seconds(status: dict[str, Any], now: str | None = None) -> int:
    """Return wall-clock duration for this one-click invocation.

    ``started_at`` predates resumable runs, so the dedicated run fields are
    authoritative whenever present. Legacy status files still fall back to
    ``started_at`` without losing their existing progress information.
    """
    started_at = str(status.get("run_started_at") or status.get("started_at") or "")
    finished_at = str(status.get("run_finished_at") or now or _now())
    if not started_at:
        return 0
    try:
        elapsed = datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)
    except (TypeError, ValueError):
        return 0
    return max(0, int(elapsed.total_seconds()))


def _refresh_run_timing(status: dict[str, Any], now: str) -> None:
    """Persist a stable duration once a run reaches a terminal state."""
    if status.get("status") in _TERMINAL_RUN_STATES:
        if not status.get("run_finished_at"):
            status["run_finished_at"] = now
    elif status.get("status") == "running":
        status["run_finished_at"] = ""
    status["run_elapsed_seconds"] = _run_elapsed_seconds(status, now)


def _safe_text(value: Any, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except Exception:
        return default


def _bounded_parallelism(
    project: Any,
    *,
    config_path: str,
    environment_name: str,
    default: int,
    maximum: int,
) -> int:
    """Resolve an optional package setting without allowing unsafe fan-out."""
    configured = get_config_value(
        project,
        config_path,
        os.environ.get(environment_name, default),
    )
    return max(1, min(maximum, _safe_int(configured, default)))


def _is_rate_limit_error(error: Exception) -> bool:
    """兼容入口：限流判定已下沉到 generation_governor（单一事实来源）。"""
    return generation_governor.is_rate_limit_error(error)


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return fallback


def _write_json(path: Path, value: Any) -> None:
    """原子写状态文件(R2-008):替换失败保留旧文件并上抛,绝不直写目标。

    历史"沙箱兼容"降级会原地覆盖目标文件,截断的一键状态会让运行进度
    丢失;失败时保留旧状态并显式报错才是可恢复语义。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp_path.write_text(payload, encoding="utf-8")
        last_exc: OSError | None = None
        for attempt in range(6):
            try:
                os.replace(temp_path, path)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.005 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except OSError as exc:
        raise RuntimeError(f"写入一键状态文件失败（已保留旧状态）：{path.name}: {exc}") from exc
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except Exception:
                pass


def _status_path(project: Any) -> Path:
    return _run_dir(project) / "planning" / STATUS_FILENAME


def _initial_status(project_id: str, run_id: str) -> dict[str, Any]:
    started_at = _now()
    return {
        "version": STATUS_VERSION,
        "project_id": project_id,
        "run_id": run_id,
        "status": "running",
        "current_stage": "preflight",
        "started_at": started_at,
        "updated_at": started_at,
        "completed_at": "",
        "run_started_at": started_at,
        "run_finished_at": "",
        "run_elapsed_seconds": 0,
        "video": None,
        "requested_mode": "",
        "previous_failed_stage": "",
        "effective_start_stage": "preflight",
        "revalidation": [],
        "stop_at": "",
        "review_checkpoint": "",
        "review_next_stage": "",
        "review_decision": "",
        "stages": [
            {
                "id": stage_id,
                "title": title,
                "status": "pending",
                "started_at": "",
                "finished_at": "",
                "message": "",
                "progress": 0,
                "warnings": [],
                "blocking_errors": [],
            }
            for stage_id, title in STAGES
        ],
    }


def _normalize_stage_catalog(status: dict[str, Any]) -> None:
    """Preserve historical progress by stable stage ID, not list position."""
    defaults = _initial_status("", "")["stages"]
    known = {item["id"] for item in defaults}
    saved = {}
    legacy = list(status.get("legacy_stages") or [])
    for item in status.get("stages") or []:
        if not isinstance(item, dict):
            continue
        original_id = str(item.get("id") or "")
        stage_id = "ai_mask" if original_id == "mask" else original_id
        if stage_id not in known:
            legacy.append(item)
        elif stage_id not in saved or original_id == stage_id:
            saved[stage_id] = item
    status["stages"] = [
        {**default, **saved.get(default["id"], {}), "id": default["id"], "title": default["title"]}
        for default in defaults
    ]
    if legacy:
        status["legacy_stages"] = legacy
    for key in ("current_stage", "effective_start_stage", "review_next_stage", "previous_failed_stage"):
        if status.get(key) == "mask":
            status[key] = "ai_mask"


def _status_for_project(project: Any, project_id: str) -> dict[str, Any]:
    status = _read_json(_status_path(project), {})
    if isinstance(status, dict) and status.get("run_id"):
        status = _read_run(project, str(status["run_id"])) or status
    if isinstance(status, dict) and status.get("version") in {"one_click_orchestrator_v1", STATUS_VERSION}:
        status["version"] = STATUS_VERSION
        status.setdefault("requested_mode", "")
        status.setdefault("previous_failed_stage", "")
        status.setdefault("effective_start_stage", status.get("current_stage") or "preflight")
        status.setdefault("revalidation", [])
        status.setdefault("stop_at", "")
        status.setdefault("review_checkpoint", "")
        status.setdefault("review_next_stage", "")
        status.setdefault("review_decision", "")
        _normalize_stage_catalog(status)
        if status.get("status") == "waiting_for_review":
            status.setdefault("review_revision", int(getattr(project, "revision", 0) or 0))
            if status.get("review_checkpoint") == "video_review" and not status.get("review_next_stage"):
                status["review_next_stage"] = "finalize"
        if "run_started_at" not in status:
            status["run_started_at"] = status.get("started_at") or ""
        if "run_finished_at" not in status:
            status["run_finished_at"] = (
                status.get("completed_at") or ""
                if status.get("status") in _TERMINAL_RUN_STATES
                else ""
            )
        if "run_elapsed_seconds" not in status:
            status["run_elapsed_seconds"] = _run_elapsed_seconds(status)
        return status
    return {
        "version": STATUS_VERSION,
        "project_id": project_id,
        "run_id": "",
        "status": "idle",
        "current_stage": "",
        "started_at": "",
        "updated_at": "",
        "completed_at": "",
        "run_started_at": "",
        "run_finished_at": "",
        "run_elapsed_seconds": 0,
        "video": None,
        "requested_mode": "",
        "previous_failed_stage": "",
        "effective_start_stage": "preflight",
        "revalidation": [],
        "stop_at": "",
        "review_checkpoint": "",
        "review_next_stage": "",
        "review_decision": "",
        "stages": _initial_status(project_id, "")["stages"],
    }


def _save_status(project: Any, status: dict[str, Any]) -> None:
    with _STATUS_IO_LOCK:
        now = _now()
        status["updated_at"] = now
        _refresh_run_timing(status, now)
        # The per-run record is the exact-operation history; the existing file is
        # the current-run mirror used by the Web workspace.
        if status.get("run_id"):
            _write_json(_run_status_path(project, str(status["run_id"])), status)
        _write_json(_status_path(project), status)


def _stage(status: dict[str, Any], stage_id: str) -> dict[str, Any]:
    with _STATUS_IO_LOCK:
        for item in status.get("stages", []):
            if item.get("id") == stage_id:
                return item
        item = {"id": stage_id, "title": stage_id, "status": "pending", "started_at": "", "finished_at": "", "message": "", "progress": 0, "warnings": [], "blocking_errors": []}
        status.setdefault("stages", []).append(item)
        return item


def _start_stage(project: Any, status: dict[str, Any], stage_id: str, message: str = "") -> None:
    with _STATUS_IO_LOCK:
        item = _stage(status, stage_id)
        item.update({"status": "running", "started_at": item.get("started_at") or _now(), "finished_at": "", "message": message, "progress": 0, "blocking_errors": []})
        status["status"] = "running"
        status["current_stage"] = stage_id
        _save_status(project, status)


def _finish_stage(project: Any, status: dict[str, Any], stage_id: str, message: str = "", progress: float = 1.0) -> None:
    with _STATUS_IO_LOCK:
        item = _stage(status, stage_id)
        item.update({"status": "done", "finished_at": _now(), "message": message, "progress": max(0, min(1, float(progress)))})
        _save_status(project, status)


def _pause_at_stage_boundary(
    project: Any,
    status: dict[str, Any],
    project_id: str,
    *,
    defer: bool = False,
) -> bool:
    """Honor a user pause request without starting another pipeline stage.

    Individual production operations are intentionally not interrupted: image
    generation, TTS, and rendering own external work that must reach a safe
    terminal point. This function runs before a stage starts and after each
    one finishes, retaining the completed stage and its progress for resume.
    """
    if project_id not in _PAUSE_REQUESTS and not (
        status.get("current_stage") == "render" and status.get("render_task_id")
        and status.get("pause_after_render_task_id") == status["render_task_id"]
    ):
        return False
    if defer:
        # Each branch must see the same stop request. Only the coordinator
        # publishes paused once both branches have reached a safe boundary.
        return True
    with _STATUS_IO_LOCK:
        current_stage = str(status.get("current_stage") or "")
        status.pop("pause_after_render_task_id", None)
        if current_stage == "render" and status.get("pending_video"):
            status["paused_render_stamp"] = _paused_render_stamp(project)
        status.update(
            {
                "status": "paused",
                "completed_at": _now(),
                "message": f"已在{current_stage or '当前'}阶段完成后暂停，后续阶段不会执行",
            }
        )
        _save_status(project, status)
    return True


def _review_input_stamp(project: Any, checkpoint: str) -> str:
    """Fingerprint reviewed assets, including edits made outside the Agent API."""
    root = _run_dir(project)
    reviewed_index = next(
        (_stage_index(stage) for stage, name in _REVIEW_CHECKPOINT_AFTER_STAGE.items() if name == checkpoint), 0,
    )
    paths = ["inputs/article.md", "planning/slide_script_plan.json", "planning/visual_contract.json"]
    if reviewed_index >= _stage_index("images"):
        for raw_slide_id in _slide_ids(project):
            slide_id = safe_identifier(raw_slide_id, label="slide_id")
            paths.append(f"slides/{slide_id}/visual_draft.png")
    if reviewed_index >= _stage_index("ai_mask"):
        paths.append("reveal_manifest.json")
    if reviewed_index >= _stage_index("narration"):
        paths.append("planning/narration_beats.json")
    if reviewed_index >= _stage_index("tts"):
        paths.append("planning/audio_confirmed.json")
    if checkpoint == "video_review":
        paths.extend(("planning/annotation_settings.json", "planning/digital_human.json", "remotion_props.json"))
    statuses = project.get_step_status() if hasattr(project, "get_step_status") else {}
    return sha256_json({
        "inputs": {path: sha256_file(safe_child(root, path)) for path in paths},
        "statuses": statuses,
    })


def _pause_for_requested_review(
    project: Any,
    status: dict[str, Any],
    stage_id: str,
) -> bool:
    """Persist a review pause after a completed stage when requested."""
    checkpoint = _REVIEW_CHECKPOINT_AFTER_STAGE.get(stage_id)
    if not checkpoint or status.get("stop_at") != checkpoint:
        return False
    stage_ids = [item[0] for item in STAGES]
    try:
        next_stage = stage_ids[stage_ids.index(stage_id) + 1]
    except IndexError:
        next_stage = "finalize"
    except ValueError:
        return False
    status.update(
        {
            "status": "waiting_for_review",
            "current_stage": stage_id,
            "completed_at": _now(),
            "review_checkpoint": checkpoint,
            "review_revision": int(getattr(project, "revision", 0) or 0),
            "review_input_stamp": _review_input_stamp(project, checkpoint),
            "review_next_stage": next_stage,
            "review_decision": "pending",
        }
    )
    _save_status(project, status)
    return True


# Map manual pause module names to the pipeline stage they pause before
# (「进入所选步骤前先暂停」). 勾画标注与数字人是渲染前的手动模块：自动流程
# 不会替用户执行它们，因此二者与「作品输出」共用渲染前这一个暂停点。
_MANUAL_PAUSE_BEFORE_STAGE: dict[str, str] = {
    "storyboard": "storyboard",
    "images": "images",
    "ai_mask": "ai_mask",
    "narration": "narration",
    "tts": "tts",
    "annotation": "annotation",
    "digital_human": "digital_human",
    "render": "render",
}


def _manual_pause_module(project: Any, status: dict[str, Any], stage_id: str) -> str | None:
    """Shared by the launch preflight and the actual pause boundary."""
    import json as _json

    raw = getattr(project, "manual_pause_steps", "[]") or "[]"
    try:
        pause_modules = _json.loads(raw)
    except (ValueError, TypeError):
        pause_modules = []
    if not isinstance(pause_modules, list) or not pause_modules:
        return None

    target = _MANUAL_PAUSE_BEFORE_STAGE.get(stage_id, stage_id)
    confirmed = set(status.get("manual_pause_resumed") or [])
    return next(
        (
            normalized
            for raw_name in pause_modules if isinstance(raw_name, str)
            # 存量创作包的 "mask" 归一为 "ai_mask"(旧值从未匹配过任何阶段)
            for normalized in ("ai_mask" if raw_name == "mask" else raw_name,)
            if _MANUAL_PAUSE_BEFORE_STAGE.get(normalized, normalized) == target
            and normalized not in confirmed
        ),
        None,
    )


def _planned_stages(project: Any, status: dict[str, Any], start_index: int) -> set[str]:
    """Only check downstream media tools for work before the next actual pause."""
    planned = set()
    for stage_id, _ in STAGES[start_index:]:
        if stage_id in _MANUAL_PAUSE_BEFORE_STAGE and _manual_pause_module(project, status, stage_id):
            break
        planned.add(stage_id)
        if status.get("stop_at") and _REVIEW_CHECKPOINT_AFTER_STAGE.get(stage_id) == status["stop_at"]:
            break
    return planned


def _pause_for_manual_step(
    project: Any,
    status: dict[str, Any],
    stage_id: str,
    should_run_fn: Any = None,
) -> bool:
    """Pause before *stage_id* starts if the user flagged that step.

    Unlike ``_pause_for_requested_review`` (which is driven by
    ``review_policy``), this checks the per-project ``manual_pause_steps``
    list — steps the user explicitly flagged for manual handling. The pause
    only fires when the stage is about to run; already-completed stages that
    will be skipped keep the flow moving toward the first pending stage.
    """
    module_name = _manual_pause_module(project, status, stage_id)
    if not module_name:
        return False
    if should_run_fn is not None and not should_run_fn(stage_id):
        return False

    checkpoint = _REVIEW_CHECKPOINT_AFTER_STAGE.get(stage_id, "")
    status.update(
        {
            "status": "waiting_for_user",
            "current_stage": stage_id,
            "completed_at": _now(),
            "review_checkpoint": checkpoint,
            "review_next_stage": stage_id,
            "review_decision": "pending",
            "manual_pause_module": module_name,
            "message": f"等待手动操作：{module_name}",
        }
    )
    _save_status(project, status)
    return True


def _warn_stage(project: Any, status: dict[str, Any], stage_id: str, warning: str) -> None:
    with _STATUS_IO_LOCK:
        item = _stage(status, stage_id)
        item.setdefault("warnings", []).append(_safe_text(warning, 1200))
        _save_status(project, status)


def _fail_stage(
    project: Any,
    status: dict[str, Any],
    stage_id: str,
    error: str,
    *,
    pause: bool = True,
) -> None:
    with _STATUS_IO_LOCK:
        item = _stage(status, stage_id)
        item.update({"status": "failed", "finished_at": _now(), "progress": item.get("progress") or 0})
        item.setdefault("blocking_errors", []).append(_safe_text(error, 3000))
        status["status"] = "paused" if pause else "failed"
        status["current_stage"] = stage_id
        status["completed_at"] = _now()
        _save_status(project, status)


_PARALLEL_AV_CHECKPOINTS = frozenset({"image_review", "mask_review", "narration_review", "audio_review"})
_PARALLEL_AV_STAGES = frozenset({"images", "confirm_images", "ai_mask", "narration", "tts"})


def _can_parallelize_visual_and_audio(
    project: Any,
    status: dict[str, Any],
    should_run_fn: Callable[[str], bool],
    services: Any = None,
) -> bool:
    """Return True when Visual (images/confirm/ai_mask) and Audio (narration/tts)
    branches can safely overlap without violating any review or manual pause gate.
    """
    if os.environ.get("PPT_STUDIO_ONE_CLICK_PARALLEL_AV", "1").strip() == "0":
        return False
    if get_config_value(project, "automation.parallel_audio_visual", True) is False:
        return False
    # Only parallelize when both long-running branches (images & tts) actually run.
    if not (should_run_fn("images") and should_run_fn("tts")):
        return False
    if services is not None and not (
        hasattr(services, "synthesize_audio") and hasattr(services, "confirm_audio")
    ):
        return False
    if str(status.get("stop_at") or "").strip() in _PARALLEL_AV_CHECKPOINTS:
        return False
    raw = getattr(project, "manual_pause_steps", "[]") or "[]"
    try:
        pause_modules = json.loads(raw)
    except (ValueError, TypeError):
        pause_modules = []
    if isinstance(pause_modules, list) and pause_modules:
        confirmed = set(status.get("manual_pause_resumed") or [])
        for raw_name in pause_modules:
            normalized = "ai_mask" if raw_name == "mask" else str(raw_name or "")
            if normalized in confirmed:
                continue
            target = _MANUAL_PAUSE_BEFORE_STAGE.get(normalized, normalized)
            if target in _PARALLEL_AV_STAGES and should_run_fn(target):
                return False
    return True


def _complete(
    project: Any,
    status: dict[str, Any],
    db: Any = None,
    video: Any = None,
) -> None:
    video_url = str(video.get("url") or "") if isinstance(video, dict) else ""
    if not video_url:
        # [完成基准 20260904] 一键生成的完成以视频产出为基准。
        # 没有可下载视频时绝不写 completed，避免前端误报"一键生成已完成"。
        status["status"] = "paused"
        status["completed_at"] = _now()
        status["message"] = "一键生成未产出可下载视频，未标记完成"
        item = _stage(status, "render")
        item.setdefault("blocking_errors", []).append("未产出可下载的视频文件")
        _save_status(project, status)
        return
    status["status"] = "completed"
    status["current_stage"] = ""
    status["completed_at"] = _now()
    status["video"] = video
    _save_status(project, status)
    # [同步 step_status 20260814] 一键生成完成时，把已完成的 stage 同步到数据库 step_status。
    # 必须复用 _run_pipeline 中持有 project ORM 对象的同一个 db session；另开 session 的
    # commit 不会提交该 project 的脏数据（旧实现误用未定义的 dependencies 名字并另开
    # session，导致 NameError 被 except 静默吞掉、step_status 从不落库）。
    try:
        current = project.get_step_status() if hasattr(project, "get_step_status") else {}
        updated = dict(current)
        completed_steps = sorted({
            int(step_key)
            for stage in (status.get("stages") or [])
            if stage.get("status") == "done"
            for step_key in [_STAGE_TO_STEP.get(stage.get("id", ""))]
            if step_key
        })
        # 一键完成同步只做"无降级的置 completed":complete_step 会把顺序在后的
        # completed 步降为 pending_reconfirmation,而本运行中各服务已经按真实
        # 结果写过状态(含 4/7),此处按阶段结果直接置位,不得误伤下游。
        for step in completed_steps:
            updated[str(step)] = "completed"
        if hasattr(project, "set_step_status"):
            project.set_step_status(updated)
        core_completed_steps = [step for step in completed_steps if step <= 8]
        if core_completed_steps and isinstance(getattr(project, "current_step", None), int):
            project.current_step = current_step_after_completion(
                project.current_step, core_completed_steps[-1]
            )
        if db is not None:
            db.commit()
    except Exception:
        if db is not None and hasattr(db, "rollback"):
            db.rollback()
        logger.exception("Failed to sync step_status after one-click completion")


def _error_text(exc: Exception) -> str:
    detail = getattr(exc, "detail", "")
    return _safe_text(detail or str(exc) or type(exc).__name__, 3000)


def _require_ok(payload: Any, label: str) -> dict[str, Any]:
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(f"{label} failed: {_safe_text(payload.get('message') or payload.get('detail') or payload, 3000)}")
    return payload if isinstance(payload, dict) else {"value": payload}


def _invoke(operation: Any, label: str) -> dict[str, Any]:
    try:
        return _require_ok(operation(), label)
    except Exception as exc:
        if isinstance(exc, RuntimeError) and str(exc).startswith(f"{label} failed:"):
            raise
        raise RuntimeError(f"{label} failed: {_error_text(exc)}") from exc


def _require_quality_gate(
    operation: Any,
    label: str,
    gates: dict[str, bool],
    gate_name: str,
) -> dict[str, Any]:
    try:
        return _invoke(operation, label)
    except Exception as exc:
        raise QualityGateFailure(
            str(exc),
            pause=bool(gates.get(gate_name, True)),
        ) from exc


# [render 终态轮询 20260904] start_render 只是异步提交后台渲染任务并立即返回，
# 一键生成 render 阶段的完成语义必须以"视频文件真正产出"为基准。
_RENDER_POLL_INTERVAL_SEC = 5.0
# Limit the orchestrator thread's wait, not the renderer's queue or run time.
_RENDER_POLL_TIMEOUT_SEC = 60 * 30
_RENDER_ACTIVE_STATES = {"queued", "rendering"}


def _render_stage_progress(stage: Any, reported: Any = None) -> float | None:
    if type(reported) in (int, float) and 0 < reported < 100:
        return float(reported) / 100
    mapped = RENDER_STAGE_PROGRESS.get(str(stage or ""))
    if mapped is None:
        return None
    return max(0.0, min(1.0, float(mapped) / 100.0))


def _render_status_label(payload: dict[str, Any], default: str) -> str:
    label = str(payload.get("stage_label") or default)
    if payload.get("status") == "rendering" and payload.get("heartbeat_at"):
        # One update per service heartbeat, including when a long page is rendering.
        elapsed = int(float(payload.get("elapsed_sec") or 0) // 10) * 10
        if elapsed:
            label += f" · 已用 {elapsed} 秒"
        if (payload.get("heartbeat_age_sec") or 0) >= 30:
            label += " · 等待服务响应"
    return label


def _matches_render_task(payload: dict[str, Any], task_id: str) -> bool:
    kind = payload.get("kind") or payload.get("scope")
    return payload.get("task_id") == task_id and kind in (None, "full") and not payload.get("preview_slide_id")


def _exact_rendered_video(payload: Any, task_id: str) -> dict[str, Any] | None:
    if not task_id or not isinstance(payload, dict) or not _matches_render_task(payload, task_id):
        return None
    video = payload.get("video")
    if payload.get("status") != "success" or not isinstance(video, dict) or not str(video.get("url") or "").strip():
        return None
    if (video.get("preview_slide_id") or video.get("kind") not in {None, "full"}
            or video.get("is_speed_variant") or video.get("artifact_state") not in {None, "current"}):
        return None
    if (payload.get("result_artifact_id") and video.get("artifact_id")
            and video["artifact_id"] != payload["result_artifact_id"]):
        return None
    result = dict(video)
    if payload.get("result_artifact_id"):
        result["artifact_id"] = payload["result_artifact_id"]
    return result


def _approved_render_video(services: Any, status: dict[str, Any]) -> dict[str, Any]:
    task_id = str(status.get("render_task_id") or "")
    pending_video = status.get("pending_video")
    if not task_id or not isinstance(pending_video, dict):
        raise ReviewConflictError("当前审查没有可核实的渲染产物，请驳回后重新渲染")
    video = _exact_rendered_video(services.render_video_status(task_id), task_id)
    if (not video or video.get("url") != pending_video.get("url")
            or video.get("artifact_id") != pending_video.get("artifact_id")):
        if status.get("paused_render_stamp"):
            raise ReviewConflictError("暂停时的成片已不可用，请核对后重新生成")
        raise ReviewConflictError("待审成片已不可用，请驳回后重新渲染")
    return video


def _paused_render_stamp(project: Any) -> str:
    return sha256_json({
        "revision": int(getattr(project, "revision", 0) or 0),
        "policy": getattr(project, "review_policy", None),
        "inputs": _review_input_stamp(project, "video_review"),
    })


def _resume_paused_render(project: Any, status: dict[str, Any], db: Any, stop_at: str) -> None:
    """A user paused *after* the render. Resume delivery, not production."""
    dependencies = get_one_click_dependencies()
    status_db = db if db is not None else dependencies.session_factory()
    try:
        with project_artifact_lock(project.run_dir):
            _refresh_project(db, project)
            steps = project.get_step_status() if hasattr(project, "get_step_status") else {}
            if steps.get("8") == "pending_reconfirmation" or status["paused_render_stamp"] != _paused_render_stamp(project):
                raise ReviewConflictError("暂停后项目内容已变化，请核对修改并重新生成")
            services = dependencies.pipeline_service_factory(status_db, str(project.id))
            video = _approved_render_video(services, status)
            status.pop("paused_render_stamp")
            status.pop("message", None)
            status["run_finished_at"] = ""
            if stop_at:
                status["stop_at"] = stop_at
            if not _pause_for_requested_review(project, status, "render"):
                status.pop("pending_video", None)
                _complete(project, status, db, video=video)
    finally:
        if db is None:
            status_db.close()


def _needs_render_tracking(status: dict[str, Any]) -> bool:
    """Only follow the active run's exact render, never a user pause or real failure."""
    task_id = status.get("render_task_id")
    if not task_id or status.get("current_stage") != "render":
        return False
    if status.get("status") == "running":
        return True
    # Earlier releases sent the local polling deadline through the failure
    # gate. Recover only that exact legacy diagnostic for this same task.
    if status.get("status") not in {"paused", "failed"} or status.get("interrupted"):
        return False
    item = _stage(status, "render")
    return item.get("status") == "failed" and item.get("blocking_errors") == [
        f"Step 8 render failed: 视频渲染等待超过 30 分钟仍未完成（任务 {task_id}）"
    ]


def _record_render_progress(project: Any, status: dict[str, Any], payload: dict[str, Any]) -> None:
    """Use the same progress and labels before and after the polling handoff."""
    item = _stage(status, "render")
    if payload["status"] == "queued":
        # Queued jobs carry the *next* worker stage ("validating") even
        # before the worker is allocated. Do not show fictitious progress.
        ahead = _safe_int(payload.get("queue_ahead"))
        label = "渲染排队中" + (f" · 前方还有 {ahead} 个任务" if ahead > 0 else "")
        progress = 0.0
    else:
        label = _render_status_label(payload, "视频渲染中")
        progress = _render_stage_progress(payload.get("stage"), payload.get("progress"))
    if progress is None:
        progress = item.get("progress", 0)
    if (status.get("status"), item.get("status"), item.get("progress"), item.get("message")) == (
        "running", "running", progress, label,
    ):
        return
    status.update({"status": "running", "current_stage": "render", "completed_at": "", "interrupted": False})
    item.update({"status": "running", "finished_at": "", "progress": progress, "message": label, "blocking_errors": []})
    _save_status(project, status)


def _wait_for_render_terminal(
    project: Any,
    status: dict[str, Any],
    services: Any,
    submission: dict[str, Any],
) -> dict[str, Any]:
    """轮询完整视频任务至终态，或把原任务交给持久化状态跟踪。

    - success 且有可下载视频：返回 {"video": video_payload}。
    - error/failed/interrupted/cancelled：抛 RuntimeError，
      由 _require_quality_gate 的 pause_on_render_failure 门统一处理。
    - 本地等待到限时仍在排队/渲染：保留 running，不重提、不冒充终态。
    """
    task_id = str(submission.get("task_id") or "") if isinstance(submission, dict) else ""
    if not task_id or not _matches_render_task(submission, task_id):
        raise RuntimeError("渲染未返回完整成片任务 ID")
    status["render_task_id"] = task_id
    _save_status(project, status)
    deadline = time.monotonic() + _RENDER_POLL_TIMEOUT_SEC
    while True:
        try:
            payload = services.render_video_status(task_id)
        except Exception:
            # The render was accepted. A read failure cannot establish its
            # outcome; the next status read uses a fresh database session.
            logger.warning("Deferring render tracking after a status read error", exc_info=True)
            return {"tracking_deferred": True}
        if not isinstance(payload, dict):
            payload = {}
        state = str(payload.get("status") or "idle")
        if state == "idle" or not _matches_render_task(payload, task_id):
            raise RuntimeError("无法找到本次完整视频渲染任务")
        if state == "success":
            video = _exact_rendered_video(payload, task_id)
            if video:
                return {"video": video}
            raise RuntimeError("本次视频渲染已结束，但没有本任务可下载的视频文件")
        if state not in _RENDER_ACTIVE_STATES:
            raise RuntimeError(
                str(payload.get("error") or f"视频渲染任务已终止（{state}）")
            )
        _record_render_progress(project, status, payload)
        if time.monotonic() >= deadline:
            return {"tracking_deferred": True}
        time.sleep(_RENDER_POLL_INTERVAL_SEC)


def _backup_narration(project: Any, run_id: str) -> Path | None:
    source = _run_dir(project) / "planning" / "narration_beats.json"
    if not source.is_file():
        return None
    backup = _run_dir(project) / "planning" / "backups" / f"narration_before_one_click_{run_id}.json"
    backup.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(source, backup)
    except OSError as exc:
        raise RuntimeError(f"备份现有演讲稿失败：{_error_text(exc)}") from exc
    return backup


def _load_existing_narration(
    services: Any,
    before_mutation: Callable[[], Any],
) -> dict[str, Any] | None:
    try:
        payload = services.narration()
    except Exception as exc:
        raise RuntimeError(f"读取现有演讲稿失败：{_error_text(exc)}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("读取现有演讲稿失败：返回结果不是有效对象")
    if payload.get("success") is False:
        message = _safe_text(payload.get("message") or payload.get("detail"), 1000)
        if "尚未生成" in message:
            return None
        raise RuntimeError(f"读取现有演讲稿失败：{message or '未知错误'}")
    beats = payload.get("beats")
    if not isinstance(beats, dict):
        raise RuntimeError("读取现有演讲稿失败：beats 结构无效")
    if payload.get("repair", {}).get("required"):
        before_mutation()
        try:
            payload = services.repair_narration()
        except Exception as exc:
            raise RuntimeError(f"修复现有演讲稿失败：{_error_text(exc)}") from exc
        if not isinstance(payload, dict) or payload.get("success") is False or not isinstance(payload.get("beats"), dict):
            raise RuntimeError("修复现有演讲稿失败：修复结果无效")
    return payload


def _quality_gates(project: Any) -> dict[str, bool]:
    return dict(load_profile(project)["quality_gates"])


def _should_annotate_narration(project: Any) -> bool:
    """Whether this automatic run should ask AI to add TTS delivery markup.

    The default intentionally remains false for old immutable project snapshots:
    plain narration can go straight to TTS, while the manual editor keeps its
    explicit AI-annotation action available.
    """
    return get_config_value(project, "automation.ai_narration_annotation", False) is True


def _should_annotate_ai_mask(project: Any) -> bool:
    """Whether an automatic run should generate element-level AI Masks.

    Old project snapshots intentionally default to ``False``. They retain
    the historical full-frame one-click output unless a creation package
    explicitly opts in to the element-reveal stage.
    """
    return automatic_ai_mask_enabled(project)


def _should_annotate_handdrawn_markup(project: Any) -> bool:
    """Whether an automatic run should execute Step 6 OCR + AI hand-drawn annotation."""
    return get_config_value(project, "automation.annotation_annotation", False) is True


def _stage_index(stage_id: str) -> int:
    for index, (candidate, _title) in enumerate(STAGES):
        if candidate == stage_id:
            return index
    return 0


def _resume_status(
    project: Any, project_id: str, run_id: str, mode: str, previous: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    previous = deepcopy(previous if previous is not None else _status_for_project(project, project_id))
    if mode == "resume" and previous.get("status") in ("waiting_for_review", "waiting_for_user"):
        # Preserve the completed stage and pending checkpoint until the worker
        # verifies that the caller supplied the matching approval token.
        status = previous
        status.update({"run_id": run_id, "requested_mode": mode, "completed_at": ""})
        return status, _stage_index(str(status.get("review_next_stage") or "preflight"))
    resumable_states = {"paused", "running", "failed", "completed"}
    if mode == "resume" and previous.get("status") in resumable_states:
        failed_stage = str(previous.get("current_stage") or ("render" if previous.get("status") == "completed" else "preflight"))
        if failed_stage == "preflight" and previous.get("effective_start_stage"):
            # A blocked preflight is not a request to discard a previous repair
            # plan (including older render-only retries). Revalidate its inputs.
            failed_stage = str(previous["effective_start_stage"])
        plan = build_resume_plan(project, failed_stage)
        start_index = _stage_index(str(plan["effective_start_stage"]))
        status = previous
        status.update({
            "run_id": run_id,
            "status": "running",
            "completed_at": "",
            "video": None,
            "pending_video": None,
            "render_task_id": "",
            "requested_mode": mode,
            **plan,
        })
        for item in status.get("stages", []):
            if _stage_index(str(item.get("id") or "")) >= start_index:
                item.update({
                    "status": "pending",
                    "started_at": "",
                    "finished_at": "",
                    "message": "",
                    "progress": 0,
                    "warnings": [],
                    "blocking_errors": [],
                })
        return status, start_index
    status = _initial_status(project_id, run_id)
    status["requested_mode"] = mode
    return status, 0


def _preflight_errors(
    dependencies: OneClickDependencies, project: Any, *,
    planned: set[str] | None = None, restart: bool = False,
) -> list[str]:
    from one_click_preflight import project_provider_errors, project_render_errors, required_model_roles

    if planned is None:
        planned = {stage for stage, _ in STAGES}
    errors: list[str] = []
    if planned.intersection({"preflight", "storyboard"}):
        # Reading also migrates articles from legacy briefs before validation.
        try:
            dependencies.read_project_article_source(project, required=False)
        except Exception:
            pass
        if not _has_article(project):
            errors.append("请先导入文章内容，或在创建项目时填写文章内容。")
    required = required_model_roles(project, planned, restart=restart)
    if "render" in planned:
        errors.extend(project_render_errors(project, dependencies.repo_root, planned=planned, required=required))
    if planned.intersection({"tts", "render"}):
        for tool_name in ("ffmpeg", "ffprobe"):
            if not dependencies.resolve_media_tool(tool_name):
                errors.append(f"未找到 {tool_name}")

    if not required:
        return errors
    errors.extend(project_provider_errors(project, dependencies.get_setting, required=required))
    bindings = get_config_value(project, "model_bindings", {}) or {}
    if not isinstance(bindings, dict):
        return errors  # project_provider_errors already reported the damaged snapshot
    # Resolve only the roles this run uses. A bound article-writing connection
    # cannot substitute for a missing storyboard or narration connection.
    text_roles = required.intersection({"storyboard", "visualization", "narration_annotation"})
    if any(bindings.get(role) is None for role in text_roles):
        if not str(dependencies.get_setting("llm_api_key") or "").strip():
            errors.append("未配置 LLM API Key")
    if "image_generation" in required and bindings.get("image_generation") is None:
        if not str(dependencies.get_setting("image_api_key") or "").strip():
            errors.append("未配置 图片生成 API Key")
    if "tts" not in required or get_config_value(project, "tts.connection", None) or bindings.get("tts"):
        return errors
    # ComfyUI/IndexTTS is a local provider and intentionally has no cloud
    # credential. Keep its preflight independent from the legacy TTS key
    # requirement, while still catching a missing workflow before the worker
    # thread starts.
    try:
        configured_provider = dependencies.get_setting("tts_provider", "minimax")
    except TypeError:
        configured_provider = dependencies.get_setting("tts_provider")
    provider = normalize_tts_provider(configured_provider)
    if provider == "comfyui_tts":
        try:
            endpoint = str(dependencies.get_setting("tts_endpoint", "") or "").strip()
        except TypeError:
            endpoint = str(dependencies.get_setting("tts_endpoint") or "").strip()
        if endpoint.lower().startswith(("http://", "https://")):
            endpoint = ""
        from repository_paths import resolve_comfyui_tts_workflow_path

        workflow_path = resolve_comfyui_tts_workflow_path(endpoint, dependencies.repo_root)
        if not workflow_path.is_file():
            errors.append(f"ComfyUI TTS 工作流不存在：{workflow_path}")
        else:
            inspector = getattr(dependencies, "inspect_tts_preflight", None)
            if callable(inspector):
                try:
                    workflow = json.loads(workflow_path.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError) as exc:
                    errors.append(f"ComfyUI TTS 工作流无法读取：{workflow_path}（{type(exc).__name__}）")
                else:
                    result = inspector(workflow)
                    if not isinstance(result, dict) or not result.get("success"):
                        details = []
                        if isinstance(result, dict):
                            details = [
                                _safe_text(item, 300)
                                for item in result.get("errors", []) or []
                                if _safe_text(item, 300)
                            ]
                        reason = "；".join(details) or "预检查未返回成功状态"
                        errors.append(
                            "ComfyUI/IndexTTS 不可用："
                            + reason
                            + "。请启动包含 IndexTTS 2.5 节点的 ComfyUI，并确认 http://127.0.0.1:8188/ 可打开。"
                        )
    elif not str(dependencies.get_setting("tts_api_key") or "").strip():
        errors.append("未配置 TTS API Key")
    return errors


def _has_manual_mask(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    manual = group.get("manual_mask")
    if not isinstance(manual, dict):
        return False
    rle = manual.get("rle")
    if isinstance(rle, dict) and isinstance(rle.get("runs"), list) and len(rle["runs"]) > 0:
        return True
    strokes = manual.get("strokes")
    return isinstance(strokes, list) and len(strokes) > 0


def _existing_mask_count(project: Any, slide_ids: list[str] | None = None) -> int:
    manifest = _read_json(_run_dir(project) / "reveal_manifest.json", {})
    if not isinstance(manifest, dict):
        return 0
    selected = set(slide_ids) if slide_ids is not None else None
    count = 0
    for slide in manifest.get("slides", []) or []:
        if not isinstance(slide, dict):
            continue
        if selected is not None and str(slide.get("slide_id") or "") not in selected:
            continue
        for collection_name in ("groups", "semantic_blocks"):
            for group in slide.get(collection_name, []) or []:
                if _has_manual_mask(group):
                    count += 1
    return count


def _ai_mask_quality_errors(result: dict[str, Any], existing_mask_count: int = 0) -> list[str]:
    errors: list[str] = []
    if not isinstance(result, dict):
        return ["AI Mask 返回结果不是有效对象"]
    if result.get("complete") is False:
        errors.append("AI Mask 尚未完成全部语块关联")
    processed = _safe_int(result.get("processed_slide_count") or result.get("processed"), 0)
    updated = _safe_int(result.get("updated_group_count"), 0)
    if processed == 0:
        errors.append("AI Mask 没有处理任何 slide")
    full_frame_count = len(result.get("whole_page_slide_ids") or [])
    if updated == 0 and existing_mask_count <= 0 and not (processed and processed == full_frame_count):
        errors.append("AI Mask 没有更新任何语块，且当前 manifest 中没有可复用的已有 Mask")
    for slide in result.get("slides", []) or []:
        if not isinstance(slide, dict):
            continue
        slide_id = _safe_text(slide.get("slide_id"), 100) or "unknown slide"
        unmatched_groups = _safe_int(slide.get("unmatched_group_count"), 0)
        if unmatched_groups > 0:
            errors.append(f"{slide_id} 有 {unmatched_groups} 个未匹配语块")
        vision_status = _safe_text(slide.get("vision_status"), 64).lower()
        quality = slide.get("quality") if isinstance(slide.get("quality"), dict) else {}
        if quality and not quality.get("passed"):
            coverage = float(quality.get("foreground_coverage_ratio") or 0)
            overlap = _safe_int(quality.get("overlap_pixel_count"), 0)
            unassigned = _safe_int(quality.get("unassigned_component_count"), 0)
            min_coverage = float(quality.get("minimum_foreground_coverage_ratio") or 0.995)
            pixel_ok = coverage >= min_coverage and unassigned == 0 and overlap == 0
            semantic = slide.get("semantic_quality") if isinstance(slide.get("semantic_quality"), dict) else {}
            semantic_blockers = []
            for _issue in (semantic.get("blocking_errors") or []):
                _t = _safe_text(_issue.get("type") if isinstance(_issue, dict) else str(_issue), 80)
                if _t:
                    semantic_blockers.append(_t)
            fallback_degraded = vision_status in {"deterministic_fallback", "quota_wait_timeout_fallback"}
            severe_semantic_types = {
                "dynamic_group_owns_title_region_pixels",
                "insufficient_visual_groups_for_independent_objects",
                "group_contains_multiple_independent_visual_islands",
            }
            has_severe_semantic = any(item in severe_semantic_types for item in semantic_blockers)
            if pixel_ok and semantic_blockers and not fallback_degraded and not has_severe_semantic:
                # 仅非阻断型语义布局提醒（如字幕安全区）放行并留给 review_issues；
                # 视觉模型退化为本地规则或正文侵占标题等结构错误必须诚实暴露以触发重试/复核。
                continue
            reasons = []
            if fallback_degraded:
                reasons.append(f"视觉模型退化({vision_status})")
            if coverage < min_coverage:
                reasons.append(f"覆盖率 {coverage:.2%}（需 ≥ {min_coverage:.2%}）")
            if unassigned > 0:
                reasons.append(f"未分配组件 {unassigned}")
            if overlap > 0:
                reasons.append(f"重叠 {overlap} 像素")
            if semantic_blockers:
                reasons.append("语义布局：" + "、".join(semantic_blockers))
            if not reasons:
                reasons.append("质量未通过")
            errors.append(f"{slide_id} Mask 质量未通过：" + "；".join(reasons))
    return errors


def _ai_mask_failed_slide_ids(result: dict[str, Any], fallback: list[str]) -> list[str]:
    failed: list[str] = []
    for slide in result.get("slides", []) if isinstance(result, dict) else []:
        if not isinstance(slide, dict):
            continue
        slide_id = _safe_text(slide.get("slide_id"), 100)
        quality = slide.get("quality") if isinstance(slide.get("quality"), dict) else {}
        if slide_id and (
            _safe_int(slide.get("unmatched_group_count"), 0) > 0
            or (quality and quality.get("passed") is not True)
            or bool(slide.get("review_required"))
        ):
            failed.append(slide_id)
    for issue in result.get("review_issues", []) if isinstance(result, dict) else []:
        if isinstance(issue, dict):
            slide_id = _safe_text(issue.get("slide_id"), 100)
            if slide_id:
                failed.append(slide_id)
    selected = list(dict.fromkeys(failed))
    return selected or list(fallback)


def _image_failure_outcome(slide_id: str, exc: BaseException) -> dict[str, Any]:
    """把单页失败异常归一成完整的结果记录（不是首个错误的片段）。

    ``image_workflow_service`` 抛出的 HTTPException 携带结构化的
    ``image_generation_failure``；中间层包装后的异常沿 ``__cause__`` 链
    向上查找。其他来源的异常退回到通用记录。
    """
    payload = None
    seen: set[int] = set()
    candidate: BaseException | None = exc
    while candidate is not None and id(candidate) not in seen:
        seen.add(id(candidate))
        payload = getattr(candidate, "image_generation_failure", None)
        if payload is not None:
            break
        candidate = candidate.__cause__ or candidate.__context__
    if payload is not None and hasattr(payload, "to_payload"):
        outcome = dict(payload.to_payload())
    else:
        outcome = {
            "slide_id": slide_id,
            "attempts": 1,
            "code": "unknown",
            "phase": "",
            "message": _error_text(exc),
            "retryable": False,
            "recoverable": False,
            "outcome_unknown": False,
            "status_code": None,
            "image_saved": False,
            "elapsed_sec": 0.0,
            "upstream_task_id": "",
        }
    if not str(outcome.get("slide_id") or "").strip():
        outcome["slide_id"] = slide_id
    return outcome


def _execution_plan(
    project: Any,
    project_id: str,
    run_id: str,
    mode: str,
    start_from: str,
    stop_at: str,
    approved_checkpoint: str,
    previous: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Resolve entry/continuation once, before making the new run visible."""
    status, start_index = _resume_status(project, project_id, run_id, mode, previous)
    previous_stop = str(status.get("stop_at") or "")
    policy = getattr(project, "review_policy", None) or "none"
    if status.get("status") == "waiting_for_review":
        checkpoint = str(status.get("review_checkpoint") or "")
        if not checkpoint or checkpoint != approved_checkpoint:
            raise ReviewConflictError(f"项目正在等待审查点 {checkpoint} 的审批")
        next_stage = str(status.get("review_next_stage") or "")
        if next_stage == "finalize" and checkpoint == "video_review":
            start_index = len(STAGES)
        elif next_stage not in {stage_id for stage_id, _ in STAGES}:
            raise ReviewConflictError("审查点缺少可恢复的下一阶段")
        else:
            start_index = _stage_index(next_stage)
        status.update({
            "current_stage": next_stage if next_stage != "finalize" else "render",
            "review_decision": "approved",
            "approved_checkpoints": [*(status.get("approved_checkpoints") or []), checkpoint],
            "approved_checkpoint": checkpoint,
            "review_checkpoint": "",
            "review_next_stage": "",
            "review_revision": None,
            "review_input_stamp": "",
            "stop_at": _next_stop_at_from_policy(policy, checkpoint),
        })
    elif status.get("status") == "waiting_for_user":
        next_stage = str(status.get("review_next_stage") or "")
        if next_stage not in {stage_id for stage_id, _ in STAGES}:
            raise ValueError("手动暂停缺少可恢复的下一阶段")
        resumed = list(status.get("manual_pause_resumed") or [])
        module = status.get("manual_pause_module")
        if module and module not in resumed:
            resumed.append(module)
        start_index = _stage_index(next_stage)
        status.update({
            "current_stage": next_stage,
            "review_decision": "",
            "review_checkpoint": "",
            "review_next_stage": "",
            "manual_pause_module": "",
            "manual_pause_resumed": resumed,
        })
    elif start_from:
        start_index = _stage_index(start_from)

    if not approved_checkpoint:
        previous_checkpoint_stage = next(
            (stage for stage, checkpoint in _REVIEW_CHECKPOINT_AFTER_STAGE.items() if checkpoint == previous_stop),
            "",
        )
        if stop_at:
            status["stop_at"] = stop_at
        elif not previous_checkpoint_stage or _stage_index(previous_checkpoint_stage) < start_index:
            # A resume may already start beyond earlier policy boundaries.
            # Select the first still-reachable checkpoint not already signed.
            approved = set(status.get("approved_checkpoints") or [])
            status["stop_at"] = next((
                checkpoint
                for stage_id, checkpoint in _REVIEW_CHECKPOINT_AFTER_STAGE.items()
                if checkpoint in _POLICY_CHECKPOINTS.get(str(policy).strip().lower(), [])
                and checkpoint not in approved and _stage_index(stage_id) >= start_index
            ), "")
    status["effective_start_stage"] = STAGES[start_index][0] if start_index < len(STAGES) else "finalize"
    status["status"] = "running"
    return status, start_index


def _run_preflight_stage(
    dependencies: OneClickDependencies, project: Any, project_id: str,
    status: dict[str, Any], start_index: int, *, restart: bool,
) -> bool:
    """Check active requirements and report whether a boundary pause was requested."""
    planned = _planned_stages(project, status, start_index)
    if not planned:
        return False
    message = "检查本次生成所需的配置和素材"
    if "render" in planned:
        message += "、视频渲染环境及数字人设置"
    _start_stage(project, status, "preflight", message)
    errors = _preflight_errors(dependencies, project, planned=planned, restart=restart)
    if errors:
        raise RuntimeError("预检查失败：" + "；".join(errors))
    _finish_stage(project, status, "preflight", "预检查通过")
    return _pause_at_stage_boundary(project, status, project_id)


def _handoff_render_tracking(project: Any, status: dict[str, Any], project_id: str) -> None:
    """Release worker ownership without losing a concurrently requested pause."""
    with _RUNNING_LOCK, _STATUS_IO_LOCK:
        if project_id in _PAUSE_REQUESTS:
            status["pause_after_render_task_id"] = status["render_task_id"]
            _save_status(project, status)
        if _RUNNING.get(project_id) is threading.current_thread():
            _RUNNING.pop(project_id)
            _PAUSE_REQUESTS.discard(project_id)


def _run_pipeline(
    dependencies: OneClickDependencies,
    project_id: str,
    run_id: str,
    mode: str = "resume",
    start_from: str = "",
    stop_at: str = "",
    approved_checkpoint: str = "",
    account_id: str = "default",
    launch_plan: tuple[dict[str, Any], int] | None = None,
    review_guard: _ReviewStartGuard | None = None,
) -> None:
    account_context_token = set_current_account_id(account_id)
    db = dependencies.session_factory()
    project = None
    audio_operation_id: str | None = None
    try:
        project_model = dependencies.project_model
        project = db.query(project_model).filter(project_model.id == project_id).first()
        if not project:
            return
        status, start_index = launch_plan or _execution_plan(
            project, project_id, run_id, mode, start_from, stop_at, approved_checkpoint,
        )
        if review_guard is not None and not _review_start_is_current(project, db, review_guard):
            return
        _save_status(project, status)
        gates = _quality_gates(project)
        services = dependencies.pipeline_service_factory(db, project_id)

        if start_index == len(STAGES):
            video = _approved_render_video(services, status)
            status.pop("pending_video", None)
            _complete(project, status, db, video=video)
            return

        def should_run(stage_id: str) -> bool:
            return _stage_index(stage_id) >= start_index

        def begin_if_not_pausing(stage_id: str, message: str, *, parallel: bool = False) -> bool:
            with _STATUS_IO_LOCK:
                if _pause_at_stage_boundary(project, status, project_id, defer=parallel):
                    return False
                _start_stage(project, status, stage_id, message)
                return True

        # A request can arrive between worker startup and the first operation.
        # Do not run preflight in that case; a smart resume revalidates it.
        if _pause_at_stage_boundary(project, status, project_id):
            return

        def _on_project_queued(pos: int, limit: int) -> None:
            with _STATUS_IO_LOCK:
                status["status"] = "queued"
                status["queue_position"] = pos
                status["message"] = (
                    f"排队等待中（第 {pos} 位，当前最多同时执行 {limit} 个一键生成任务）"
                )
                _save_status(project, status)

        acquired_gate = _ONE_CLICK_RUN_GATE.acquire(
            project_id,
            on_queued=_on_project_queued,
            is_cancelled=lambda: project_id in _PAUSE_REQUESTS,
        )
        if not acquired_gate:
            with _STATUS_IO_LOCK:
                status.pop("queue_position", None)
                status.update(
                    {
                        "status": "paused",
                        "completed_at": _now(),
                        "message": "已在排队阶段暂停，可随时智能继续",
                    }
                )
                _save_status(project, status)
            return
        if status.get("status") == "queued" or "queue_position" in status:
            with _STATUS_IO_LOCK:
                status["status"] = "running"
                status.pop("queue_position", None)
                status["message"] = "已获得执行槽位，开始执行一键生成"
                _save_status(project, status)
        if _pause_at_stage_boundary(project, status, project_id):
            return

        if _run_preflight_stage(dependencies, project, project_id, status, start_index, restart=mode == "restart"):
            return

        # Preflight can wait on local services. Do not begin paid work or
        # confirm inputs if they changed after the human's approval.
        if review_guard is not None and not _review_start_is_current(project, db, review_guard):
            return
        if _pause_for_manual_step(project, status, "storyboard", should_run):
            return
        if should_run("storyboard"):
            _start_stage(project, status, "storyboard", "生成或复用 visual_contract.json")
            # 与 resume 复用策略同一口径：合约文件存在且校验通过不代表可以复用。
            # 分镜规划里增删演讲稿页后 step 2 会回到 in_progress，此时必须从
            # 当前演讲稿重建可视化与合约，否则后续阶段会沿用旧合约，把已删除
            # 页面的图片和音频原样渲染进新视频。
            rebuild_reasons = (
                ["restart_requested"] if mode == "restart" else _storyboard_rebuild_reasons(project)
            )
            if rebuild_reasons:
                script_action = "regenerate" if mode == "restart" else storyboard_script_resume_action(project)
                if script_action == "review":
                    raise QualityGateFailure(
                        "文章已经变化，已保留人工或来源不明的演讲稿。请在分镜规划核对并修改或重新生成演讲稿后继续。",
                        pause=True,
                    )
                if script_action == "regenerate":
                    _require_quality_gate(
                        services.storyboard_script,
                        "Step 2 article-to-slide",
                        gates,
                        "pause_on_storyboard_validation_error",
                    )
                else:
                    # 演讲稿以用户已保存的版本为准：跳过按文章重新生成，
                    # 只重建其下游（可视化 + 合约），避免覆盖用户的手动增删改。
                    dependencies.write_project_log(
                        project,
                        "one_click_storyboard_reuse_saved_script",
                        reasons=rebuild_reasons,
                    )
                _require_quality_gate(
                    services.storyboard_visual,
                    "Step 2 slide-to-visual",
                    gates,
                    "pause_on_storyboard_validation_error",
                )
                _require_quality_gate(
                    services.storyboard_compose,
                    "Step 2 compose",
                    gates,
                    "pause_on_storyboard_validation_error",
                )
                db.refresh(project)
            _finish_stage(project, status, "storyboard", "分镜规划已就绪")
            if _pause_at_stage_boundary(project, status, project_id):
                return
            if _pause_for_requested_review(project, status, "storyboard"):
                return

        def _run_narration_stage(active_services: Any, *, parallel_mode: bool = False) -> bool:
            if not parallel_mode and _pause_for_manual_step(project, status, "narration", should_run):
                return False
            if not should_run("narration"):
                return True
            if not begin_if_not_pausing("narration", "生成或复用演讲稿", parallel=parallel_mode):
                return False
            narration_backed_up = False

            def backup_narration_once() -> None:
                nonlocal narration_backed_up
                if not narration_backed_up:
                    _backup_narration(project, run_id)
                    narration_backed_up = True

            existing_payload = _load_existing_narration(active_services, backup_narration_once)
            if existing_payload is not None:
                backup_narration_once()
            if (
                mode != "restart"
                and _has_fresh_narration(project)
                and isinstance(existing_payload, dict)
                and existing_payload.get("success") is True
                and isinstance(existing_payload.get("beats"), dict)
            ):
                init = {"beats": existing_payload["beats"]}
                _warn_stage(project, status, "narration", "已保留并复用现有演讲稿")
            else:
                init = _invoke(active_services.init_narration, "Step 6 init")
            narration_beats = init.get("beats") or {}
            annotation_enabled = _should_annotate_narration(project)
            if annotation_enabled:
                try:
                    annotated = _invoke(
                        lambda: active_services.annotate_narration(narration_beats),
                        "Step 6 annotate",
                    )
                    narration_beats = annotated.get("beats") or narration_beats
                except Exception as exc:
                    _warn_stage(project, status, "narration", f"AI TTS 标记失败，继续使用原演讲稿：{_error_text(exc)}")
            _invoke(lambda: active_services.save_narration(narration_beats), "Step 6 confirm narration")
            _finish_stage(
                project,
                status,
                "narration",
                "演讲稿已就绪" if annotation_enabled else "演讲稿已就绪（未启用 AI 语音标注）",
            )
            if parallel_mode:
                return project_id not in _PAUSE_REQUESTS
            if _pause_at_stage_boundary(project, status, project_id):
                return False
            if _pause_for_requested_review(project, status, "narration"):
                return False
            return True

        def _confirm_tts_stage(active_services: Any, *, operation_id: str) -> bool:
            # Audio files are complete at this point, and all required
            # animation timelines are ready. Binding belongs to confirmation.
            if not begin_if_not_pausing("tts", "绑定音画时间轴并技术确认"):
                return False
            generation_control.checkpoint(project_id, "tts")
            _refresh_project(db, project)
            _require_quality_gate(
                lambda: active_services.confirm_audio(operation_id=operation_id),
                "Step 7 confirm",
                gates,
                "pause_on_tts_failure",
            )
            _finish_stage(project, status, "tts", "音频已生成并通过自动技术检查（未人工试听）")
            if _pause_at_stage_boundary(project, status, project_id):
                return False
            if _pause_for_requested_review(project, status, "tts"):
                return False
            return True

        def _run_tts_stage(active_services: Any, *, parallel_mode: bool = False) -> bool:
            nonlocal audio_operation_id
            if not parallel_mode and _pause_for_manual_step(project, status, "tts", should_run):
                return False
            if not should_run("tts"):
                return True
            if not begin_if_not_pausing(
                "tts", f"合成 TTS 音频（共 {len(_slide_ids(project))} 页）",
                parallel=parallel_mode,
            ):
                return False
            audio_operation_id = generation_control.reserve(project_id, "tts")
            _require_quality_gate(
                lambda: active_services.synthesize_audio(
                    bind_timeline=False, operation_id=audio_operation_id,
                ),
                "Step 7 synthesize",
                gates,
                "pause_on_tts_failure",
            )
            if parallel_mode:
                # The coordinator confirms after joining the visual branch.
                return True
            if _pause_at_stage_boundary(project, status, project_id):
                return False
            try:
                return _confirm_tts_stage(active_services, operation_id=audio_operation_id)
            finally:
                generation_control.finish(project_id, "tts", audio_operation_id)
                audio_operation_id = None

        parallel_av = _can_parallelize_visual_and_audio(project, status, should_run, services)
        audio_thread: threading.Thread | None = None
        audio_state: dict[str, Any] = {"error": None, "stage": "", "elapsed_sec": 0.0, "synthesized": False}
        parallel_started_at = time.monotonic()
        visual_elapsed_sec = 0.0
        visual_exc: BaseException | None = None
        visual_current_stage = "images"
        visual_stage_at_error = ""
        visual_paused = False

        if parallel_av:
            audio_account_id = str(getattr(project, "account_id", "") or get_current_account_id())

            def _run_audio_branch() -> None:
                a_started = time.monotonic()
                audio_db = dependencies.session_factory()
                acct_token = set_current_account_id(audio_account_id)
                cur_stage = "narration"
                try:
                    audio_services = dependencies.pipeline_service_factory(audio_db, project_id)
                    if not _run_narration_stage(audio_services, parallel_mode=True):
                        return
                    cur_stage = "tts"
                    audio_state["synthesized"] = _run_tts_stage(audio_services, parallel_mode=True)
                except Exception as exc:
                    audio_state["error"] = exc
                    audio_state["stage"] = cur_stage
                finally:
                    audio_state["elapsed_sec"] = round(time.monotonic() - a_started, 3)
                    reset_current_account_id(acct_token)
                    try:
                        audio_db.close()
                    except Exception:
                        pass

            dependencies.write_project_log(
                project,
                "one_click_parallel_av_start",
                visual_stages=[s for s in ("images", "confirm_images", "ai_mask") if should_run(s)],
                audio_stages=[s for s in ("narration", "tts") if should_run(s)],
            )
            audio_thread = threading.Thread(
                target=_run_audio_branch,
                name=f"one-click-audio-{project_id}",
                daemon=True,
            )
            audio_thread.start()

        try:
            if _pause_for_manual_step(project, status, "images", should_run):
                return
            if _pause_at_stage_boundary(project, status, project_id, defer=parallel_av):
                return
            if should_run("images"):
                if not begin_if_not_pausing("images", "生成缺失或过期的 slide 图片", parallel=parallel_av):
                    return
                review_image_ids = slides_requiring_image_review(project)
                if review_image_ids:
                    raise QualityGateFailure(
                        f"已保留来源待核对的图片：{', '.join(review_image_ids)}。请在图片生成页重新上传原图确认来源，或明确生成新图后继续；未自动重画。",
                        pause=True,
                    )
                prompts_payload = _invoke(services.image_prompts, "Step 3 prompts")
                prompts_by_slide = {str(item.get("slide_id") or ""): item for item in prompts_payload.get("prompts", []) if isinstance(item, dict)}
                requiring_images = _slides_requiring_images(project)
                image_jobs: list[tuple[int, str, str, str]] = []
                for index, slide_id in enumerate(requiring_images, start=1):
                    item = prompts_by_slide.get(slide_id, {})
                    prompt, input_version = item.get("prompt"), item.get("input_version")
                    if not prompt or not input_version:
                        raise RuntimeError(f"缺少 {slide_id} 的生图 Prompt 或输入版本")
                    image_jobs.append((index, slide_id, prompt, input_version))

                image_workers = min(
                    _bounded_parallelism(
                        project,
                        config_path="automation.image_concurrency",
                        environment_name="PPT_STUDIO_IMAGE_CONCURRENCY",
                        default=5,
                        maximum=12,
                    ),
                    len(image_jobs),
                ) if image_jobs else 1
                from image_workflow_service import step3_image_batch_plan

                image_workers, first_contract_sid = step3_image_batch_plan(
                    project, [sid for _, sid, _, _ in image_jobs], workers=image_workers,
                )
                account_id = str(getattr(project, "account_id", "") or get_current_account_id())

                def generate_one_image(
                    index: int,
                    slide_id: str,
                    prompt: str,
                    input_version: str,
                ) -> tuple[int, str, dict[str, Any], float]:
                    worker_db = dependencies.session_factory()
                    account_token = set_current_account_id(account_id)
                    started = time.monotonic()
                    try:
                        worker_services = dependencies.pipeline_service_factory(
                            worker_db,
                            project_id,
                        )
                        result = _require_quality_gate(
                            lambda: worker_services.generate_image(
                                slide_id,
                                prompt,
                                defer_invalidation=True,
                                expected_input_version=input_version,
                            ),
                            f"Step 3 image {slide_id}",
                            gates,
                            "pause_on_image_generation_failure",
                        )
                        return index, slide_id, result, round(time.monotonic() - started, 3)
                    finally:
                        reset_current_account_id(account_token)
                        worker_db.close()

                generated = 0
                page_outcomes: list[dict[str, Any]] = []
                completed_slide_ids: list[str] = []
                if image_jobs:
                    dependencies.write_project_log(
                        project,
                        "step3_parallel_image_start",
                        submitted=len(image_jobs),
                        concurrency=image_workers,
                    )

                    # 上游额度治理（网关全局 RPM + 全局并发 + FIFO 排队）由
                    # generation_governor 在 provider 层统一负责，这里只保留**本项目**
                    # 的并发扇出上限。原先的 _AdaptiveImageLimiter 用"每项目一个、
                    # 只降不升、归 1 即抛错"的方式模拟限流，既无法约束跨账号叠加的
                    # 请求速率，又会在额度紧张时直接判死整条流水线。
                    def generate_limited_image(
                        index: int,
                        slide_id: str,
                        prompt: str,
                        input_version: str,
                    ) -> tuple[int, str, dict[str, Any], float]:
                        try:
                            return generate_one_image(index, slide_id, prompt, input_version)
                        except Exception as exc:
                            if generation_governor.is_rate_limit_error(exc) or isinstance(
                                exc, generation_governor.GovernorTimeout
                            ):
                                dependencies.write_project_log(
                                    project,
                                    "step3_parallel_image_throttled",
                                    slide_id=slide_id,
                                    reason=type(exc).__name__,
                                    detail=_safe_text(exc, 500),
                                )
                            raise

                    remaining_jobs = list(image_jobs)
                    if first_contract_sid:
                        anchor_job = next(job for job in image_jobs if job[1] == first_contract_sid)
                        remaining_jobs = [job for job in image_jobs if job[1] != first_contract_sid]
                        try:
                            _, _, _, elapsed_sec = generate_limited_image(*anchor_job)
                            generated += 1
                            completed_slide_ids.append(first_contract_sid)
                            page_outcomes.append({"slide_id": first_contract_sid, "ok": True, "elapsed_sec": elapsed_sec})
                            dependencies.write_project_log(
                                project,
                                "step3_parallel_image_success",
                                slide_id=first_contract_sid,
                                elapsed_sec=elapsed_sec,
                                role="auto_style_anchor",
                            )
                            item = _stage(status, "images")
                            item["progress"] = generated / len(image_jobs)
                            item["message"] = f"已生成首图风格锚点 {first_contract_sid}（{generated}/{len(image_jobs)}），开始并行生成其余页面"
                            _save_status(project, status)
                        except Exception as exc:
                            page_outcomes.append(_image_failure_outcome(first_contract_sid, exc))

                    # 显式的 future -> slide_id 映射：任何一页的最终结果都能准确
                    # 归位，成功页保留、失败页聚合，批次不在中途因单页错误提前结束。
                    if remaining_jobs:
                        with ThreadPoolExecutor(
                            max_workers=min(image_workers, len(remaining_jobs)),
                            thread_name_prefix="one-click-image",
                        ) as executor:
                            future_to_slide = {
                                executor.submit(
                                    generate_limited_image, index, slide_id, prompt, input_version
                                ): slide_id
                                for index, slide_id, prompt, input_version in remaining_jobs
                            }
                            for future in as_completed(future_to_slide):
                                slide_id = future_to_slide[future]
                                try:
                                    _, _, _, elapsed_sec = future.result()
                                except Exception as exc:
                                    page_outcomes.append(
                                        _image_failure_outcome(slide_id, exc)
                                    )
                                    continue
                                generated += 1
                                completed_slide_ids.append(slide_id)
                                page_outcomes.append(
                                    {
                                        "slide_id": slide_id,
                                        "ok": True,
                                        "elapsed_sec": elapsed_sec,
                                    }
                                )
                                dependencies.write_project_log(
                                    project,
                                    "step3_parallel_image_success",
                                    slide_id=slide_id,
                                    elapsed_sec=elapsed_sec,
                                )
                                item = _stage(status, "images")
                                item["progress"] = generated / len(image_jobs)
                                item["message"] = (
                                    f"已生成 {generated}/{len(image_jobs)} 张（刚完成 {slide_id}）"
                                )
                                _save_status(project, status)
                    if completed_slide_ids:
                        # 已成功图片统一收尾（延迟失效 + 单次项目级失效提交），
                        # 与失败页解耦：失败页不影响成功页的下游状态。
                        _invoke(
                            lambda: services.finalize_images(completed_slide_ids),
                            "Step 3 finalize images",
                        )
                failed_outcomes = [
                    outcome for outcome in page_outcomes if not outcome.get("ok")
                ]
                if failed_outcomes:
                    # 批次末尾统一汇总：列出全部失败页、尝试次数和原因，默认暂停；
                    # 用户点击继续后按图片完整性只补缺失页，成功页不会重做。
                    blocking_lines = [
                        "{slide_id}: 已尝试 {attempts} 次仍未成功（{code}{saved}）：{message}".format(
                            slide_id=outcome.get("slide_id"),
                            attempts=outcome.get("attempts") or 1,
                            code=outcome.get("code") or "unknown",
                            saved="，图片已保存仅收尾缺失" if outcome.get("image_saved") else "",
                            message=_safe_text(outcome.get("message") or "", 400),
                        )
                        for outcome in failed_outcomes
                    ]
                    dependencies.write_project_log(
                        project,
                        "step3_image_batch_failed",
                        requested=len(image_jobs),
                        generated=generated,
                        failed=failed_outcomes,
                    )
                    item = _stage(status, "images")
                    item.setdefault("blocking_errors", []).extend(
                        _safe_text(line, 600) for line in blocking_lines
                    )
                    _save_status(project, status)
                    attempt_summary = "、".join(
                        f"{outcome.get('slide_id')}（{outcome.get('attempts') or 1} 次）"
                        for outcome in failed_outcomes
                    )
                    raise QualityGateFailure(
                        (
                            f"已完成 {generated}/{len(image_jobs)} 张图片，其余失败页已保留失败原因。"
                            f"{attempt_summary} 自动尝试后仍未成功，已保留其他成功图片；"
                            "点击继续可补齐缺失页。"
                        ),
                        pause=bool(gates.get("pause_on_image_generation_failure", True)),
                    )
                _finish_stage(project, status, "images", f"图片已就绪，新增或刷新 {generated} 张")
                if _pause_at_stage_boundary(project, status, project_id, defer=parallel_av):
                    return
                if _pause_for_requested_review(project, status, "images"):
                    return

            if _pause_for_manual_step(project, status, "confirm_images", should_run):
                return
            if should_run("confirm_images"):
                visual_current_stage = "confirm_images"
                if not begin_if_not_pausing("confirm_images", "确认整页图片并准备视频场景", parallel=parallel_av):
                    return
                confirmation = _invoke(services.confirm_images, "Step 3 confirm")
                manifest_payload = _invoke(services.mask_manifest, "Static scene manifest")
                if manifest_payload.get("repair", {}).get("required"):
                    manifest_payload = _invoke(services.repair_mask_manifest, "Static scene repair")
                manifest = manifest_payload.get("manifest")
                if not isinstance(manifest, dict):
                    raise RuntimeError("整页场景清单返回为空")
                # When ai_mask will run immediately next, skip the throwaway full-frame
                # reveal build here (ai_mask will rewrite reveal_manifest and build once).
                will_run_ai_mask = should_run("ai_mask") and _should_annotate_ai_mask(project)
                if not will_run_ai_mask and not confirmation.get("static_scene_ready"):
                    _invoke(lambda: services.build_mask_assets(manifest), "Build full-frame scenes")
                _finish_stage(project, status, "confirm_images", "图片已确认，整页场景已准备")
                if _pause_at_stage_boundary(project, status, project_id, defer=parallel_av):
                    return

            if _pause_for_manual_step(project, status, "ai_mask", should_run):
                return
            if should_run("ai_mask"):
                visual_current_stage = "ai_mask"
                ai_mask_enabled = _should_annotate_ai_mask(project)
                if not ai_mask_enabled:
                    # Persist the explicit no-op. A skipped optional stage is
                    # complete rather than pending so status, resume, and Agent
                    # progress all reflect that the creation package chose the
                    # full-frame path.
                    _finish_stage(
                        project,
                        status,
                        "ai_mask",
                        "已跳过（创作包未启用 AI Mask 标注，使用整页展示）",
                    )
                else:
                    if not begin_if_not_pausing("ai_mask", "自动标注页面元素并构建 Reveal 场景", parallel=parallel_av):
                        return
                    slide_ids = _slide_ids(project)
                    if not slide_ids:
                        raise RuntimeError("AI Mask 标注前未找到可处理的 slide")
                    existing_mask_count = _existing_mask_count(project, slide_ids)
                    annotation_settings = {
                        # Re-run automatically generated Masks on resume, while
                        # preserving deliberate manual painting and locked groups.
                        "overwrite_existing_manual_mask": False,
                        "overwrite_existing_ai_mask": True,
                        "skip_locked_groups": True,
                    }
                    result = _require_quality_gate(
                        lambda: services.annotate_ai_mask(
                            {"settings": annotation_settings, "slide_ids": slide_ids}
                        ),
                        "Step 5 AI Mask annotate",
                        gates,
                        "pause_on_ai_mask_low_confidence",
                    )
                    quota_timeout_slides = [
                        _safe_text(slide_id, 100)
                        for slide_id in (result.get("quota_wait_timeout_slide_ids") or [])
                        if _safe_text(slide_id, 100)
                    ]
                    if quota_timeout_slides:
                        # 额度排队超时不能悄悄改变质量策略：确定性回退被明确记录，
                        # 用户可据此选择继续或稍后重跑这些页面。
                        _warn_stage(
                            project,
                            status,
                            "ai_mask",
                            "以下页面因 LLM 额度排队超时按确定性回退标注（结果已区分，可稍后重跑）："
                            + ", ".join(quota_timeout_slides),
                        )
                    quality_errors = _ai_mask_quality_errors(result, existing_mask_count)
                    if quality_errors:
                        retry_slide_ids = _ai_mask_failed_slide_ids(result, slide_ids)
                        retry_result = _require_quality_gate(
                            lambda: services.annotate_ai_mask(
                                {"settings": annotation_settings, "slide_ids": retry_slide_ids}
                            ),
                            "Step 5 AI Mask retry",
                            gates,
                            "pause_on_ai_mask_low_confidence",
                        )
                        result = retry_result
                        quality_errors = _ai_mask_quality_errors(
                            retry_result,
                            _existing_mask_count(project, retry_slide_ids),
                        )
                    if quality_errors:
                        raise QualityGateFailure(
                            "；".join(quality_errors),
                            pause=bool(gates.get("pause_on_ai_mask_low_confidence", True)),
                        )
                    manifest_payload = _invoke(services.mask_manifest, "AI Mask scene manifest")
                    if manifest_payload.get("repair", {}).get("required"):
                        manifest_payload = _invoke(
                            services.repair_mask_manifest,
                            "AI Mask scene repair",
                        )
                    manifest = manifest_payload.get("manifest")
                    if not isinstance(manifest, dict):
                        raise RuntimeError("AI Mask 场景清单返回为空")
                    _invoke(lambda: services.build_mask_assets(manifest), "Build AI Mask scenes")
                    updated = _safe_int(result.get("updated_group_count"), 0)
                    whole_page_count = len(result.get("whole_page_slide_ids") or [])
                    protected_count = len(result.get("protected_background_slide_ids") or [])
                    mask_message = f"AI Mask 标注已完成，更新 {updated} 个语义元素"
                    if whole_page_count:
                        mask_message += f"；{whole_page_count} 页背景不适合逐步揭示，使用整页展示"
                    if protected_count:
                        mask_message += f"；{protected_count} 页保留人工标注，请预览核对"
                    _finish_stage(project, status, "ai_mask", mask_message)
            if _pause_at_stage_boundary(project, status, project_id, defer=parallel_av):
                visual_paused = True
            elif _pause_for_requested_review(project, status, "ai_mask"):
                visual_paused = True
        except Exception as exc:
            visual_exc = exc
            visual_stage_at_error = visual_current_stage
        finally:
            visual_elapsed_sec = round(time.monotonic() - parallel_started_at, 3)
            if audio_thread is not None:
                audio_thread.join()
                if project_id in _PAUSE_REQUESTS:
                    _pause_at_stage_boundary(project, status, project_id)
                    visual_paused = True
                wall_elapsed_sec = round(time.monotonic() - parallel_started_at, 3)
                audio_elapsed_sec = float(audio_state.get("elapsed_sec") or 0.0)
                saved_sec = round(max(0.0, (visual_elapsed_sec + audio_elapsed_sec) - wall_elapsed_sec), 3)
                dependencies.write_project_log(
                    project,
                    "one_click_parallel_av_completed",
                    visual_elapsed_sec=visual_elapsed_sec,
                    audio_elapsed_sec=audio_elapsed_sec,
                    wall_elapsed_sec=wall_elapsed_sec,
                    saved_sec=saved_sec,
                    visual_ok=visual_exc is None,
                    audio_ok=audio_state["error"] is None,
                )

        if visual_paused and project_id in _PAUSE_REQUESTS:
            return
        if visual_exc is not None:
            if visual_stage_at_error:
                status["current_stage"] = visual_stage_at_error
                _save_status(project, status)
            raise visual_exc
        if audio_state["error"] is not None:
            if audio_state["stage"]:
                status["current_stage"] = audio_state["stage"]
                _save_status(project, status)
            raise audio_state["error"]
        if visual_paused:
            return
        if parallel_av and _pause_at_stage_boundary(project, status, project_id):
            return

        if parallel_av:
            if not audio_state["synthesized"] or audio_operation_id is None:
                raise RuntimeError("音频合成分支未完成，不能确认时间轴")
            try:
                if not _confirm_tts_stage(services, operation_id=audio_operation_id):
                    return
            finally:
                generation_control.finish(project_id, "tts", audio_operation_id)
                audio_operation_id = None
        else:
            if not _run_narration_stage(services, parallel_mode=False):
                return
            if not _run_tts_stage(services, parallel_mode=False):
                return

        if _pause_for_manual_step(project, status, "annotation", should_run):
            return
        if should_run("annotation"):
            auto_annotation = _should_annotate_handdrawn_markup(project)
            _start_stage(
                project,
                status,
                "annotation",
                "执行 AI 勾画标注（OCR 识别 → 标注规划 → 自动确认）"
                if auto_annotation
                else "检查勾画标注开关（未启用，直接跳过）",
            )
            try:
                annotation_msg = _run_auto_annotation_stage(
                    project,
                    db,
                    project_id,
                    _slide_ids(project),
                    enabled=auto_annotation,
                    pause_requested=lambda: project_id in _PAUSE_REQUESTS,
                )
            except AnnotationPausedByUser:
                if _pause_at_stage_boundary(project, status, project_id):
                    return
                raise
            _finish_stage(project, status, "annotation", annotation_msg)
            if _pause_at_stage_boundary(project, status, project_id):
                return

        if _pause_for_manual_step(project, status, "digital_human", should_run):
            return
        if should_run("digital_human"):
            dh_enabled = _digital_human_stage_enabled(project)
            _start_stage(
                project,
                status,
                "digital_human",
                "生成数字人讲解视频（拼接整课音频 → 口型同步）"
                if dh_enabled
                else "检查数字人开关（未启用，直接跳过）",
            )

            def _on_dh_progress(progress: float, message: str) -> None:
                with _STATUS_IO_LOCK:
                    item = _stage(status, "digital_human")
                    item["progress"] = max(0.0, min(1.0, float(progress)))
                    item["message"] = message
                    _save_status(project, status)

            dh_msg = _run_digital_human_stage(
                project,
                db,
                project_id,
                pause_requested=lambda: project_id in _PAUSE_REQUESTS,
                on_progress=_on_dh_progress,
            )
            _finish_stage(project, status, "digital_human", dh_msg)
            if _pause_at_stage_boundary(project, status, project_id):
                return

        video = None
        if _pause_for_manual_step(project, status, "render", should_run):
            return
        if should_run("render"):
            _start_stage(project, status, "render", "渲染最终视频")

            def _render_until_video_ready() -> dict[str, Any]:
                submission = _invoke(services.render_video, "Step 8 render")
                # start_render 只做异步提交；必须轮询到渲染任务终态、
                # 确认视频文件产出后，render 阶段才算完成。
                return _wait_for_render_terminal(project, status, services, submission)

            result = _require_quality_gate(
                _render_until_video_ready,
                "Step 8 render",
                gates,
                "pause_on_render_failure",
            )
            if result.get("tracking_deferred"):
                _handoff_render_tracking(project, status, project_id)
                return
            # The renderer commits Step 8 in a different DB session. Do not
            # sign a checkpoint against the orchestration session's stale row.
            _refresh_project(db, project)
            video = result.get("video")
            status["pending_video"] = video
            _finish_stage(project, status, "render", "视频渲染完成")
            if _pause_at_stage_boundary(project, status, project_id):
                return
            if _pause_for_requested_review(project, status, "render"):
                return

        # Defensive final boundary: prevents a conditional future stage from
        # falling through to the video-completion guard after a pause.
        if _pause_at_stage_boundary(project, status, project_id):
            return

        if not (isinstance(video, dict) and str(video.get("url") or "")):
            # 正常流程由 _wait_for_render_terminal 保证 video 有 url；这里
            # 兜底防御，确保完成事件只在视频真正产出时记录。
            raise RuntimeError("一键生成未能产出可下载的视频，不能标记完成")

        status.pop("pending_video", None)
        _complete(project, status, db, video=video)
        try:
            dependencies.write_project_log(
                project,
                "one_click_generate_completed",
                run_id=run_id,
                video=video,
                total_elapsed_seconds=status.get("run_elapsed_seconds", 0),
            )
        except Exception:
            pass
    except Exception as exc:
        try:
            if project is not None:
                status = _status_for_project(project, project_id)
                stage_id = status.get("current_stage") or "preflight"
                _fail_stage(
                    project,
                    status,
                    str(stage_id),
                    str(exc),
                    pause=getattr(exc, "pause", True),
                )
                event = "one_click_generate_paused" if getattr(exc, "pause", True) else "one_click_generate_failed"
                dependencies.write_project_log(
                    project,
                    event,
                    run_id=run_id,
                    stage=stage_id,
                    error=str(exc),
                    total_elapsed_seconds=status.get("run_elapsed_seconds", 0),
                )
        except Exception:
            pass
    finally:
        _ONE_CLICK_RUN_GATE.release(project_id)
        if audio_operation_id is not None:
            generation_control.finish(project_id, "tts", audio_operation_id)
        try:
            db.close()
        except Exception:
            pass
        with _RUNNING_LOCK, _STATUS_IO_LOCK:
            if _RUNNING.get(project_id) in (None, threading.current_thread()):
                _RUNNING.pop(project_id, None)
                _PAUSE_REQUESTS.discard(project_id)
        reset_current_account_id(account_context_token)


@dataclass(frozen=True)
class CheckpointDecision:
    checkpoint: str
    operation_id: str
    review_revision: int


def _review_status(project: Any, status: dict[str, Any], review: CheckpointDecision, *, approving: bool) -> None:
    if status.get("status") != "waiting_for_review" or not status.get("run_id"):
        raise ReviewConflictError("项目当前不在等待审查状态")
    if (review.checkpoint != status.get("review_checkpoint")
            or review.operation_id != f"pipeline:{status['run_id']}"
            or review.review_revision != status.get("review_revision")):
        raise ReviewConflictError("审批已过期，请重新读取当前审查点和运行版本")
    if status.get("review_decision") == "rejected":
        raise ReviewConflictError("该检查点已驳回，请从头重跑后提交新的审批")
    if approving:
        current_revision = int(getattr(project, "revision", 0) or 0)
        stamp = status.get("review_input_stamp")
        statuses = project.get_step_status() if hasattr(project, "get_step_status") else {}
        output_is_stale = review.checkpoint == "video_review" and statuses.get("8") == "pending_reconfirmation"
        if (output_is_stale or review.review_revision != current_revision
                or (stamp and stamp != _review_input_stamp(project, review.checkpoint))):
            raise ReviewConflictError("审查后项目内容已变化，请驳回当前审查并重新生成")


@dataclass(frozen=True)
class _ReviewStartGuard:
    review: CheckpointDecision
    awaiting_status: dict[str, Any]


def _review_start_is_current(project: Any, db: Any, guard: _ReviewStartGuard) -> bool:
    with project_artifact_lock(project.run_dir):
        _refresh_project(db, project)
        try:
            _review_status(project, guard.awaiting_status, guard.review, approving=True)
        except ReviewConflictError:
            # Preserve the old proof (not a new stamp with the old approval token).
            # A reviewer can explicitly reject this run and restart; the same
            # operation/revision cannot accidentally authorize different bytes.
            waiting = deepcopy(guard.awaiting_status)
            waiting["status"] = "waiting_for_review"
            waiting["message"] = "审批后输入已变化，未执行后续阶段；请驳回本次审查并重新生成。"
            waiting["error"] = waiting["message"]
            _save_status(project, waiting)
            return False
        return True


def _assert_automatic(project: Any) -> None:
    if str(getattr(project, "ai_mode", "auto") or "auto").strip().lower() == "manual":
        raise ManualModeOneClickError("手动模式项目不能启动一键自动化，请逐步完成各个创作环节")


def _refresh_project(db: Any, project: Any) -> None:
    refresh = getattr(db, "refresh", None)
    if refresh is None:
        return
    try:
        refresh(project)
    except InvalidRequestError as exc:
        raise ReviewConflictError("项目已删除或不可继续生成") from exc


def _sync_one_click_mode(db: Any, project: Any) -> None:
    """Web and Agent apply the same creation-package choice on an accepted start."""
    if db is None:
        return
    ai_mask = _should_annotate_ai_mask(project)
    requested = ("one_click", "reveal" if ai_mask else "full_frame", int(ai_mask))
    current = (
        getattr(project, "production_mode", None), getattr(project, "presentation_mode", None),
        getattr(project, "mask_enabled", None),
    )
    if requested != current:
        try:
            AgentIdempotencyService.bump_revision(db, project)
        except IdempotencyConflictError as exc:
            raise ReviewConflictError("项目设置刚有变化，请重新读取后启动一键生成") from exc
        project.production_mode, project.presentation_mode, project.mask_enabled = requested
        db.commit()


def start_one_click(
    project: Any,
    payload: dict[str, Any] | None = None,
    *,
    db: Any = None,
    review: CheckpointDecision | None = None,
) -> dict[str, Any]:
    _assert_automatic(project)
    project_id = str(project.id)
    payload = payload or {}
    if payload.get("approved_checkpoint"):
        raise ReviewConflictError("请使用绑定到当前任务与版本的审批入口")
    mode = str(payload.get("mode") or "resume").strip().lower()
    if mode not in {"resume", "restart"}:
        raise ValueError("mode 必须是 resume 或 restart")
    start_from = str(payload.get("start_from") or "").strip()
    valid_stages = {stage_id for stage_id, _ in STAGES}
    if start_from and start_from not in valid_stages:
        raise ValueError(f"start_from 必须是以下阶段之一: {', '.join(sorted(valid_stages))}")
    stop_at = str(payload.get("stop_at") or "").strip()
    valid_checkpoints = set(_REVIEW_CHECKPOINT_AFTER_STAGE.values())
    if stop_at and stop_at not in valid_checkpoints:
        raise ValueError(f"stop_at 必须是以下审查点之一: {', '.join(sorted(valid_checkpoints))}")

    with project_execution_guard(project_id), _RUNNING_LOCK:
        _refresh_project(db, project)
        _assert_automatic(project)
        previous = _status_for_project(project, project_id)
        review_guard = None
        if review is not None:
            with project_artifact_lock(project.run_dir):
                _review_status(project, previous, review, approving=True)
                awaiting = deepcopy(previous)
                if not awaiting.get("review_input_stamp"):
                    awaiting["review_input_stamp"] = _review_input_stamp(project, review.checkpoint)
                review_guard = _ReviewStartGuard(review, awaiting)
        thread = _RUNNING.get(project_id)
        if thread and thread.is_alive():
            if review is not None:
                raise ReviewConflictError("上一阶段仍在收尾，请稍候用同一审批请求重试")
            return {"success": True, "already_running": True, "status": previous}
        if _needs_render_tracking(previous):
            # A retry can be the first read after the worker yielded. Even if
            # that read finds a terminal result, return it instead of launching
            # (and potentially billing) an entirely new pipeline in this call.
            tracked = _reconcile_render_status(project, project_id, previous)
            return {"success": True, "started": False, "already_running": tracked["status"] == "running",
                    "status": tracked}
        if (mode == "resume" and not start_from and stop_at in {"", "video_review"}
                and previous.get("status") == "paused" and previous.get("current_stage") == "render"
                and previous.get("paused_render_stamp") and _stage(previous, "render")["status"] == "done"):
            _resume_paused_render(project, previous, db, stop_at)
            return {"success": True, "started": False, "status": previous}
        if previous.get("status") == "waiting_for_review" and review is None:
            if mode != "restart" or previous.get("review_decision") != "rejected":
                raise ReviewConflictError(f"项目正在等待审查点 {previous.get('review_checkpoint')} 的审批")
        if review and previous.get("review_next_stage") == "finalize" and not previous.get("render_task_id"):
            raise ReviewConflictError("旧审查没有可核实的渲染任务，请驳回并重新生成")

        dependencies = get_one_click_dependencies()
        run_id = str(previous["run_id"]) if review else uuid.uuid4().hex[:12]
        status, start_index = _execution_plan(
            project, project_id, run_id, mode, start_from, stop_at,
            review.checkpoint if review else "", previous,
        )
        if status.get("current_stage") == "":
            status["current_stage"] = status["effective_start_stage"]
        status.pop("paused_render_stamp", None)
        status.update({"interrupted": False, "run_finished_at": ""})
        if not review:
            status.update({"run_started_at": _now(), "run_elapsed_seconds": 0})
        if review_guard is not None and start_index == len(STAGES):
            # Final approval publishes only the reviewed result; there is no
            # next asynchronous stage and the operation ID does not change.
            status_db = db if db is not None else dependencies.session_factory()
            try:
                with project_artifact_lock(project.run_dir):
                    _review_status(project, review_guard.awaiting_status, review_guard.review, approving=True)
                    services = dependencies.pipeline_service_factory(status_db, project_id)
                    video = _approved_render_video(services, status)
                    status.pop("pending_video", None)
                    _complete(project, status, db, video=video)
            finally:
                if db is None:
                    status_db.close()
            return {"success": True, "started": False, "status": status}
        # Only a newly accepted run is allowed to synchronize project modes.
        # Approval resumes the exact existing run and must not advance the
        # revision or invalidate its own reviewed input stamp.
        if review is None:
            _sync_one_click_mode(db, project)
        if not review and previous.get("run_id"):
            archived = dict(previous)
            if archived.get("status") == "running":
                archived["interrupted"] = True
            _write_json(_run_status_path(project, str(archived["run_id"])), archived)

        with _STATUS_IO_LOCK:
            _PAUSE_REQUESTS.discard(project_id)
            _save_status(project, status)
        # The start response and the worker use independent copies of the
        # same plan. A fast worker cannot regress to the pre-launch snapshot.
        thread = threading.Thread(
            name=f"ppt-one-click-{project_id}-{run_id}",
            target=_run_pipeline,
            args=(dependencies, project_id, run_id, mode, start_from, stop_at,
                  review.checkpoint if review else "",
                  str(getattr(project, "account_id", None) or get_current_account_id()),
                  (deepcopy(status), start_index), review_guard),
            daemon=True,
        )
        _RUNNING[project_id] = thread
        try:
            thread.start()
        except BaseException:
            _RUNNING.pop(project_id, None)
            if review:
                _save_status(project, previous)
            else:
                status.update({
                    "status": "failed", "completed_at": _now(),
                    "message": "一键生成后台线程启动失败，请重试",
                })
                _save_status(project, status)
            raise
    return {"success": True, "started": True, "status": status}


def _registered_worker(project_id: str) -> threading.Thread | None:
    with _RUNNING_LOCK:
        thread = _RUNNING.get(project_id)
        return thread if thread is not None and thread.is_alive() else None


def active_one_click_operation_id(project: Any) -> str | None:
    """Return the exact operation currently occupying this local project."""
    project_id = str(project.id)
    with project_execution_guard(project_id), _RUNNING_LOCK:
        status = _status_for_project(project, project_id)
        if _registered_worker(project_id) is None:
            if not _needs_render_tracking(status):
                return None
            status = _reconcile_render_status(project, project_id, status)
            if status.get("status") != "running":
                return None
        run_id = status.get("run_id")
        return f"pipeline:{run_id}" if run_id else "pipeline:active"


def _mark_recovery_paused(
    project: Any, status: dict[str, Any], message: str, *, interrupted: bool,
) -> dict[str, Any]:
    status.pop("pause_after_render_task_id", None)
    status.update({
        "status": "paused", "interrupted": interrupted,
        "completed_at": status.get("completed_at") or _now(), "message": message,
    })
    if not interrupted:
        item = _stage(status, "render")
        item["status"] = "failed"
        item["blocking_errors"] = [message]
    _save_status(project, status)
    return status


def _reconcile_render_status(project: Any, project_id: str, status: dict[str, Any]) -> dict[str, Any]:
    """Track only the exact renderer that was durably assigned to this run."""
    task_id = str(status.get("render_task_id") or "")
    if not task_id:
        return _mark_recovery_paused(project, status, "历史记录未关联本次渲染任务，无法核实成片", interrupted=True)
    if status.get("status") in {"paused", "failed"}:
        if not _needs_render_tracking(status):
            return status
        status.update({"status": "running", "completed_at": "", "run_finished_at": ""})
        _stage(status, "render").update({"status": "running", "finished_at": "", "blocking_errors": []})
        _save_status(project, status)
    try:
        dependencies = get_one_click_dependencies()
        db = dependencies.session_factory()
        try:
            services = dependencies.pipeline_service_factory(db, project_id)
            payload = services.render_video_status(task_id)
        finally:
            db.close()
    except Exception:
        logger.debug("one-click render reconciliation unavailable", exc_info=True)
        return status   # A transient status read is not evidence of interruption.
    if not isinstance(payload, dict) or not _matches_render_task(payload, task_id):
        return _mark_recovery_paused(project, status, "未找到本次渲染任务，请重新提交", interrupted=True)
    state = str(payload.get("status") or "idle")
    if state in _RENDER_ACTIVE_STATES:
        _record_render_progress(project, status, payload)
        return status
    if state == "success":
        video = _exact_rendered_video(payload, task_id)
        if not video:
            return _mark_recovery_paused(project, status, "本次渲染未产出可下载文件", interrupted=False)
        # Fetching this request's Project can race the renderer's commit.
        # Use the now-published project's revision and step state for the
        # pause/review stamp, just like the inline worker completion path.
        orm_state = inspect_orm(project, raiseerr=False)
        _refresh_project(getattr(orm_state, "session", None), project)
        status["pending_video"] = video
        _finish_stage(project, status, "render", "视频渲染完成（已恢复跟踪）")
        if _pause_at_stage_boundary(project, status, project_id) or _pause_for_requested_review(project, status, "render"):
            return status
        # The render worker owns Step 8 in the database; recovery repairs
        # only the orchestration record, not the historical step statuses.
        status.pop("pending_video", None)
        status.update({"status": "completed", "current_stage": "", "completed_at": _now(), "video": video, "interrupted": False})
        _save_status(project, status)
        return status
    if state in {"idle", "interrupted"}:
        return _mark_recovery_paused(
            project, status, str(payload.get("error") or f"本次渲染未完成：{state}"),
            interrupted=True,
        )
    status.pop("pause_after_render_task_id", None)
    _fail_stage(project, status, "render", str(payload.get("error") or f"本次渲染未完成：{state}"),
                pause=bool(_quality_gates(project).get("pause_on_render_failure", True)))
    return status


def _delivery_view(project_id: str, status: dict[str, Any]) -> None:
    """Project current delivery onto a read-only run view, not its persisted history.

    A separate Step 8 export may resolve the user's need without completing the
    original operation. Never substitute that artifact into the run, or bypass
    a pending manual pause / Agent review.
    """
    completed = status.get("status") == "completed"
    failed_render = (
        status.get("status") in {"paused", "failed"} and status.get("current_stage") == "render"
        and _stage(status, "render").get("status") == "failed"
        and not status.get("pending_video") and not status.get("paused_render_stamp")
    )
    if not (completed or failed_render):
        return
    saved = status["video"] if isinstance(status.get("video"), dict) else {}
    task_id = str(status.get("render_task_id") or "")
    payload = {}
    try:
        dependencies = get_one_click_dependencies()
        db = dependencies.session_factory()
        try:
            if failed_render:
                # Do not poll or resume a failed task. Its history is immutable.
                from video_render_service import get_video_render_service
                payload = get_video_render_service().list_videos(db, project_id)
            else:
                services = dependencies.pipeline_service_factory(db, project_id)
                payload = services.render_video_status(task_id or None)
        finally:
            db.close()
    except Exception:
        logger.warning("Could not verify current delivery for %s", project_id, exc_info=True)
    if not isinstance(payload, dict):
        payload = {}
    exact = _exact_rendered_video(payload, task_id)
    if (completed and exact and exact.get("url") == saved.get("url")
            and exact.get("artifact_id") == saved.get("artifact_id")
            and (not exact.get("filename") or exact.get("artifact_state") == "current")):
        status.update(video=exact, current_video=exact, delivery_state="current")
        return

    # Only the publisher's current full outputs are eligible. A stale exact
    # task, preview or speed variant cannot stand in for a current master.
    other = next((item for item in payload.get("videos") or [] if (
        isinstance(item, dict) and item.get("kind") == "full" and item.get("artifact_state") == "current"
        and not item.get("preview_slide_id") and not item.get("is_speed_variant")
        and item.get("url") and item.get("artifact_id") and item["artifact_id"] != saved.get("artifact_id")
    )), None)
    if other:
        status.update(delivery_state="other_current", current_video=other, video=None)
        status["message"] = "当前项目另有匹配成片，以下为上次一键生成记录。"
        return
    if not completed:
        return

    # Fail closed in this response only. Restoring the exact inputs or file
    # makes the completed task deliverable again without a write or a rerun.
    outcome = "unverified"
    message = "暂时无法核实上次成片，请刷新状态或在作品输出中检查。"
    if task_id and _matches_render_task(payload, task_id) and payload.get("status") == "success":
        if not payload.get("video"):
            outcome = "missing"
            message = "本次成片文件已移走或删除，请恢复原文件或重新生成"
        elif payload["video"].get("artifact_state") == "stale":
            outcome = "stale"
            message = "项目输入已变化，请重新生成；旧版仍可在作品输出中下载。"
    status.update(status="paused", current_stage="render", video=None, current_video=None,
                  delivery_state=outcome, message=message)
    _stage(status, "render").update(status="failed", blocking_errors=[message], message=message)


def get_one_click_status(project: Any) -> dict[str, Any]:
    project_id = str(project.id)
    reconciled = False
    with project_execution_guard(project_id), _RUNNING_LOCK:
        status = _status_for_project(project, project_id)
        if _registered_worker(project_id) is None:
            if _needs_render_tracking(status):
                reconciled = True
                status = _reconcile_render_status(project, project_id, status)
            elif status.get("status") in {"running", "queued"}:
                status.pop("queue_position", None)
                status = _mark_recovery_paused(project, status, "本次后台任务已中断，可以智能继续", interrupted=True)
            elif status.get("status") == "completed":
                video = status.get("video")
                if not isinstance(video, dict) or not video.get("url"):
                    reconciled = True
                    status = _reconcile_render_status(project, project_id, status)
    # Preserve the historical outcome before projecting current deliverability.
    status["run_status"] = status.get("status", "idle")
    # Reconciliation just validated this exact task. Don't poll it twice.
    if reconciled and status.get("status") == "completed" and status.get("video"):
        status.update(delivery_state="current", current_video=status["video"])
    else:
        # Fingerprints may involve many files. Don't hold the global worker lock.
        _delivery_view(project_id, status)
    return {"success": True, "status": status}


def get_one_click_run(project: Any, run_id: str) -> dict[str, Any] | None:
    """Read an exact run; never substitute a newer run for a missing ID."""
    _run_status_path(project, run_id)  # Validate before any filesystem reads.
    current = get_one_click_status(project)["status"]
    if current.get("run_id") == run_id:
        return current
    archived = _read_run(project, run_id)
    if archived:
        _normalize_stage_catalog(archived)
    return archived


def list_one_click_runs(project: Any) -> list[dict[str, Any]]:
    current = get_one_click_status(project)["status"]
    ids = set(_list_run_ids(project))
    if current.get("run_id"):
        ids.add(str(current["run_id"]))
    runs = []
    for run_id in sorted(ids):
        status = current if run_id == current.get("run_id") else _read_run(project, run_id)
        if status:
            _normalize_stage_catalog(status)
            runs.append(status)
    return runs


def reject_one_click_checkpoint(
    project: Any, review: CheckpointDecision, notes: str = "", *, db: Any = None,
) -> dict[str, Any]:
    """Persist a rejection without allowing the pipeline to continue."""
    project_id = str(project.id)
    with project_execution_guard(project_id), _RUNNING_LOCK:
        _refresh_project(db, project)
        status = _status_for_project(project, project_id)
        _review_status(project, status, review, approving=False)
        status["review_decision"] = "rejected"
        status["review_notes"] = _safe_text(notes, 2000)
        _save_status(project, status)
    return status


def pause_one_click(project: Any) -> dict[str, Any]:
    """Request the running pipeline to pause at the next stage boundary."""
    project_id = str(project.id)
    with project_execution_guard(project_id), _RUNNING_LOCK, _STATUS_IO_LOCK:
        thread = _registered_worker(project_id)
        status = _status_for_project(project, project_id)
        if status.get("status") not in {"running", "queued"}:
            return {"success": True, "status": status}
        if thread is not None:
            _PAUSE_REQUESTS.add(project_id)
            _ONE_CLICK_RUN_GATE.wake()
        elif _needs_render_tracking(status):
            status["pause_after_render_task_id"] = status["render_task_id"]
            _save_status(project, status)
        else:
            return {"success": True, "status": status}
        return {"success": True, "status": status, "pause_requested": True}


def batch_one_click_status(
    project_model: Any,
    session_factory: Callable,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Return one-click status for projects owned by one creative account."""
    account_id = str(account_id or get_current_account_id())
    db = session_factory()
    try:
        projects = (
            db.query(project_model)
            .filter(project_model.account_id == account_id)
            .all()
        )
    finally:
        db.close()
    items: list[dict[str, Any]] = []
    for project in projects:
        project_id = str(project.id)
        status = get_one_click_status(project)["status"]
        items.append(
            {
                "project_id": project_id,
                "project_name": getattr(project, "name", ""),
                "status": status.get("status", ""),
                "queue_position": status.get("queue_position"),
                "current_stage": status.get("current_stage", ""),
                "manual_pause_module": status.get("manual_pause_module", ""),
                "run_status": status["run_status"],
                "delivery_state": status.get("delivery_state", ""),
                "progress": _overall_progress(status),
                "completed_at": status.get("completed_at", ""),
            }
        )
    return {"success": True, "items": items}


def _overall_progress(status: dict[str, Any]) -> float:
    """Compute overall pipeline progress as a 0-1 float."""
    stages = status.get("stages") or []
    if not stages:
        return 0.0
    # Newer run records persist completed stages as ``done``.  Retain
    # ``completed`` for historical projects created by earlier releases.
    done = sum(
        1 for item in stages
        if isinstance(item, dict) and item.get("status") in {"done", "completed"}
    )
    return round(done / len(stages), 4)
