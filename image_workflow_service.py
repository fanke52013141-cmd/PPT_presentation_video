"""Step 3 prompt, generation, upload, ordering, and confirmation."""

from __future__ import annotations
from runtime_support import run_subprocess_killable

from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote
import uuid
from zipfile import ZIP_DEFLATED, ZipFile
from PIL import Image, ImageDraw

from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session

from ai_mask_contracts import (
    mask_source_marker_path,
    mask_source_raw_path,
    remove_mask_source_pair,
    rename_mask_source_pair,
    resolve_mask_source_master,
    seal_mask_source_pair,
)
from ai_provider_service import (
    is_minimal_generations_image_provider,
    is_toapis_image_provider,
    normalize_image_size,
)
import image_generation_errors
from image_generation_errors import (
    CODE_GATEWAY_BUSY,
    CODE_SAVE_FAILED,
    ImageGenerationError,
    ImagePageFailure,
    PHASE_DOWNLOAD,
    classify_image_error,
)
from image_generation_retry import (
    ImageRetryPolicy,
    decide_download_retry,
    decide_retry,
)
from canvas_profile_service import get_canvas_profile, get_project_canvas
from artifact_fingerprint import sha256_bytes, sha256_file, sha256_json
from runtime_credential_values import (
    connection_value as _connection_value,
    credential_value as _credential_value,
    redact_runtime_secrets as _redact_runtime_secrets,
)
from image_change_preview import preview_image_change
from image_originals import original_metadata, preserve_original, verified_original
# Retain the Step 3 dependency name; this implementation fits *both* working
# canvases into the available space, rather than overwriting the caption band.
from image_layout_service import fit_canvas_above_subtitles as enforce_white_image_region
from image_style_anchor import (
    auto_slide1_style_anchor_path as _auto_slide1_style_anchor_path,
    auto_style_anchor_enabled as _auto_style_anchor_enabled,
    read_or_extract_style_fingerprint,
)
from config_store import get_setting
from database import ArtifactRecord, Project
from project_path_service import project_or_404
from global_image_style_service import (
    active_style_reference_paths,
    read_style_tokens_data,
    should_send_style_reference_images,
)
from ai_provider_service import ImagePayloadTooLarge
import invalidation_service
import generation_governor
from artifact_registry import record_artifact, remove_artifact_record
from pipeline_lifecycle import project_artifact_lock, read_json_file as read_json_artifact, write_json_atomic
from project_storage import safe_child, slide_file as storage_slide_file
from project_style_reference_service import (
    can_send_project_references,
    profile_style_prompt,
    project_generate_prompt_for_slide,
    project_reference_paths,
)
from storyboard_prompt_templates import read_prompt_template
from scripts.step3_prompt_policy import STEP3_IMAGE_PROMPTS_FILE, custom_image_prompt
from ip_character_service import (
    refresh_managed_ip_prompt,
    ip_character_reference_paths,
    render_ip_character_prompt,
)
from visual_contract_service import normalize_visual_type
from visual_provenance import (
    PROVENANCE_SCHEMA_VERSION,
    promote_candidate_provenance,
    provenance_path as visual_provenance_path,
    validate_visual_provenance_set,
    visual_provenance_status,
    visual_slide_contract_hash,
    visual_slide_entry_hashes,
    write_visual_provenance,
)
from repository_paths import (
    STEP3_IMAGE_PROMPT_TEMPLATE_PATH,
)
from repository_paths import REPO_ROOT as REPO_ROOT  # noqa: F401 - public path-registry compatibility export
from project_config_runtime import get_config_value, project_layout_mode, project_slide_title_enabled

try:
    from project_config_runtime import project_subtitles_enabled
except ImportError:
    # Older portable editions predate the shared subtitle-switch helper. Keep
    # this one module safely replaceable in those editions: their saved
    # project_config.json / visual_settings.json already contain the same
    # ``subtitle.enabled`` contract.
    def project_subtitles_enabled(project: Any, default: bool = True) -> bool:
        package_value = get_config_value(project, "subtitle.enabled", default)
        enabled = bool(package_value) if isinstance(package_value, bool) else default
        run_dir = getattr(project, "run_dir", None)
        if not isinstance(run_dir, str) or not run_dir.strip():
            return enabled
        try:
            payload = json.loads(
                (Path(run_dir) / "visual_settings.json").read_text(
                    encoding="utf-8-sig"
                )
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return enabled
        style = payload.get("subtitle_style") if isinstance(payload, dict) else None
        if isinstance(style, dict) and isinstance(style.get("enabled"), bool):
            return style["enabled"]
        return enabled


logger = logging.getLogger("PPTStudio.ImageWorkflow")


def archive_current_slide_image(
    project: Any, slide_id: str, *, keep_derivatives: bool = True,
) -> Path | None:
    """Keep the current source image recoverable before replacement or deletion."""
    image_path = Path(storage_slide_file(project.run_dir, slide_id, "visual_draft.png"))
    if not image_path.is_file():
        return None
    archive_dir = (
        Path(project.run_dir) / "recovery" / "images" /
        f"{slide_id}-{uuid.uuid4().hex}"
    )
    archive_dir.mkdir(parents=True, exist_ok=False)
    for source in (
        image_path,
        mask_source_raw_path(image_path),
        mask_source_marker_path(image_path),
        visual_provenance_path(project.run_dir, slide_id),
    ):
        if source.is_file():
            shutil.copy2(source, archive_dir / source.name)
    manifest = read_json_artifact(Path(project.run_dir) / "reveal_manifest.json")
    if isinstance(manifest, dict):
        for entry in manifest.get("slides", []) or []:
            if isinstance(entry, dict) and str(entry.get("slide_id") or "") == slide_id:
                write_json_atomic(archive_dir / "mask_slide.json", entry)
                break
    if keep_derivatives:
        slide_dir = image_path.parent
        for name in (
            "annotations.json", "text_layout.json", "annotation_timeline.json",
            "scene.json", "animation_timeline.json", "reveal_report.json",
            "mask_preview.png",
        ):
            source = slide_dir / name
            if source.is_file():
                shutil.copy2(source, archive_dir / name)
        for name in ("assets", "auto_mask"):
            source = slide_dir / name
            if source.is_dir():
                shutil.copytree(source, archive_dir / name)
    write_json_atomic(archive_dir / "archive.json", {
        "slide_id": slide_id,
        "image_sha256": sha256_file(image_path),
        "keep_derivatives": keep_derivatives,
        "created_at": datetime.now().isoformat(),
    })
    return archive_dir


def get_slide_image_change_preview(project_id: str, slide_id: str, db: Session) -> dict[str, Any]:
    project = project_or_404(db, project_id)
    current_slide_file_or_404(project, slide_id, "visual_draft.png")
    with reveal_lock_for(project):
        preview = preview_image_change(project.run_dir, slide_id)
        slide = _find_contract_slide_for_qa(project, slide_id) or {}
        return {
            "success": True, **preview,
            "review_title": str(slide.get("main_title") or slide.get("slide_title") or ""),
            "review_text": [
                str(group.get("display_text") or group.get("visible_text") or group.get("visual_anchor") or "")
                for group in (slide.get("visual_groups") or []) if isinstance(group, dict)
            ],
        }


def _check_image_change_choice(
    project: Any, slide_id: str, disposition: str, expected_version: str | None,
) -> bool:
    if disposition not in {"keep", "cleanup"}:
        raise HTTPException(status_code=422, detail="图片变更处理方式无效")
    if expected_version and preview_image_change(project.run_dir, slide_id)["version"] != expected_version:
        raise HTTPException(status_code=409, detail="图片或关联素材已变化，请重新查看影响预览")
    return disposition == "keep"


def _image_recovery_dir(project: Any, slide_id: str, archive_id: str) -> Path:
    if not re.fullmatch(rf"{re.escape(slide_id)}-[0-9a-f]{{32}}", archive_id):
        raise HTTPException(status_code=400, detail="图片归档编号无效")
    archive = safe_child(project.run_dir, "recovery", "images", archive_id)
    if not archive.is_dir():
        raise HTTPException(status_code=404, detail="图片归档不存在")
    metadata = read_json_artifact(archive / "archive.json")
    if not isinstance(metadata, dict) or metadata.get("slide_id") != slide_id:
        raise HTTPException(status_code=409, detail="图片归档与当前页面不匹配")
    return archive


def list_slide_image_recovery(project_id: str, slide_id: str, db: Session) -> dict[str, Any]:
    project = project_or_404(db, project_id)
    image_path = Path(current_slide_file_or_404(project, slide_id, "visual_draft.png"))
    root = safe_child(project.run_dir, "recovery", "images")
    items = []
    if root.is_dir():
        for archive in sorted(root.glob(f"{slide_id}-*"), reverse=True):
            if archive.is_symlink() or not archive.is_dir() or not re.fullmatch(rf"{re.escape(slide_id)}-[0-9a-f]{{32}}", archive.name):
                continue
            metadata = read_json_artifact(archive / "archive.json")
            if not isinstance(metadata, dict) or metadata.get("slide_id") != slide_id:
                continue
            mask = read_json_artifact(archive / "mask_slide.json")
            annotations = read_json_artifact(archive / "annotations.json")
            items.append({
                "archive_id": archive.name,
                "created_at": metadata.get("created_at"),
                "image_sha256": metadata.get("image_sha256"),
                "original": original_metadata(project.run_dir, archive),
                "mask_groups": len(mask.get("groups") or []) if isinstance(mask, dict) else 0,
                "annotation_items": len(annotations.get("items") or []) if isinstance(annotations, dict) else 0,
            })
    return {
        "success": True,
        "slide_id": slide_id,
        "current_image_sha256": sha256_file(image_path),
        "original": original_metadata(project.run_dir, image_path.parent) if image_path.is_file() else None,
        "version": preview_image_change(project.run_dir, slide_id)["version"],
        "items": sorted(items, key=lambda row: str(row.get("created_at") or ""), reverse=True),
    }


def image_recovery_overlay(project_id: str, slide_id: str, archive_id: str, db: Session) -> Response:
    project = project_or_404(db, project_id)
    archive = _image_recovery_dir(project, slide_id, archive_id)
    image_path = Path(current_slide_file_or_404(project, slide_id, "visual_draft.png"))
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="当前图片不存在")
    with Image.open(image_path) as source:
        canvas = source.convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    mask = read_json_artifact(archive / "mask_slide.json")
    if isinstance(mask, dict):
        for group in mask.get("groups") or []:
            if not isinstance(group, dict):
                continue
            rle = (group.get("manual_mask") or {}).get("rle") or {}
            if rle.get("encoding") != "row_runs_v1" or (
                int(rle.get("width", canvas.width)) != canvas.width
                or int(rle.get("height", canvas.height)) != canvas.height
            ):
                continue
            for run in rle.get("runs") or []:
                if isinstance(run, list) and len(run) >= 3:
                    y, x1, x2 = (int(run[0]), int(run[1]), int(run[2]))
                    if 0 <= y < canvas.height and x2 > x1:
                        draw.line((max(0, x1), y, min(canvas.width - 1, x2 - 1), y), fill=(244, 106, 56, 90))
    annotations = read_json_artifact(archive / "annotations.json")
    if isinstance(annotations, dict):
        for item in annotations.get("items") or []:
            target = item.get("target") if isinstance(item, dict) else None
            if not isinstance(target, dict):
                continue
            for polygon in target.get("polygons") or []:
                if isinstance(polygon, list) and len(polygon) >= 2:
                    points = [tuple(point[:2]) for point in polygon if isinstance(point, list) and len(point) >= 2]
                    if len(points) >= 2:
                        draw.line(points + [points[0]], fill=(26, 91, 224, 220), width=5)
    result = Image.alpha_composite(canvas, overlay).convert("RGB")
    buffer = BytesIO()
    result.save(buffer, format="PNG")
    return Response(content=buffer.getvalue(), media_type="image/png")


def reuse_slide_image_geometry(project_id: str, slide_id: str, payload: Dict[str, Any], db: Session) -> dict[str, Any]:
    project = project_or_404(db, project_id)
    archive = _image_recovery_dir(project, slide_id, str(payload.get("archive_id") or ""))
    image_path = Path(current_slide_file_or_404(project, slide_id, "visual_draft.png"))
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="当前图片不存在")
    expected_version = str(payload.get("expected_version") or "")
    if not expected_version:
        raise HTTPException(status_code=428, detail="请先查看当前图片上的复用预览")
    reuse_mask = payload.get("reuse_mask") is True
    reuse_annotations = payload.get("reuse_annotations") is True
    if not (reuse_mask or reuse_annotations):
        raise HTTPException(status_code=422, detail="请选择要复用的 Mask 或勾画")
    archived_mask = read_json_artifact(archive / "mask_slide.json") if reuse_mask else None
    archived_annotations = read_json_artifact(archive / "annotations.json") if reuse_annotations else None
    if reuse_mask and not isinstance(archived_mask, dict):
        raise HTTPException(status_code=404, detail="该归档没有 Mask 数据")
    if reuse_annotations and not isinstance(archived_annotations, dict):
        raise HTTPException(status_code=404, detail="该归档没有勾画数据")
    with Image.open(image_path) as current_image, Image.open(archive / "visual_draft.png") as old_image:
        current_size = current_image.size
        if current_size != old_image.size:
            raise HTTPException(status_code=409, detail="新旧图片尺寸不同，请重新绘制 Mask 和勾画")
    if reuse_mask:
        for group in archived_mask.get("groups") or []:
            if not isinstance(group, dict):
                raise HTTPException(status_code=422, detail="归档 Mask 数据无效")
            rle = (group.get("manual_mask") or {}).get("rle") or {}
            if rle.get("encoding") == "row_runs_v1" and (
                int(rle.get("width", 0)) != current_size[0]
                or int(rle.get("height", 0)) != current_size[1]
            ):
                raise HTTPException(status_code=409, detail="归档 Mask 尺寸与当前图片不匹配")
    with reveal_lock_for(project):
        if preview_image_change(project.run_dir, slide_id)["version"] != expected_version:
            raise HTTPException(status_code=409, detail="图片或关联素材已变化，请重新查看复用预览")
        annotation_path = image_path.parent / "annotations.json"
        parsed_page = None
        if reuse_annotations:
            current_page = read_json_artifact(annotation_path)
            restored = dict(archived_annotations)
            restored["revision"] = max(
                int(restored.get("revision") or 0),
                int(current_page.get("revision") or 0) if isinstance(current_page, dict) else 0,
            ) + 1
            for item in restored.get("items") or []:
                if not isinstance(item, dict):
                    continue
                item["confirmed_inputs"] = None
                status = item.get("status") or {}
                if status.get("content") != "disabled":
                    status["content"] = "draft"
                    status["spatial"] = "needs_review"
                item["status"] = status
                inputs = item.get("inputs") or {}
                inputs["image_hash"] = sha256_file(image_path)
                item["inputs"] = inputs
            from annotation_contracts import AnnotationPage

            issues: list[Any] = []
            parsed_page = AnnotationPage.from_payload(restored, issues, canvas=current_size)
            if issues or parsed_page is None:
                raise HTTPException(status_code=422, detail="归档勾画数据与当前画布不兼容，请手动调整")
        if reuse_mask:
            manifest_path = Path(project.run_dir) / "reveal_manifest.json"
            manifest = read_json_artifact(manifest_path)
            if not isinstance(manifest, dict):
                raise HTTPException(status_code=409, detail="当前 Mask 配置不存在，请先确认图片")
            slide = next((item for item in manifest.get("slides", []) or []
                          if isinstance(item, dict) and str(item.get("slide_id") or "") == slide_id), None)
            if slide is None:
                raise HTTPException(status_code=409, detail="当前 Mask 页面不存在")
            slide["groups"] = archived_mask.get("groups") or []
            slide["semantic_blocks"] = archived_mask.get("semantic_blocks") or []
            slide["status"] = "pending"
            write_json_atomic(manifest_path, manifest)
            invalidation_service.mask_content_changed(project)
        if parsed_page is not None:
            write_json_atomic(annotation_path, parsed_page.to_dict())
            invalidation_service.annotation_content_changed(project, (slide_id,))
        db.commit()
    return {"success": True, "slide_id": slide_id, "mask_draft_restored": reuse_mask,
            "annotation_draft_restored": reuse_annotations}


def _same_effective_slide_image(current_path: Path, candidate_path: Path) -> bool:
    """Compare the image bytes consumed by the static and Mask pipelines.

    A Step 3 upload is normalized to the project canvas before it becomes the
    static slide image.  The Mask pipeline may additionally consume the sealed
    raw sidecar, so a byte match of the PNG master alone is insufficient: a
    newly active (or changed) raw pair can alter the reveal result.
    """
    if sha256_file(current_path) != sha256_file(candidate_path):
        return False
    current_raw = resolve_mask_source_master(current_path)
    candidate_raw = resolve_mask_source_master(candidate_path)
    if (current_raw is None) != (candidate_raw is None):
        return False
    if current_raw is None:
        return True
    return sha256_file(current_raw) == sha256_file(candidate_raw)
MAX_IMAGE_UPLOAD_BYTES = int(
    os.environ.get(
        "PPT_STUDIO_MAX_IMAGE_UPLOAD_BYTES",
        str(20 * 1024 * 1024),
    )
)

# This package reserves the subtitle band as part of its teaching-page layout,
# even when a legacy project-level subtitle switch is off.
XIAXIAOHUA_CREATION_CONFIG_PACKAGE_ID = "d086a3590bb34b8eb22a46d2e0ce2380"


