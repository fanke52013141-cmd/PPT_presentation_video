"""Project-level AI Mask annotation task service."""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from typing import Any, Callable

import ai_mask_engine
from ai_mask_contracts import LAYOUT_STATUS_DISABLED, LAYOUT_STATUS_OK
from ai_mask_config import get_ai_mask_settings, read_ai_mask_prompts, resolve_ai_mask_prompts


@dataclass(frozen=True)
class AiMaskDependencies:
    get_setting: Callable[..., Any]
    get_openai_client: Callable[..., Any]
    reveal_lock_for: Callable[[Any], Any]
    write_project_log: Callable[..., None]
    read_style_tokens_data: Callable[[], dict[str, Any]]
    step2_llm_vendor_options: Callable[..., dict[str, Any]]
    clean_json_markdown: Callable[[str], str]
    is_timeout_exception: Callable[[BaseException], bool]
    vision_matcher: Callable[..., dict[str, Any] | None]
    logger: logging.Logger


import generation_control
from mask_manifest_service import (
    check_mask_revision, mark_mask_change, mask_manifest_digest, read_mask_manifest,
)


class AiMaskTaskService:
    def __init__(self, dependencies: AiMaskDependencies) -> None:
        self.dependencies = dependencies
        # The algorithm receives a frozen capability record, never the server
        # module or FastAPI application.
        self.engine_dependencies = ai_mask_engine.AiMaskEngineDependencies(
            get_setting=dependencies.get_setting,
            get_openai_client=dependencies.get_openai_client,
            read_style_tokens_data=dependencies.read_style_tokens_data,
            step2_llm_vendor_options=dependencies.step2_llm_vendor_options,
            clean_json_markdown=dependencies.clean_json_markdown,
            is_timeout_exception=dependencies.is_timeout_exception,
            write_project_log=dependencies.write_project_log,
            logger=dependencies.logger,
            check_cancelled=lambda project_id: generation_control.checkpoint(project_id, 'mask'),
        )

    @generation_control.controlled('mask', method=True)
    def annotate_project(
        self,
        project: Any,
        settings_override: dict[str, Any] | None = None,
        slide_ids: list[str] | None = None,
        *,
        revision_payload: dict[str, Any] | None = None,
        db: Any = None,
    ) -> dict[str, Any]:
        settings = get_ai_mask_settings()
        if isinstance(settings_override, dict):
            settings = ai_mask_engine.normalize_settings(
                {**settings, **settings_override}
            )
        from project_annotation_models import resolve_vision
        from project_config_runtime import get_config_value, ProjectConfigBindingError

        methodology, output_structure = resolve_ai_mask_prompts(
            get_config_value(project, "prompts.ai_mask.system_content"), read_ai_mask_prompts(),
        )
        capabilities = self.engine_dependencies
        if get_config_value(project, "model_bindings.ai_mask") is not None:
            try:
                vision = resolve_vision(project, capabilities.get_setting, role="ai_mask")
            except ProjectConfigBindingError as exc:
                from fastapi import HTTPException
                raise HTTPException(409, detail=f"AI Mask：{exc}。请检查创作包的读图模型。") from exc
            capabilities = replace(capabilities, get_setting=vision.settings(capabilities.get_setting))
        with self.dependencies.reveal_lock_for(project):
            before = read_mask_manifest(project)
            check_mask_revision(before, revision_payload or {})
            result = ai_mask_engine._annotate_project(
                capabilities,
                project,
                settings,
                methodology,
                output_structure,
                self.dependencies.vision_matcher,
                slide_ids,
            )
            after = read_mask_manifest(project)
            if db is not None and mark_mask_change(project, before, after):
                db.commit()
            result["manifest_sha256"] = mask_manifest_digest(after)
        try:
            self.dependencies.write_project_log(
                project,
                "ai_mask_annotation",
                **result,
            )
        except Exception:
            self.dependencies.logger.exception(
                "Failed to write AI Mask annotation log for %s",
                getattr(project, "id", ""),
            )
        # A degraded stage must be readable as its own event: the annotation
        # record is large, and "no layout boxes" has several distinct causes.
        for slide in result.get("slides", []) or []:
            if not isinstance(slide, dict):
                continue
            for event, payload in _degradation_events(slide):
                try:
                    self.dependencies.write_project_log(
                        project,
                        event,
                        slide_id=slide.get("slide_id"),
                        **payload,
                    )
                except Exception:
                    self.dependencies.logger.exception(
                        "Failed to write AI Mask degradation log for %s",
                        getattr(project, "id", ""),
                    )
        return result


def _degradation_events(slide: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    layout = slide.get("layout_detection")
    layout = layout if isinstance(layout, dict) else {}
    status = str(layout.get("status") or "")
    events: list[tuple[str, dict[str, Any]]] = []
    if status and status not in {LAYOUT_STATUS_OK, LAYOUT_STATUS_DISABLED}:
        events.append(("ai_mask_layout_degraded", {
            "status": status,
            "enabled": bool(layout.get("enabled")),
            "box_count": int(layout.get("box_count") or 0),
            "reason": str(layout.get("fallback_reason") or layout.get("load_error") or status)[:400],
            "error_type": str(layout.get("error_type") or ""),
            # Which device actually served the page, not which one was requested:
            # a CPU fallback is only diagnosable if the log can tell them apart.
            "device_mode": str(layout.get("device_mode") or ""),
            "actual_providers": [str(v) for v in layout.get("actual_providers") or []],
            "device_reason": str(layout.get("device_reason") or ""),
        }))
    if str(slide.get("vision_status") or "ok") != "ok":
        events.append(("ai_mask_vision_degraded", {
            "status": str(slide.get("vision_status")),
            "reason": str(slide.get("vision_error_type") or ""),
        }))
    # Ownership evidence is a third, independent kind of degradation: the pixels
    # can be complete and the model can have answered, yet whole groups may only
    # exist because a rule or the coverage closer put them there.
    semantic = slide.get("semantic_quality")
    semantic = semantic if isinstance(semantic, dict) else {}
    quality = slide.get("quality")
    quality = quality if isinstance(quality, dict) else {}
    unconfirmed_group_ids = [
        str(value) for value in semantic.get("unconfirmed_group_ids", []) or [] if str(value)
    ] if semantic.get("model_participated") else []
    forced_large_count = sum(
        1
        for warning in semantic.get("warnings", []) or []
        if isinstance(warning, dict) and warning.get("type") == "forced_large_component_completed"
    )
    if unconfirmed_group_ids or forced_large_count:
        events.append(("ai_mask_semantic_risk", {
            "unconfirmed_group_count": len(unconfirmed_group_ids),
            "unconfirmed_group_ids": unconfirmed_group_ids[:20],
            "forced_large_component_count": forced_large_count,
            "confirmed_group_count": int(semantic.get("confirmed_group_count") or 0),
            "narration_contract_passed": bool(semantic.get("narration_contract_passed")),
            "pixel_contract_passed": bool(quality.get("pixel_contract_passed")),
        }))
    return events


_TASK_SERVICE: AiMaskTaskService | None = None


def configure_ai_mask_task_service(
    dependencies: AiMaskDependencies,
) -> AiMaskTaskService:
    global _TASK_SERVICE
    _TASK_SERVICE = AiMaskTaskService(dependencies)
    return _TASK_SERVICE


def get_ai_mask_task_service() -> AiMaskTaskService:
    if _TASK_SERVICE is None:
        raise RuntimeError("AI Mask task service has not been configured")
    return _TASK_SERVICE
