"""Shared frame-alignment rules for full video, cached slides and course audio."""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any, Iterable


RENDER_FPS = 30


def frame_index(seconds: float, fps: int = RENDER_FPS) -> int:
    return int((Decimal(str(seconds)) * fps).to_integral_value(rounding=ROUND_HALF_UP))


def total_frames(seconds: float, fps: int = RENDER_FPS) -> int:
    return max(1, int((Decimal(str(seconds)) * fps).to_integral_value(rounding=ROUND_CEILING)))


def frame_windows(slides: Iterable[dict[str, Any]], fps: int = RENDER_FPS,
                  total_seconds: float | None = None) -> list[tuple[int, int]]:
    """Use rounded cumulative starts and a single ceiling for the whole lesson."""
    ordered = list(slides)
    if not ordered:
        return []
    if fps <= 0:
        raise ValueError("Render frame rate must be positive")
    starts = [frame_index(float(slide.get("start_sec") or 0), fps) for slide in ordered]
    if total_seconds is None:
        final = ordered[-1]
        total_seconds = round(float(final.get("start_sec") or 0) + float(final["duration_sec"]), 3)
    ends = starts[1:] + [total_frames(total_seconds, fps)]
    if starts[0] != 0 or any(end <= start for start, end in zip(starts, ends)):
        raise ValueError("Slide frame windows must be positive and start at frame zero")
    return list(zip(starts, ends))