def _not_configured(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("Image workflow dependencies have not been configured")


all_current_slide_images_exist: Callable[..., Any] = _not_configured
current_slide_file_or_404: Callable[..., Any] = _not_configured
extract_image_bytes_from_response: Callable[..., Any] = _not_configured
generate_image_response: Callable[..., Any] = _not_configured
get_openai_client: Callable[..., Any] = _not_configured
handle_step_navigation: Callable[..., Any] = _not_configured
mark_slide_image_changed: Callable[..., Any] = _not_configured
process_and_save_image: Callable[..., Any] = _not_configured
read_current_slide_ids_or_404: Callable[..., Any] = _not_configured
read_json_file: Callable[..., Any] = _not_configured
refresh_reveal_semantic_blocks: Callable[..., Any] = _not_configured
reveal_lock_for: Callable[..., Any] = _not_configured
sync_reveal_manifest_to_contract: Callable[..., Any] = _not_configured
write_project_log: Callable[..., Any] = _not_configured
resolve_model_connection: Callable[..., Any] = _not_configured
get_credential: Callable[..., Any] = _not_configured


@dataclass(frozen=True)
class ImageWorkflowDependencies:
    all_current_slide_images_exist: Callable[..., Any]
    current_slide_file_or_404: Callable[..., Any]
    extract_image_bytes_from_response: Callable[..., Any]
    generate_image_response: Callable[..., Any]
    get_openai_client: Callable[..., Any]
    handle_step_navigation: Callable[..., Any]
    mark_slide_image_changed: Callable[..., Any]
    process_and_save_image: Callable[..., Any]
    read_current_slide_ids_or_404: Callable[..., Any]
    read_json_file: Callable[..., Any]
    refresh_reveal_semantic_blocks: Callable[..., Any]
    reveal_lock_for: Callable[..., Any]
    sync_reveal_manifest_to_contract: Callable[..., Any]
    write_project_log: Callable[..., Any]
    resolve_model_connection: Callable[..., Any] = _not_configured
    get_credential: Callable[..., Any] = _not_configured


def configure_image_workflow_dependencies(
    dependencies: ImageWorkflowDependencies,
) -> None:
    global all_current_slide_images_exist
    global current_slide_file_or_404
    global extract_image_bytes_from_response
    global generate_image_response
    global get_openai_client
    global handle_step_navigation
    global mark_slide_image_changed
    global process_and_save_image
    global read_current_slide_ids_or_404
    global read_json_file
    global refresh_reveal_semantic_blocks
    global reveal_lock_for
    global sync_reveal_manifest_to_contract
    global write_project_log
    global resolve_model_connection
    global get_credential
    all_current_slide_images_exist = dependencies.all_current_slide_images_exist
    current_slide_file_or_404 = dependencies.current_slide_file_or_404
    extract_image_bytes_from_response = dependencies.extract_image_bytes_from_response
    generate_image_response = dependencies.generate_image_response
    get_openai_client = dependencies.get_openai_client
    handle_step_navigation = dependencies.handle_step_navigation
    mark_slide_image_changed = dependencies.mark_slide_image_changed
    process_and_save_image = dependencies.process_and_save_image
    read_current_slide_ids_or_404 = dependencies.read_current_slide_ids_or_404
    read_json_file = dependencies.read_json_file
    refresh_reveal_semantic_blocks = dependencies.refresh_reveal_semantic_blocks
    reveal_lock_for = dependencies.reveal_lock_for
    sync_reveal_manifest_to_contract = dependencies.sync_reveal_manifest_to_contract
    write_project_log = dependencies.write_project_log
    resolve_model_connection = dependencies.resolve_model_connection
    get_credential = dependencies.get_credential


def _project_image_runtime(project: Project) -> Optional[Dict[str, Any]]:
    """Resolve a project-pinned image connection without exposing its secret."""
    binding = get_config_value(
        project,
        "model_bindings.image_generation",
        None,
    )
    if not isinstance(binding, dict):
        return None
    connection_id = str(binding.get("connection_id") or "").strip()
    if not connection_id:
        raise HTTPException(status_code=400, detail="项目图片模型连接配置无效。")
    try:
        connection = resolve_model_connection(connection_id, None)
    except Exception as exc:
        logger.warning("Project image connection cannot be resolved: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail="项目图片模型连接不可用。") from exc
    if _connection_value(connection, "kind") != "image":
        raise HTTPException(status_code=400, detail="项目图片模型连接类型不正确。")
    credential_ref = _connection_value(connection, "credential_ref")
    if not isinstance(credential_ref, str) or not credential_ref:
        raise HTTPException(status_code=400, detail="项目图片模型连接缺少凭据。")
    try:
        secrets = get_credential(credential_ref)
    except Exception as exc:
        logger.warning("Project image credential is unavailable: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail="项目图片模型凭据不可用。") from exc
    api_key = _credential_value(secrets, "api_key", "access_token", "token", "key")
    if not api_key:
        raise HTTPException(status_code=400, detail="项目图片模型凭据缺少 API Key。")
    public_config = _connection_value(connection, "public_config", {})
    public_config = public_config if isinstance(public_config, dict) else {}
    return {
        "api_key": api_key,
        "base_url": _connection_value(connection, "endpoint") or "",
        "model": str(_connection_value(connection, "model") or "").strip(),
        "provider": str(_connection_value(connection, "provider") or "openai_compatible"),
        "image_size": (
            public_config.get("image_size") or public_config.get("size")
        ),
        "public_config": public_config,
        "secrets": secrets,
    }


def _image_reference_policy(project: Project) -> dict[str, Any]:
    value = get_config_value(project, "image_style", {})
    value = value if isinstance(value, dict) else {}
    policy = str(value.get("reference_policy") or "preferred").strip().lower()
    if policy not in {"required", "preferred", "text_only"}:
        policy = "preferred"
    try:
        minimum = int(value.get("minimum_reference_images", 1))
    except (TypeError, ValueError):
        minimum = 1
    minimum = max(0, min(3, minimum))
    if policy == "required":
        minimum = max(1, minimum)
    elif policy == "text_only":
        minimum = 0
    return {"policy": policy, "minimum": minimum}


def _project_requires_subtitle_safe_zone(project: Any) -> bool:
    """Return whether this project's image pixels must leave the caption band blank.

    The 夏晓华 creation package treats the band as a fixed page-layout safety
    boundary. Preserve an explicit subtitle-off full-frame layout for every
    other package.
    """
    return project_subtitles_enabled(project) or (
        str(getattr(project, "creation_config_package_id", "") or "").strip()
        == XIAXIAOHUA_CREATION_CONFIG_PACKAGE_ID
    )


def _slide_qa_contract_context(project: Any, slide_id: str) -> tuple[int, str]:
    """Return the slide's expected body element count and layout for QA."""
    slide = _find_contract_slide_for_qa(project, slide_id)
    if slide is None:
        return 0, ""
    count = sum(
        1
        for group in slide.get("visual_groups") or []
        if isinstance(group, dict) and str(group.get("role") or "").strip().lower() != "title"
    )
    return count, str(slide.get("diagram_layout") or "").strip().lower()


def _enforce_project_subtitle_safe_zone(
    project: Project,
    slide_id: str,
    image_path: str,
    *,
    source: str,
    audit_report: dict[str, Any] | None = None,
) -> bool:
    """Fit generated body content before enforcing the required caption band."""
    canvas = get_project_canvas(project)
    requires_safe_zone = _project_requires_subtitle_safe_zone(project)
    title_enabled = project_slide_title_enabled(project)
    needs_fit = audit_report is None
    if source == "generated":
        try:
            if audit_report is None:
                from image_layout_service import audit_generated_slide_image, audit_image_border

                expected_count, layout_key = _slide_qa_contract_context(project, slide_id)
                audit_report = audit_generated_slide_image(
                    image_path,
                    canvas,
                    subtitles_enabled=requires_safe_zone,
                    title_enabled=title_enabled,
                    expected_body_count=expected_count,
                    diagram_layout=layout_key,
                )
                raw_candidate = mask_source_raw_path(Path(image_path))
                if raw_candidate.exists():
                    audit_report["raw_border_min_p10"], audit_report["raw_border_pure_white_ratio"] = (
                        audit_image_border(raw_candidate)
                    )
            logger.info(
                "Step 3 image QA audit: slide=%s title=%s border_p10=%s raw_border_p10=%s "
                "title_gap=%s v_fill=%.4f sub_overflow=%.5f",
                slide_id,
                title_enabled,
                audit_report["border_min_p10"],
                audit_report.get("raw_border_min_p10", audit_report["border_min_p10"]),
                audit_report["title_isolation_white_ratio"],
                audit_report["vertical_content_fill_ratio"],
                audit_report["subtitle_overflow_ratio"],
            )
            if callable(globals().get("write_project_log")) and hasattr(project, "run_dir"):
                write_project_log(
                    project,
                    "step3_image_qa_audit",
                    slide_id=str(slide_id),
                    **audit_report,
                )
        except Exception:
            logger.debug("Step 3 image QA audit skipped for %s", slide_id, exc_info=True)
    if not requires_safe_zone:
        logger.info(
            "Subtitle-safe zone is disabled for %s image: slide=%s; retaining the full PPT image.",
            source,
            slide_id,
        )
        return False
    if source == "generated" and needs_fit:
        from image_layout_service import fit_generated_body_to_safe_area

        fit_area = dict(canvas["content_safe_area"])
        if not title_enabled:
            fit_area["top"] = 64 if canvas.get("orientation") == "portrait" else 60
        if fit_generated_body_to_safe_area(image_path, fit_area):
            logger.info("Generated bitmap fitted into safe area without clipping: slide=%s", slide_id)
    safe_zone = canvas.get("subtitle_safe_zone") or get_canvas_profile(
        getattr(project, "canvas_profile", None)
    )["subtitle_safe_zone"]
    adjusted = enforce_white_image_region(
        image_path,
        top=safe_zone["top"],
        bottom=safe_zone["bottom"],
    )
    if adjusted:
        logger.info("Fitted %s image above subtitles without clipping: slide=%s", source, slide_id)
    return bool(adjusted)


def _image_reference_capability(
    model: str,
    base_url: str,
    public_config: dict[str, Any],
    reference_paths: List[str],
    *,
    provider: str | None = None,
) -> tuple[bool, int]:
    explicit = public_config.get("supports_reference_images")
    if generation_governor.is_capped_image_relay(base_url):
        supported = False
    elif isinstance(explicit, bool):
        supported = explicit
    elif not is_toapis_image_provider(provider, base_url) and is_minimal_generations_image_provider(base_url, model):
        supported = False
    else:
        supported = can_send_project_references(model, base_url, reference_paths)
    try:
        maximum = int(public_config.get("max_reference_images", 3))
    except (TypeError, ValueError):
        maximum = 3
    return supported, max(1, min(6, maximum))


def step3_image_batch_plan(
    project: Project, slide_ids: list[str], *, workers: int,
) -> tuple[int, str | None]:
    """Return the provider-aware worker limit and a first-slide prerequisite."""
    if not slide_ids:
        return workers, None
    runtime = _project_image_runtime(project)
    base_url = runtime["base_url"] if runtime else get_setting("image_base_url")
    model = runtime["model"] if runtime else get_setting("image_model", "gpt-image-1")
    public_config = runtime["public_config"] if runtime else {}
    provider = runtime.get("provider") if runtime else None
    if not is_toapis_image_provider(provider, base_url) and is_minimal_generations_image_provider(base_url, model):
        workers = min(workers, generation_governor.MINIMAL_IMAGE_RELAY_CONCURRENCY)
    if (
        len(slide_ids) < 2
        or not _auto_style_anchor_enabled(project)
        or _image_reference_policy(project)["policy"] == "text_only"
    ):
        return workers, None

    first_id = next(iter(read_current_slide_ids_or_404(project)), None)
    if first_id not in slide_ids:
        return workers, None
    references = list(project_reference_paths(project))
    if not references:
        legacy_refs = active_style_reference_paths()
        if should_send_style_reference_images(
            model=model, base_url=base_url, reference_paths=legacy_refs,
            style_tokens=read_style_tokens_data(),
        ):
            references = legacy_refs
    if references and _image_reference_capability(model, base_url, public_config, references, provider=provider)[0]:
        return workers, None
    return workers, first_id


def step3_image_prompts_path(project: Project) -> str:
    return os.path.join(project.run_dir, "planning", STEP3_IMAGE_PROMPTS_FILE)


def default_step3_image_system_content() -> str:
    return read_prompt_template(STEP3_IMAGE_PROMPT_TEMPLATE_PATH)


def inherited_step3_image_system_content(project: Project) -> str:
    """Use the live package (or archived snapshot), upgrading only known old defaults."""
    default = default_step3_image_system_content()
    configured = get_config_value(project, "prompts.image_generation.system_content")
    return custom_image_prompt(configured, default) or default


def read_step3_image_system_content(project: Project) -> str:
    # Existing project edits predate configuration packages. Editing or importing
    # a package must not silently discard a genuinely custom project instruction.
    stored = read_json_artifact(step3_image_prompts_path(project))
    override = custom_image_prompt(stored, default_step3_image_system_content())
    return override or inherited_step3_image_system_content(project)


def write_step3_image_system_content(project: Project, system_content: str) -> None:
    inherited = inherited_step3_image_system_content(project)
    # "恢复默认" follows future package edits rather than pinning today's text.
    value = "" if system_content.strip() == inherited else system_content.strip()
    path = step3_image_prompts_path(project)
    if custom_image_prompt(read_json_artifact(path), default_step3_image_system_content()) == value:
        return
    write_json_atomic(
        path,
        {
            "version": "step3_image_prompt_settings_v1",
            "system_content": value,
        },
    )


def step3_image_input_contract() -> Dict[str, Any]:
    return {
        "slide_id": "仅用于区分任务，不会作为画面文字",
        "main_title": "唯一主标题，必须准确呈现",
        "body_elements": [
            {
                "type": "text 或 picture",
                "content": "必须呈现的正文文字，或必须落实的可视化描述",
            }
        ],
    }


def step3_image_input_example() -> Dict[str, Any]:
    return {
        "slide_id": "slide_003",
        "main_title": "为什么要拆分 Token？",
        "body_elements": [
            {"type": "picture", "content": "左侧展示一句中文被切分成彩色 Token 积木"},
            {"type": "text", "content": "模型按 Token 计算，而不是直接读取文字"},
        ],
    }


def step3_image_example_slide() -> Dict[str, Any]:
    example = step3_image_input_example()
    groups = []
    for item in example["body_elements"]:
        visual_type = str(item.get("type") or "picture")
        content = str(item.get("content") or "")
        groups.append(
            {
                "role": "content_body",
                "visual_type": visual_type,
                "display_text": content if visual_type == "text" else "",
                "visual_anchor": content,
            }
        )
    return {
        "slide_id": example["slide_id"],
        "main_title": example["main_title"],
        "visual_groups": groups,
    }


def slide_shows_title(slide: Any, project: Any = None) -> bool:
    """Resolve whether a slide renders a visible on-canvas main title."""
    if isinstance(slide, dict):
        if isinstance(slide.get("show_title"), bool):
            return slide["show_title"]
        groups = [g for g in (slide.get("visual_groups") or []) if isinstance(g, dict)]
        if any(str(g.get("role") or "").strip().lower() == "title" for g in groups):
            return True
    if project is not None and hasattr(project, "run_dir"):
        return project_slide_title_enabled(project)
    return True


def slide_layout_mode(
    slide: Any,
    project: Any = None,
    *,
    title_enabled: Optional[bool] = None,
) -> str:
    """Resolve whether a slide uses classic_ppt or open_canvas layout strategy."""
    if project is not None and hasattr(project, "run_dir"):
        return project_layout_mode(project)
    if title_enabled is not None:
        return "open_canvas" if not title_enabled else "classic_ppt"
    if isinstance(slide, dict) and slide.get("show_title") is False:
        return "open_canvas"
    return "classic_ppt"


# 辅助生成某一页 PPT 生图的 Prompt。
def step3_slide_input_payload(
    slide: Dict[str, Any],
    *,
    title_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    slide_id = str(slide.get("slide_id") or "").strip()
    main_title = str(slide.get("main_title") or "").strip()
    show_title = slide_shows_title(slide) if title_enabled is None else bool(title_enabled)
    body_elements: List[Dict[str, str]] = []
    for group in slide.get("visual_groups", []) or []:
        if not isinstance(group, dict):
            continue
        role = str(group.get("role") or "content_body").strip().lower()
        if role == "title":
            continue
        visual_type = normalize_visual_type(
            group.get("visual_type"),
            has_text=bool(str(group.get("display_text") or "").strip()),
        )
        if visual_type == "text":
            content = str(
                group.get("display_text")
                or group.get("visible_text")
                or group.get("visual_anchor")
                or ""
            ).strip()
        else:
            content = str(
                group.get("visual_anchor")
                or group.get("mask_target")
                or group.get("visible_text")
                or ""
            ).strip()
        if content:
            body_elements.append({"type": visual_type, "content": content})
    payload: Dict[str, Any] = {"slide_id": slide_id}
    if show_title:
        payload["main_title"] = main_title
    payload["body_elements"] = body_elements
    return payload


def compact_slide_element_lines(slide: Dict[str, Any]) -> List[str]:
    payload = step3_slide_input_payload(slide)
    return [
        f"- [{item['type']}] {item['content']}" for item in payload["body_elements"]
    ]


def _canvas_for_value(canvas_profile: Any = None) -> Dict[str, Any]:
    return (
        get_project_canvas(canvas_profile)
        if hasattr(canvas_profile, "canvas_profile")
        else get_canvas_profile(canvas_profile)
    )


def adapt_step3_system_content_for_canvas(
    system_content: str,
    canvas_profile: Any = None,
) -> str:
    """Adapt the built-in production-area wording without changing legacy prompts."""
    canvas = _canvas_for_value(canvas_profile)
    if canvas["orientation"] != "portrait":
        return str(system_content or "")
    subtitle = canvas["subtitle_safe_zone"]
    content = canvas["content_safe_area"]
    return (
        str(system_content or "")
        .replace("1920×1080、16:9", "1080×1920、9:16")
        .replace("1920×1080 画布", "1080×1920 画布")
        .replace("字幕安全区始终对应画布底部约 14% 的高度区域", "字幕安全区对应画布底部约 14% 的高度区域")
        .replace("`x=80..1840, y=60..210`", "`x=64..1016, y=72..170`")
        .replace("`x=80..1840, y=230..930`", f"`x={content['left']}..{content['right']}, y={content['top']}..{content['bottom']}`")
        .replace("`y=930..1080`", f"`y={subtitle['top']}..{subtitle['bottom']}`")
    )


def build_step3_global_image_prompt(
    style_prompt: str,
    system_content: Optional[str] = None,
    canvas_profile: Any = None,
) -> str:
    return (
        "=== 图片生成 System Content ===\n"
        f"{adapt_step3_system_content_for_canvas(str(system_content or default_step3_image_system_content()).strip(), canvas_profile)}\n\n"
        "=== 当前生效的图片风格 ===\n"
        f"{str(style_prompt or '').strip()}"
    )


def _expand_open_canvas_blueprint(
    layout_key: str,
    count: int,
    *,
    is_portrait: bool,
    title_enabled: bool,
) -> str:
    """Expand a style-agnostic geometric & arrow topology blueprint for open_canvas mode.

    Automatically adapts between standard (<=5 modules) and high-density (6–13 modules)
    landscape topologies across all 12 blueprints while staying 100% art-style agnostic.
    """
    ratio_tag = "竖版 9:16" if is_portrait else "横版 16:9"
    canvas_tag = f"{ratio_tag} · 无标题开放画布" if not title_enabled else f"{ratio_tag} · 开放画布"
    is_dense_landscape = (not is_portrait) and count >= 6
    dense_guard = (
        "【高密度防粘连与纯净底色纪律】整页背景保持绝对纯白（#FFFFFF、零纸纹噪点与底纹），"
        "每个模块严格控制为“简洁清晰小图标 + 3–5 字大号清晰中文短标”，任意相邻模块间留 ≥45px 纯白通道，"
        "所有短箭头悬浮在纯白缝隙中间（双端距图形/文字 ≥15px），严禁线条触碰或画贯通大外框。"
    )

    if layout_key == "linear_flow":
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 纵向递进流）：锁定唯一结构——{count} 个模块自上而下垂直一字排开，"
                "相邻模块间各画 1 条居中简短垂直向下连接箭头 ↓（尾端离上模块稍远、尖端靠近下模块，双端留清晰纯白空隙绝不碰线）；"
                "全页严格统一“图形在左或上、主标签与简短标注居中对齐”的节奏，模块内部不再额外画弯曲小引线。"
            )
        if is_dense_landscape:
            rows = 3 if count >= 9 else 2
            cols = (count + rows - 1) // rows
            return (
                f"版式骨架（{canvas_tag} · S 形多步全景路径）：锁定唯一高密度 S 形折返结构——{count} 个独立模块排成 {rows} 排 × 约 {cols} 列，"
                "奇数排自左向右（→）、偶数排自右向左（←），每排末尾经简短向下转弯箭头 ↓ 承接下一排；"
                "严禁画贯通整排的长轨道或共享外框，各模块统一“图标在上、短标签在下”。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 横向递进流）：锁定唯一结构——{count} 个模块从左到右水平一字排开，"
            "相邻模块间各画 1 条简短水平连接箭头（尾端离前模块稍远、尖端靠近后模块，两端均留清晰纯白空隙绝不碰线）；"
            "全页严格统一“主体图形在上、主标签与简短标注居中在正下方”的对齐节奏，模块内部不再额外画弯曲小引线。"
        )
    if layout_key == "cycle_loop":
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 顺时针闭环循环）：锁定唯一闭环结构——{count} 个模块呈紧凑 2×2 环形/菱形顺时针排布，"
                "中央区域保持纯白留空；相邻模块间沿外侧画简短弧形连接箭头串联（箭头靠目标端、双端留纯白空隙绝不碰线），各模块统一“图形在上、标注在下”。"
            )
        if is_dense_landscape:
            return (
                f"版式骨架（{canvas_tag} · 多阶段顺时针大闭环飞轮）：锁定唯一大椭圆闭环结构——{count} 个独立模块沿大椭圆轨道顺时针均匀分布，"
                "中心区域保持大面积绝对纯白留空（绝不画中心大底纹或贯通大圆环线）；相邻模块间各画 1 条简短弧形顺时针箭头串联（双端留 ≥15px 纯白空隙）。"
                + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 顺时针闭环循环）：锁定唯一闭环结构——{count} 个模块沿大圆周顺时针均匀排布，"
            "中央区域保持大面积纯白留空；相邻模块间沿外环画流畅弧形连接箭头串联（箭头靠目标端、双端留纯白空隙绝不碰线），各模块统一“图形在上、标注在下”。"
        )
    if layout_key == "timeline_milestones":
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 纵向时间轴演进）：锁定唯一时间轴结构——{count} 个阶段模块沿左侧纵轴自上而下依次展开，"
                "轴线或短指向箭头必须在每个模块外轮廓外侧断开留纯白间隙，严禁贯穿图形或文字；各阶段统一左标时间节点、右排图形与简短标注。"
            )
        if is_dense_landscape:
            per_row = (count + 1) // 2
            return (
                f"版式骨架（{canvas_tag} · 双排折返历史时间轴）：锁定唯一双排折返时间轴结构——{count} 个里程碑分为上下两排（每排约 {per_row} 个，行间留 ≥90px 纯白走廊），"
                "上排自左向右（→），右侧经 1 条向下短箭头 ↓ 折返至下排最右并自右向左（←）推进；"
                "每块统一“上方图标 + 下方年份与精炼短标”，严禁画贯通整排的实线时间轴。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 横向时间轴演进）：锁定唯一时间轴结构——{count} 个里程碑模块从左到右沿水平时间主轴依次排开，"
            "模块间以简短水平分段轴线与短箭头衔接（每段轴线须在模块外轮廓外侧约 25~40px 处断开留白，严禁画贯穿插图或文字的通长实线）；全页统一“时间节点与图形在上、简短标注居中在下”。"
        )
    if layout_key == "funnel_filter":
        if is_dense_landscape and count % 2 == 0:
            layers = count // 2
            return (
                f"版式骨架（{canvas_tag} · 左漏斗右批注双列筛选）：锁定唯一左右双列漏斗结构——左侧半区排布 {layers} 层自上而下逐级收窄的独立彩色漏斗横条（层间留 ≥45px 纯白空隙与居中短 ↓，严禁画共享大漏斗外框），"
                f"右侧半区排布与左侧 {layers} 层一一水平对齐的 {layers} 个独立策略/指标批注卡片，左右之间留 ≥70px 纯白垂直通道并各悬浮 1 条向右短箭头 →。"
                + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 漏斗筛选转化）：锁定唯一漏斗结构——{count} 个模块自上而下水平居中排布，宽度由宽到窄阶梯递减，"
            "相邻层级之间留出 ≥60px 纯白水平走廊并在正中画 1 条简短垂直向下连接箭头 ↓（双端留白绝不碰线）；"
            "严禁画连接各层的共享连续斜边外框，确保每一层都是独立完整模块。"
        )
    if layout_key == "versus_split":
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 上下二元对比）：锁定唯一对称对比结构——上半区与下半区 50/50 均衡分置对比双方，"
                "中部保留宽阔纯白水平走廊（可居中悬空极简 VS 符号，严禁画贯通左右的水平分割长线）；上下模块各自独立、图文对齐统一。"
            )
        if is_dense_landscape:
            rows = (count + 1) // 2
            return (
                f"版式骨架（{canvas_tag} · 左右双栏多维逐行对比）：锁定唯一左右双栏 {rows} 行对照结构——左列排布 {rows} 个旧法/对比方独立横向模块，右列一一水平对齐排布对应新法/正解模块，"
                "左右之间留 ≥95px 宽阔纯白垂直通道（每行中间仅悬浮 1 条短箭头 → 或极简 VS，严禁画贯通竖分割线或外包大列框），行间留 ≥40px 纯白空隙。"
                + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 左右二元对比）：锁定唯一对称对比结构——左半区与右半区 50/50 均衡分置对比双方，"
            "画面正中保留宽阔纯白垂直走廊（可居中悬空极简 VS 符号，严禁画贯通上下的长竖分割线或共享对比大外框）；左右模块彼此独立、统一“图形在上、标注在下”，不强加流程箭头。"
        )
    if layout_key == "top_flow_bottom_contrast":
        if is_dense_landscape:
            top_n = count // 2
            bottom_n = count - top_n
            return (
                f"版式骨架（{canvas_tag} · 上排痛点链下排破局链对照）：锁定唯一上下双轨破局结构——上排自左向右水平串联前 {top_n} 个痛点/前因模块（节点间悬浮短 →），"
                f"下排自左向右水平串联后 {bottom_n} 个破局/正解模块（节点间悬浮短 →）；上下两排之间留 ≥105px 宽阔纯白水平走廊，仅在正中央悬浮 1 条醒目向下总箭头 ↓（双端留 ≥20px 纯白空隙），严禁画上下外包大横框。"
                + dense_guard
            )
        top_count = max(2, count - 1)
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 上因下果对照结构）：锁定唯一结构——上方自上而下排布前 {top_count} 个痛点/前因模块（节点间用居中垂直短箭头串联、双端留白），"
                "其下方居中画 1 条醒目垂直向下总箭头 ↓（上下两端留宽纯白空隙绝不碰线），最下方水平居中呈现最后 1 个破局/正解模块。"
            )
        return (
            f"版式骨架（{canvas_tag} · 上因下果对照结构）：锁定唯一对称结构——上排自左向右水平排布前 {top_count} 个痛点/前因模块（各节点严格统一“图形在上、标注在正下方”，节点间用水平短箭头串联，箭头靠目标端且双端留纯白缝，不画多余内部弯曲小引线）；"
            "上排与下排之间在画面水平正中画 1 条醒目垂直向下总箭头 ↓（上下两端各留宽纯白空隙绝不碰线）；"
            "下排水平居中呈现最后 1 个破局/正解模块，整体形成端正稳重的“上排→中↓→下居中”倒三角均衡构图，彻底杜绝偏斜悬空尾巴。"
        )
    if layout_key == "fork_branching":
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 起点双路径分叉对比）：锁定唯一分叉结构——第 1 个模块位于顶部水平居中作为起点，"
                "向下分出左/右两条简洁短分叉箭头（双端留纯白空隙绝不碰线），分别引出下方两段对照路径，各模块间保持充足纯白走廊。"
            )
        if is_dense_landscape:
            branch_n = (count - 1) // 2
            return (
                f"版式骨架（{canvas_tag} · 起点双路径多步分叉对比）：锁定唯一分叉双轨结构——第 1 个模块位于最左侧垂直居中作为起点，"
                f"向右上方 ↗ 与右下方 ↘ 各悬浮 1 条独立分叉短箭头，分别引出上路径约 {branch_n} 步旧法流与下路径约 {count - 1 - branch_n} 步正解流（同路径相邻模块间悬浮短 →）；"
                "上下两条路径之间留 ≥95px 纯白水平通道，各模块彼此独立绝不粘连。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 起点双路径分叉对比）：锁定唯一分叉结构——第 1 个模块位于最左侧垂直居中作为起点，"
            "向右上方 ↗ 与右下方 ↘ 各伸出 1 条流畅分叉连接箭头（双端留纯白空隙不碰线）；"
            "上路径横向展开误区/旧法模块（标注统一在图形正上方），下路径横向展开正解/新法模块（标注统一在图形正下方），路径内相邻模块间用水平短箭头串联（靠目标端且双端留白），模块内部不再叠加多余小引线。"
        )
    if layout_key == "radial_anatomy":
        outer_count = max(2, count - 1)
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 中心放射解剖结构）：锁定唯一放射结构——第 1 个模块居中作为核心主图，严格控制主图尺寸（宽度不超过画布 50%、高度不超过 32%），"
                f"其余 {outer_count} 个标注模块对称分布于主图上方与下方外圈，每组标注配 1 条简洁弯曲引线箭头指向中心主图；"
                "【绝对防撞铁律】每条引线箭头必须停在中心主图最外轮廓外侧约 30px 纯白空白处立刻止步，严禁穿过、压过或触碰人物头发、衣服、袖子、手臂或物件内部线条。"
            )
        if is_dense_landscape:
            return (
                f"版式骨架（{canvas_tag} · 中心主图多方位环绕放射结构）：锁定唯一中心放射结构——第 1 个模块居中作为精巧核心主图（宽度不超过画布 25%、高度不超过 42%，四周留宽纯白隔离环），"
                f"其余 {outer_count} 个独立批注模块顺时针均匀环绕在外圈多方位，每个外圈模块朝向中心外缘仅画 1 条简短指向箭头；"
                "【绝对防撞铁律】每条短箭头双端与中心主图及外圈模块均须保留 ≥20px 纯白空隙，严禁触碰中心轮廓或画整圈大环把外圈串连。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 中心放射解剖结构）：锁定唯一放射结构——第 1 个模块居中作为核心主图，严格控制主图尺寸（宽度不超过画布 30%、高度不超过 52%，居中留出宽阔白色走廊）；"
            f"其余 {outer_count} 个文字标注模块对称分布在主图四周外圈（左上/右上/左下/右下），每组标注配 1 条简洁弯曲引线箭头指向中心主图；"
            "【绝对防撞铁律】每条引线箭头必须停在中心主图最外轮廓外侧约 30px 纯白空白处立刻止步，严禁穿过、压过或触碰人物头发、衣服、袖子、手臂或任何物件内部线条（如需强调小器官/符号，必须画在主图外缘周边空白处或跟随外圈标注呈现）。"
        )
    if layout_key == "pyramid_layers":
        if is_dense_landscape and count % 2 == 0 and count <= 10:
            layers = count // 2
            return (
                f"版式骨架（{canvas_tag} · 左金字塔右批注分层对照）：锁定唯一双列分层结构——左侧半区自上而下排布 {layers} 层逐级加宽的独立圆角阶梯块（层间留 ≥35px 纯白水平缝隙，严禁画共享大三角形外框），"
                f"右侧半区排布与左侧 {layers} 层一一水平对齐的 {layers} 个独立场景/行动批注卡片，左右之间留 ≥70px 纯白垂直走廊并各悬浮 1 条向右短箭头 →。"
                + dense_guard
            )
        if is_dense_landscape:
            return (
                f"版式骨架（{canvas_tag} · 多层系统架构全景）：锁定唯一 3 层水平分层架构——{count} 个独立圆角模块卡片按自上而下 3 层均衡分布（如上层交互、中层能力、底层支撑，层间悬浮少量向下短箭头 ↓），"
                "严禁画通栏大底框把同层卡片包成一块，确保每张卡片彼此独立封闭。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 层级架构/金字塔分层）：锁定唯一分层结构——{count} 个层级模块自上而下水平居中叠放（可呈现上窄下宽阶梯感或等宽架构层），"
            "相邻层级之间必须保留 ≥60px 连续纯白水平缝隙（如需表示由底向上支撑或由顶向下传导，可在缝隙正中放极简短箭头并双端留白）；"
            "【绝对防粘连铁律】严禁画包住全部层级的共享大三角形外框或相连斜边，每一层必须独立封闭完整。"
        )
    if layout_key == "tree_breakdown":
        sub_count = max(2, count - 1)
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 总分树状拆解）：锁定唯一总分结构——第 1 个模块位于顶部居中作为总概念/根因，"
                f"向下发出简短不交叉的连接箭头（双端留纯白空隙绝不碰线），指向下方依次展开的 {sub_count} 个独立子模块，各子模块间留宽纯白通道。"
            )
        if is_dense_landscape:
            return (
                f"版式骨架（{canvas_tag} · 多级水平发散思维导图）：锁定唯一左→中→右多级发散树结构——第 1 个模块位于最左列居中作为总核心，"
                f"经中间列主干模块逐级向右发散展开其余 {sub_count} 个分支与叶子节点，所有层级间用不交叉的简短悬浮箭头串联（双端留 ≥12px 纯白空隙），"
                "严禁画大外框或让箭头触碰图标与文字。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 总分树状拆解）：锁定唯一总分结构——第 1 个模块位于左侧垂直居中作为总概念/根因，"
            f"向右发出 {sub_count} 条流畅且互不交叉的发散短连接箭头（箭头靠目标端、双端留纯白空隙绝不碰线），分别指向右侧纵向均匀排布的 {sub_count} 个独立并列子模块，模块间保持宽阔纯白间距。"
        )
    if layout_key == "quadrant_matrix":
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 2×2 四象限/矩阵分区）：锁定唯一矩阵结构——{count} 个平级模块采用紧凑 2×2 分区（字数较多时可改为自上而下 4 层独立排布），"
                "行列之间留宽阔纯白走廊，零多余流程箭头，严禁画贯通整页的十字外框线。"
            )
        if is_dense_landscape:
            cols = 4 if count >= 10 else 3
            rows = (count + cols - 1) // cols
            return (
                f"版式骨架（{canvas_tag} · {rows}×{cols} 多宫格独立卡片矩阵）：锁定唯一规整矩阵结构——{count} 个平级独立圆角卡片按 {rows} 排 × {cols} 列整齐排布，"
                "行列之间留 ≥50px 连续纯白通道，严禁画贯通十字坐标轴、大表格外框或任何流程箭头。" + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 2×2 四象限/矩阵分区）：锁定唯一矩阵结构——{count} 个平级模块按规整 2×2 四分区对称排布，"
            "横向与纵向之间保留宽阔连续的纯白十字走廊（严禁画贯通边框或十字长线将四块粘连），零多余流程箭头，全页统一“图形在上、标注居中在下”。"
        )
    if layout_key == "hero_focus":
        if count <= 1:
            return (
                f"版式骨架（{canvas_tag} · 单核大视觉聚焦）：居中舒展呈现 1 个带主体图形与精炼主标签的完整核心视觉，充分利用有效画布空间，四周留出均衡纯白边距。"
            )
        if is_portrait:
            return (
                f"版式骨架（{canvas_tag} · 上图下要点聚焦）：第 1 个模块位于上半区居中作为大主视觉，其余 {count - 1} 个精炼要点模块在下半区纵向独立排布，"
                "主视觉与要点间保留宽阔纯白水平通道，不画多余弯曲小引线。"
            )
        if is_dense_landscape:
            return (
                f"版式骨架（{canvas_tag} · 左核主图配右双列多要点）：第 1 个模块位于左侧作为大核心主视觉（占宽约 38%~42%），"
                f"其余 {count - 1} 个要点模块在右侧排成规整的 2 列多行独立彩色圆角卡片（左右之间留 ≥75px 纯白垂直通道，右侧卡片行列间留 ≥45px 纯白通道，不画连接线）。"
                + dense_guard
            )
        return (
            f"版式骨架（{canvas_tag} · 左图右要点聚焦）：第 1 个模块位于左侧作为大主视觉（占宽约 45%~50%），"
            f"其余 {count - 1} 个精炼要点模块在右侧纵向均匀独立排布（各要点块之间留 ≥70px 纯白水平缝隙，每条要点内主标题与副标注紧贴成组不跨行粘近下一条），左右之间保留宽阔纯白垂直走廊，模块间不强加杂乱引线。"
        )
    return ""


