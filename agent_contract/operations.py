"""Unified Operation status model for long-running Agent tasks.

All long-running operations (pipeline runs, TTS synthesis, video rendering)
return an OperationResult with a consistent status vocabulary. This replaces
the heterogeneous task_id / job_id / run_id patterns with a single model.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class OperationStatus(str, Enum):
    unknown = "unknown"
    queued = "queued"
    running = "running"
    waiting_for_review = "waiting_for_review"
    waiting_for_user = "waiting_for_user"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"
    interrupted = "interrupted"


# Map one-click orchestrator statuses to unified OperationStatus
_ONE_CLICK_STATUS_MAP = {
    "queued": OperationStatus.queued,
    "rendering": OperationStatus.running,
    "success": OperationStatus.succeeded,
    "idle": OperationStatus.unknown,
    "running": OperationStatus.running,
    "waiting_for_review": OperationStatus.waiting_for_review,
    "waiting_for_user": OperationStatus.waiting_for_user,
    "paused": OperationStatus.waiting_for_review,
    "succeeded": OperationStatus.succeeded,
    "completed": OperationStatus.succeeded,
    "failed": OperationStatus.failed,
    "interrupted": OperationStatus.interrupted,
    "cancelled": OperationStatus.cancelled,
}


def normalize_status(raw: str) -> OperationStatus:
    """Convert any internal status string to the unified OperationStatus."""
    if raw in _ONE_CLICK_STATUS_MAP:
        return _ONE_CLICK_STATUS_MAP[raw]
    # Job-level statuses
    if raw in ("100", "done", "ok"):
        return OperationStatus.succeeded
    if raw in ("error", "0"):
        return OperationStatus.failed
    return OperationStatus.unknown


def unwrap_one_click_status(result: dict[str, Any]) -> dict[str, Any]:
    """Return the inner status document from a one-click result.

    The orchestrator wraps public responses as ``{"success": true,
    "status": {...}}``.  Older callers may already provide the inner status,
    so this adapter intentionally accepts both shapes.
    """
    nested_status = result.get("status") if isinstance(result, dict) else None
    if isinstance(nested_status, dict):
        return nested_status
    return result if isinstance(result, dict) else {}


class AnnotationBatchOutcome(BaseModel):
    """Optional additive business view; never replaces an operation status."""

    outcome: Optional[Literal["completed", "partial", "blocked", "failed", "cancelled", "interrupted"]] = Field(
        None, description="批注任务业务结局；status 仅表示工作线程状态，不能代替逐页验收")
    retry_slide_ids: list[str] = Field(default_factory=list, description="仅重新提交这些未执行或失败页，使用新请求键")
    blocked_slide_ids: list[str] = Field(default_factory=list, description="须先补足素材的页面")
    review_slide_ids: list[str] = Field(default_factory=list, description="已有待核候选，不可盲目重跑")
    page_outcomes: list[dict[str, Any]] = Field(default_factory=list)


class OperationResult(AnnotationBatchOutcome):
    """Unified long-running operation result."""

    operation_id: str
    project_id: str
    operation_type: str = Field("", description="pipeline_run / tts_synthesize / video_render")
    status: OperationStatus = OperationStatus.queued
    stage: str = Field("", description="当前阶段标识")
    progress: int = Field(0, ge=0, le=100)
    message: str = ""
    blocking_errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    raw_status: str = ""
    cancellation_supported: bool = False
    cancellation_requested: bool = False
    render_progress: Optional[dict[str, Any]] = Field(None, description="视频任务实际阶段、完成/总页数、复用页数与降级原因")


class OperationListRequest(BaseModel):
    offset: int = Field(0, ge=0)
    limit: int = Field(50, ge=1, le=200)


class OperationListResult(BaseModel):
    project_id: str
    operations: list[OperationResult]
    total: int
    next_offset: Optional[int] = None


class OperationCancelResult(BaseModel):
    operation_id: str
    accepted: bool
    status: OperationStatus
    message: str


# Checkpoint stages — review gates the Agent can pause at
CHECKPOINT_STAGES = {
    "storyboard_review": {
        "label": "分镜审查",
        "internal_stage": "storyboard",
        "description": "分镜规划完成，等待确认后再生成图片",
    },
    "image_review": {
        "label": "图片审查",
        "internal_stage": "confirm_images",
        "description": "图片生成完成，等待确认后再进行 Mask 标注",
    },
    "mask_review": {
        "label": "Mask 审查",
        # One-click now reports the optional automatic annotation stage as
        # ``ai_mask``.  It is marked done when explicitly skipped, so Agent
        # checkpoint/progress consumers see the same canonical stage ID as
        # the user-facing pipeline.
        "internal_stage": "ai_mask",
        "description": "Mask 标注完成，等待确认后再生成旁白",
    },
    "narration_review": {
        "label": "旁白审查",
        "internal_stage": "narration",
        "description": "旁白生成完成，等待确认后再合成音频",
    },
    "audio_review": {
        "label": "音频审查",
        "internal_stage": "tts",
        "description": "音频合成完成，等待确认后再渲染视频",
    },
    "video_review": {
        "label": "视频审查",
        "internal_stage": "render",
        "description": "视频渲染完成，等待最终确认",
    },
}


def get_checkpoint(checkpoint: str) -> dict[str, str]:
    """Get checkpoint metadata or raise ValueError."""
    if checkpoint not in CHECKPOINT_STAGES:
        raise ValueError(
            f"Unknown checkpoint '{checkpoint}'. Valid: {', '.join(CHECKPOINT_STAGES.keys())}"
        )
    return CHECKPOINT_STAGES[checkpoint]


def pipeline_progress(status_dict: dict[str, Any]) -> float:
    """One fraction for both SSE (0–1) and operation/status (0–100)."""
    import math

    if normalize_status(status_dict.get("status", "")) == OperationStatus.succeeded:
        return 1.0
    stages = status_dict.get("stages") or []
    if not stages:
        return 0.0
    done = 0.0
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        if stage.get("status") in {"done", "succeeded", "completed"}:
            done += 1.0
        elif stage.get("status") in {"running", "rendering", "in_progress"}:
            value = stage.get("progress")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                done += max(0.0, min(1.0, value))
    return min(0.9999, done / len(stages))


def operation_from_one_click(status_dict: dict[str, Any], project_id: str) -> OperationResult:
    """Convert a one-click orchestrator status dict to unified OperationResult."""
    status_dict = unwrap_one_click_status(status_dict)
    raw_status = status_dict.get("status", "idle")
    op_status = normalize_status(raw_status)
    run_id = status_dict.get("run_id", "")
    stages = status_dict.get("stages", [])
    current_stage = status_dict.get("current_stage", "")

    blocking_errors: list[str] = []
    warnings: list[str] = []
    progress = int(pipeline_progress(status_dict) * 100)
    message = str(status_dict.get("message") or "")
    for stage in stages:
        if isinstance(stage, dict):
            if (op_status == OperationStatus.running and stage.get("id") == current_stage
                    and stage.get("message")):
                message = str(stage["message"])
            errs = stage.get("blocking_errors", [])
            if isinstance(errs, list):
                blocking_errors.extend(str(e) for e in errs if e)
            warns = stage.get("warnings", [])
            if isinstance(warns, list):
                warnings.extend(str(w) for w in warns if w)

    if status_dict.get("interrupted"):
        op_status = OperationStatus.interrupted
    elif raw_status == "paused":
        op_status = OperationStatus.failed if blocking_errors else OperationStatus.waiting_for_user
    if op_status == OperationStatus.succeeded:
        progress = 100

    return OperationResult(
        operation_id=f"pipeline:{run_id}" if run_id else "unknown",
        project_id=project_id,
        operation_type="pipeline_run",
        status=op_status,
        stage=current_stage,
        progress=progress,
        message=message,
        blocking_errors=blocking_errors,
        warnings=warnings,
        artifacts=[{"url": str(status_dict["video"]["url"]), "artifact_type": "video"}]
        if isinstance(status_dict.get("video"), dict) and status_dict["video"].get("url") else [],
        started_at=status_dict.get("run_started_at") or status_dict.get("started_at"),
        finished_at=status_dict.get("run_finished_at") or status_dict.get("completed_at") or None,
        raw_status=str(raw_status),
    )
