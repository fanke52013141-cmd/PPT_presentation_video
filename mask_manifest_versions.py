"""Effective Reveal inputs, shared by editing and output freshness checks."""

from __future__ import annotations

from typing import Any


_SLIDE_KEYS = ("slide_id", "slide_dir", "master", "canvas", "default_duration_sec")
_GROUP_KEYS = (
    "id", "role", "visible_text", "z_index", "reveal", "link_to_narration",
    "narration_beat_id", "narration_beat_ids", "linked_segment_id",
    "is_static", "is_static_header",
)


def _fields(value: dict, keys: tuple[str, ...]) -> dict:
    return {key: value[key] for key in keys if key in value}


def _mask(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    strokes = value.get("strokes")
    rle = value.get("rle")
    result = {}
    if isinstance(rle, dict):
        result["rle"] = _fields(rle, ("encoding", "width", "height", "runs"))
    if isinstance(strokes, list):
        result["strokes"] = [_fields(stroke, ("mode", "eraser", "size", "points"))
                             for stroke in strokes if isinstance(stroke, dict)]
    return result


def effective_mask_slide(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    result = _fields(value, _SLIDE_KEYS)
    guard = value.get("mask_background_guard")
    if isinstance(guard, dict):
        from mask_background_guard import has_protected_masks

        result["mask_background_guard"] = {
            **_fields(guard, ("mode", "source_sha256")),
            "has_protected_masks": has_protected_masks(value),
        }
    groups = value.get("groups")
    if isinstance(groups, list):
        compact = []
        for group in groups:
            if not isinstance(group, dict):
                compact.append(group)
                continue
            item = _fields(group, _GROUP_KEYS)
            if "manual_mask" in group:
                item["manual_mask"] = _mask(group["manual_mask"])
            compact.append(item)
        result["groups"] = compact
    return result


def effective_mask_manifest(value: Any) -> Any:
    """Keep pixels, timing and builder inputs; drop AI diagnostics and UI-only blocks."""
    if not isinstance(value, dict):
        return value
    result = _fields(value, ("version", "canvas", "animation_defaults"))
    if isinstance(value.get("slides"), list):
        result["slides"] = [effective_mask_slide(slide) for slide in value["slides"]]
    return result