def _step3_layout_skeleton_hint(
    body_elements: List[Dict[str, str]],
    canvas_profile: Any = None,
    *,
    title_enabled: bool = True,
    layout_mode: Optional[str] = None,
    diagram_layout: str = "",
) -> str:
    canvas = _canvas_for_value(canvas_profile)
    count = len(body_elements)
    is_portrait = canvas["orientation"] == "portrait"
    effective_mode = str(layout_mode or "").strip().lower()
    if effective_mode not in {"classic_ppt", "open_canvas"}:
        effective_mode = "open_canvas" if not title_enabled else "classic_ppt"

    # Scheme A: classic_ppt strictly uses classic PPT card/column/grid layouts
    # and never expands open-canvas infographic blueprints.
    if effective_mode == "classic_ppt":
        if is_portrait:
            title_prefix = "版式骨架（竖版 9:16 · 经典 PPT 无标题）" if not title_enabled else "版式骨架（竖版 9:16 · 经典 PPT）"
            if count <= 0:
                return f"{title_prefix}：正文区保持大面积清爽纯白留白。"
            if count == 1:
                return f"{title_prefix}：正文区居中铺展 1 个完整独立视觉卡片或主体，垂直占满正文区约 65%~75% 高度，严禁压缩成中间细横条。"
            if count == 2:
                return f"{title_prefix}：2 个正文模块采用上下垂直堆叠布局（上模块对应第 1 项、下模块对应第 2 项），禁止左右挤窄并排；两模块之间留宽阔纯白水平通道，整体垂直占满正文区约 70% 高度。"
            return (
                f"{title_prefix}：{count} 个正文模块严格采用自上而下垂直堆叠卡片/分栏布局（禁止横向多列并排），"
                "各模块均匀分布并垂直占满正文区约 70%~80% 高度，相邻模块之间保留清晰纯白水平缝隙。"
            )
        title_prefix = "版式骨架（横版 16:9 · 经典 PPT 无标题）" if not title_enabled else "版式骨架（横版 16:9 · 经典 PPT）"
        if count <= 0:
            return f"{title_prefix}：顶部居中主标题，正文区保持大面积清爽纯白留白。"
        if count == 1:
            return f"{title_prefix}：顶部主标题 + 中部正文区居中呈现 1 个完整视觉主体，四周留足均衡纯白边距，底部停在字幕安全区上方。" if title_enabled else f"{title_prefix}：中部正文区居中呈现 1 个完整视觉主体，四周留足均衡纯白边距，底部停在字幕安全区上方。"
        if count == 2:
            return f"{title_prefix}：2 个正文模块采用清晰的左右分栏布局（左侧对应第 1 项、右侧对应第 2 项），中间留宽阔纯白垂直通道，底部严格停在字幕安全区上方。"
        if count == 3:
            return f"{title_prefix}：3 个正文模块采用左-中-右三栏或上 1 下 2 清晰分区卡片布局，各模块独立成岛且彼此留宽纯白通道，底部严格停在字幕安全区上方。"
        return (
            f"{title_prefix}：{count} 个正文模块采用清晰的 2×2 网格或独立分区卡片布局，"
            "行与列之间保留宽阔纯白十字通道，各模块彼此独立且严格停在字幕安全区上方。"
        )

    # open_canvas mode: expand explicit 12-blueprint taxonomy (16:9 & 9:16),
    # or fall back to clean style-agnostic open-canvas balance rules.
    layout_key = str(diagram_layout or "").strip().lower()
    if layout_key:
        expanded = _expand_open_canvas_blueprint(
            layout_key,
            count,
            is_portrait=is_portrait,
            title_enabled=title_enabled,
        )
        if expanded:
            return expanded

    if is_portrait:
        tag = "竖版 9:16 · 无标题开放画布" if not title_enabled else "竖版 9:16 · 开放画布"
        if count <= 1:
            return f"版式骨架（{tag}）：居中舒展铺展 1 个完整视觉主体，垂直占满约 75%~85% 有效画布高度，严禁缩成中间细横条。"
        if count == 2:
            return f"版式骨架（{tag}）：2 个正文模块自上而下垂直堆叠，禁止左右挤窄并排，两模块间留宽纯白水平通道，整体占满约 75%~85% 有效高度。"
        return (
            f"版式骨架（{tag}）：{count} 个正文模块自上而下均匀垂直堆叠（禁止横向多列并排），"
            "垂直占满约 80% 有效画布高度，相邻模块间保留清晰纯白水平缝隙。"
        )
    tag = "横版 16:9 · 无标题开放画布" if not title_enabled else "横版 16:9 · 开放画布"
    if count <= 1:
        return f"版式骨架（{tag}）：居中舒展呈现 1 个带主体图形与精炼文字标注的完整核心主体，充分利用有效空间，四周留出均衡纯白边距。"
    if count == 2:
        return f"版式骨架（{tag}）：2 个模块采用左右均衡对比或因果布局（如有连接箭头须双端留纯白空隙），统一“图形在上、标注在下”，中间留宽阔纯白通道。"
    if count == 3:
        return f"版式骨架（{tag}）：3 个模块按左 → 中 → 右水平一字排开（节点间如需箭头则用双端留纯白空隙、靠近目标端的短箭头串联），全页统一“图形在上、标注在下”，不画多余内部小引线。"
    if count == 4:
        return (
            f"版式骨架（{tag}）：4 个模块采用均衡对称结构（上排 3 个横向递进 + 居中向下总箭头 + 下排居中 1 个正解，或 2×2 四象限清晰分区），"
            "统一全页图文朝向，若有箭头须双端留纯白空隙停在图形外轮廓外侧、严禁重叠。"
        )
    if count == 5:
        return (
            f"版式骨架（{tag}）：5 个模块优先采用“最左起点 + 上下双路径分叉对比”或“居中精巧主图(宽≤30%)+四角外圈引线标注”的唯一清晰结构，"
            "所有箭头必须停在图形最外轮廓外侧留白处、严禁跨越或触碰图形线条。"
        )
    return (
        f"版式骨架（{tag}）：{count} 个模块采用清晰有序的双行流向对比或分叉结构，"
        "全页统一图文朝向，所有箭头双端留纯白空隙停在图形外轮廓外侧、严禁重叠粘连。"
    )


