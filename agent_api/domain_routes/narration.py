"""Agent narration adapters to source-owned business services."""

from __future__ import annotations

from typing import Any
from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session
from database import get_db
from agent_contract.models import (
    NarrationUpdateRequest,
    TtsSynthesizeRequest,
    TtsSynthesizeResult,
)
from agent_contract.operations import normalize_status
from agent_api.errors import (
    AgentAPIError,
    ConflictError,
    OperationFailedError,
)
from agent_api.fingerprints import request_fingerprint
from agent_idempotency_service import (
    AgentIdempotencyService,
    get_idempotency_service,
    IdempotencyConflictError,
)
from fastapi import APIRouter

from agent_api.domain_routes.common import (
    _idempotency_replay_or_raise,
    _resolve_project,
    finalize_claim_failure,
)

router = APIRouter()


@router.patch("/projects/{project_id}/narration/{slide_id}")
def agent_update_narration(
    project_id: str,
    slide_id: str,
    payload: NarrationUpdateRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update narration text for a specific slide."""
    project = _resolve_project(db, project_id)

    idempotency = get_idempotency_service()
    try:
        claim = idempotency.claim(
            "narration.update",
            project_id,
            payload.idempotency_key or "",
            request_fingerprint(
                "narration.update",
                payload.model_dump(mode="json"),
                project_id=project_id,
                slide_id=slide_id,
            ),
        )
    except IdempotencyConflictError as e:
        raise ConflictError(str(e), details=e.details)
    replay = _idempotency_replay_or_raise(claim)
    if replay is not None:
        return replay

    try:
        from narration_service import build_slide_narration_update, update_step6_result
        from pipeline_lifecycle import project_artifact_lock

        with project_artifact_lock(project.run_dir):
            AgentIdempotencyService.check_revision(project, payload.expected_revision)
            beats, changed = build_slide_narration_update(project, slide_id, payload.narration_text)
            expected = payload.expected_narration_sha256
            digest = beats["expected_narration_sha256"]
            if expected is not None and expected != digest:
                raise ConflictError("旁白已更新，请读取最新版本后重试。", details={"narration_sha256": digest})
            if changed:
                AgentIdempotencyService.bump_revision(db, project)
                result = update_step6_result(project_id, beats, db)
                digest = result["narration_sha256"]
                db.commit()

            response = {
                "project_id": project_id,
                "slide_id": slide_id,
                "updated": changed,
                "narration_text": payload.narration_text,
                "revision": project.revision,
                "narration_sha256": digest,
            }
        idempotency.finalize(claim.record_pk, True, response)
        return response
    except IdempotencyConflictError as e:
        db.rollback()
        idempotency.finalize(claim.record_pk, False, None, retryable=True)
        raise ConflictError(str(e), details=e.details)
    except AgentAPIError as exc:
        db.rollback()
        finalize_claim_failure(claim, exc)
        raise
    except HTTPException as exc:
        from agent_api.domain_routes.common import raise_typed_http_error

        db.rollback()
        finalize_claim_failure(claim, exc)
        raise_typed_http_error(exc)
    except Exception as e:
        db.rollback()
        finalize_claim_failure(claim, e)
        raise OperationFailedError(f"Narration update failed: {e}")


@router.post("/projects/{project_id}/tts")
def agent_tts_synthesize(
    project_id: str,
    payload: TtsSynthesizeRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Start TTS audio synthesis."""
    _resolve_project(db, project_id)

    idempotency = get_idempotency_service()
    try:
        claim = idempotency.claim(
            "tts.synthesize",
            project_id,
            payload.idempotency_key or "",
            request_fingerprint(
                "tts.synthesize", payload.model_dump(mode="json"), project_id=project_id
            ),
        )
    except IdempotencyConflictError as e:
        raise ConflictError(str(e), details=e.details)
    replay = _idempotency_replay_or_raise(claim)
    if replay is not None:
        return replay

    try:
        from tts_service import get_tts_async_service

        options = {"force": payload.force}
        if payload.slide_ids is not None:
            options["slide_id"] = payload.slide_ids[0]
        result = get_tts_async_service().create_job(db, project_id, options)
    except HTTPException as exc:
        finalize_claim_failure(claim, exc)
        from agent_api.domain_routes.common import raise_typed_http_error
        raise_typed_http_error(exc)
    except Exception as e:
        finalize_claim_failure(claim, e)
        raise OperationFailedError(f"TTS synthesis failed: {e}")

    response = TtsSynthesizeResult(
        operation_id="job:" + result["job"]["id"],
        project_id=project_id,
        status=normalize_status(str(result["job"]["status"])).value,
        job_id=result["job"]["id"],
    ).model_dump()
    idempotency.finalize(claim.record_pk, True, response)
    return response
