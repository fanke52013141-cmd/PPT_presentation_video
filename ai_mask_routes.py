"""Explicit FastAPI routes for AI Mask configuration and annotation."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ai_mask_config import ai_mask_config_payload, save_ai_mask_settings
from ai_mask_service import get_ai_mask_task_service
from mask_manifest_service import MaskManifestError
from account_context import get_current_account_id
from database import Project, get_db


router = APIRouter()


@router.get("/api/settings/ai-mask")
def get_ai_mask_settings_route() -> dict[str, Any]:
    return ai_mask_config_payload()


@router.put("/api/settings/ai-mask")
def put_ai_mask_settings_route(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "success": True,
        "settings": save_ai_mask_settings(payload),
    }


@router.post("/api/projects/{project_id}/steps/5/ai-mask/annotate")
def annotate_ai_mask_route(
    project_id: str,
    payload: dict[str, Any] | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    project = (
        db.query(Project)
        .filter(
            Project.id == project_id,
            Project.account_id == get_current_account_id(),
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    settings = (
        payload.get("settings")
        if isinstance(payload, dict) and isinstance(payload.get("settings"), dict)
        else {}
    )
    slide_ids = payload.get("slide_ids") if isinstance(payload, dict) else None
    if slide_ids is not None and not isinstance(slide_ids, list):
        raise HTTPException(status_code=400, detail="slide_ids 必须是数组")
    try:
        return get_ai_mask_task_service().annotate_project(
            project, settings, slide_ids, revision_payload=payload, db=db,
        )
    except MaskManifestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