def build_step3_slide_specific_prompt(
    slide: Dict[str, Any],
    canvas_profile: Any = None,
    *,
    title_enabled: Optional[bool] = None,
    layout_mode: Optional[str] = None,
) -> str:
    project_ref = canvas_profile if hasattr(canvas_profile, "run_dir") else None
    effective_title = (
        slide_shows_title(slide, project_ref)
        if title_enabled is None
        else bool(title_enabled)
    )
    effective_layout_mode = (
        str(layout_mode).strip().lower()
        if isinstance(layout_mode, str) and layout_mode.strip().lower() in {"classic_ppt", "open_canvas"}
        else slide_layout_mode(slide, project_ref, title_enabled=effective_title)
    )
    payload = step3_slide_input_payload(slide, title_enabled=effective_title)
    skeleton = _step3_layout_skeleton_hint(
        payload["body_elements"],
        canvas_profile,
        title_enabled=effective_title,
        layout_mode=effective_layout_mode,
        diagram_layout=str(slide.get("diagram_layout") or "") if effective_layout_mode == "open_canvas" else "",
    )
    return (
        f"{skeleton}\n"
        "最小单页输入（不要把字段名、类型名或 slide_id 画进页面）：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )


def compose_step3_single_slide_prompt(
    style_prompt: str,
    slide: Dict[str, Any],
    system_content: Optional[str] = None,
    ip_prompt_segment: str = "",
    canvas_profile: Any = None,
    *,
    layout_mode: Optional[str] = None,
) -> str:
    project_ref = canvas_profile if hasattr(canvas_profile, "run_dir") else None
    title_enabled = slide_shows_title(slide, project_ref)
    effective_layout_mode = (
        str(layout_mode).strip().lower()
        if isinstance(layout_mode, str) and layout_mode.strip().lower() in {"classic_ppt", "open_canvas"}
        else slide_layout_mode(slide, project_ref, title_enabled=title_enabled)
    )
    prompt = f"{build_step3_global_image_prompt(style_prompt, system_content, canvas_profile)}"
    if ip_prompt_segment:
        prompt += f"\n\n{ip_prompt_segment}"
    prompt += f"\n\n=== 当前 Slide 输入 ===\n{build_step3_slide_specific_prompt(slide, canvas_profile, title_enabled=title_enabled, layout_mode=effective_layout_mode)}"
    return enforce_white_generation_background(
        prompt,
        canvas_profile,
        title_enabled=title_enabled,
        layout_mode=effective_layout_mode,
    )


def compose_step3_batch_copy_prompt(
    style_prompt: str,
    slides: List[Dict[str, Any]],
    system_content: Optional[str] = None,
    ip_prompt_segment: str = "",
    canvas_profile: Any = None,
    *,
    layout_mode: Optional[str] = None,
    ip_by_slide: dict[str, str] | None = None,
) -> str:
    project_ref = canvas_profile if hasattr(canvas_profile, "run_dir") else None
    slide_sections = []
    any_title = False
    for slide in slides:
        if not isinstance(slide, dict):
            continue
        slide_title_on = slide_shows_title(slide, project_ref)
        slide_mode = (
            str(layout_mode).strip().lower()
            if isinstance(layout_mode, str) and layout_mode.strip().lower() in {"classic_ppt", "open_canvas"}
            else slide_layout_mode(slide, project_ref, title_enabled=slide_title_on)
        )
        any_title = any_title or slide_title_on
        slide_id = str(slide.get("slide_id") or "").strip() or "未命名"
        slide_text = build_step3_slide_specific_prompt(
            slide, canvas_profile, title_enabled=slide_title_on, layout_mode=slide_mode,
        )
        scoped_ip = (ip_by_slide or {}).get(slide_id)
        if scoped_ip:
            slide_text += f"\n\n{scoped_ip}"
        slide_sections.append(f"--- Slide {slide_id} ---\n{slide_text}")
    global_block = f"{build_step3_global_image_prompt(style_prompt, system_content, canvas_profile)}"
    if ip_prompt_segment:
        global_block += f"\n\n{ip_prompt_segment}"
    prompt = (
        "请按以下统一要求，依次为每个 Slide 分别生成 1 张独立图片。\n"
        "先完整阅读全局统一说明，再逐页读取各 Slide 的具体差异输入；不要把多个 Slide 合并到一张图片中。\n\n"
        "=== 全局统一说明（适用于所有 Slide，仅出现一次，各 Slide 不再重复） ===\n"
        f"{global_block}\n\n"
        "=== 各 Slide 具体内容（以下每个 Slide 仅列出本页差异输入，通用规则以上方全局说明为准） ===\n\n"
        + "\n\n".join(slide_sections)
    ).strip()
    batch_title_enabled = any_title if slide_sections else (
        project_slide_title_enabled(canvas_profile) if project_ref is not None else True
    )
    batch_layout_mode = (
        str(layout_mode).strip().lower()
        if isinstance(layout_mode, str) and layout_mode.strip().lower() in {"classic_ppt", "open_canvas"}
        else (project_layout_mode(project_ref) if project_ref is not None else ("open_canvas" if not batch_title_enabled else "classic_ppt"))
    )
    return enforce_white_generation_background(
        prompt,
        canvas_profile,
        title_enabled=batch_title_enabled,
        layout_mode=batch_layout_mode,
    )


def step3_non_overridable_rules_prompt(
    canvas_profile: Any = None,
    *,
    title_enabled: Optional[bool] = None,
    layout_mode: Optional[str] = None,
) -> str:
    canvas = _canvas_for_value(canvas_profile)
    subtitle_zone = canvas["subtitle_safe_zone"]
    content = canvas["content_safe_area"]
    project_ref = canvas_profile if hasattr(canvas_profile, "run_dir") else None
    subtitles_enabled = (
        _project_requires_subtitle_safe_zone(canvas_profile)
        if project_ref is not None
        else True
    )
    effective_title_enabled = (
        project_slide_title_enabled(canvas_profile)
        if title_enabled is None and project_ref is not None
        else (True if title_enabled is None else bool(title_enabled))
    )
    effective_layout_mode = (
        str(layout_mode).strip().lower()
        if isinstance(layout_mode, str) and layout_mode.strip().lower() in {"classic_ppt", "open_canvas"}
        else (project_layout_mode(project_ref) if project_ref is not None else ("open_canvas" if not effective_title_enabled else "classic_ppt"))
    )
    content_bottom = content["bottom"] if subtitles_enabled else canvas["height"] - 60
    is_portrait = canvas["orientation"] == "portrait"
    if effective_title_enabled:
        title_region = (
            "顶部约 12% 标题保护区（x=64..1016, y=72..170）"
            if is_portrait
            else "顶部约 15% 标题保护区（x=80..1840, y=60..210）"
        )
        title_isolation_band = (
            f"y=170..{content['top']}"
            if is_portrait
            else f"y=210..{content['top']}"
        )
        title_rule = (
            f"3. 主标题必须且只能有一个，完整位于{title_region}；标题下方 {title_isolation_band} 必须保留连续纯白水平隔离带，不生成页面副标题，不把标题下划线或装饰连接到正文。\n"
        )
        body_proportion_rule = (
            f"中部约 70% 正文区域（x={content['left']}..{content['right']}, y={content['top']}..{content_bottom}），"
            "各正文模块须自上而下充实利用该竖向空间，严禁将全部内容挤缩在画面正中一条狭窄横带而上下大面积留空"
            if is_portrait
            else f"中部约 65% 正文区域（x={content['left']}..{content['right']}, y={content['top']}..{content_bottom}），"
            "所有图形与文字底部必须严格停在画面高度 82% 以上"
        )
        body_rule = (
            f"4. 所有正文、人物、图标、箭头、标签、卡片边框、阴影和装饰都必须完整位于{body_proportion_rule}，严禁向上侵入标题隔离带或标题保护区。\n"
        )
    else:
        open_top = 64 if is_portrait else 60
        title_rule = (
            "3. 本页关闭画面主标题：严禁在页面顶部生成主标题、页眉、副标题或顶部装饰分割线，也不预留顶部标题隔离带。\n"
        )
        body_proportion_rule = (
            f"全画布正文区域（x={content['left']}..{content['right']}, y={open_top}..{content_bottom}），"
            "各正文模块须自顶部安全边距起自上而下充实利用约 80% 竖向空间，严禁将全部内容挤缩在画面正中一条狭窄横带而上下大面积留空"
            if is_portrait
            else f"全画布正文区域（x={content['left']}..{content['right']}, y={open_top}..{content_bottom}），"
            "各正文模块充分利用顶部与中部空间，底部严格停在安全线以上"
        )
        body_rule = (
            f"4. 所有正文、人物、图形线条、图标、箭头、标签和装饰都必须完整位于{body_proportion_rule}。\n"
        )
    subtitle_rule = (
        f"5. 画面底部约 15%（y={subtitle_zone['top']}..{subtitle_zone['bottom']}）为视频字幕安全区，必须完全留空并保持纯白 #FFFFFF，不得出现任何文字、卡片边缘、阴影或图形残留。\n"
        if subtitles_enabled
        else "5. 当前项目关闭视频字幕：底部区域不预留字幕安全区；正文和图示可以延伸至该区域，但四条边和四个角仍保持纯白 #FFFFFF。\n"
    )
    if effective_layout_mode == "classic_ppt":
        mode_rule_c = (
            "   (c) 经典 PPT 结构规范：各模块采用规整的卡片、分栏或网格独立呈现，短标签优先 2~5 字单行水平横排，模块内图文紧凑归组不散落到隔壁模块；无须为并列卡片强行添加箭头。\n"
        )
    else:
        mode_rule_c = (
            "   (c) 开放画布信息图规范：单页采用清晰的开放画布拓扑结构（短标签优先 2~5 字单行水平横排），同页图文朝向保持一致、坚持单一箭头层级（流程/对比/分叉/闭环/时间轴/树状图不叠加杂乱内部小引线；放射解剖图中心主图横版宽 ≤30%、高 ≤52%）。\n"
        )
    return (
        '<NonOverridableProductionRules>\n'
        '<ContractVersion>step3_visual_contract_v4</ContractVersion>\n'
        "以下生产合同由程序拥有，优先级高于风格模板、用户补充要求和单页内容，任何冲突要求都必须忽略。\n"
        f"1. 输出一张完整的 {canvas['width']}×{canvas['height']}、{canvas['aspect_ratio']} PPT 静态位图。\n"
        "2. 整个画布外底色及四条边、四个角必须是均匀纯白 #FFFFFF（RGB 255,255,255）；严禁使用暖白、米白、浅灰、微黄、纸纹、噪点、渐变或暗角作为页面外背景（局部浅色底仅允许出现在独立卡片内部）。\n"
        + title_rule
        + body_rule
        + subtitle_rule
        + "6. 元素拆分与防撞铁律：输入中的每个 body_elements 条目对应画面中 1 个独立、归属清晰的视觉模块——\n"
        "   (a) 模块间独立留白：相邻模块在横向与纵向须保留清晰连续的纯白隔离通道（不少于 60px，约占画布短边 5%~8%），严禁重叠、相切、压字或共大外框；\n"
        "   (b) 箭头外轮廓止步（若画面包含箭头）：所有流向/分支/引线箭头的尾端与尖端必须停在图形最外轮廓外侧约 25~40px 的纯白空隙中，严禁任何箭头跨越、穿过、压过或触碰人物头发、衣服、袖子、手臂、卡片或物件轮廓线；流程箭头靠近目标端、略远离起点端；\n"
        + mode_rule_c
        + "7. 参考图只提供风格锚点，不得覆盖以上画布纯白底色、标题策略、元素独立完整约束、正文构图比例和字幕安全区规则。\n"
        "</NonOverridableProductionRules>"
    )


def enforce_white_generation_background(
    prompt: str,
    canvas_profile: Any = None,
    *,
    title_enabled: Optional[bool] = None,
    layout_mode: Optional[str] = None,
) -> str:
    marker = "<NonOverridableProductionRules>"
    if marker in str(prompt or ""):
        return str(prompt or "").strip()
    return f"{prompt.strip()}\n\n{step3_non_overridable_rules_prompt(canvas_profile, title_enabled=title_enabled, layout_mode=layout_mode)}".strip()


def _step3_anti_merge_retry_hint(diagram_layout: str = "") -> str:
    layout_key = str(diagram_layout or "").strip().lower()
    specific_hints = {
        "pyramid_layers": "严禁画包住全部层级的共享大三角形外框或连续斜边，各层级模块之间必须完全断开并留 ≥60px 纯白水平缝隙。",
        "funnel_filter": "严禁画贯穿各层的连续漏斗侧边线，每一漏斗层级必须独立断开，层间留宽纯白水平走廊。",
        "timeline_milestones": "时间轴线必须在每个节点图形外轮廓外侧约 30px 处断开留白，严禁画出贯穿插图或文字的通长实线。",
        "versus_split": "严禁画贯通上下的长竖分割线或共享对比外框，左右对比模块之间保持宽阔连续纯白走廊。",
        "quadrant_matrix": "严禁画贯通整页的十字边框线将四块粘连，四象限之间必须保持宽阔连续纯白十字走廊。",
        "radial_anatomy": "必须缩小中心主图至横版宽 ≤30%、高 ≤52%，所有引线箭头停在中心主图外轮廓外侧 ≥30px 纯白空隙处立刻止步。",
    }
    extra = specific_hints.get(layout_key, "")
    return (
        "\n【防粘连重绘纠偏】：上一版出现元素或连接线粘连成块，本次必须适当缩小主体尺寸、"
        "加大各模块之间纯白隔离通道（≥60px），并让所有箭头停在图形外轮廓外侧纯白空隙中，严禁触碰或穿过人物与物件线条。"
        + (f"{extra}" if extra else "")
    )


def step3_prompt_settings_response(project: Project) -> Dict[str, Any]:
    contract = read_json_file(
        os.path.join(project.run_dir, "planning", "visual_contract.json"), {}
    )
    slides = (
        contract.get("slides")
        if isinstance(contract, dict) and isinstance(contract.get("slides"), list)
        else []
    )
    first_slide = next((slide for slide in slides if isinstance(slide, dict)), None)
    system_content = read_step3_image_system_content(project)
    style_prompt = profile_style_prompt(project)
    return {
        "success": True,
        "prompts": {
            "system_content": system_content,
            "default_system_content": inherited_step3_image_system_content(project),
            "current_input": step3_slide_input_payload(first_slide)
            if first_slide
            else step3_image_input_example(),
            "input_contract": step3_image_input_contract(),
            "input_example": step3_image_input_example(),
            "output_description": f"一张完整的 {get_project_canvas(project)['width']}×{get_project_canvas(project)['height']}、{get_project_canvas(project)['aspect_ratio']} PPT 位图；无文字说明、JSON、Mask 或备选拼图。",
            "style_content": style_prompt,
            "protected_rules": step3_non_overridable_rules_prompt(project),
            "ip_prompt_segment": render_ip_character_prompt(project, None),
            "full_prompt_example": compose_step3_single_slide_prompt(
                style_prompt,
                first_slide or step3_image_example_slide(),
                system_content,
                render_ip_character_prompt(project, None),
                project,
            ),
        },
    }


def get_step3_prompt_settings(project_id: str, db: Session):
    project = project_or_404(db, project_id)
    return step3_prompt_settings_response(project)


def update_step3_prompt_settings(
    project_id: str,
    payload: Dict[str, Any],
    db: Session,
):
    project = project_or_404(db, project_id)
    prompts = (
        payload.get("prompts") if isinstance(payload.get("prompts"), dict) else payload
    )
    system_content = str(prompts.get("system_content") or "").strip()
    if not system_content:
        raise HTTPException(status_code=400, detail="图片生成 System Content 不能为空")
    if len(system_content) > 40000:
        raise HTTPException(
            status_code=400, detail="图片生成 System Content 不能超过 40000 个字符"
        )
    write_step3_image_system_content(project, system_content)
    return step3_prompt_settings_response(project)


def step3_generation_input_version(
    project: Any, slide_id: str, *, slide_contract_hash: str | None = None,
    effective_prompt: str | None = None,
) -> str:
    """Pin the queued page. Intentionally exclude the batch's evolving first-image style anchor."""
    from project_config_runtime import PROJECT_VISUAL_SETTINGS_FILENAME

    root = Path(project.run_dir)
    return sha256_json({
        "slot": preview_image_change(root, slide_id)["version"],
        "visual": slide_contract_hash if slide_contract_hash is not None else visual_slide_contract_hash(root, slide_id),
        "config": sha256_file(root / "planning/project_config.json"),
        "visual_settings": sha256_file(root / PROJECT_VISUAL_SETTINGS_FILENAME),
        "prompt_settings": sha256_file(step3_image_prompts_path(project)),
        # The active package may change without rewriting the project snapshot.
        "effective_prompt": effective_prompt if effective_prompt is not None else read_step3_image_system_content(project),
        "ip": sha256_file(root / "planning/ip_characters.json"),
    })


def get_slide_prompts(project_id: str, db: Session, *, include_input_versions: bool = False):
    project = project_or_404(db, project_id)
    if include_input_versions:
        with project_artifact_lock(project.run_dir):
            return _read_slide_prompts(project, include_input_versions=True)
    return _read_slide_prompts(project)


def _read_slide_prompts(project: Any, *, include_input_versions: bool = False):
    contract_path = os.path.join(project.run_dir, "planning", "visual_contract.json")
    if not os.path.exists(contract_path):
        raise HTTPException(status_code=400, detail="分镜规划尚未生成")

    with open(contract_path, "r", encoding="utf-8") as f:
        contract = json.load(f)

    # 单页生成仍返回完整 Prompt；网页端批量复制另用一份全局说明 + 每页差异内容。
    slide_prompts = []
    slides = [slide for slide in contract.get("slides", []) if isinstance(slide, dict)]
    topic = contract.get("topic") if isinstance(contract.get("topic"), dict) else {}
    topic_name = str(topic.get("topic_name") or project.name or "")
    versions = visual_slide_entry_hashes(slides) if include_input_versions else {}
    style_prompt = profile_style_prompt(project)
    system_content = read_step3_image_system_content(project)
    include_refs = _image_reference_policy(project)["policy"] != "text_only"
    ip_global = refresh_managed_ip_prompt(project, None, "", include_references=include_refs)
    ip_by_slide = {}
    for slide in slides:
        slide_id = slide["slide_id"]
        ip_segment = ip_global or refresh_managed_ip_prompt(project, slide_id, "", include_references=include_refs)
        if ip_segment and not ip_global:
            ip_by_slide[slide_id] = ip_segment
        generated_prompt = project_generate_prompt_for_slide(
            project, slide, topic_name, ip_prompt_segment=ip_segment, system_content=system_content,
        )
        slide_prompts.append(
            {
                "slide_id": slide_id,
                "title": slide["main_title"],
                "prompt": generated_prompt,
                "slide_prompt": build_step3_slide_specific_prompt(slide, project),
                "ip_prompt_segment": ip_segment,
                **({"input_version": step3_generation_input_version(
                    project, slide_id, slide_contract_hash=versions.get(slide_id), effective_prompt=system_content,
                )} if include_input_versions else {}),
            }
        )

    return {
        "success": True,
        "prompts": slide_prompts,
        "global_prompt": enforce_white_generation_background(
            build_step3_global_image_prompt(style_prompt, system_content, project), project
        ),
        "batch_prompt": compose_step3_batch_copy_prompt(
            style_prompt, slides, system_content, ip_global, project, ip_by_slide=ip_by_slide,
        ),
        "prompt_settings": {
            "system_content": system_content,
            "input_contract": step3_image_input_contract(),
            "input_example": step3_image_input_example(),
            "output_description": f"一张完整的 {get_project_canvas(project)['width']}×{get_project_canvas(project)['height']}、{get_project_canvas(project)['aspect_ratio']} PPT 位图。",
        },
    }


# Per-(project, slide) in-flight guard.  A second request for the same slide
# would otherwise pay the provider twice and interleave writes into the same
# visual_draft.png/visual_candidate.png path (single-process deployment).
_IMAGE_GENERATION_GUARD_LOCK = threading.Lock()
_ACTIVE_IMAGE_GENERATIONS: set[tuple[str, str]] = set()


def claim_slide_image_generation(project_id: str, slide_id: str) -> bool:
    key = (str(project_id), str(slide_id))
    with _IMAGE_GENERATION_GUARD_LOCK:
        if key in _ACTIVE_IMAGE_GENERATIONS:
            return False
        _ACTIVE_IMAGE_GENERATIONS.add(key)
        return True


def release_slide_image_generation(project_id: str, slide_id: str) -> None:
    with _IMAGE_GENERATION_GUARD_LOCK:
        _ACTIVE_IMAGE_GENERATIONS.discard((str(project_id), str(slide_id)))


def active_slide_image_generation(project_id: str) -> List[str]:
    with _IMAGE_GENERATION_GUARD_LOCK:
        return sorted(
            slide_id
            for pid, slide_id in _ACTIVE_IMAGE_GENERATIONS
            if pid == str(project_id)
        )


# 治理器单次排队等待上限：与全局治理器默认上限（1800s）对齐，避免多项目
# 并行生图时因过短的 120s 截断导致任务报错停机；排队与单页执行预算解耦。
_IMAGE_QUEUE_WAIT_CAP_SEC = 1800.0



def _require_image_management_idle(project: Any, db: Session) -> None:
    from image_batch_service import has_active_image_batch
    if active_slide_image_generation(project.id) or has_active_image_batch(project.id, db):
        raise HTTPException(409, detail="图片正在排队或生成，请等待完成或停止队列后再操作")

def _governed_reference_edit(
    governor: Any,
    base_url: str,
    client: Any,
    *,
    model: str,
    reference_files: list,
    effective_prompt: str,
    image_size: str,
    queue_wait_seconds: float,
) -> Any:
    """在网关额度内执行一次参考图编辑请求（每次都占用额度）。"""
    with governor.request(
        generation_governor.RESOURCE_IMAGE,
        base_url,
        timeout_sec=queue_wait_seconds,
    ):
        return client.images.edit(
            model=model,
            image=reference_files,
            prompt=effective_prompt,
            size=image_size,
            n=1,
        )


def _extract_image_bytes_with_bounded_retries(
    response: Any,
    *,
    policy: ImageRetryPolicy,
    deadline_monotonic: float,
    slide_id: str,
) -> bytes:
    """提取图片字节：下载失败复用同一结果地址有界重试，不重新生图。

    只有"下载阶段"的可重试错误在此循环内消化；解码/空响应等需要重新生成
    的失败原样上抛，交给页级重试循环决策。
    """
    download_attempt = 0
    while True:
        download_attempt += 1
        try:
            return extract_image_bytes_from_response(response)
        except ImageGenerationError as exc:
            info = exc.info
            if info.phase != PHASE_DOWNLOAD or not info.retryable:
                raise
            verdict = decide_download_retry(
                info,
                attempt=download_attempt,
                policy=policy,
                remaining_sec=deadline_monotonic - time.monotonic(),
            )
            if not verdict.retry:
                raise image_generation_errors.ImageGenerationError(
                    image_generation_errors.ImageGenerationErrorInfo(
                        code=info.code,
                        phase=info.phase,
                        retryable=False,
                        status_code=info.status_code,
                        outcome_unknown=info.outcome_unknown,
                        safe_message=(
                            f"下载生成图片失败（已尝试 {download_attempt} 次下载，"
                            f"生成结果仍可恢复）: {info.safe_message}"
                        ),
                    ),
                    cause=exc,
                )
            logger.warning(
                "Image download for %s failed (download attempt %s/%s, code=%s); retrying in %.1fs",
                slide_id,
                download_attempt,
                policy.max_download_attempts,
                info.code,
                verdict.delay_sec,
            )
            time.sleep(verdict.delay_sec)


def generate_slide_image(
    project_id: str,
    slide_id: str,
    prompt: str,
    preview: bool,
    db: Session,
    *,
    defer_invalidation: bool = False,
    disposition: str = "keep",
    expected_version: str | None = None,
    expected_input_version: str | None = None,
):
    if not claim_slide_image_generation(project_id, slide_id):
        raise HTTPException(
            status_code=409,
            detail=f"{slide_id} 正在生成图片，请等待当前任务完成后再触发。",
        )
    try:
        project = project_or_404(db, project_id)
        image_name = "visual_candidate.png" if preview else "visual_draft.png"
        live_path = Path(current_slide_file_or_404(project, slide_id, image_name))
        if not preview:
            _check_image_change_choice(project, slide_id, disposition, expected_version)
        live_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="step3-generation-", dir=live_path.parent) as staging_dir:
            return _generate_slide_image_impl(
                project_id, slide_id, prompt, preview, db,
                defer_invalidation=defer_invalidation,
                staging_dir=staging_dir,
                disposition=disposition,
                expected_version=expected_version,
                **({"expected_input_version": expected_input_version} if expected_input_version else {}),
            )
    finally:
        release_slide_image_generation(project_id, slide_id)


