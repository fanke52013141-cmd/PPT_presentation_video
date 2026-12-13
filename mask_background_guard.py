"""Conservative whole-page safety valve for contaminated automatic Reveal masks."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

MODE = "whole_page_background_risk"
MESSAGE = "页面边缘的大面积背景可能被误当成讲稿元素；已保留整页原图，不做自动逐步揭示。"
PRESERVED_MESSAGE = "页面边缘疑似有背景误入。现有人工或锁定标注已保留，未重新覆盖，请预览后确认。"


def _coverage_in_frame(rle: dict[str, Any], width: int, height: int) -> dict[str, float]:
    """Count exact, already unioned runs in an outer 4% frame."""
    x_size, y_size = max(1, round(width * .04)), max(1, round(height * .04))
    top = bottom = left = right = 0
    for y, x0, x1 in rle.get("runs", []):
        if y < y_size:
            top += x1 - x0
        elif y >= height - y_size:
            bottom += x1 - x0
        else:
            left += max(0, min(x_size, x1) - x0)
            right += max(0, x1 - max(width - x_size, x0))
    side_pixels = max(1, (height - 2 * y_size) * x_size)
    total = 2 * y_size * width + 2 * side_pixels
    return {
        "top": top / (y_size * width),
        "bottom": bottom / (y_size * width),
        "left": left / side_pixels,
        "right": right / side_pixels,
        "frame": (top + bottom + left + right) / total,
    }


def evaluate_background_guard(
    rle: dict[str, Any],
    width: int,
    height: int,
    foreground_pixel_count: int,
    estimated_background: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Only broad leakage on a clearly non-white background changes the mode.

    A near-white deck or an isolated border-touching object retains the published
    algorithm. A full-bleed illustration may conservatively use whole-page mode.
    """
    if width < 100 or height < 100 or not estimated_background:
        return None
    channels = estimated_background.get("bg_color") or []
    if len(channels) != 3 or sum(channels) / 3 >= 230:
        return None
    fraction = foreground_pixel_count / (width * height)
    if fraction < .25:
        return None
    edges = _coverage_in_frame(rle, width, height)
    opposite_edges = sum(edges[k] >= .07 for k in ("top", "bottom", "left", "right"))
    if edges["frame"] < .18 or opposite_edges < 2:
        return None
    return {
        "type": "background_leakage",
        "edge_foreground_ratio": round(edges["frame"], 4),
        "ink_fraction": round(fraction, 4),
        "edge_ratios": {k: round(v, 4) for k, v in edges.items() if k != "frame"},
    }


def has_protected_masks(slide: dict[str, Any]) -> bool:
    """Never supersede meaningful user paint, approved/locked masks or a manual anchor."""
    for group in slide.get("groups") or []:
        if not isinstance(group, dict):
            continue
        manual = group.get("manual_mask")
        if not isinstance(manual, dict):
            continue
        runs = (manual.get("rle") or {}).get("runs") if isinstance(manual.get("rle"), dict) else []
        strokes = [
            s for s in manual.get("strokes") or []
            if isinstance(s, dict) and s.get("points")
        ]
        if strokes:
            return True
        source = str(manual.get("source") or group.get("source") or "")
        if runs and (
            not source.startswith("ai_auto_mask")
            or group.get("review_status") in {"approved", "locked"}
            or group.get("narration_binding_mode") == "manual"
        ):
            return True
    return False


def applied_guard(slide: dict[str, Any], source_sha256: str) -> dict[str, Any] | None:
    guard = slide.get("mask_background_guard")
    if (
        isinstance(guard, dict)
        and guard.get("mode") == MODE
        and guard.get("source_sha256") == source_sha256
        and not has_protected_masks(slide)
    ):
        return guard
    return None

def mark_background_guard(
    slide: dict[str, Any] | None, risk: dict[str, Any] | None, master_image_path: Path,
) -> dict[str, Any] | None:
    """Bind the decision to the source image without changing or removing groups."""
    if not isinstance(slide, dict):
        return None
    if not risk:
        slide.pop("mask_background_guard", None)
        return None
    protected = has_protected_masks(slide)
    notice = {
        **risk,
        "severity": "warning",
        "mode": MODE,
        "disposition": "preserved_manual" if protected else "whole_page",
        "message": PRESERVED_MESSAGE if protected else MESSAGE,
        "source_sha256": hashlib.sha256(master_image_path.read_bytes()).hexdigest(),
    }
    slide["mask_background_guard"] = notice
    return notice
