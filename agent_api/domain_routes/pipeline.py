"""Agent pipeline adapters to source-owned business services."""

from __future__ import annotations

from typing import Any
from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from database import get_db
from account_context import get_current_account_id
from agent_contract.models import (
    PipelineRunRequest,
    PipelineRunResult,
    PipelineStatusResult,
    PipelineResumeRequest,
    StageGetResult,
    CheckpointApproveRequest,
    CheckpointResult,
)
from agent_contract.operations import (
    CHECKPOINT_STAGES,
    get_checkpoint,
    operation_from_one_click,
    pipeline_progress,
    unwrap_one_click_status,
)
from agent_api.errors import (
    AgentAPIError,
    ValidationFailedError,
    ConflictError,
    OperationFailedError,
)
from agent_api.fingerprints import request_fingerprint
from agent_idempotency_service import get_idempotency_service, IdempotencyConflictError
from fastapi import APIRouter
from one_click_orchestrator import ManualModeOneClickError, ReviewConflictError

from agent_api.domain_routes.common import (
    _idempotency_replay_or_raise,
    _resolve_project,
    finalize_claim_failure,
)

router = APIRouter()


def _pipeline_start_response(result: dict[str, Any], project_id: str) -> dict[str, Any]:
    # A retry may discover the original render has now finished, failed or
    # reached a requested pause. Match operation.get and pipeline.status.
    operation = operation_from_one_click(result, project_id)
    return PipelineRunResult(
        operation_id=operation.operation_id,
        project_id=project_id,
        status=operation.status.value,
        current_stage=operation.stage,
        message=operation.message or next(iter(operation.blocking_errors), ""),
    ).model_dump()