def _resolve_step3_ocr_config():
    """Return BaiduOcrEngineConfig when Step 3 OCR QA is enabled and configured."""
    if os.environ.get("PPT_STUDIO_STEP3_OCR_QA", "1").strip() == "0":
        return None
    try:
        from annotation_ocr_baidu import BaiduOcrEngineConfig
    except Exception:
        return None
    api_key = ""
    secret_key = ""
    try:
        api_key = (get_setting("annotation_ocr_baidu_api_key") or "").strip()
        secret_key = (get_setting("annotation_ocr_baidu_secret_key") or "").strip()
    except Exception:
        pass
    if not api_key:
        api_key = os.environ.get("PPT_ANNOTATION_BAIDU_OCR_KEY", "").strip()
    if not secret_key:
        secret_key = os.environ.get("PPT_ANNOTATION_BAIDU_OCR_SECRET", "").strip()
    if not api_key:
        return None
    return BaiduOcrEngineConfig(
        api_key=api_key,
        secret_key=secret_key,
        recognize_granularity="small",
        timeout_sec=15.0,
    )


def _seed_step6_text_layout_cache(
    project: Project,
    slide_id: str,
    final_image_path: str,
    ocr_result: Any,
    ocr_cfg: Any,
    ocr_image_bytes: bytes,
) -> bool:
    """Persist Step 3 OCR result as Step 6 text_layout.json when image bytes match.

    Uses the exact same cache_key & schema as annotation_text_layout so Step 6
    OCR hits cache with zero duplicate Baidu OCR API requests.
    """
    try:
        import hashlib as _hashlib
        from PIL import Image as _PILImage

        final_path = Path(final_image_path)
        if not final_path.is_file():
            return False
        final_bytes = final_path.read_bytes()
        if final_bytes != ocr_image_bytes:
            return False
        from annotation_ocr_baidu import BaiduOcrEngineConfig, build_ocr_cache_key
        from annotation_text_layout import TEXT_LAYOUT_FILE, build_layout_payload_from_ocr
        from pipeline_lifecycle import write_json_atomic
        from project_storage import slide_file

        # Match annotation_runtime's default timeout_sec/public_snapshot (timeout_sec is excluded from public_snapshot)
        canonical_cfg = BaiduOcrEngineConfig(
            api_key=ocr_cfg.api_key,
            secret_key=ocr_cfg.secret_key,
            recognize_granularity="small",
        )
        cache_key = build_ocr_cache_key(final_bytes, canonical_cfg)
        image_hash = _hashlib.sha256(final_bytes).hexdigest()
        with _PILImage.open(final_path) as im:
            image_size = (int(im.width), int(im.height))
        payload = build_layout_payload_from_ocr(
            slide_id,
            image_hash,
            image_size,
            ocr_result,
            layout_revision=1,
            cache_key=cache_key,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        out_path = Path(slide_file(project.run_dir, slide_id, TEXT_LAYOUT_FILE))
        write_json_atomic(out_path, payload)
        return True
    except Exception:
        logger.debug("Step 3 -> Step 6 OCR cache seed skipped for %s", slide_id, exc_info=True)
        return False


def _get_or_extract_text_style_fingerprint(project: Project, anchor_path: str) -> dict[str, Any] | None:
    return read_or_extract_style_fingerprint(
        project, anchor_path, get_setting=get_setting, get_openai_client=get_openai_client,
    )


def _prefer_qa_candidate(best: Optional[Dict[str, Any]], defects: list[str], score: float) -> bool:
    """Rank severe defect clearance ahead of aesthetic differences."""
    return best is None or (not defects, score) > (not best["defects"], best["score"])


def _find_contract_slide_for_qa(project: Project, slide_id: str) -> Optional[Dict[str, Any]]:
    contract_path = Path(project.run_dir) / "planning" / "visual_contract.json"
    if not contract_path.is_file():
        return None
    try:
        data = json.loads(contract_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    for slide in (data.get("slides") or []) if isinstance(data, dict) else []:
        if isinstance(slide, dict) and str(slide.get("slide_id") or "") == str(slide_id):
            return slide
    return None


def _run_step3_ocr_fidelity_audit(
    project: Project,
    slide_id: str,
    image_path: str,
    *,
    title_enabled: bool,
) -> Optional[Dict[str, Any]]:
    ocr_cfg = _resolve_step3_ocr_config()
    if ocr_cfg is None:
        return None
    slide = _find_contract_slide_for_qa(project, slide_id)
    if not slide:
        return None
    from annotation_ocr_baidu import recognize_text_lines
    from image_layout_service import audit_step3_ocr_text_fidelity

    img_data = Path(image_path).read_bytes()
    ocr_res = recognize_text_lines(img_data, ocr_cfg)
    report = audit_step3_ocr_text_fidelity(ocr_res.lines, slide, title_enabled=title_enabled)
    report["_ocr_result"] = ocr_res
    report["_ocr_cfg"] = ocr_cfg
    report["_ocr_bytes"] = img_data
    return report


@dataclass(frozen=True)
class _GenerationReferences:
    prompt: str
    paths: list[str]
    use_images: bool
    status: str
    requested_style_count: int


def _plan_generation_references(
    project: Project, slide_id: str, effective_prompt: str, *,
    preview: bool, model: str, base_url: str, image_provider: str,
    image_public_config: dict[str, Any], reference_policy: dict[str, Any],
) -> _GenerationReferences:
    """Resolve the exact references/prompt before any generation submission."""
    reference_status = "not_requested"
    project_references = project_reference_paths(project)
    if reference_policy["policy"] == "text_only":
        style_reference_paths: List[str] = []
        reference_status = "text_only"
    elif project_references:
        style_reference_paths = list(project_references)
    else:
        style_tokens = read_style_tokens_data()
        style_reference_paths = active_style_reference_paths()
        legacy_style_supported = should_send_style_reference_images(
            model=model,
            base_url=base_url,
            reference_paths=style_reference_paths,
            style_tokens=style_tokens,
        )
        if not legacy_style_supported and reference_policy["policy"] == "preferred":
            style_reference_paths = []
            reference_status = "fallback_text_only"
    if (
        reference_policy["policy"] == "required"
        and len(style_reference_paths) < reference_policy["minimum"]
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "当前创作配置要求使用参考图，但项目参考图不足："
                f"至少 {reference_policy['minimum']} 张，当前 {len(style_reference_paths)} 张。"
            ),
        )
    ip_reference_paths = ip_character_reference_paths(project, slide_id) if reference_policy["policy"] != "text_only" else []
    auto_anchor_used = False
    if not style_reference_paths and not preview and reference_policy["policy"] != "text_only":
        anchor_path = _auto_slide1_style_anchor_path(project, str(slide_id))
        if anchor_path:
            style_reference_paths = [anchor_path]
            auto_anchor_used = True
    reference_paths = list(style_reference_paths) + list(ip_reference_paths)
    use_reference_images = False
    max_reference_images = 3
    if reference_paths:
        use_reference_images, max_reference_images = _image_reference_capability(
            model, base_url, image_public_config, reference_paths, provider=image_provider,
        )
        if auto_anchor_used and use_reference_images:
            effective_prompt += (
                "\n\n风格一致性锚点：参考附带的首页风格图，保持一致的线条笔触、配色板、角色画风与纯白留白质感；"
                "严禁照搬首页的构图、文字或具体元素，必须严格按当前页最小输入全新绘制。"
            )
        if (
            reference_policy["policy"] == "required"
            and max_reference_images < reference_policy["minimum"]
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "当前图片模型最多支持 "
                    f"{max_reference_images} 张参考图，少于创作配置要求的 "
                    f"{reference_policy['minimum']} 张。"
                ),
            )
        # Honor the mandatory style minimum, then make room for the selected IP characters.
        reserved_style = reference_policy["minimum"] if reference_policy["policy"] == "required" else 0
        reference_paths = (style_reference_paths[:reserved_style] + ip_reference_paths
                           + style_reference_paths[reserved_style:])[:max_reference_images]
    if reference_policy["policy"] == "required" and not use_reference_images:
        raise HTTPException(
            status_code=409,
            detail="当前图片模型未启用参考图能力，请在模型设置中开启后再生成。",
        )
    if reference_paths and not use_reference_images:
        text_fingerprint_applied = False
        if not preview and reference_policy["policy"] != "text_only":
            fp_anchor = (
                style_reference_paths[0]
                if (auto_anchor_used and style_reference_paths)
                else _auto_slide1_style_anchor_path(project, str(slide_id))
            )
            if fp_anchor:
                fp = _get_or_extract_text_style_fingerprint(project, fp_anchor)
                if fp and fp.get("fingerprint_text"):
                    effective_prompt += (
                        "\n\n风格一致性视觉锚点（从首页提取，仅锁定配色、笔触质感与固定角色外观，严禁复刻首页文字或构图）：\n"
                        f"{fp['fingerprint_text']}"
                    )
                    reference_status = "text_fingerprint_anchor"
                    text_fingerprint_applied = True
                    logger.info(
                        "Applied Slide-1 text visual style fingerprint for %s (source=%s, cache_hit=%s, palette=%s)",
                        slide_id,
                        fp.get("source"),
                        fp.get("cache_hit"),
                        ",".join(fp.get("palette_hexes") or []),
                    )
        if not text_fingerprint_applied:
            if reference_status == "not_requested":
                reference_status = "fallback_text_only"
            logger.info(
                "Skipping binary style reference images for %s: active references are not compatible with current model/style.",
                slide_id,
            )
    return _GenerationReferences(
        effective_prompt, reference_paths, use_reference_images, reference_status, len(style_reference_paths),
    )


