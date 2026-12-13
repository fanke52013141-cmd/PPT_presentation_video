"""Build the public per-slide report for the mask engine."""
from __future__ import annotations

from typing import Any

from ai_mask_manifest_apply import _review_issues
from ai_mask_segmentation_backend import ENGINE_DETERMINISTIC


def _layout_detection_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Compact the layout record for logs: timings already live in ``timing_ms``."""
    return {key: value for key, value in record.items() if key != "elapsed_ms"}


def slide_result(
    item: dict[str, Any],
    match: dict[str, Any],
    applied: dict[str, int],
    background_notice: dict[str, Any] | None,
    slide_quality: dict[str, Any],
) -> dict[str, Any]:
    slide_id = item["slide_id"]
    semantic_quality = match.get("semantic_quality")
    slide_review_issues = [{"slide_id": slide_id, **issue} for issue in _review_issues(match)]
    if background_notice and background_notice["disposition"] == "preserved_manual":
        slide_review_issues.append({"slide_id": slide_id, **background_notice})
    return {
        "slide_id": slide_id,
        "mask_source": item["mask_source"],
        "detected_element_count": len(item["element_list"]),
        "residual_component_count": len(item["elements"].get("residual_elements", [])),
        "matched_group_count": len(match.get("matches", [])),
        "updated_group_count": applied["updated"],
        "skipped_group_count": applied["skipped"],
        "unmatched_element_count": len(match.get("unmatched_elements", [])),
        "unmatched_group_count": len(match.get("unmatched_groups", [])),
        "matching_method": match.get("matching_method"),
        "quality": slide_quality,
        "semantic_quality": semantic_quality if isinstance(semantic_quality, dict) else {},
        "warnings": match.get("warnings", []),
        "background_guard": background_notice,
        "review_required": bool(slide_review_issues),
        "review_issues": slide_review_issues,
        "layout_detection": _layout_detection_summary(item["layout_detection"]),
        "vision_status": item.get("vision_status", "ok"),
        "vision_request_count": int(item.get("vision_request_count", 0) or 0),
        "vision_total_tokens": int(item.get("vision_total_tokens", 0) or 0),
        "segmentation_engine": str(item.get("segmentation_engine") or ENGINE_DETERMINISTIC),
        "snap_diagnostics": dict(item.get("snap_diagnostics") or {}),
        "cache_hit": bool(item["elements"].get("cache_hit")),
        "timing_ms": dict(item["stage_ms"]),
    }
