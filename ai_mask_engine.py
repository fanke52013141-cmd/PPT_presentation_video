"""Automatic multimodal AI Mask annotation routes.

The annotator detects exact foreground components, associates every component
with one narrated visual group, and writes mutually-exclusive pixel masks into
``reveal_manifest.json``. Brush strokes remain available as manual corrections
on top of the automatic base mask.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import time
from pathlib import Path
from typing import Any, Callable


from ai_mask_contracts import (  # noqa: F401 (AI_MASK_VISION_TIMEOUT_SEC is re-exported for ai_mask_semantic_matcher)
    AI_MASK_VISION_TIMEOUT_SEC,
    LAYOUT_STATUS_DISABLED,
    LAYOUT_STATUS_INFERENCE_FAILED,
    LAYOUT_STATUS_NO_BOXES,
    LAYOUT_STATUS_OK,
    LAYOUT_STATUS_SESSION_INIT_FAILED,
    resolve_mask_source_master,
    elapsed_ms as _elapsed_ms,
)
# Only the pure normalizer is imported here; the ONNX detector itself stays a
# lazy import inside ``_detect_layout`` so a machine without onnxruntime can
# still import, configure and run the rest of the pipeline.
from ai_mask_doclayout import normalize_device_mode
from pipeline_lifecycle import write_json_atomic
from mask_background_guard import mark_background_guard
from ai_mask_result import slide_result
import generation_governor


from ai_mask_contracts import SETTING_PREFIX as SETTING_PREFIX

DEFAULT_SETTINGS: dict[str, Any] = {
    "white_threshold": 245,
    "color_tolerance": 12,
    # "auto" estimates the slide background from the border band; decks whose
    # border band is still white keep the legacy formula bit-for-bit, so this
    # only changes behavior for beige/gray/tinted canvases.
    "background_mode": "auto",
    "closing_radius": 6,
    "add_border": 2,
    "connectivity": 8,
    "min_element_area": 120,
    "component_padding_px": 12,
    # The w7 benchmark A/B (outputs/ai_mask_w7_*) measured 11/11 passed with
    # fine-grained detection versus 0/11 with whole-image closing, so P1 is
    # the default detector; "false" restores the closing path.
    "fine_grained_detection": True,
    "pale_support_threshold": 254,
    "enclosed_support_max_area_px": 20000,
    "pixel_evidence_separation": True,
    "layout_binding_v2": True,
    "layout_merge_bound_atoms": False,
    "atomic_object_matching": True,
    "provenance_review_routing": True,
    "vision_object_batch_size": 12,
    "vision_max_requests": 4,
    "doclayout_enabled": True,
    "doclayout_device_mode": "auto",
    "doclayout_model_path": "",
    "doclayout_conf_threshold": 0.35,
    "doclayout_input_size": 1024,
    "doclayout_iou_threshold": 0.45,
    "doclayout_min_area_ratio": 0.002,
    "max_group_elements": 60,
    "llm_confidence_threshold": 0.72,
    "llm_temperature": 0.1,
    "overwrite_existing_manual_mask": False,
    "overwrite_existing_ai_mask": True,
    "skip_locked_groups": True,
    # 分割引擎：auto 自动探测 ComfyUI (SAM 3.1 → SAM 2)，cpu 强制确定性白底，cuda 要求 GPU。
    "segmentation_device_mode": "auto",
    # ComfyUI 服务地址，可逗号分隔多个候选；留空则用本机 127.0.0.1:8188。
    "comfyui_base_url": "",
    # SAM2 档位：tiny/small/base_plus/large；5080 16GB 默认 large。
    "sam2_tier": "large",
    # SAM2 单对象分割 API 工作流模板路径。
    "sam2_workflow_path": "",
    # 语义定位模式：auto（优先 Top-down VLM Grounding + SAM 3.1 + 像素吸附，失败回退切图）、
    # grounding（强制新三段式）、legacy（旧切图批处理）。
    "grounding_mode": "auto",
    # ComfyUI 原生 SAM 3.1 checkpoint 与工作流模板参数。
    "sam3_checkpoint": "sam3.1_multiplex_fp16.safetensors",
    "sam3_workflow_path": "",
    "sam3_threshold": 0.45,
    "sam3_refine_iterations": 2,
}

@dataclass(frozen=True)
class AiMaskEngineDependencies:

    get_setting: Callable[..., Any]
    get_openai_client: Callable[..., Any]
    read_style_tokens_data: Callable[[], dict[str, Any]]
    step2_llm_vendor_options: Callable[..., dict[str, Any]]
    clean_json_markdown: Callable[[str], str]
    is_timeout_exception: Callable[[BaseException], bool]
    write_project_log: Callable[..., None]
    logger: Any
    check_cancelled: Callable[[str], None] = lambda _project_id: None

from ai_mask_prompt_templates import (  # noqa: F401 - compatibility exports
    LEGACY_DEFAULT_METHODOLOGY_V2,
    LEGACY_STORED_METHODOLOGY_V2,
    LEGACY_DEFAULT_OUTPUT_STRUCTURE_V2,
    DEFAULT_METHODOLOGY,
    LEGACY_METHODOLOGY_V3,
    DEFAULT_OUTPUT_STRUCTURE,
    LEGACY_OUTPUT_STRUCTURE_V3,
    PROMPT_METHOD_KEY,
    PROMPT_OUTPUT_KEY,
    LEGACY_TITLE_RULE,
    STATIC_TITLE_RULE,
    PREVIOUS_TITLE_AND_ISLAND_RULES,
    PREVIOUS_OBJECT_FIELD_RULE,
    PAGED_OBJECT_FIELD_RULE,
    CURRENT_OBJECT_FIELD_RULE,
    CURRENT_TITLE_AND_ISLAND_RULES,
    LEGACY_METHODOLOGY_V3_PAGED,
)


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n"}:
        return False
    return default


def _int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        parsed = int(float(str(value).strip()))
    except Exception:
        parsed = default
    return max(lo, min(hi, parsed))


def _float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = float(str(value).strip())
    except Exception:
        parsed = default
    return max(lo, min(hi, parsed))


def normalize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = {**DEFAULT_SETTINGS, **(raw or {})}
    return {
        "white_threshold": _int(raw.get("white_threshold"), 245, 220, 255),
        "color_tolerance": _int(raw.get("color_tolerance"), 12, 0, 40),
        "background_mode": (
            "auto" if str(raw.get("background_mode") or "").strip().lower() == "auto" else "white"
        ),
        "closing_radius": _int(raw.get("closing_radius"), 6, 0, 20),
        "add_border": _int(raw.get("add_border"), 2, 0, 8),
        "connectivity": 4 if str(raw.get("connectivity")) == "4" else 8,
        "min_element_area": _int(raw.get("min_element_area"), 120, 10, 10000),
        "component_padding_px": _int(raw.get("component_padding_px"), 12, 0, 80),
        "fine_grained_detection": _bool(raw.get("fine_grained_detection"), True),
        "pale_support_threshold": _int(raw.get("pale_support_threshold"), 254, 246, 255),
        "enclosed_support_max_area_px": _int(raw.get("enclosed_support_max_area_px"), 20000, 1000, 200000),
        # Both default to the fixed algorithm; setting either to false rolls the
        # detector back to the v3 behaviour (closing-as-ink, order-consumed boxes).
        "pixel_evidence_separation": _bool(raw.get("pixel_evidence_separation"), True),
        "layout_binding_v2": _bool(raw.get("layout_binding_v2"), True),
        # A layout box labels the ink islands inside it by default; setting this to
        # true restores the measured-harmful v4 behaviour of fusing every island a
        # container box covered into one Mask.
        "layout_merge_bound_atoms": _bool(raw.get("layout_merge_bound_atoms"), False),
        # v4 matching keeps every atomic object addressable and splits a slide
        # into budgeted requests; setting it to false rolls back to the
        # "(beats + 3) spatial clusters in one request" strategy.
        "atomic_object_matching": _bool(raw.get("atomic_object_matching"), True),
        # Rollback for the W4 review routing: with this off, a group is sent to
        # review by its confidence number only (the pre-provenance behaviour).
        # The provenance record and its warnings are still written either way,
        # so turning the routing off never turns the diagnostics off.
        "provenance_review_routing": _bool(raw.get("provenance_review_routing"), True),
        "vision_object_batch_size": _int(raw.get("vision_object_batch_size"), 12, 1, 40),
        "vision_max_requests": _int(raw.get("vision_max_requests"), 4, 1, 8),
        "max_group_elements": max(20, _int(raw.get("max_group_elements"), 60, 1, 120)),
        "doclayout_enabled": _bool(raw.get("doclayout_enabled"), DEFAULT_SETTINGS["doclayout_enabled"]),
        # "cpu" is an immediate bypass, "cuda" demands verified CUDA binding plus
        # a smoke run, and either failure falls back to CPU for the whole process.
        "doclayout_device_mode": normalize_device_mode(raw.get("doclayout_device_mode")),
        "doclayout_model_path": str(raw.get("doclayout_model_path") or "").strip(),
        "doclayout_conf_threshold": _float(raw.get("doclayout_conf_threshold"), 0.35, 0, 1),
        "doclayout_input_size": _int(raw.get("doclayout_input_size"), 1024, 256, 2048),
        "doclayout_iou_threshold": _float(raw.get("doclayout_iou_threshold"), 0.45, 0, 1),
        "doclayout_min_area_ratio": _float(raw.get("doclayout_min_area_ratio"), 0.002, 0, 0.5),
        "llm_confidence_threshold": _float(raw.get("llm_confidence_threshold"), 0.72, 0, 1),
        "llm_temperature": _float(raw.get("llm_temperature"), 0.1, 0, 1),
        "overwrite_existing_manual_mask": _bool(raw.get("overwrite_existing_manual_mask"), False),
        "overwrite_existing_ai_mask": _bool(raw.get("overwrite_existing_ai_mask"), True),
        "skip_locked_groups": _bool(raw.get("skip_locked_groups"), True),
        # 分割引擎路由设置，归一化逻辑在 segmentation_backend 内实现。
        "segmentation_device_mode": _normalize_segment_device(raw.get("segmentation_device_mode")),
        "comfyui_base_url": str(raw.get("comfyui_base_url") or "").strip(),
        "sam2_tier": _normalize_sam2_tier(raw.get("sam2_tier")),
        "sam2_workflow_path": str(raw.get("sam2_workflow_path") or "").strip(),
        "grounding_mode": (
            str(raw.get("grounding_mode") or "auto").strip().lower()
            if str(raw.get("grounding_mode") or "auto").strip().lower() in {"auto", "grounding", "legacy"}
            else "auto"
        ),
        "sam3_checkpoint": str(raw.get("sam3_checkpoint") or "sam3.1_multiplex_fp16.safetensors").strip() or "sam3.1_multiplex_fp16.safetensors",
        "sam3_workflow_path": str(raw.get("sam3_workflow_path") or "").strip(),
        "sam3_threshold": _float(raw.get("sam3_threshold"), 0.45, 0.05, 0.95),
        "sam3_refine_iterations": _int(raw.get("sam3_refine_iterations"), 2, 1, 5),
    }


from ai_mask_component_detection import (
    _read_json,
    _write_json,
    detect_elements,
)


from ai_mask_segmentation_backend import (
    ENGINE_DETERMINISTIC,
    ENGINE_SAM3,
    normalize_device_mode as _normalize_segment_device,
    normalize_sam2_tier as _normalize_sam2_tier,
    probe_backend as _probe_segmentation_backend,
    segment_elements,
    segment_grounded_regions,
)
from ai_mask_grounding import run_vlm_grounding
from ai_mask_pixel_snap import (
    build_elements_ink_mask,
    is_complex_background,
    snap_grounding_and_masks,
)


from ai_mask_assignment import (
    _clean_match,
    _complete_component_coverage,
    _configured_title_regions,
    _consolidate_title_regions,
    _ensure_narrated_group_anchors,
    _fallback_match,
    _merge_match_results,
    _rebind_shared_containers,
)


def _resolved_vision_model(capabilities: Any) -> tuple[str, str]:
    from ai_provider_service import resolve_vision_model

    return resolve_vision_model(capabilities.get_setting)


def _is_timeout(capabilities: Any, exc: BaseException) -> bool:
    helper = getattr(capabilities, "is_timeout_exception", None)
    if callable(helper):
        try:
            return bool(helper(exc))
        except Exception:
            pass
    return isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower()


from ai_mask_manifest_apply import (
    _apply,
)


def _select_contract_slides(
    contract: dict[str, Any],
    slide_ids: list[str] | None,
) -> list[dict[str, Any]]:
    contract_slides = [slide for slide in contract.get("slides", []) or [] if isinstance(slide, dict)]
    if slide_ids is None:
        return contract_slides
    requested_ids = list(dict.fromkeys(str(value).strip() for value in slide_ids if str(value).strip()))
    contract_ids = {str(slide.get("slide_id") or "") for slide in contract_slides}
    unknown_ids = [slide_id for slide_id in requested_ids if slide_id not in contract_ids]
    if unknown_ids:
        raise ValueError(f"AI Mask slide_ids 不属于当前 Contract: {', '.join(unknown_ids)}")
    requested_set = set(requested_ids)
    selected = [slide for slide in contract_slides if str(slide.get("slide_id") or "") in requested_set]
    if not selected:
        raise ValueError("AI Mask slide_ids 不能为空")
    return selected


def _detect_layout(
    capabilities: Any,
    settings: dict[str, Any],
    image_path: Path,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
    """Run the optional DocLayout stage and always return a diagnosable record.

    A degraded page must state why it degraded (disabled, missing dependency,
    missing model, session init failure, inference failure, or no boxes) instead
    of surfacing as an empty box list; the pipeline then continues on the
    deterministic flood-fill path.
    """
    enabled = bool(settings.get("doclayout_enabled"))
    if not enabled:
        return None, {
            "enabled": False,
            "available": False,
            "status": LAYOUT_STATUS_DISABLED,
            "fallback_reason": "doclayout_enabled is off",
            "elapsed_ms": {"layout_load": 0.0, "layout_infer": 0.0},
        }
    try:
        from ai_mask_doclayout import DocLayoutDetector
        from PIL import Image
        detector = DocLayoutDetector(
            model_path=str(settings.get("doclayout_model_path") or ""),
            conf_threshold=float(settings.get("doclayout_conf_threshold", 0.35)),
            input_size=int(settings.get("doclayout_input_size", 1024)),
            iou_threshold=float(settings.get("doclayout_iou_threshold", 0.45)),
            min_area_ratio=float(settings.get("doclayout_min_area_ratio", 0.002)),
            device_mode=str(settings.get("doclayout_device_mode") or "auto"),
        )
        # The page hash keys the box cache, so a re-annotation of an unchanged
        # image never re-runs the model.  Image bytes, not mtime: a regenerated
        # picture with the same timestamp must still be recomputed.
        source_sha256 = hashlib.sha256(image_path.read_bytes()).hexdigest()
        with Image.open(image_path) as handle:
            outcome = detector.detect_with_status(handle.convert("RGB"), source_sha256)
    except Exception as exc:
        return None, {
            "enabled": True,
            "available": False,
            "status": LAYOUT_STATUS_SESSION_INIT_FAILED,
            "error_type": type(exc).__name__,
            "fallback_reason": f"{type(exc).__name__}: {exc}"[:400],
            "elapsed_ms": {"layout_load": 0.0, "layout_infer": 0.0},
        }
    boxes = outcome.pop("boxes", [])
    outcome["enabled"] = True
    if not boxes and outcome["status"] == LAYOUT_STATUS_OK:
        outcome["status"] = LAYOUT_STATUS_NO_BOXES
    if not boxes:
        outcome.setdefault("fallback_reason", str(outcome.get("status") or ""))
    if outcome["status"] in {
        LAYOUT_STATUS_SESSION_INIT_FAILED,
        LAYOUT_STATUS_INFERENCE_FAILED,
    } and capabilities.logger is not None:
        # Missing model or dependency is a configuration state; a session that
        # cannot be created or a run that throws is an environment surprise.
        capabilities.logger.warning(
            "DocLayout-YOLO %s: %s", outcome["status"], outcome.get("fallback_reason")
        )
    return (boxes if boxes else None), outcome


def _should_use_grounding(
    settings: dict[str, Any],
    vision_matcher: Any,
    capabilities: Any,
) -> bool:
    mode = str(settings.get("grounding_mode") or "auto").strip().lower()
    if mode == "legacy":
        return False
    if not capabilities.get_setting("llm_api_key"):
        return False
    if mode == "grounding":
        return True
    # In ``auto`` mode, engage Top-down VLM Grounding for the production
    # matcher while letting unit tests with custom injected mock matchers run
    # their mock cleanly.
    return (
        vision_matcher is None
        or getattr(type(vision_matcher), "__name__", "") == "SemanticVisionMatcher"
    )


def _annotate_project(
    capabilities: AiMaskEngineDependencies,
    project: Any,
    settings: dict[str, Any],
    methodology: str,
    output_structure: str,
    vision_matcher: Callable[..., dict[str, Any] | None],
    slide_ids: list[str] | None = None,
) -> dict[str, Any]:
    run_dir = Path(project.run_dir)
    contract = _read_json(run_dir / "planning" / "visual_contract.json")
    manifest = _read_json(run_dir / "reveal_manifest.json")
    contract_slides = _select_contract_slides(contract, slide_ids)
    use_grounding = _should_use_grounding(settings, vision_matcher, capabilities)
    skip_unused_doclayout = use_grounding and bool(settings.get("fine_grained_detection", True))
    if use_grounding and str(settings.get("segmentation_device_mode") or "auto").strip().lower() != "cpu":
        # Warm backend probe once before parallel workers start so unreachable
        # ComfyUI endpoints never pay cold connect-timeout latency per thread.
        _probe_segmentation_backend(settings)

    manifest_slides_by_id = {
        str(item.get("slide_id") or ""): item
        for item in manifest.get("slides", []) or []
        if isinstance(item, dict) and str(item.get("slide_id") or "")
    }

    def prepare_slide(slide: dict[str, Any]) -> dict[str, Any]:
        capabilities.check_cancelled(str(getattr(project, 'id', '')))
        slide_id = str(slide.get("slide_id") or "")
        slide_dir = run_dir / "slides" / slide_id
        master_image_path = slide_dir / "visual_draft.png"
        # A sealed raw sidecar keeps the pre-wash pale/halo pixels; detection,
        # crops, DocLayout, and the multimodal full image all read that source.
        # Without a valid pair the behavior is byte-identical to the master.
        image_path = resolve_mask_source_master(master_image_path) or master_image_path
        mask_source = "raw_pair" if image_path != master_image_path else "normalized_master"
        # ---- DocLayout-YOLO layout detection (bypassed when unused) ----
        if skip_unused_doclayout:
            layout_boxes = None
            layout_record = {
                "enabled": bool(settings.get("doclayout_enabled")),
                "available": False,
                "status": LAYOUT_STATUS_DISABLED,
                "fallback_reason": "skipped_by_vlm_grounding_fine_grained",
                "elapsed_ms": {"layout_load": 0.0, "layout_infer": 0.0},
            }
        else:
            layout_boxes, layout_record = _detect_layout(capabilities, settings, image_path)
            if layout_boxes and capabilities.logger is not None:
                capabilities.logger.info(
                    "DocLayout-YOLO: %d layout boxes detected for %s", len(layout_boxes), slide_id
                )
        if use_grounding:
            # Grounding pipeline extracts razor-sharp deterministic pixel
            # evidence first; SAM 3.1 / SAM 2 runs in Stage 2 guided by VLM
            # boxes + ink-sampled points rather than DocLayout box centers.
            elements = detect_elements(image_path, slide_dir, settings, layout_boxes, layout_record)
        else:
            elements = segment_elements(
                capabilities, image_path, slide_dir, settings, layout_boxes, layout_record
            )
        stage_ms = dict(layout_record.get("elapsed_ms") or {})
        stage_ms.update(elements.get("stage_timing_ms") or {})
        canvas = elements.get("canvas", {}) if isinstance(elements.get("canvas"), dict) else {}
        prepare_started = time.perf_counter()
        title_regions = _configured_title_regions(
            capabilities,
            max(1, int(canvas.get("width", 1920))),
            max(1, int(canvas.get("height", 1080))),
        )
        element_list = elements.get("elements", []) + elements.get("residual_elements", [])
        manifest_slide = manifest_slides_by_id.get(slide_id, {})
        background_risk = elements.get("background_guard")
        fallback = {} if background_risk else _fallback_match(slide, element_list, manifest_slide)
        stage_ms["object_prepare"] = _elapsed_ms(prepare_started)
        return {
            "slide": slide,
            "slide_id": slide_id,
            "slide_dir": slide_dir,
            "image_path": image_path,
            "master_image_path": master_image_path,
            "background_risk": background_risk,
            "mask_source": mask_source,
            "elements": elements,
            "element_list": element_list,
            "fallback": fallback,
            "title_regions": title_regions,
            "layout_detection": layout_record,
            "stage_ms": stage_ms,
            "segmentation_engine": str(elements.get("segmentation_engine") or ENGINE_DETERMINISTIC),
            "vision_request_count": 0,
            "vision_total_tokens": 0,
            "snap_diagnostics": {},
        }

    def match_slide(item: dict[str, Any]) -> dict[str, Any]:
        capabilities.check_cancelled(str(getattr(project, 'id', '')))
        stage_ms: dict[str, float] = item["stage_ms"]
        vision_started = time.monotonic()
        vision_mark = time.perf_counter()
        resolved_model, configured_model = _resolved_vision_model(capabilities)
        try:
            raw_vision: dict[str, Any] | None = None
            if use_grounding:
                seg_mode = str(settings.get("segmentation_device_mode") or "auto").strip().lower()
                need_sam3_concepts = False
                if seg_mode != "cpu":
                    probe = _probe_segmentation_backend(settings)
                    need_sam3_concepts = (
                        probe.get("status") == "available"
                        and probe.get("engine") == ENGINE_SAM3
                    )
                grounding_mark = time.perf_counter()
                grounding = run_vlm_grounding(
                    capabilities,
                    item["slide"],
                    item["image_path"],
                    item["slide_dir"],
                    settings,
                    resolved_model=resolved_model,
                    need_sam_concepts=need_sam3_concepts,
                )
                stage_ms["vlm_grounding"] = _elapsed_ms(grounding_mark)
                if grounding and int(grounding.get("found_group_count", 0) or 0) > 0:
                    item["vision_request_count"] = int(grounding.get("vlm_request_count", 0) or 0)
                    item["vision_total_tokens"] = int((grounding.get("usage") or {}).get("total_tokens", 0) or 0)
                    canvas = item["elements"].get("canvas", {}) if isinstance(item["elements"].get("canvas"), dict) else {}
                    cw = max(1, int(canvas.get("width", 1920)))
                    ch = max(1, int(canvas.get("height", 1080)))
                    ink_mask = build_elements_ink_mask(item["element_list"], cw, ch)

                    sam_mark = time.perf_counter()
                    sam_masks, sam_meta = segment_grounded_regions(
                        capabilities,
                        item["image_path"],
                        grounding,
                        ink_mask,
                        settings,
                    )
                    stage_ms["sam_segment"] = _elapsed_ms(sam_mark)
                    item["segmentation_engine"] = str(sam_meta.get("engine") or ENGINE_DETERMINISTIC)

                    snap_mark = time.perf_counter()
                    from PIL import Image as _PILImage
                    import numpy as _np
                    with _PILImage.open(item["image_path"]).convert("RGB") as _img:
                        complex_bg, bg_stats = is_complex_background(_np.asarray(_img))
                    updated_elements, raw_vision, snap_diag = snap_grounding_and_masks(
                        item["slide"],
                        item["elements"],
                        grounding,
                        sam_masks,
                        settings,
                        complex_background=complex_bg,
                    )
                    stage_ms["pixel_snap"] = _elapsed_ms(snap_mark)
                    item["elements"] = updated_elements
                    item["element_list"] = (
                        updated_elements.get("elements", [])
                        + updated_elements.get("residual_elements", [])
                    )
                    item["snap_diagnostics"] = {**snap_diag, **bg_stats, "sam_meta": sam_meta}
                elif str(settings.get("grounding_mode") or "auto").strip().lower() == "auto" and vision_matcher is not None:
                    # Grounding yielded no usable regions; transparently fall back to legacy matcher
                    raw_vision = vision_matcher(
                        capabilities,
                        project,
                        item["slide"],
                        item["element_list"],
                        item["image_path"],
                        item["slide_dir"] / "auto_mask" / "candidate_overlay.png",
                        methodology,
                        output_structure,
                        settings,
                    )
            else:
                raw_vision = vision_matcher(
                    capabilities,
                    project,
                    item["slide"],
                    item["element_list"],
                    item["image_path"],
                    item["slide_dir"] / "auto_mask" / "candidate_overlay.png",
                    methodology,
                    output_structure,
                    settings,
                )
            if isinstance(raw_vision, dict) and not item["vision_request_count"]:
                vb = raw_vision.get("vision_batches") if isinstance(raw_vision.get("vision_batches"), dict) else {}
                item["vision_request_count"] = int(vb.get("request_count", 0) or 0)
                usage = vb.get("usage") if isinstance(vb.get("usage"), dict) else {}
                item["vision_total_tokens"] = int(usage.get("total_tokens", 0) or 0)
            raw = _merge_match_results(raw_vision, item["fallback"])
        except Exception as exc:
            import generation_control

            if isinstance(exc, (generation_governor.GovernorCancelled, generation_control.GenerationStopped)):
                raise
            # 额度排队超时与普通失败都必须可区分：同样保留确定性回退，
            # 但超时页单独标记并汇总到运行级结果，供调用方明确决策。
            quota_timeout = isinstance(exc, generation_governor.GovernorTimeout)
            log = capabilities.logger
            if log is not None:
                log.warning("AI Mask vision %s for %s; deterministic prior: %s",
                            "quota wait timed out" if quota_timeout else "match failed",
                            item["slide_id"], exc)
            try:
                capabilities.write_project_log(
                    project,
                    "ai_mask_vision_quota_timeout" if quota_timeout else "ai_mask_vision_failed",
                    slide_id=item["slide_id"],
                    elapsed_sec=round(time.monotonic() - vision_started, 2),
                    timeout=None if quota_timeout else _is_timeout(capabilities, exc),
                    error_type=type(exc).__name__,
                    error=str(exc)[:500],
                    configured_vision_model=configured_model,
                    resolved_vision_model=resolved_model,
                    thinking_disabled=bool(capabilities.step2_llm_vendor_options(
                        resolved_model, capabilities.get_setting("llm_base_url")
                    )),
                )
            except Exception:
                pass
            raw = item["fallback"]
            item["vision_status"] = "quota_wait_timeout_fallback" if quota_timeout else "deterministic_fallback"
            item["vision_error_type"] = type(exc).__name__
        else:
            item["vision_status"] = "ok"
        stage_ms["vision"] = _elapsed_ms(vision_mark)
        assignment_mark = time.perf_counter()
        slide_dict = item["slide"] if isinstance(item.get("slide"), dict) else {}
        try:
            from project_config_runtime import project_slide_title_enabled

            project_title_enabled = project_slide_title_enabled(project)
        except Exception:
            project_title_enabled = True
        slide_groups = [g for g in (slide_dict.get("visual_groups") or []) if isinstance(g, dict)]
        if isinstance(slide_dict.get("show_title"), bool):
            slide_has_title = slide_dict["show_title"]
        elif any(str(g.get("role") or "").strip().lower() == "title" for g in slide_groups):
            slide_has_title = True
        else:
            slide_has_title = project_title_enabled

        cleaned = _clean_match(raw, item["slide"], item["element_list"], settings, item["fallback"])
        cleaned = _consolidate_title_regions(
            cleaned,
            item["elements"],
            item["slide"],
            item["title_regions"],
            title_enabled=slide_has_title,
        )
        cleaned = _rebind_shared_containers(cleaned, item["elements"], item["slide"])
        cleaned = _ensure_narrated_group_anchors(cleaned, item["elements"], item["slide"])
        try:
            _write_json(item["slide_dir"] / "auto_mask" / "auto_match_before_completion.json", cleaned)
        except Exception:
            pass
        try:
            from reveal_manifest_service import _project_requires_subtitle_safe_zone

            subtitles_enabled = _project_requires_subtitle_safe_zone(project)
        except Exception:
            subtitles_enabled = True
        completed = _complete_component_coverage(
            cleaned,
            item["elements"],
            item["slide"],
            subtitles_enabled=subtitles_enabled,
            has_title_region=slide_has_title,
        )
        try:
            _write_json(item["slide_dir"] / "auto_mask" / "auto_match_after_completion.json", completed)
        except Exception:
            pass
        stage_ms["assignment"] = _elapsed_ms(assignment_mark)
        return completed

    def process_slide(slide: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        item = prepare_slide(slide)
        if item["background_risk"]:
            item["vision_status"] = "skipped_background_leakage"
            return item, {
                "matching_method": "background_guard",
                "matches": [],
                "warnings": [],
                "quality": {},
            }
        completed = match_slide(item)
        return item, completed

    prepared_by_id: dict[str, dict[str, Any]] = {}
    matches: dict[str, dict[str, Any]] = {}
    if contract_slides:
        if len(contract_slides) == 1:
            item, completed = process_slide(contract_slides[0])
            prepared_by_id[item["slide_id"]] = item
            matches[item["slide_id"]] = completed
        else:
            with ThreadPoolExecutor(
                max_workers=min(4, len(contract_slides)),
                thread_name_prefix="ai-mask-pipeline",
            ) as executor:
                futures = {
                    executor.submit(process_slide, slide): str(slide.get("slide_id") or "")
                    for slide in contract_slides
                }
                for future in as_completed(futures):
                    item, completed = future.result()
                    prepared_by_id[item["slide_id"]] = item
                    matches[item["slide_id"]] = completed
    prepared = [
        prepared_by_id[str(slide.get("slide_id") or "")]
        for slide in contract_slides
        if str(slide.get("slide_id") or "") in prepared_by_id
    ]

    quota_timeout_slide_ids = [
        item["slide_id"] for item in prepared
        if item.get("vision_status") == "quota_wait_timeout_fallback"
    ]

    slides_out: list[dict[str, Any]] = []
    stage_totals: dict[str, float] = {}
    total_updated = 0
    total_unmatched_groups = 0
    total_skipped = 0
    quality_passed = True
    review_issues: list[dict[str, Any]] = []
    whole_page_slide_ids: list[str] = []
    protected_background_slide_ids: list[str] = []
    for item in prepared:
        slide_id = item["slide_id"]
        match = matches[slide_id]
        apply_mark = time.perf_counter()
        mslide = manifest_slides_by_id.get(slide_id)
        background_notice = mark_background_guard(mslide, item["background_risk"], item["master_image_path"])
        if background_notice:
            if background_notice["disposition"] == "preserved_manual":
                protected_background_slide_ids.append(slide_id)
            else:
                whole_page_slide_ids.append(slide_id)
            match["warnings"] = [background_notice]
            applied = {"updated": 0, "skipped": 0}
        else:
            applied = _apply(manifest, item["slide"], item["elements"], match, settings)
        item["stage_ms"]["apply"] = _elapsed_ms(apply_mark)
        _write_json(item["slide_dir"] / "auto_mask" / "auto_match.json", match)
        _write_json(item["slide_dir"] / "auto_mask" / "semantic_quality_report.json", {
            "slide_id": slide_id,
            "quality": match.get("quality", {}),
            "semantic_quality": match.get("semantic_quality", {}),
            "residual_assignment_report": match.get("residual_assignment_report", []),
        })
        for stage, value in item["stage_ms"].items():
            stage_totals[stage] = round(stage_totals.get(stage, 0.0) + float(value), 1)
        total_updated += applied["updated"]
        total_skipped += applied["skipped"]
        unmatched_group_count = len(match.get("unmatched_groups", []))
        total_unmatched_groups += unmatched_group_count
        slide_quality = match.get("quality", {}) if isinstance(match.get("quality"), dict) else {}
        quality_passed = quality_passed and bool(
            (background_notice and background_notice["disposition"] == "whole_page")
            or slide_quality.get("passed")
        )
        result = slide_result(item, match, applied, background_notice, slide_quality)
        review_issues.extend(result["review_issues"])
        slides_out.append(result)
    # ``complete`` remains a backward-compatible processing signal.  Consumers
    # must use ``quality_status`` to distinguish a clean result from a usable
    # result that still needs human review.
    guarded_count = len(whole_page_slide_ids) + len(protected_background_slide_ids)
    complete = bool(slides_out) and (total_updated > 0 or guarded_count == len(slides_out))
    if not complete:
        quality_status = "failed"
    elif quality_passed and not review_issues:
        quality_status = "passed"
    else:
        quality_status = "needs_review"
    annotation_status = {
        "passed": "completed",
        "needs_review": "completed_needs_review",
        "failed": "incomplete",
    }[quality_status]
    layout_status_counts: dict[str, int] = {}
    for item in prepared:
        status = str(item["layout_detection"].get("status") or "")
        layout_status_counts[status] = layout_status_counts.get(status, 0) + 1
    manifest["ai_mask_annotation"] = {
        "version": "ai_mask_annotation_v3_exact_rle",
        "status": annotation_status,
        "quality_status": quality_status,
        "settings": settings,
        "processed_slide_count": len(slides_out),
        "updated_group_count": total_updated,
        "unmatched_group_count": total_unmatched_groups,
        "skipped_group_count": total_skipped,
        "quality_passed": quality_passed,
        "review_required": bool(review_issues),
        "review_issue_count": len(review_issues),
        "review_issues": review_issues,
        "layout_status_counts": layout_status_counts,
        "fallback_slide_ids": [
            row["slide_id"] for row in slides_out
            if row.get("vision_status") != "skipped_background_leakage" and (
                row.get("vision_status") in ("deterministic_fallback", "quota_wait_timeout_fallback")
                or row["semantic_quality"].get("model_participated") is False
                or str(row.get("matching_method") or "").startswith("deterministic_prior")
            )
        ],
        "quota_wait_timeout_slide_ids": list(quota_timeout_slide_ids),
        "whole_page_slide_ids": list(whole_page_slide_ids),
        "protected_background_slide_ids": list(protected_background_slide_ids),
        "timing_ms": stage_totals,
        "scope_slide_ids": [item["slide_id"] for item in prepared],
        "mask_sources": {
            item["slide_id"]: item["mask_source"] for item in prepared
        },
    }
    capabilities.check_cancelled(str(getattr(project, 'id', '')))
    write_json_atomic(run_dir / "reveal_manifest.json", manifest)
    return {
        "success": True,
        "complete": complete,
        "quality_status": quality_status,
        "quality_passed": quality_passed,
        "processed_slide_count": len(slides_out),
        "updated_group_count": total_updated,
        "unmatched_group_count": total_unmatched_groups,
        "review_required": bool(review_issues),
        "review_issue_count": len(review_issues),
        "review_issues": review_issues,
        "layout_status_counts": layout_status_counts,
        "quota_wait_timeout_slide_ids": list(quota_timeout_slide_ids),
        "whole_page_slide_ids": list(whole_page_slide_ids),
        "protected_background_slide_ids": list(protected_background_slide_ids),
        "timing_ms": stage_totals,
        "slides": slides_out,
        "manifest_path": str(run_dir / "reveal_manifest.json"),
    }