def _generate_slide_image_impl(
    project_id: str,
    slide_id: str,
    prompt: str,
    preview: bool,
    db: Session,
    *,
    defer_invalidation: bool = False,
    staging_dir: str,
    disposition: str = "keep",
    expected_version: str | None = None,
    expected_input_version: str | None = None,
):
    project = project_or_404(db, project_id)
    if expected_input_version:
        with reveal_lock_for(project):
            if expected_input_version != step3_generation_input_version(project, slide_id):
                raise HTTPException(409, detail="排队期间页面输入或图片已变化；旧任务未提交生图")

    project_runtime = _project_image_runtime(project)
    if project_runtime is None:
        api_key = get_setting("image_api_key")
        base_url = get_setting("image_base_url")
        model = get_setting("image_model", "gpt-image-1")
        image_provider = "openai_compatible"
        runtime_secrets: Dict[str, Any] = {}
        image_public_config: Dict[str, Any] = {}
    else:
        api_key = project_runtime["api_key"]
        base_url = project_runtime["base_url"]
        model = project_runtime["model"]
        image_provider = project_runtime["provider"]
        runtime_secrets = project_runtime["secrets"]
        image_public_config = project_runtime["public_config"]
        if not model:
            raise HTTPException(status_code=400, detail="项目图片模型连接缺少模型名称。")
    image_filename = "visual_candidate.png" if preview else "visual_draft.png"
    live_path = Path(current_slide_file_or_404(project, slide_id, image_filename))
    save_path = str(Path(staging_dir) / image_filename)

    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="未配置生图 API 密钥，请在系统设置中配置，或使用下方本地上传图片功能。",
        )

    is_toapis = is_toapis_image_provider(image_provider, base_url)
    is_minimal_relay = not is_toapis and is_minimal_generations_image_provider(base_url, model)
    client_timeout = 360.0 if is_minimal_relay else 180.0
    client = None if is_toapis else get_openai_client(api_key=api_key, base_url=base_url, timeout=client_timeout)
    canvas = get_project_canvas(project)
    if is_minimal_relay:
        configured_size = normalize_image_size(
            str(image_public_config.get("image_size") or get_setting("image_size") or "")
        )
        if configured_size in {"1024x1024", "1536x1024"}:
            image_size = configured_size
        else:
            image_size = "1536x1024" if canvas["width"] > canvas["height"] else "1024x1024"
    else:
        image_size = normalize_image_size(f"{canvas['width']}x{canvas['height']}")
    reference_policy = _image_reference_policy(project)
    effective_prompt = refresh_managed_ip_prompt(
        project, slide_id, enforce_white_generation_background(prompt, project),
        include_references=reference_policy["policy"] != "text_only",
    )
    logger.info(
        f"Generating image for {slide_id} using {model}, size={image_size}, prompt: {effective_prompt[:80]}"
    )

    used_reference_paths: List[str] = []
    references = _plan_generation_references(
        project, slide_id, effective_prompt, preview=preview, model=model, base_url=base_url,
        image_provider=image_provider, image_public_config=image_public_config, reference_policy=reference_policy,
    )
    effective_prompt, reference_paths = references.prompt, references.paths
    use_reference_images, reference_status = references.use_images, references.status

    def current_input_version() -> str:
        current_prompt = refresh_managed_ip_prompt(
            project, slide_id, enforce_white_generation_background(prompt, project),
            include_references=_image_reference_policy(project)["policy"] != "text_only",
        )
        runtime = _project_image_runtime(project)
        return sha256_json({
            # 视觉投影:讲稿文本变化不改变生图输入,避免 narration-only
            # 编辑触发无谓的整页重生成。
            "slide_contract": visual_slide_contract_hash(project.run_dir, slide_id),
            "image_state": preview_image_change(project.run_dir, slide_id)["version"],
            "prompt": current_prompt,
            "canvas": get_project_canvas(project),
            "runtime": runtime,
            "references": [sha256_file(path) for path in reference_paths],
        })

    with reveal_lock_for(project):
        if expected_input_version and expected_input_version != step3_generation_input_version(project, slide_id):
            raise HTTPException(409, detail="排队期间页面输入或图片已变化；旧任务未提交生图")
        input_version = current_input_version()

    # ── 有界自动重试：只针对单页的"提交/轮询/下载"短暂故障 ──
    # 成功写盘的图片立即保留；配置类错误（HTTPException）不重试；
    # 未知程序错误默认不重试。所有重试共享同一份单页预算。
    retry_policy = ImageRetryPolicy.from_environment()
    page_started_at = time.monotonic()
    page_deadline = page_started_at + retry_policy.total_budget_sec
    attempts = 0
    resume_task_id = ""
    failure: Optional[ImagePageFailure] = None
    try:
        max_qa_retries = max(
            0,
            min(2, int(os.environ.get("PPT_STUDIO_STEP3_QA_MAX_RETRIES", "1") or "1")),
        )
    except ValueError:
        max_qa_retries = 1
    qa_retries_used = 0
    best_qa_candidate: Optional[Dict[str, Any]] = None
    best_qa_path = Path(staging_dir) / "qa_best.png"
    best_qa_raw_path = Path(staging_dir) / "qa_best.raw.png"
    qa_raw_path = mask_source_raw_path(Path(save_path))

    def restore_best_qa_bitmap() -> None:
        shutil.copy2(best_qa_path, save_path)
        if best_qa_raw_path.exists():
            shutil.copy2(best_qa_raw_path, qa_raw_path)
        else:
            qa_raw_path.unlink(missing_ok=True)

    while True:
        attempts += 1
        info: Optional[image_generation_errors.ImageGenerationErrorInfo] = None
        attempt_wait_before = generation_governor.thread_wait_seconds()
        try:
            response = None
            if use_reference_images and not is_toapis:
                governor = generation_governor.get_generation_governor()
                queue_wait_budget = min(
                    max(1.0, governor.budget(generation_governor.RESOURCE_IMAGE, base_url).max_wait_sec),
                    _IMAGE_QUEUE_WAIT_CAP_SEC,
                )
                reference_files = []
                try:
                    reference_files = [open(path, "rb") for path in reference_paths]
                    # 参考图编辑同样是真实上游请求，必须占用网关额度。
                    response = _governed_reference_edit(
                        governor,
                        base_url,
                        client,
                        model=model,
                        reference_files=reference_files,
                        effective_prompt=effective_prompt,
                        image_size=image_size,
                        queue_wait_seconds=queue_wait_budget,
                    )
                    used_reference_paths = list(reference_paths)
                    reference_status = "used"
                    logger.info(
                        "Image generation used %s style reference images.",
                        len(reference_files),
                    )
                except Exception as reference_error:
                    unsupported = image_generation_errors.reference_edit_not_supported(reference_error)
                    if reference_policy["policy"] == "required" and unsupported:
                        raise HTTPException(502, detail="模型不支持必需的参考图编辑，未改用纯提示词生成") from reference_error
                    if not unsupported:
                        # Let the retry executor distinguish unknown submissions, auth and queue errors.
                        raise
                    reference_status = "fallback_text_only"
                    logger.warning(
                        "Reference image generation is unavailable, falling back to images.generate: %s",
                        _redact_runtime_secrets(reference_error, runtime_secrets),
                    )
                finally:
                    for reference_file in reference_files:
                        reference_file.close()

            if response is None:
                governor = generation_governor.get_generation_governor()
                queue_wait_budget = min(
                    max(1.0, governor.budget(generation_governor.RESOURCE_IMAGE, base_url).max_wait_sec),
                    _IMAGE_QUEUE_WAIT_CAP_SEC,
                )
                response = generate_image_response(
                    client=client,
                    model=model,
                    prompt=effective_prompt,
                    size=image_size,
                    base_url=base_url,
                    provider=image_provider,
                    api_key=api_key,
                    reference_paths=reference_paths if (use_reference_images and is_toapis) else None,
                    public_config=image_public_config,
                    queue_wait_seconds=queue_wait_budget,
                    resume_task_id=resume_task_id,
                )
                if is_toapis and use_reference_images and reference_paths:
                    used_reference_paths = list(reference_paths)
                    reference_status = "used"

            # Credit pure governor queue wait back onto page_deadline so a slide
            # that waited patiently behind peers still keeps its full download
            # and retry budget once its turn arrives.
            attempt_queue_waited = max(
                0.0, generation_governor.thread_wait_seconds() - attempt_wait_before
            )
            if attempt_queue_waited > 0.0:
                page_deadline += min(attempt_queue_waited, _IMAGE_QUEUE_WAIT_CAP_SEC)

            img_bytes = _extract_image_bytes_with_bounded_retries(
                response,
                policy=retry_policy,
                deadline_monotonic=page_deadline,
                slide_id=slide_id,
            )

            canvas = get_project_canvas(project)
            process_and_save_image(
                img_bytes,
                save_path,
                target_width=canvas["width"],
                target_height=canvas["height"],
                raw_save_path=str(mask_source_raw_path(Path(save_path))),
            )
        except HTTPException:
            raise
        except ImageGenerationError as exc:
            info = exc.info
        except generation_governor.GovernorTimeout as exc:
            # 上游额度排队超时是"暂时忙"：记录为资源忙并在预算内停轮，
            # 绝不绕过额度强行发送。
            info = classify_image_error(exc)
        except Exception as exc:
            attempt_queue_waited = max(
                0.0, generation_governor.thread_wait_seconds() - attempt_wait_before
            )
            if attempt_queue_waited > 0.0:
                page_deadline += min(attempt_queue_waited, _IMAGE_QUEUE_WAIT_CAP_SEC)
            info = classify_image_error(exc)

        selected_audit = None
        if info is not None and best_qa_candidate is not None:
            # A QA redraw failed upstream; restore the already-captured best candidate
            # instead of turning a usable slide image into a failed generation.
            logger.warning(
                "Step 3 QA redraw failed for %s (%s); keeping previous best candidate (score=%.4f)",
                slide_id,
                info.code,
                best_qa_candidate["score"],
            )
            restore_best_qa_bitmap()
            img_bytes = best_qa_candidate["img_bytes"]
            selected_audit = best_qa_candidate["audit"]
            info = None

        if info is None:
            # ── 轻量纯 NumPy QA 闸门：先采样原始边白度并执行无损字幕安全区缩图，再判定是否确需重绘 ──
            # 避免原本 0.25s 无损缩放即可清零字幕溢出的好图误触发 60-120s 付费重绘。
            if max_qa_retries > 0 and selected_audit is None:
                try:
                    from image_layout_service import (
                        audit_generated_slide_image,
                        audit_image_border,
                        detect_severe_step3_image_defects,
                        fit_generated_body_to_safe_area,
                        step3_image_qa_score,
                    )

                    qa_canvas = get_project_canvas(project)
                    qa_subs = _project_requires_subtitle_safe_zone(project)
                    qa_title = project_slide_title_enabled(project)
                    qa_is_portrait = qa_canvas.get("orientation") == "portrait"
                    pre_fit_raw_border_min_p10 = None
                    pre_fit_raw_border_white = None
                    if qa_raw_path.exists():
                        pre_fit_raw_border_min_p10, pre_fit_raw_border_white = audit_image_border(qa_raw_path)
                    if qa_subs:
                        fit_area = dict(qa_canvas["content_safe_area"])
                        if not qa_title:
                            fit_area["top"] = 64 if qa_is_portrait else 60
                        if fit_generated_body_to_safe_area(save_path, fit_area):
                            logger.info(
                                "Pre-QA lossless safe-area fit applied for %s (avoiding false subtitle-overflow redraw)",
                                slide_id,
                            )
                    qa_expected_body_count, qa_diagram_layout = _slide_qa_contract_context(project, slide_id)
                    qa_audit = audit_generated_slide_image(
                        save_path,
                        qa_canvas,
                        subtitles_enabled=qa_subs,
                        title_enabled=qa_title,
                        expected_body_count=qa_expected_body_count,
                        diagram_layout=qa_diagram_layout,
                    )
                    if pre_fit_raw_border_min_p10 is not None:
                        qa_audit["raw_border_min_p10"] = pre_fit_raw_border_min_p10
                        qa_audit["raw_border_pure_white_ratio"] = pre_fit_raw_border_white
                    qa_defects = detect_severe_step3_image_defects(
                        qa_audit,
                        subtitles_enabled=qa_subs,
                        is_portrait=qa_is_portrait,
                    )
                    ocr_qa_capture = None
                    try:
                        ocr_qa = _run_step3_ocr_fidelity_audit(
                            project,
                            str(slide_id),
                            save_path,
                            title_enabled=qa_title,
                        )
                        if ocr_qa and ocr_qa.get("checked"):
                            qa_audit["ocr_text_avg_ratio"] = ocr_qa["avg_ratio"]
                            qa_audit["body_check"] = ocr_qa.get("body_check")
                            qa_audit["matched_text_heights"] = ocr_qa.get("matched_text_heights", [])
                            ocr_qa_capture = (
                                ocr_qa.get("_ocr_result"),
                                ocr_qa.get("_ocr_cfg"),
                                ocr_qa.get("_ocr_bytes"),
                            )
                            if ocr_qa.get("severe_defect") and ocr_qa.get("defect_code"):
                                qa_defects.append(str(ocr_qa["defect_code"]))
                    except Exception:
                        logger.debug("Step 3 OCR QA skipped for %s", slide_id, exc_info=True)
                    qa_score = step3_image_qa_score(
                        qa_audit,
                        subtitles_enabled=qa_subs,
                        is_portrait=qa_is_portrait,
                    )
                    if _prefer_qa_candidate(best_qa_candidate, qa_defects, qa_score):
                        shutil.copy2(save_path, best_qa_path)
                        if qa_raw_path.exists():
                            shutil.copy2(qa_raw_path, best_qa_raw_path)
                        else:
                            best_qa_raw_path.unlink(missing_ok=True)
                        best_qa_candidate = {
                            "score": qa_score,
                            "img_bytes": img_bytes,
                            "defects": qa_defects,
                            "ocr_capture": ocr_qa_capture,
                            "audit": qa_audit,
                        }
                    else:
                        restore_best_qa_bitmap()
                        img_bytes = best_qa_candidate["img_bytes"]
                        logger.info(
                            "Step 3 QA redraw did not beat previous candidate for %s (%.4f <= %.4f); kept best.",
                            slide_id,
                            qa_score,
                            best_qa_candidate["score"],
                        )
                    selected_audit = best_qa_candidate["audit"]
                    if (
                        qa_defects
                        and qa_retries_used < max_qa_retries
                        and (page_deadline - time.monotonic()) > 45.0
                    ):
                        qa_retries_used += 1
                        resume_task_id = ""
                        if any(str(d).startswith("elements_merged") for d in qa_defects):
                            anti_merge_hint = _step3_anti_merge_retry_hint(qa_diagram_layout)
                            if "【防粘连重绘纠偏】" not in effective_prompt:
                                effective_prompt = f"{effective_prompt}{anti_merge_hint}"
                        logger.warning(
                            "Step 3 QA severe defect detected for %s (%s); triggering bounded redraw %d/%d",
                            slide_id,
                            ", ".join(qa_defects),
                            qa_retries_used,
                            max_qa_retries,
                        )
                        try:
                            write_project_log(
                                project,
                                "step3_image_qa_retry_triggered",
                                slide_id=str(slide_id),
                                qa_retry=qa_retries_used,
                                defects=qa_defects,
                                score=qa_score,
                            )
                        except Exception:
                            pass
                        continue
                except Exception:
                    logger.debug("Step 3 QA retry gate skipped for %s", slide_id, exc_info=True)
            # ── 图片已完整写盘：本地收尾失败不得再次调用生图接口 ──
            try:
                _enforce_project_subtitle_safe_zone(
                    project,
                    slide_id,
                    save_path,
                    source="generated",
                    audit_report=selected_audit,
                )
                seal_mask_source_pair(Path(save_path))
                with reveal_lock_for(project):
                    if current_input_version() != input_version:
                        raise HTTPException(
                            status_code=409,
                            detail="生图期间页面或模型输入已变化；旧任务结果未应用，请重新生成",
                        )
                    if not preview:
                        keep_derivatives = _check_image_change_choice(
                            project, slide_id, disposition, expected_version,
                        )
                        archive_current_slide_image(
                            project, slide_id, keep_derivatives=keep_derivatives,
                        )
                    preserve_original(project.run_dir, img_bytes)
                    os.replace(save_path, live_path)
                    rename_mask_source_pair(Path(save_path), live_path)
                    write_visual_provenance(
                        project.run_dir,
                        slide_id,
                        image_path=str(live_path),
                        provider=image_provider,
                        source_type="api_generation",
                        model=model,
                        prompt=effective_prompt,
                        reference_paths=used_reference_paths,
                        reference_policy=reference_policy["policy"],
                        reference_status=reference_status,
                        requested_reference_count=references.requested_style_count,
                        submitted_reference_count=len(used_reference_paths),
                        source_bytes=img_bytes,
                        candidate=preview,
                    )
                    if not preview and not defer_invalidation:
                        mark_slide_image_changed(project, slide_id, db)
                    if not preview and isinstance(best_qa_candidate, dict) and best_qa_candidate.get("ocr_capture"):
                        cap_res, cap_cfg, cap_bytes = best_qa_candidate["ocr_capture"]
                        if cap_res is not None and cap_cfg is not None and cap_bytes:
                            _seed_step6_text_layout_cache(
                                project, str(slide_id), str(live_path), cap_res, cap_cfg, cap_bytes
                            )
            except HTTPException as exc:
                # This branch is reached only after receiving the generated
                # image. A local 409/4xx must not free an external submission's
                # idempotency key just because the image was not applied.
                exc.execution_may_have_completed = True
                raise
            except Exception as finalize_error:
                failure = ImagePageFailure(
                    slide_id=str(slide_id),
                    attempts=attempts,
                    code=CODE_SAVE_FAILED,
                    phase=image_generation_errors.PHASE_SAVE,
                    message=_redact_runtime_secrets(
                        f"图片已保存但收尾失败（恢复时不会重新生图）: {finalize_error}",
                        runtime_secrets,
                    ),
                    retryable=False,
                    recoverable=True,
                    image_saved=True,
                    elapsed_sec=time.monotonic() - page_started_at,
                )
                break
            logger.info(
                f"Image saved for {slide_id}: {live_path} (attempts={attempts})"
            )
            if preview:
                return {
                    "success": True,
                    "reference_status": reference_status,
                    "reference_count": len(used_reference_paths),
                    "generation_attempts": attempts,
                    "candidate_url": f"/api/projects/{project_id}/slides/{slide_id}/candidate?t={uuid.uuid4().hex[:6]}",
                    "change_version": preview_image_change(project.run_dir, slide_id)["version"],
                    "candidate_sha256": sha256_file(live_path),
                    "image_sha256": sha256_file(Path(live_path).with_name("visual_draft.png")),
                }
            return {
                "success": True,
                "reference_status": reference_status,
                "reference_count": len(used_reference_paths),
                "generation_attempts": attempts,
                "image_url": f"/api/projects/{project_id}/slides/{slide_id}/image?t={uuid.uuid4().hex[:6]}",
            }

        resume_task_id = info.upstream_task_id or resume_task_id
        safe_error = _redact_runtime_secrets(info.safe_message, runtime_secrets)
        try:
            write_project_log(
                project,
                "step3_image_attempt_failed",
                slide_id=str(slide_id),
                attempt=attempts,
                code=info.code,
                phase=info.phase,
                retryable=info.retryable,
                outcome_unknown=info.outcome_unknown,
                status_code=info.status_code,
                error=safe_error[:800],
            )
        except Exception:
            logger.debug("step3_image_attempt_failed log unavailable", exc_info=True)
        verdict = decide_retry(
            info,
            attempt=attempts,
            policy=retry_policy,
            remaining_sec=page_deadline - time.monotonic(),
        )
        if not verdict.retry:
            failure = ImagePageFailure(
                slide_id=str(slide_id),
                attempts=attempts,
                code=info.code,
                phase=info.phase,
                message=safe_error[:800],
                retryable=info.retryable,
                recoverable=verdict.recoverable,
                outcome_unknown=info.outcome_unknown,
                status_code=info.status_code,
                elapsed_sec=time.monotonic() - page_started_at,
                upstream_task_id=resume_task_id,
            )
            break
        logger.warning(
            "Image generation for %s failed (attempt %s/%s, code=%s); retrying in %.1fs",
            slide_id,
            attempts,
            retry_policy.max_generation_attempts,
            info.code,
            verdict.delay_sec,
        )
        if info.retry_scope == image_generation_errors.RETRY_SCOPE_REGENERATE:
            resume_task_id = ""
        time.sleep(verdict.delay_sec)

    assert failure is not None
    # 页级失败以结构化结果上抛：HTTP 边界映射为响应，一键编排层读取
    # image_generation_failure 汇总所有失败页，而不是只见首个异常。
    failure_exc = image_generation_errors.ImageGenerationFailure(failure)
    status_code = 503 if (failure.recoverable or failure.retryable) else 500
    if failure.outcome_unknown:
        detail = {
            "code": "image_submission_outcome_unknown",
            "message": "上游是否完成生图暂不明确。已停止自动重发；请先核对结果，再决定是否重新生成。",
        }
    elif failure.code == CODE_GATEWAY_BUSY:
        detail = f"生图网关额度排队超时，请稍后继续：{failure.message}"
    elif failure.recoverable:
        detail = (
            f"图片生成暂时失败（已尝试 {failure.attempts} 次，code={failure.code}），"
            f"可稍后继续补齐：{failure.message}"
        )
    else:
        detail = f"生成图片失败: {failure.message}"
    http_error = HTTPException(status_code=status_code, detail=detail)
    http_error.image_generation_failure = failure  # type: ignore[attr-defined]
    raise http_error from failure_exc


