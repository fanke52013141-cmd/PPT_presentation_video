"""Normalize presenter geometry for composition and input identity."""

from __future__ import annotations

import math
from typing import Any


def bounded_number(value: Any, minimum: float, maximum: float, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return max(minimum, min(maximum, number)) if math.isfinite(number) else fallback


def normalize_video_crop(value: Any) -> dict[str, float]:
    crop = value if isinstance(value, dict) else {}
    return {
        "ox": bounded_number(crop.get("ox"), 0.0, 1.0, 0.5),
        "oy": bounded_number(crop.get("oy"), 0.0, 1.0, 0.5),
        "zoom": bounded_number(crop.get("zoom"), 1.0, 4.0, 1.0),
    }


def normalize_circle(value: Any, defaults: dict[str, float]) -> dict[str, float]:
    circle = value if isinstance(value, dict) else {}
    return {
        "cx": bounded_number(circle.get("cx"), 0.0, 1.0, defaults["cx"]),
        "cy": bounded_number(circle.get("cy"), 0.0, 1.0, defaults["cy"]),
        "r": bounded_number(circle.get("r"), 0.02, 0.95, defaults["r"]),
    }


def positive_round(value: float) -> int:
    """Use the same half-up rule as browser pixel calculations."""
    return math.floor(value + 0.5)


def cover_crop_pixels(diameter: int, source_size: tuple[int, int], params: Any) -> tuple[int, int, int, int]:
    width, height = source_size
    if min(width, height, diameter) <= 0:
        raise ValueError("无法读取讲师视频的画面尺寸")
    cfg = normalize_video_crop(params)
    scale = diameter * cfg["zoom"] / min(width, height)
    scaled_w, scaled_h = positive_round(width * scale), positive_round(height * scale)
    return (
        scaled_w, scaled_h,
        positive_round(max(0, scaled_w - diameter) * cfg["ox"]),
        positive_round(max(0, scaled_h - diameter) * cfg["oy"]),
    )
