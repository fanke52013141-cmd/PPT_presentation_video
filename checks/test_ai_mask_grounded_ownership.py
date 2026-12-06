"""A distant component keeps its owner only when a grounding box supports it."""

import numpy as np
import pytest

from ai_mask_assignment import _clean_match, _complete_component_coverage
from ai_mask_engine import normalize_settings
from ai_mask_pixel_snap import binary_mask_to_rle, snap_grounding_and_masks


@pytest.mark.parametrize(
    "label_coverage,competitor_coverage,confidence,expected",
    [(1.0, 0.0, 0.95, "right"), (0.6, 0.0, 0.95, "left"),
     (1.0, 0.5, 0.95, "left"), (1.0, 0.0, 0.70, "left")],
    ids=["exclusive-box", "weak-box", "competing-boxes", "low-confidence"],
)
def test_local_grounding_controls_distance_reassignment(
    label_coverage, competitor_coverage, confidence, expected,
):
    width, height = 640, 360
    left, right, label = (30, 90, 150, 180), (430, 90, 550, 180), (160, 115, 180, 130)

    def atom(element_id, area):
        x1, y1, x2, y2 = area
        pixels = np.zeros((height, width), dtype=bool)
        pixels[y1:y2, x1:x2] = True
        box = {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}
        return {"element_id": element_id, "raw_bbox": box, "bbox": box,
                "area": int(pixels.sum()), "mask_rle": binary_mask_to_rle(pixels)}

    def region(bounds):
        return {"bbox_px": dict(zip(("x1", "y1", "x2", "y2"), bounds))}

    def label_region(ratio):
        x1, y1, x2, y2 = label
        return region((x1, y1, x1 + round((x2 - x1) * ratio), y2))

    groups = [{"id": gid, "role": "content_body"} for gid in ("left", "right")]
    beats = [{"id": f"beat_{g['id']}", "group_id": g["id"]} for g in groups]
    slide = {"slide_id": "slide_001", "show_title": False, "visual_groups": groups, "narration_beats": beats}
    canvas = {"width": width, "height": height}
    grounding = {"groups": [
        {"group_id": "left", "narration_beat_id": "beat_left", "confidence": 0.95,
         "regions": [region(left)] + ([label_region(competitor_coverage)] if competitor_coverage else [])},
        {"group_id": "right", "narration_beat_id": "beat_right", "confidence": confidence,
         "regions": [region(right), label_region(label_coverage)]},
    ]}
    settings = normalize_settings({})
    elements, raw, _ = snap_grounding_and_masks(
        slide, {"canvas": canvas, "elements": [atom("l", left), atom("r", right), atom("label", label)]},
        grounding, {}, settings,
    )
    assert any(m["group_id"] == "right" and "label" in m["element_ids"] for m in raw["matches"])
    cleaned = _clean_match(raw, slide, elements["elements"], settings, {})
    final = _complete_component_coverage(cleaned, elements, slide)
    assert next(m["group_id"] for m in final["matches"] if "label" in m["element_ids"]) == expected
    assert final["quality"]["foreground_coverage_ratio"] == 1.0
    assert final["quality"]["overlap_pixel_count"] == 0
    assert bool(final.get("retained_grounding")) == (expected == "right")