def finalize_generated_images(
    project_id: str,
    slide_ids: List[str],
    db: Session,
) -> Dict[str, Any]:
    """Invalidate downstream artifacts once after a concurrent image batch.

    Individual image requests can safely write separate slide files in parallel.
    The project-level invalidation and database commit must stay singular so
    concurrent workers cannot overwrite each other's step-status updates.
    """
    project = project_or_404(db, project_id)
    normalized_ids = list(
        dict.fromkeys(
            str(slide_id).strip() for slide_id in slide_ids if str(slide_id).strip()
        )
    )
    if not normalized_ids:
        return {"success": True, "slide_ids": []}
    invalidation_service.slide_images_changed(
        project,
        normalized_ids,
        all_images_exist=all_current_slide_images_exist(project),
    )
    db.commit()
    return {"success": True, "slide_ids": normalized_ids}


def _confirm_existing_image(
    project: Any, slide_id: str, image_path: Path, content: bytes, expected_version: str | None,
) -> dict[str, Any]:
    """Adopt the exact, reviewed bitmap without laundering a changed file or provider.

    A version also covers the current storyboard, not just the old pixels.
    Never rescale an already fitted draft, invent an original, or discard
    geometry, annotations or the input provider's evidence on confirmation.
    """
    if not expected_version:
        raise HTTPException(428, detail="请先核对图片与当前分镜")
    with reveal_lock_for(project):
        _check_image_change_choice(project, slide_id, "keep", expected_version)
        path = visual_provenance_path(project.run_dir, slide_id)
        record = read_json_artifact(path)
        status = visual_provenance_status(project.run_dir, slide_id)
        digest = visual_slide_contract_hash(project.run_dir, slide_id)
        if (
            not digest or status.get("reason") != "contract_hash_changed"
            or not isinstance(record, dict) or record.get("slide_id") != slide_id
            or sha256_bytes(content) != sha256_file(image_path)
        ):
            raise HTTPException(409, detail="图片或来源已变化，请重新核对或上传原图")
        record.update({
            "schema_version": PROVENANCE_SCHEMA_VERSION,
            "contract_slide_sha256": digest,
            "contract_sha256": sha256_file(safe_child(project.run_dir, "planning", "visual_contract.json")),
            "reconfirmed_at": datetime.now().isoformat(timespec="seconds"),
            "previous_contract_slide_sha256": record.get("contract_slide_sha256"),
        })
        write_json_atomic(path, record)
    return {"success": True, "unchanged": True, "source_verified": True}


def upload_slide_image(
    project_id: str,
    slide_id: str,
    file: UploadFile,
    db: Session,
    disposition: str = "keep",
    expected_version: str | None = None,
):
    project = project_or_404(db, project_id)
    content_type = str(getattr(file, "content_type", "") or "").lower()
    if (
        content_type
        and content_type != "application/octet-stream"
        and not content_type.startswith("image/")
    ):
        raise HTTPException(status_code=415, detail="仅支持图片文件（image/*）")
    save_path = current_slide_file_or_404(project, slide_id, "visual_draft.png")
    try:
        content = file.file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
        if len(content) > MAX_IMAGE_UPLOAD_BYTES:
            raise ImagePayloadTooLarge(
                f"图片文件超过 {MAX_IMAGE_UPLOAD_BYTES // (1024 * 1024)} MB 限制"
            )
        if disposition == "reconfirm":
            return _confirm_existing_image(project, slide_id, Path(save_path), content, expected_version)
        canvas = get_project_canvas(project)
        target_save_path = save_path
        image_path = Path(target_save_path)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        # Normalize into an isolated candidate first.  Upload bytes often vary
        # by PNG metadata or compression despite producing the same project
        # canvas, and replacing the live master before comparison used to
        # discard Mask work for those no-op saves.
        with tempfile.TemporaryDirectory(
            prefix="step3-upload-", dir=image_path.parent
        ) as temporary_value:
            candidate_path = Path(temporary_value) / image_path.name
            save_path = str(candidate_path)
            process_and_save_image(
                content,
                save_path,
                target_width=canvas["width"],
                target_height=canvas["height"],
                raw_save_path=str(mask_source_raw_path(Path(save_path))),
            )
            fitted = _enforce_project_subtitle_safe_zone(
                project,
                slide_id,
                save_path,
                source="uploaded",
            )
            seal_mask_source_pair(candidate_path)
            with reveal_lock_for(project):
                keep_derivatives = _check_image_change_choice(
                    project, slide_id, disposition, expected_version,
                )
                preserve_original(project.run_dir, content)
                if _same_effective_slide_image(image_path, candidate_path):
                    # Explicit re-upload can adopt an old identical bitmap whose
                    # origin could not be proven. Do not rewrite good source or
                    # invalidate geometry/audio just to record that decision.
                    source_verified = not visual_provenance_status(project.run_dir, slide_id).get("valid")
                    if source_verified:
                        write_visual_provenance(
                            project.run_dir, slide_id, image_path=image_path,
                            provider="manual_upload", source_type="local_upload",
                            source_bytes=content, source_filename=str(file.filename or ""),
                        )
                    return {
                        "success": True, "unchanged": True, "source_verified": source_verified,
                        "fitted_for_subtitles": bool(fitted),
                        "image_url": f"/api/projects/{project_id}/slides/{slide_id}/image",
                    }
                archive_current_slide_image(project, slide_id, keep_derivatives=keep_derivatives)
                os.replace(save_path, image_path)
                rename_mask_source_pair(Path(save_path), image_path)
                save_path = target_save_path
                # Re-seal after promotion so readers never observe an
                # unmatched raw pair.
                seal_mask_source_pair(Path(save_path))
                write_visual_provenance(
                    project.run_dir,
                    slide_id,
                    image_path=save_path,
                    provider="manual_upload",
                    source_type="local_upload",
                    source_bytes=content,
                    source_filename=str(file.filename or ""),
                )
                mark_slide_image_changed(project, slide_id, db)
        return {
            "success": True,
            "fitted_for_subtitles": bool(fitted),
            "image_url": f"/api/projects/{project_id}/slides/{slide_id}/image?t={uuid.uuid4().hex[:6]}",
        }
    except ImagePayloadTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e)) from e
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Upload image error for {slide_id}: {e}")
        raise HTTPException(status_code=500, detail=f"上传图片失败: {str(e)}")


# 获取指定页面的图片资源接口
def get_slide_image_file(
    project_id: str, slide_id: str, db: Session, *, variant: str = "working", archive_id: str = "",
):
    project = project_or_404(db, project_id)
    image_path = Path(current_slide_file_or_404(project, slide_id, "visual_draft.png"))
    if archive_id:
        archive = _image_recovery_dir(project, slide_id, archive_id)
        image_path = safe_child(archive, "visual_draft.png")
        manifest = read_json_artifact(archive / "archive.json")
        if not manifest.get("image_sha256") or manifest["image_sha256"] != sha256_file(image_path):
            raise HTTPException(409, detail="归档图片校验失败，请重新上传原图")
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    if variant == "original":
        original = verified_original(project.run_dir, image_path.parent)
        if original is None:
            raise HTTPException(404, detail="没有可校验的原图，处理版不能恢复已丢失的内容，请重新上传原图")
        # Never expose archived file names/metadata as executable browser content.
        return FileResponse(original, media_type="application/octet-stream",
                            headers={"Content-Disposition": "attachment", "Cache-Control": "no-store",
                                     "X-Content-Type-Options": "nosniff"})
    if variant != "working":
        raise HTTPException(422, detail="无效的图片版本")
    return FileResponse(image_path, media_type="image/png")


def _zip_entry_slide_id(slide_id: str) -> str:
    """Make a slide id safe for use as a flat ZIP entry filename."""
    forbidden = '\\/:*?"<>|'
    return "".join(
        "_" if character in forbidden or ord(character) < 32 else character
        for character in slide_id
    ).strip(". ") or "slide"


def download_all_slide_images(project_id: str, db: Session) -> Response:
    """Return the current Visual Contract's generated images as one ZIP file."""
    project = project_or_404(db, project_id)
    slide_ids = read_current_slide_ids_or_404(project)
    images: list[tuple[int, str, Path]] = []
    for page_number, slide_id in enumerate(slide_ids, start=1):
        image_path = Path(
            current_slide_file_or_404(project, slide_id, "visual_draft.png")
        )
        if image_path.is_file():
            images.append((page_number, slide_id, image_path))

    if not images:
        raise HTTPException(
            status_code=404,
            detail="当前项目没有已生成的图片，无法批量下载。",
        )

    archive = BytesIO()
    with ZipFile(archive, mode="w", compression=ZIP_DEFLATED) as zip_file:
        for page_number, slide_id, image_path in images:
            entry_name = f"{page_number:03d}_{_zip_entry_slide_id(slide_id)}.png"
            zip_file.write(image_path, arcname=entry_name)

    project_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(project.name or "项目")).strip(" .")
    project_name = project_name[:120].strip(" .") or "项目"
    encoded_filename = quote(f"{project_name}.zip", safe="")
    return Response(
        content=archive.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                'attachment; filename="project-images.zip"; '
                f"filename*=UTF-8''{encoded_filename}"
            )
        },
    )


def get_slide_candidate_file(project_id: str, slide_id: str, db: Session):
    project = project_or_404(db, project_id)
    candidate_path = current_slide_file_or_404(
        project, slide_id, "visual_candidate.png"
    )
    if not os.path.exists(candidate_path):
        raise HTTPException(status_code=404, detail="候选图片不存在")
    return FileResponse(candidate_path, media_type="image/png")


def apply_slide_candidate(project_id: str, payload: Dict[str, Any], db: Session):
    project = project_or_404(db, project_id)

    slide_id = str(payload.get("slide_id") or "").strip()
    candidate_path = current_slide_file_or_404(
        project, slide_id, "visual_candidate.png"
    )
    image_path = current_slide_file_or_404(project, slide_id, "visual_draft.png")
    from image_region_repair import ImageCandidateApplyPayload, ImageRegionConflict, prepare_regional_candidate
    from pydantic import ValidationError

    try:
        request = ImageCandidateApplyPayload.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_input=False, include_context=False)) from exc
    with reveal_lock_for(project), tempfile.TemporaryDirectory(prefix="region-repair-", dir=Path(image_path).parent) as staging:
        original_candidate = Path(candidate_path)
        if not original_candidate.exists():
            raise HTTPException(404, detail="候选图片不存在，请先生成")
        if not request.expected_candidate_sha256 and not request.expected_version:
            raise HTTPException(428, detail="采纳前请核对候选图片，提交候选摘要或变更预览版本")
        keep_derivatives = _check_image_change_choice(
            project, slide_id, request.disposition, request.expected_version or None,
        )
        if (
            request.expected_candidate_sha256 and sha256_file(original_candidate) != request.expected_candidate_sha256
            or "expected_image_sha256" in request.model_fields_set and sha256_file(image_path) != request.expected_image_sha256
        ):
            raise HTTPException(409, detail="原图或候选图已变化，请重新查看后再采纳")
        if request.regions:
            try:
                candidate_path = str(prepare_regional_candidate(image_path, candidate_path,
                    Path(staging) / "visual_candidate.png", request))
            except ImageRegionConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        same_visual = (
            os.path.exists(image_path)
            and sha256_file(candidate_path) == sha256_file(image_path)
            and sha256_file(mask_source_raw_path(Path(candidate_path)))
            == sha256_file(mask_source_raw_path(Path(image_path)))
        )
        if not same_visual:
            archive_current_slide_image(project, slide_id, keep_derivatives=keep_derivatives)
        os.replace(candidate_path, image_path)
        # A candidate without a raw pair must clear the old draft pair.
        rename_mask_source_pair(Path(candidate_path), Path(image_path))
        repair_metadata = {"regional_repair": {
            "regions": request.regions, "base_image_sha256": request.expected_image_sha256,
            "candidate_sha256": request.expected_candidate_sha256,
        }} if request.regions else {}
        promote_candidate_provenance(project.run_dir, slide_id, **repair_metadata)
        if not same_visual:
            mark_slide_image_changed(project, slide_id, db)
        if request.regions:
            original_candidate.unlink(missing_ok=True)
            remove_mask_source_pair(original_candidate)
    return {
        "success": True,
        "image_url": f"/api/projects/{project_id}/slides/{slide_id}/image?t={uuid.uuid4().hex[:6]}",
    }


