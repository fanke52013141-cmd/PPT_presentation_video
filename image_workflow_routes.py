"""Explicit FastAPI routes for the Step 3 image workflow."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session

from database import get_db
import image_batch_service as batch
import image_workflow_service as service
from image_region_repair import ImageCandidateApplyPayload


router = APIRouter()


@router.get("/api/projects/{project_id}/steps/3/prompt-settings")
def get_step3_prompt_settings(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.get_step3_prompt_settings(project_id, db)


@router.put("/api/projects/{project_id}/steps/3/prompt-settings")
def update_step3_prompt_settings(
    project_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.update_step3_prompt_settings(
        project_id,
        payload,
        db,
    )


@router.get("/api/projects/{project_id}/steps/3/prompts")
def get_slide_prompts(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.get_slide_prompts(project_id, db)


@router.post("/api/projects/{project_id}/steps/3/generate")
def generate_slide_image(
    project_id: str,
    slide_id: str = Form(...),
    prompt: str = Form(...),
    preview: bool = Form(False),
    disposition: str = Form("keep"),
    expected_version: str = Form(""),
    idempotency_key: str = Form(""),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    def generate():
        return service.generate_slide_image(
            project_id,
            slide_id,
            prompt,
            preview,
            db,
            disposition=disposition,
            expected_version=expected_version or None,
        )

    if not idempotency_key:
        return generate()
    from agent_idempotency_service import IdempotencyConflictError, compute_fingerprint, get_idempotency_service
    from project_path_service import project_or_404

    try:
        key = UUID(idempotency_key).hex
    except (TypeError, ValueError):
        raise HTTPException(422, detail="生图请求编号无效") from None
    project_or_404(db, project_id)  # Verify account ownership before creating/replaying a claim.
    idempotency = get_idempotency_service()
    try:
        claim = idempotency.claim("image.web.generate", project_id, key, compute_fingerprint({
            "slide_id": slide_id, "prompt": prompt, "preview": preview,
            "disposition": disposition, "expected_version": expected_version,
        }))
    except IdempotencyConflictError as exc:
        raise HTTPException(409, detail={"message": str(exc), **exc.details}) from exc
    if claim.replay_response is not None:
        return claim.replay_response
    try:
        result = generate()
        idempotency.finalize(claim.record_pk, True, result)
        return result
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        retryable = isinstance(status, int) and 400 <= status < 500 and not getattr(exc, "execution_may_have_completed", False)
        idempotency.finalize(claim.record_pk, False, None, retryable=retryable)
        raise


@router.post("/api/projects/{project_id}/steps/3/upload")
def upload_slide_image(
    project_id: str,
    slide_id: str = Form(...),
    file: UploadFile = File(...),
    disposition: str = Form("keep"),
    expected_version: str = Form(""),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.upload_slide_image(
        project_id,
        slide_id,
        file,
        db,
        disposition=disposition,
        expected_version=expected_version or None,
    )


@router.get("/api/projects/{project_id}/steps/3/images/{slide_id}/change-preview")
def get_slide_image_change_preview(
    project_id: str,
    slide_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.get_slide_image_change_preview(project_id, slide_id, db)


@router.get("/api/projects/{project_id}/steps/3/images/{slide_id}/recovery")
def list_slide_image_recovery(
    project_id: str, slide_id: str, db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.list_slide_image_recovery(project_id, slide_id, db)


@router.get("/api/projects/{project_id}/steps/3/images/{slide_id}/recovery/{archive_id}/overlay")
def image_recovery_overlay(
    project_id: str, slide_id: str, archive_id: str, db: Session = Depends(get_db),
) -> Response:
    return service.image_recovery_overlay(project_id, slide_id, archive_id, db)


@router.post("/api/projects/{project_id}/steps/3/images/{slide_id}/reuse-geometry")
def reuse_slide_image_geometry(
    project_id: str, slide_id: str, payload: dict[str, Any], db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.reuse_slide_image_geometry(project_id, slide_id, payload, db)


@router.get("/api/projects/{project_id}/slides/{slide_id}/image")
def get_slide_image_file(
    project_id: str,
    slide_id: str,
    db: Session = Depends(get_db),
    variant: str = "working",
    archive_id: str = "",
) -> FileResponse:
    return service.get_slide_image_file(project_id, slide_id, db, variant=variant, archive_id=archive_id)


@router.get("/api/projects/{project_id}/steps/3/images/download")
def download_all_slide_images(
    project_id: str,
    db: Session = Depends(get_db),
):
    return service.download_all_slide_images(project_id, db)


@router.get("/api/projects/{project_id}/slides/{slide_id}/candidate")
def get_slide_candidate_file(
    project_id: str,
    slide_id: str,
    db: Session = Depends(get_db),
) -> FileResponse:
    return service.get_slide_candidate_file(project_id, slide_id, db)


@router.post("/api/projects/{project_id}/steps/3/apply-candidate")
def apply_slide_candidate(
    project_id: str,
    payload: ImageCandidateApplyPayload,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.apply_slide_candidate(project_id, payload.model_dump(exclude_unset=True), db)


@router.delete("/api/projects/{project_id}/steps/3/images")
def delete_all_slide_images(
    project_id: str,
    payload: dict[str, Any] | None = Body(None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.delete_all_slide_images(project_id, db, payload or {})


@router.delete(
    "/api/projects/{project_id}/steps/3/images/{slide_id}"
)
def delete_slide_image(
    project_id: str,
    slide_id: str,
    disposition: str = Query("keep"),
    expected_version: str = Query(""),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.delete_slide_image(
        project_id, slide_id, db,
        disposition=disposition, expected_version=expected_version or None,
    )


@router.get("/api/projects/{project_id}/steps/3/images")
def get_all_images(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.get_all_images(project_id, db)


@router.put("/api/projects/{project_id}/steps/3/image-order")
def update_step3_image_order(
    project_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.update_step3_image_order(project_id, payload, db)


@router.post("/api/projects/{project_id}/steps/3/confirm")
def confirm_images(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.confirm_images(project_id, db)

@router.post("/api/projects/{project_id}/steps/3/image-batch")
def submit_image_batch(
    project_id: str, payload: batch.ImageBatchRequest, db: Session = Depends(get_db),
) -> batch.ImageBatchStatus:
    return batch.submit(project_id, payload, db)


@router.get("/api/projects/{project_id}/steps/3/image-batch")
def get_image_batch(project_id: str, db: Session = Depends(get_db)) -> batch.ImageBatchLatest:
    return batch.get_latest(project_id, db)


@router.post("/api/projects/{project_id}/steps/3/image-batch/{job_id}/stop")
def stop_image_batch(project_id: str, job_id: str, db: Session = Depends(get_db)) -> batch.ImageBatchStatus:
    return batch.stop(project_id, job_id, db)
