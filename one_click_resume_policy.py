"""Artifact revalidation policy for resumable one-click generation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

from artifact_fingerprint import sha256_file
from storyboard_reuse import storyboard_reuse_approval_current
from tts_artifacts import confirmation_status
from visual_provenance import PROVENANCE_SCHEMA_VERSION, provenance_path, visual_provenance_status
from project_config_runtime import get_config_value


STAGE_IDS = (
    "preflight",
    "storyboard",
    "images",
    "confirm_images",
    "ai_mask",
    "narration",
    "tts",
    "annotation",
    "digital_human",
    "render",
)


def run_dir(project: Any) -> Path:
    return Path(str(project.run_dir)).resolve()


def read_json(path: Path, fallback: Any) -> Any:
    if not path.is_file():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return fallback


def mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def has_article(project: Any) -> bool:
    try:
        return bool((run_dir(project) / "inputs" / "article.md").read_text(encoding="utf-8-sig").strip())
    except OSError:
        return False


def has_contract(project: Any) -> bool:
    root = run_dir(project)
    contract_path = root / "planning" / "visual_contract.json"
    if not contract_path.is_file():
        return False
    validation = read_json(root / "planning" / "visual_contract.validation.json", {})
    if not isinstance(validation, dict) or validation.get("valid") is not True:
        return False
    explicit_reuse = storyboard_reuse_approval_current(root)
    for key, path in (
        ("source_article_sha256", root / "inputs/article.md"),
        ("source_script_sha256", root / "planning/slide_script_plan.json"),
    ):
        # The existing review action approves using a composed storyboard for
        # the new article. It never blesses an unapplied edit to its script.
        if key == "source_article_sha256" and explicit_reuse:
            continue
        if key in validation:
            if validation[key] != sha256_file(path):
                return False
        elif mtime(path) > mtime(contract_path):
            # Old validation reports have no source hash.
            return False
    try:
        actual_hash = hashlib.sha256(contract_path.read_bytes()).hexdigest()
    except OSError:
        return False
    return bool(validation.get("contract_sha256")) and validation.get("contract_sha256") == actual_hash


def storyboard_script_resume_action(project: Any) -> str:
    """Choose whether to keep, regenerate, or ask to review a saved script."""
    root = run_dir(project)
    article = root / "inputs/article.md"
    script_path = root / "planning/slide_script_plan.json"
    plan = read_json(script_path, {})
    if not isinstance(plan, dict) or not plan.get("slides"):
        return "regenerate"
    source = plan.get("article_source")
    if isinstance(source, dict) and source.get("sha256"):
        if source["sha256"] == sha256_file(article):
            return "reuse"
        return "regenerate" if source.get("origin") == "auto" else "review"
    # Legacy authorship is unknown: do not silently regenerate a possibly hand-written draft.
    return "review" if mtime(article) > mtime(script_path) else "reuse"


def slide_ids(project: Any) -> list[str]:
    contract = read_json(run_dir(project) / "planning" / "visual_contract.json", {})
    slides = contract.get("slides") if isinstance(contract, dict) else []
    return [
        str(slide.get("slide_id") or "").strip()
        for slide in slides or []
        if isinstance(slide, dict) and str(slide.get("slide_id") or "").strip()
    ]


def _image_resume_action(root: Path, slide_id: str) -> str:
    if not (root / "slides" / slide_id / "visual_draft.png").is_file():
        return "generate"
    status = visual_provenance_status(root, slide_id)
    if status.get("valid"):
        return "reuse"
    if status.get("reason") == "contract_hash_changed":
        source = read_json(provenance_path(root, slide_id), {})
        if isinstance(source, dict) and source.get("schema_version") == PROVENANCE_SCHEMA_VERSION:
            return "generate"
    # A bitmap with missing/legacy-wide or invalid proof is not permission
    # to pay for and replace it. Keep the current bytes for human review.
    return "review"


def image_needs_generation(project: Any, slide_id: str) -> bool:
    return _image_resume_action(run_dir(project), slide_id) == "generate"


def slides_requiring_images(project: Any) -> list[str]:
    return [slide_id for slide_id in slide_ids(project) if image_needs_generation(project, slide_id)]


def slides_requiring_image_review(project: Any) -> list[str]:
    root = run_dir(project)
    return [slide_id for slide_id in slide_ids(project) if _image_resume_action(root, slide_id) == "review"]


def has_fresh_narration(project: Any) -> bool:
    root = run_dir(project)
    narration_path = root / "planning" / "narration_beats.json"
    payload = read_json(narration_path, {})
    slides = payload.get("slides") if isinstance(payload, dict) else None
    if not isinstance(slides, list) or mtime(narration_path) < mtime(root / "planning" / "visual_contract.json"):
        return False
    actual_ids = [
        str(slide.get("slide_id") or "").strip()
        for slide in slides
        if isinstance(slide, dict) and str(slide.get("slide_id") or "").strip()
    ]
    return bool(actual_ids) and actual_ids == slide_ids(project)


def _validate_preflight(project: Any) -> list[str]:
    return [] if has_article(project) else ["article_missing"]


def _validate_storyboard(project: Any) -> list[str]:
    return [] if has_contract(project) else ["visual_contract_stale_or_invalid"]


def _validate_images(project: Any) -> list[str]:
    ids = slide_ids(project)
    if not ids:
        return ["contract_has_no_slides"]
    stale = slides_requiring_images(project)
    review = slides_requiring_image_review(project)
    return (
        ([f"images_stale:{','.join(stale)}"] if stale else [])
        + ([f"images_need_source_review:{','.join(review)}"] if review else [])
    )


def _validate_confirm_images(project: Any) -> list[str]:
    manifest = read_json(run_dir(project) / "reveal_manifest.json", {})
    slides = manifest.get("slides") if isinstance(manifest, dict) else None
    actual = [
        str(slide.get("slide_id") or "").strip()
        for slide in slides or []
        if isinstance(slide, dict) and str(slide.get("slide_id") or "").strip()
    ]
    if actual != slide_ids(project) or not actual:
        return ["reveal_manifest_slide_set_mismatch"]
    return static_scene_issues(project)


def static_scene_issues(project: Any) -> list[str]:
    from tts_scene_preflight import has_bindable_timeline

    root = run_dir(project)
    manifest_path = root / "reveal_manifest.json"
    manifest = read_json(manifest_path, {})
    if not isinstance(manifest, dict) or not isinstance(manifest.get("slides"), list):
        return ["reveal_manifest_slide_set_mismatch"]
    by_id = {s.get("slide_id"): s for s in manifest["slides"] if isinstance(s, dict)}
    missing_or_stale: list[str] = []
    for slide_id in slide_ids(project):
        slide_root = root / "slides" / slide_id
        outputs = [slide_root / "scene.json", slide_root / "animation_timeline.json", slide_root / "reveal_report.json"]
        if any(not path.is_file() for path in outputs) or not has_bindable_timeline(project, slide_id):
            missing_or_stale.append(slide_id)
            continue
        source_mtime = max(mtime(manifest_path), mtime(slide_root / "visual_draft.png"))
        if any(mtime(path) < source_mtime for path in outputs):
            # Rebuilding one page re-saves the shared manifest. A cache hit on
            # another page preserves its older timestamps, not stale content.
            from scripts.build_reveal_scene import scene_inputs_match
            if not scene_inputs_match(slide_root, by_id.get(slide_id), manifest.get("canvas")):
                missing_or_stale.append(slide_id)
    return [] if not missing_or_stale else [f"static_scene_assets_stale:{','.join(missing_or_stale)}"]


def _validate_narration(project: Any) -> list[str]:
    return [] if has_fresh_narration(project) else ["narration_stale_or_invalid"]


def automatic_ai_mask_enabled(project: Any) -> bool:
    """Old/full-frame projects omit AI annotation but still require a valid scene."""
    return get_config_value(project, "automation.ai_mask_annotation", False) is True


def _validate_ai_mask(project: Any) -> list[str]:
    if not automatic_ai_mask_enabled(project):
        return _validate_confirm_images(project)
    manifest = read_json(run_dir(project) / "reveal_manifest.json", {})
    slides = manifest.get("slides") if isinstance(manifest, dict) else None
    actual = [
        str(slide.get("slide_id") or "").strip()
        for slide in slides or []
        if isinstance(slide, dict) and str(slide.get("slide_id") or "").strip()
    ]
    if actual != slide_ids(project) or not actual:
        return ["reveal_manifest_slide_set_mismatch"]
    annotation = manifest.get("ai_mask_annotation")
    if not isinstance(annotation, dict):
        return ["ai_mask_annotation_missing"]
    status = str(annotation.get("status") or "")
    if status not in {"completed", "completed_needs_review"}:
        return [f"ai_mask_annotation_status:{status or 'unknown'}"]
    return []


def _validate_tts(project: Any) -> list[str]:
    status = confirmation_status(run_dir(project), slide_ids(project))
    return [] if status.get("confirmed") else [f"audio_not_confirmed:{status.get('reason') or 'unknown'}"]


def _validate_annotation(project: Any) -> list[str]:
    if get_config_value(project, "automation.annotation_annotation", False) is not True:
        return []
    from annotation_auto_state import explicitly_off
    from annotation_readiness import project_annotation_readiness
    from annotation_store import AnnotationStoreError

    settings = read_json(run_dir(project) / "planning" / "annotation_settings.json", {})
    if isinstance(settings, dict) and explicitly_off(settings):
        return []
    try:
        state = project_annotation_readiness(project, slide_ids(project))
    except (AnnotationStoreError, ValueError):
        return ["annotation_state_unavailable"]
    if not state["can_render"]:
        return [f"annotation_not_ready:{row['slide_id']}:{row['reason']}" for row in state["blocking"]]
    if not state.get("auto_scope") and (not isinstance(settings, dict) or settings.get("enabled") is not True):
        return ["annotation_not_enabled"]
    return []

def _validate_digital_human(project: Any) -> list[str]:
    from one_click_digital_human_stage import digital_human_stage_enabled

    if not digital_human_stage_enabled(project):
        return []
    from digital_human_source_service import presenter_readiness

    readiness = presenter_readiness(project.run_dir)
    if readiness.get("ready"):
        return []
    issues = readiness.get("issues") or ["presenter_video_missing"]
    return [f"digital_human_not_ready:{issue}" for issue in issues]


VALIDATORS: dict[str, Callable[[Any], list[str]]] = {
    "preflight": _validate_preflight,
    "storyboard": _validate_storyboard,
    "images": _validate_images,
    "confirm_images": _validate_confirm_images,
    "ai_mask": _validate_ai_mask,
    "narration": _validate_narration,
    "tts": _validate_tts,
    "annotation": _validate_annotation,
    "digital_human": _validate_digital_human,
}

STAGE_INTERNAL_STEP = {
    "preflight": 1,
    "storyboard": 2,
    "images": 3,
    "confirm_images": 4,
    "ai_mask": 5,
    "narration": 6,
    "tts": 7,
    "annotation": 10,
    "digital_human": 9,
    "render": 8,
}


def _project_state_reasons(project: Any, stage_id: str) -> list[str]:
    if stage_id == "storyboard" and storyboard_reuse_approval_current(run_dir(project)):
        return []
    if stage_id == "ai_mask" and not automatic_ai_mask_enabled(project):
        return []
    if stage_id == "digital_human":
        from one_click_digital_human_stage import digital_human_stage_enabled
        if not digital_human_stage_enabled(project):
            return []
        # Step 9 is optional and its readiness is governed by presenter_readiness().
        return []
    if stage_id == "annotation":
        if get_config_value(project, "automation.annotation_annotation", False) is not True:
            return []
        settings = read_json(run_dir(project) / "planning" / "annotation_settings.json", {})
        from annotation_auto_state import explicitly_off
        if isinstance(settings, dict) and explicitly_off(settings):
            return []
    get_status = getattr(project, "get_step_status", None)
    if not callable(get_status):
        return []
    statuses = get_status()
    if not isinstance(statuses, dict):
        return []
    value = statuses.get(str(STAGE_INTERNAL_STEP[stage_id]))
    if value in {"pending", "in_progress", "pending_reconfirmation"}:
        return [f"project_step_state:{value}"]
    return []


def storyboard_rebuild_reasons(project: Any) -> list[str]:
    """Why the storyboard stage must be rebuilt instead of reused.

    Uses the same checks as the resume revalidation for the storyboard stage,
    so the executor and the resume plan cannot disagree: a script-plan edit
    (for example deleting slides in Step 2) flips step 2 to in_progress while
    visual_contract.json still exists and still validates — the stage must
    rebuild from the saved script instead of silently reusing the stale
    contract and re-rendering the deleted pages.
    """
    return [*_validate_storyboard(project), *_project_state_reasons(project, "storyboard")]


def inspect_stage_artifacts(project: Any, stage_id: str) -> list[str]:
    """Read-only checks shared by resume planning and external state readers."""
    return [*VALIDATORS[stage_id](project), *_project_state_reasons(project, stage_id)]


def build_resume_plan(project: Any, failed_stage: str) -> dict[str, Any]:
    failed_stage = failed_stage if failed_stage in STAGE_IDS else "preflight"
    failed_index = STAGE_IDS.index(failed_stage)
    validation: list[dict[str, Any]] = []
    effective_stage = failed_stage
    for stage_id in STAGE_IDS[: failed_index + 1]:
        reasons = (
            ["previous_stage_failed"]
            if stage_id == failed_stage
            else inspect_stage_artifacts(project, stage_id)
        )
        valid = not reasons
        validation.append({"stage": stage_id, "valid": valid, "reasons": reasons})
        if not valid and STAGE_IDS.index(stage_id) < STAGE_IDS.index(effective_stage):
            effective_stage = stage_id
    return {
        "previous_failed_stage": failed_stage,
        "effective_start_stage": effective_stage,
        "revalidation": validation,
    }