def delete_all_slide_images(project_id: str, db: Session, payload: Dict[str, Any] | None = None):
    project = project_or_404(db, project_id)
    with reveal_lock_for(project):
        _require_image_management_idle(project, db)
        slide_ids = read_current_slide_ids_or_404(project)
        targets = [
            slide_id for slide_id in slide_ids
            if Path(storage_slide_file(project.run_dir, slide_id, "visual_draft.png")).is_file()
        ]
        supplied = (payload or {}).get("changes")
        if supplied is None and not targets:
            return {"success": True, "deleted_count": 0, "slide_ids": []}
        if not isinstance(supplied, list) or any(
            not isinstance(item, dict) or not item.get("slide_id") or not item.get("expected_version")
            for item in supplied
        ):
            raise HTTPException(428, detail="批量删除需要每个待删图片的变更预览版本")
        choices = {str(item["slide_id"]): item for item in supplied}
        if len(choices) != len(supplied) or set(choices) != set(targets):
            raise HTTPException(409, detail="图片列表已变化，请重新查看后批量删除")
        order_version = (payload or {}).get("order_version")
        if order_version and order_version != step3_image_assignment_version(project.run_dir, slide_ids):
            raise HTTPException(409, detail="图片对应关系已变化，请重新查看后批量删除")
        if not targets:
            return {"success": True, "deleted_count": 0, "slide_ids": []}
        for slide_id in targets:
            item = choices[slide_id]
            _check_image_change_choice(project, slide_id, str(item.get("disposition") or "keep"), str(item["expected_version"]))
        for slide_id in targets:
            item = choices[slide_id]
            image_path = Path(storage_slide_file(project.run_dir, slide_id, "visual_draft.png"))
            candidate_path = Path(storage_slide_file(project.run_dir, slide_id, "visual_candidate.png"))
            archive_current_slide_image(
                project, slide_id, keep_derivatives=str(item.get("disposition") or "keep") == "keep",
            )
            for path in (
                image_path, candidate_path,
                visual_provenance_path(project.run_dir, slide_id),
                visual_provenance_path(project.run_dir, slide_id, candidate=True),
            ):
                path.unlink(missing_ok=True)
            remove_mask_source_pair(image_path)
            remove_mask_source_pair(candidate_path)
        invalidation_service.slide_images_changed(project, targets, all_images_exist=False)
        try:
            db.query(ArtifactRecord).filter(
                ArtifactRecord.project_id == project.id, ArtifactRecord.artifact_type == "image",
                ArtifactRecord.relative_path.in_([f"slides/{slide_id}/visual_draft.png" for slide_id in targets]),
            ).delete(synchronize_session=False)
        except Exception:
            logger.warning("Failed to remove image artifact records for project %s", project.id, exc_info=True)
        db.commit()
    return {"success": True, "deleted_count": len(targets), "slide_ids": targets}


def delete_slide_image(
    project_id: str, slide_id: str, db: Session,
    disposition: str = "keep", expected_version: str | None = None,
):
    project = project_or_404(db, project_id)
    image_path = current_slide_file_or_404(project, slide_id, "visual_draft.png")
    candidate_path = current_slide_file_or_404(
        project, slide_id, "visual_candidate.png"
    )
    if not os.path.exists(image_path):
        raise HTTPException(status_code=404, detail="图片不存在")
    with reveal_lock_for(project):
        _require_image_management_idle(project, db)
        keep_derivatives = _check_image_change_choice(
            project, slide_id, disposition, expected_version,
        )
        archive_current_slide_image(project, slide_id, keep_derivatives=keep_derivatives)
        os.remove(image_path)
        if os.path.exists(candidate_path):
            os.remove(candidate_path)
        remove_mask_source_pair(Path(image_path))
        remove_mask_source_pair(Path(candidate_path))
        for candidate in (
            visual_provenance_path(project.run_dir, slide_id),
            visual_provenance_path(project.run_dir, slide_id, candidate=True),
        ):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass
        mark_slide_image_changed(project, slide_id, db)
    try:
        remove_artifact_record(
            db,
            project_id=project.id,
            artifact_type="image",
            filename="visual_draft.png",
            relative_path=f"slides/{slide_id}/visual_draft.png",
        )
    except Exception:
        logger.warning("Failed to remove image artifact record for slide %s", slide_id, exc_info=True)
    return {"success": True, "slide_id": slide_id}


def get_all_images(project_id: str, db: Session):
    project = project_or_404(db, project_id)

    slides_dir = os.path.join(project.run_dir, "slides")
    contract_path = os.path.join(project.run_dir, "planning", "visual_contract.json")
    contract_slide_ids: List[str] = []
    if os.path.exists(contract_path):
        try:
            with open(contract_path, "r", encoding="utf-8") as f:
                contract = json.load(f)
            contract_slide_ids = [
                str(slide.get("slide_id", "")).strip()
                for slide in contract.get("slides", [])
                if isinstance(slide, dict) and str(slide.get("slide_id", "")).strip()
            ]
        except Exception as exc:
            logger.warning(
                f"Failed to read visual contract for image list filtering: {exc}"
            )
    results = []

    if contract_slide_ids:
        for slide_id in contract_slide_ids:
            img_file = os.path.join(slides_dir, slide_id, "visual_draft.png")
            exists = os.path.exists(img_file)
            results.append(
                {
                    "slide_id": slide_id,
                    "exists": exists,
                    "url": f"/api/projects/{project_id}/slides/{slide_id}/image?t={os.stat(img_file).st_mtime_ns}-{os.stat(img_file).st_size}"
                    if exists
                    else None,
                    "provenance": visual_provenance_status(project.run_dir, slide_id)
                    if exists
                    else None,
                }
            )
    elif os.path.exists(slides_dir):
        # 扫描 slides 目录下的子目录，按名称字母排序
        for slide_dir_name in sorted(os.listdir(slides_dir)):
            slide_path = os.path.join(slides_dir, slide_dir_name)
            if os.path.isdir(slide_path):
                img_file = os.path.join(slide_path, "visual_draft.png")
                exists = os.path.exists(img_file)
                results.append(
                    {
                        "slide_id": slide_dir_name,
                        "exists": exists,
                        "url": f"/api/projects/{project_id}/slides/{slide_dir_name}/image?t={os.stat(img_file).st_mtime_ns}-{os.stat(img_file).st_size}"
                        if exists
                        else None,
                        "provenance": visual_provenance_status(
                            project.run_dir, slide_dir_name
                        )
                        if exists
                        else None,
                    }
                )
    archive_root = safe_child(project.run_dir, "recovery", "images")
    archived = {item.name.rsplit("-", 1)[0] for item in archive_root.iterdir()
                if item.is_dir() and re.fullmatch(r".+-[0-9a-f]{32}", item.name)} if archive_root.is_dir() else set()
    for result in results:
        result["has_history"] = result["slide_id"] in archived
    return {
        "success": True,
        "images": results,
        "active_slide_ids": active_slide_image_generation(project_id),
        "order_version": step3_image_assignment_version(
            project.run_dir,
            [item["slide_id"] for item in results],
        ),
    }


def step3_image_assignment_version(run_dir: str, slide_ids: List[str]) -> str:
    """Fingerprint fixed storyboard slots and the image currently assigned to each slot."""
    root = Path(run_dir)
    return sha256_json(
        {
            "storyboard": sha256_file(safe_child(root, "planning", "visual_contract.json")),
            "slots": [
                {
                    "slide_id": str(slide_id),
                    "image_sha256": sha256_file(
                        storage_slide_file(root, str(slide_id), "visual_draft.png")
                    ),
                    "provenance_sha256": sha256_file(
                        visual_provenance_path(root, str(slide_id))
                    ),
                }
                for slide_id in slide_ids
            ]
        }
    )


def _copy_file_atomic(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _restore_optional_file(snapshot: Optional[Path], destination: Path) -> None:
    if snapshot is not None and snapshot.exists():
        _copy_file_atomic(snapshot, destination)
        return
    try:
        destination.unlink()
    except FileNotFoundError:
        pass


def update_step3_image_order(project_id: str, payload: Dict[str, Any], db: Session):
    project = project_or_404(db, project_id)

    from_index = payload.get("from_index")
    to_index = payload.get("to_index")
    if (
        isinstance(from_index, bool)
        or isinstance(to_index, bool)
        or not isinstance(from_index, int)
        or not isinstance(to_index, int)
    ):
        raise HTTPException(status_code=400, detail="from_index 和 to_index 必须是整数")

    expected_version = str(payload.get("order_version") or "").strip()
    if not expected_version:
        raise HTTPException(status_code=428, detail="缺少排序版本，请刷新页面后重试")

    slide_ids = read_current_slide_ids_or_404(project)
    if not (0 <= from_index < len(slide_ids) and 0 <= to_index < len(slide_ids)):
        raise HTTPException(status_code=400, detail="图片移动位置超出当前分镜范围")
    if from_index == to_index:
        return {
            "success": True,
            "slide_ids": slide_ids,
            "order_version": step3_image_assignment_version(project.run_dir, slide_ids),
        }

    root = Path(project.run_dir)
    with reveal_lock_for(project):
        current_version = step3_image_assignment_version(project.run_dir, slide_ids)
        if expected_version != current_version:
            raise HTTPException(
                status_code=409, detail="图片对应关系已被其他操作更新，请刷新后重试"
            )

        source_slide_id = slide_ids[from_index]
        source_image = Path(
            storage_slide_file(root, source_slide_id, "visual_draft.png")
        )
        if not source_image.exists():
            raise HTTPException(status_code=400, detail="被移动的位置没有图片")

        source_ids = list(slide_ids)
        moved_source_id = source_ids.pop(from_index)
        source_ids.insert(to_index, moved_source_id)
        affected_indexes = range(
            min(from_index, to_index), max(from_index, to_index) + 1
        )
        affected_slide_ids = [slide_ids[index] for index in affected_indexes]
        choices = {
            str(item.get("slide_id") or ""): item
            for item in payload.get("changes", [])
            if isinstance(item, dict)
        } if isinstance(payload.get("changes"), list) else {}
        for affected_id in affected_slide_ids:
            item = choices.get(affected_id, {})
            _check_image_change_choice(
                project, affected_id,
                str(item.get("disposition") or "keep"),
                str(item.get("expected_version") or "") or None,
            )
        for affected_id in affected_slide_ids:
            item = choices.get(affected_id, {})
            archive_current_slide_image(
                project, affected_id,
                keep_derivatives=str(item.get("disposition") or "keep") == "keep",
            )

        with tempfile.TemporaryDirectory(
            prefix="step3-image-move-", dir=root
        ) as temporary_value:
            snapshot_root = Path(temporary_value)
            for slide_id in affected_slide_ids:
                slide_snapshot = snapshot_root / slide_id
                slide_snapshot.mkdir(parents=True, exist_ok=True)
                image_path = Path(
                    storage_slide_file(root, slide_id, "visual_draft.png")
                )
                provenance_path = visual_provenance_path(root, slide_id)
                if image_path.exists():
                    shutil.copy2(image_path, slide_snapshot / "visual_draft.png")
                if provenance_path.exists():
                    shutil.copy2(
                        provenance_path, slide_snapshot / "visual_provenance.json"
                    )
                # The raw pair travels with its master image; the marker binds
                # them by content hash so a stale or missing pair is ignored.
                for pair_path in (
                    mask_source_raw_path(image_path),
                    mask_source_marker_path(image_path),
                ):
                    if pair_path.exists():
                        shutil.copy2(pair_path, slide_snapshot / pair_path.name)

            try:
                reassigned_at = datetime.now().isoformat(timespec="seconds")
                for index in affected_indexes:
                    target_slide_id = slide_ids[index]
                    assigned_source_id = source_ids[index]
                    source_snapshot = snapshot_root / assigned_source_id
                    target_dir = Path(
                        storage_slide_file(root, target_slide_id, "visual_draft.png")
                    ).parent
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target_image = target_dir / "visual_draft.png"
                    target_provenance = visual_provenance_path(root, target_slide_id)

                    _restore_optional_file(
                        source_snapshot / "visual_draft.png", target_image
                    )
                    _restore_optional_file(
                        source_snapshot / mask_source_raw_path(target_image).name,
                        mask_source_raw_path(target_image),
                    )
                    _restore_optional_file(
                        source_snapshot / mask_source_marker_path(target_image).name,
                        mask_source_marker_path(target_image),
                    )
                    source_provenance_path = source_snapshot / "visual_provenance.json"
                    if source_provenance_path.exists() and target_image.exists():
                        try:
                            provenance = json.loads(
                                source_provenance_path.read_text(encoding="utf-8-sig")
                            )
                        except (OSError, json.JSONDecodeError):
                            provenance = None
                        if isinstance(provenance, dict):
                            history = provenance.get("assignment_history")
                            if not isinstance(history, list):
                                history = []
                            history.append(
                                {
                                    "from_slide_id": assigned_source_id,
                                    "to_slide_id": target_slide_id,
                                    "reassigned_at": reassigned_at,
                                }
                            )
                            provenance["assignment_history"] = history[-20:]
                            provenance["slide_id"] = target_slide_id
                            provenance["copied_to"] = (
                                f"slides/{target_slide_id}/visual_draft.png"
                            )
                            provenance["output_sha256"] = sha256_file(target_image)
                            if provenance.get("schema_version") == "visual_provenance_v3":
                                # 新写入统一视觉投影口径(与 build_visual_provenance 一致)。
                                provenance["contract_slide_sha256"] = visual_slide_contract_hash(
                                    root, target_slide_id
                                )
                            write_json_atomic(target_provenance, provenance)
                        else:
                            _restore_optional_file(None, target_provenance)
                    else:
                        _restore_optional_file(None, target_provenance)
            except Exception:
                for slide_id in affected_slide_ids:
                    slide_snapshot = snapshot_root / slide_id
                    target_dir = Path(
                        storage_slide_file(root, slide_id, "visual_draft.png")
                    ).parent
                    _restore_optional_file(
                        slide_snapshot / "visual_draft.png",
                        target_dir / "visual_draft.png",
                    )
                    _restore_optional_file(
                        slide_snapshot / mask_source_raw_path(target_dir / "visual_draft.png").name,
                        mask_source_raw_path(target_dir / "visual_draft.png"),
                    )
                    _restore_optional_file(
                        slide_snapshot / mask_source_marker_path(target_dir / "visual_draft.png").name,
                        mask_source_marker_path(target_dir / "visual_draft.png"),
                    )
                    _restore_optional_file(
                        slide_snapshot / "visual_provenance.json",
                        visual_provenance_path(root, slide_id),
                    )
                raise

        for slide_id in affected_slide_ids:
            for candidate in (
                Path(storage_slide_file(root, slide_id, "visual_candidate.png")),
                visual_provenance_path(root, slide_id, candidate=True),
            ):
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    pass
            remove_mask_source_pair(
                Path(storage_slide_file(root, slide_id, "visual_candidate.png"))
            )
        invalidation_service.slide_images_changed(
            project,
            affected_slide_ids,
            all_images_exist=all_current_slide_images_exist(project),
        )
        db.commit()

    return {
        "success": True,
        "slide_ids": slide_ids,
        "order_version": step3_image_assignment_version(project.run_dir, slide_ids),
    }


def confirm_images(project_id: str, db: Session):
    project = project_or_404(db, project_id)
    from project_impact_service import snapshot_impacts

    root = Path(project.run_dir)
    contract_path = root / "planning/visual_contract.json"
    manifest_path = root / "reveal_manifest.json"
    with reveal_lock_for(project):
        _require_image_management_idle(project, db)
        impact_snapshot = snapshot_impacts(project.run_dir, affected=("images",))
        slide_ids = read_current_slide_ids_or_404(project)
        missing = [slide_id for slide_id in slide_ids if not (root / "slides" / slide_id / "visual_draft.png").is_file()]
        if missing:
            raise HTTPException(400, detail=f"以下页面还没有图片: {', '.join(missing)}")
        provenance_errors = validate_visual_provenance_set(project.run_dir, slide_ids)
        if provenance_errors:
            details = ", ".join(f"{item['slide_id']}({item['reason']})" for item in provenance_errors)
            raise HTTPException(409, detail=f"以下页面图片来源缺失或已过期，请重新生成或上传: {details}")
        expected_contract = sha256_file(contract_path)
        expected_assignment = step3_image_assignment_version(project.run_dir, slide_ids)
        frozen_contract = contract_path.read_bytes() if not manifest_path.is_file() else None

    manifest = None
    if frozen_contract is not None:
        template_script = Path(__file__).resolve().parent / "scripts/write_reveal_manifest_template.py"
        with tempfile.TemporaryDirectory(prefix="ppt-image-confirm-") as temporary:
            staged_contract = Path(temporary) / "visual_contract.json"
            staged_contract.write_bytes(frozen_contract)
            staged_manifest = Path(temporary) / "reveal_manifest.json"
            res = run_subprocess_killable(
                [sys.executable, str(template_script), "--run-dir", project.run_dir,
                 "--contract", str(staged_contract), "--out", str(staged_manifest)],
                capture_output=True, text=True, encoding="utf-8", timeout_sec=90,
            )
            if res.returncode == 0:
                manifest = read_json_artifact(staged_manifest)
            if not isinstance(manifest, dict):
                write_project_log(project, "step5_manifest_template_error",
                                  returncode=res.returncode, stderr=res.stderr.strip())
                raise HTTPException(500, detail="自动创建 Mask 标注文件失败，请确认分镜规划正常")

    with reveal_lock_for(project):
        _require_image_management_idle(project, db)
        if (
            expected_contract != sha256_file(contract_path)
            or expected_assignment != step3_image_assignment_version(project.run_dir, slide_ids)
            or impact_snapshot != snapshot_impacts(project.run_dir, affected=("images",))
        ):
            raise HTTPException(409, detail="确认期间分镜或图片已修改，请重新查看后确认")
        if manifest is not None and not manifest_path.is_file():
            write_json_atomic(manifest_path, manifest)
        # Final rendering does not use historical box-fitting algorithms.
        sync_reveal_manifest_to_contract(project)
        refresh_reveal_semantic_blocks(project)

        from static_scene_service import prepare_confirmed_scene

        prepared_static = prepare_confirmed_scene(project, slide_ids)
        for slide_id in slide_ids:
            img_path = str(root / "slides" / slide_id / "visual_draft.png")
            try:
                record_artifact(
                    db, project_id=project.id, artifact_type="image", path=img_path,
                    relative_path=f"slides/{slide_id}/visual_draft.png", mime_type="image/png",
                    metadata={"slide_id": slide_id},
                )
            except Exception:
                logger.warning("Failed to register image artifact for slide %s", slide_id, exc_info=True)

        handle_step_navigation(project, 4, db, impact_snapshot=impact_snapshot)
        if prepared_static:
            handle_step_navigation(project, 5, db)
    return {"success": True, "static_scene_ready": prepared_static}