@router.post("/projects/{project_id}/runs")
def agent_start_pipeline(
    project_id: str,
    payload: PipelineRunRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Start or resume the automated pipeline."""
    project = _resolve_project(db, project_id)

    one_click_payload = {
        key: value.strip() for key in ("start_from", "stop_at", "mode")
        if (value := getattr(payload, key)) and value.strip()
    }

    one_click_payload["mode"] = (one_click_payload.get("mode") or "resume").lower()

    idempotency = get_idempotency_service()
    try:
        claim = idempotency.claim(
            "pipeline.run",
            project_id,
            payload.idempotency_key or "",
            request_fingerprint(
                "pipeline.run", one_click_payload, project_id=project_id
            ),
        )
    except IdempotencyConflictError as e:
        raise ConflictError(str(e), details=e.details)
    replay = _idempotency_replay_or_raise(claim)
    if replay is not None:
        return replay

    try:
        from one_click_orchestrator import start_one_click

        result = start_one_click(project, one_click_payload, db=db)
        response = _pipeline_start_response(result, project_id)
        idempotency.finalize(claim.record_pk, True, response)
        return response
    except (ManualModeOneClickError, ReviewConflictError) as e:
        idempotency.finalize(claim.record_pk, False, None, retryable=True)
        raise ConflictError(str(e)) from e
    except ValueError as e:
        # 请求级校验错误：副作用发生前失败，同键同体重试安全。
        idempotency.finalize(claim.record_pk, False, None, retryable=True)
        raise ValidationFailedError(str(e))
    except Exception as e:
        finalize_claim_failure(claim, e)
        raise OperationFailedError(f"Pipeline start failed: {e}")


@router.get("/projects/{project_id}/runs/latest")
def agent_pipeline_status(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Get current pipeline status."""
    project = _resolve_project(db, project_id)

    from one_click_orchestrator import get_one_click_status

    status_dict = unwrap_one_click_status(get_one_click_status(project))
    op = operation_from_one_click(status_dict, project_id)

    return PipelineStatusResult(
        operation_id=op.operation_id,
        project_id=op.project_id,
        status=op.status.value,
        current_stage=op.stage,
        progress=op.progress,
        message=op.message,
        stages=status_dict.get("stages", []),
        blocking_errors=op.blocking_errors,
        warnings=op.warnings,
        artifacts=op.artifacts,
        run_status=str(status_dict.get("run_status") or status_dict.get("status") or "idle"),
        delivery_state=str(status_dict.get("delivery_state") or ""),
        current_video=status_dict.get("current_video"),
        review_checkpoint=str(status_dict.get("review_checkpoint") or ""),
        review_revision=status_dict.get("review_revision"),
        review_decision=str(status_dict.get("review_decision") or ""),
        candidate_video=status_dict.get("pending_video") if status_dict.get("status") == "waiting_for_review" else None,
        queue_position=status_dict.get("queue_position"),
    ).model_dump()


_SSE_TERMINAL_STATES = frozenset(
    {
        "completed",
        "succeeded",
        "success",
        "cancelled",
        "interrupted",
        "failed",
        "waiting_for_review",
        "waiting_for_user",
        "idle",
        "paused",
    }
)


_SSE_POLL_INTERVAL = 1.0


_SSE_HEARTBEAT_INTERVAL = 15.0


_SSE_MAX_DURATION = 1800.0  # 30 minutes safety valve


def _sse_event(data: dict[str, Any], event_name: str = "progress") -> bytes:
    """Format a Server-Sent Events frame."""
    import json

    payload = json.dumps(data, ensure_ascii=False, default=str)
    frame = f"event: {event_name}\ndata: {payload}\n\n"
    return frame.encode("utf-8")


def _sse_heartbeat() -> bytes:
    """SSE heartbeat comment for connection keep-alive."""
    return b": heartbeat\n\n"


def _sse_generator(
    project_id: str,
    db_session_factory,
    account_id: str = "default",
    poll_interval: float = _SSE_POLL_INTERVAL,
    heartbeat_interval: float = _SSE_HEARTBEAT_INTERVAL,
    max_duration: float = _SSE_MAX_DURATION,
):
    """Generate SSE events by polling the pipeline status.

    Yields progress events when the pipeline stage or status changes,
    a final terminal event when the pipeline reaches a terminal state,
    and heartbeat comments periodically.
    """
    import time

    from one_click_orchestrator import get_one_click_status
    from database import Project

    start_time = time.monotonic()
    last_heartbeat = start_time
    last_sent = None
    terminal_sent = False

    while True:
        elapsed = time.monotonic() - start_time
        if elapsed >= max_duration:
            yield _sse_event(
                {
                    "project_id": project_id,
                    "reason": "max_duration_exceeded",
                    "status": "timeout",
                },
                event_name="close",
            )
            return

        # Poll the current status
        db = db_session_factory()
        try:
            project = (
                db.query(Project)
                .filter(
                    Project.id == project_id,
                    Project.account_id == account_id,
                )
                .first()
            )
            if not project:
                yield _sse_event(
                    {"project_id": project_id, "error": "Project not found"},
                    event_name="error",
                )
                return
            status_dict = unwrap_one_click_status(get_one_click_status(project))
        finally:
            db.close()

        status = status_dict.get("status", "idle")
        current_stage = status_dict.get("current_stage", "")
        run_id = status_dict.get("run_id", "")
        stages = status_dict.get("stages", [])

        # Compute aggregate progress from stages
        stage_items = stages if isinstance(stages, list) else []
        progress = round(pipeline_progress(status_dict), 4)

        snapshot = {
            "project_id": project_id,
            "run_id": run_id,
            "status": status,
            "current_stage": current_stage,
            "progress": progress,
            "stages": stage_items,
            "blocking_errors": status_dict.get("blocking_errors", []),
            "review_checkpoint": status_dict.get("review_checkpoint", ""),
            "review_revision": status_dict.get("review_revision"),
            "review_decision": status_dict.get("review_decision", ""),
            "candidate_video": status_dict.get("pending_video") if status == "waiting_for_review" else None,
            "run_status": status_dict.get("run_status", status),
            "delivery_state": status_dict.get("delivery_state", ""),
            "current_video": status_dict.get("current_video"),
            "updated_at": status_dict.get("updated_at", ""),
        }

        # Send event when something changes
        fingerprint = (status, current_stage, run_id, progress, tuple(
            (stage.get("id"), stage.get("status"), stage.get("progress"), stage.get("message"))
            for stage in stage_items if isinstance(stage, dict)))
        if fingerprint != last_sent:
            yield _sse_event(snapshot, event_name="progress")
            last_sent = fingerprint

        # Check for terminal state
        if status in _SSE_TERMINAL_STATES:
            if not terminal_sent:
                yield _sse_event(snapshot, event_name="complete")
                terminal_sent = True
            return

        # Heartbeat
        now = time.monotonic()
        if now - last_heartbeat >= heartbeat_interval:
            yield _sse_heartbeat()
            last_heartbeat = now

        # Wait before next poll
        time.sleep(poll_interval)


@router.get("/projects/{project_id}/runs/latest/stream")
def agent_pipeline_stream(
    project_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Stream real-time pipeline progress via Server-Sent Events.

    The client connects once and receives ``event: progress`` frames
    whenever the pipeline stage or status changes, an ``event: complete``
    frame when the pipeline reaches a terminal state, and periodic
    ``: heartbeat`` comments to keep the connection alive.

    The stream auto-closes after the terminal event or after 30 minutes.
    """
    _resolve_project(db, project_id)

    from database import SessionLocal

    session_factory = SessionLocal

    return StreamingResponse(
        _sse_generator(project_id, session_factory, get_current_account_id()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/projects/{project_id}/runs/latest/resume")
def agent_resume_pipeline(
    project_id: str,
    payload: PipelineResumeRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Resume a paused or failed pipeline."""
    project = _resolve_project(db, project_id)

    idempotency = get_idempotency_service()
    try:
        claim = idempotency.claim(
            "pipeline.resume",
            project_id,
            payload.idempotency_key or "",
            request_fingerprint(
                "pipeline.resume",
                payload.model_dump(mode="json"),
                project_id=project_id,
            ),
        )
    except IdempotencyConflictError as e:
        raise ConflictError(str(e), details=e.details)
    replay = _idempotency_replay_or_raise(claim)
    if replay is not None:
        return replay

    try:
        from one_click_orchestrator import start_one_click

        one_click_payload: dict[str, Any] = {"mode": "resume"}
        if payload.stop_at:
            one_click_payload["stop_at"] = payload.stop_at

        result = start_one_click(project, one_click_payload, db=db)
        response = _pipeline_start_response(result, project_id)
        idempotency.finalize(claim.record_pk, True, response)
        return response
    except (ManualModeOneClickError, ReviewConflictError) as e:
        idempotency.finalize(claim.record_pk, False, None, retryable=True)
        raise ConflictError(str(e)) from e
    except ValueError as e:
        # 请求级校验错误：副作用发生前失败，同键同体重试安全。
        idempotency.finalize(claim.record_pk, False, None, retryable=True)
        raise ValidationFailedError(str(e))
    except Exception as e:
        finalize_claim_failure(claim, e)
        raise OperationFailedError(f"Pipeline resume failed: {e}")


@router.get("/projects/{project_id}/checkpoints")
def agent_list_checkpoints(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List available checkpoints for a project."""
    _resolve_project(db, project_id)
    return {
        "project_id": project_id,
        "checkpoints": [
            {"name": k, "label": v["label"], "description": v["description"]}
            for k, v in CHECKPOINT_STAGES.items()
        ],
    }


@router.post("/projects/{project_id}/checkpoints/{checkpoint}/approve")
def agent_approve_checkpoint(
    project_id: str,
    checkpoint: str,
    payload: CheckpointApproveRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Approve or reject a pipeline checkpoint."""
    project = _resolve_project(db, project_id)
    get_checkpoint(checkpoint)
    if payload.checkpoint != checkpoint:
        raise ValidationFailedError(
            "Checkpoint in the path and request body must match"
        )

    idempotency = get_idempotency_service()
    try:
        claim = idempotency.claim(
            "checkpoint.approve",
            project_id,
            payload.idempotency_key or "",
            request_fingerprint(
                "checkpoint.approve",
                payload.model_dump(mode="json"),
                project_id=project_id,
                checkpoint=checkpoint,
            ),
        )
    except IdempotencyConflictError as e:
        raise ConflictError(str(e), details=e.details)
    replay = _idempotency_replay_or_raise(claim)
    if replay is not None:
        return replay

    try:
        from one_click_orchestrator import CheckpointDecision, reject_one_click_checkpoint, start_one_click

        review = CheckpointDecision(checkpoint, payload.operation_id, payload.review_revision)
        if payload.approved:
            status = unwrap_one_click_status(start_one_click(project, db=db, review=review))
            next_stage = str(status.get("effective_start_stage") or "")
        else:
            status = reject_one_click_checkpoint(project, review, payload.notes, db=db)
            next_stage = ""

        response = CheckpointResult(
            project_id=project_id,
            operation_id=payload.operation_id,
            checkpoint=checkpoint,
            approved=payload.approved,
            next_stage=next_stage,
        ).model_dump()
        idempotency.finalize(claim.record_pk, True, response)
        return response
    except (ManualModeOneClickError, ReviewConflictError) as exc:
        idempotency.finalize(claim.record_pk, False, None, retryable=True)
        raise ConflictError(str(exc)) from exc
    except AgentAPIError as exc:
        finalize_claim_failure(claim, exc)
        raise
    except Exception as e:
        finalize_claim_failure(claim, e)
        raise OperationFailedError(f"Checkpoint approve failed: {e}")


@router.get("/projects/{project_id}/stages/{stage}")
def agent_get_stage(
    project_id: str,
    stage: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Get detailed data for a specific pipeline stage."""
    project = _resolve_project(db, project_id)
    from pathlib import Path

    run_dir = Path(project.run_dir)

    stage_data: dict[str, Any] = {}
    slide_ids: list[str] = []

    if stage == "storyboard":
        contract_path = run_dir / "planning" / "visual_contract.json"
        if contract_path.exists():
            import json

            stage_data = json.loads(contract_path.read_text(encoding="utf-8-sig"))
            slides = stage_data.get("slides", [])
            slide_ids = [s.get("slide_id", "") for s in slides if isinstance(s, dict)]

    elif stage == "narration":
        narration_path = run_dir / "planning" / "narration_beats.json"
        if narration_path.exists():
            import json

            stage_data = json.loads(narration_path.read_text(encoding="utf-8-sig"))

    elif stage == "images":
        slides_dir = run_dir / "slides"
        if slides_dir.exists():
            for d in sorted(slides_dir.iterdir()):
                if d.is_dir():
                    slide_ids.append(d.name)
                    img = d / "visual_draft.png"
                    if img.exists():
                        stage_data.setdefault("slides", {})[d.name] = {
                            "has_image": True,
                            "image_path": str(img.relative_to(run_dir)),
                        }

    elif stage == "mask":
        manifest_path = run_dir / "planning" / "reveal_manifest.json"
        if manifest_path.exists():
            import json

            stage_data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))

    return StageGetResult(
        project_id=project_id,
        stage=stage,
        data=stage_data,
        slide_ids=slide_ids,
    ).model_dump()
