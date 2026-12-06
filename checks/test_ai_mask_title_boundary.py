"""Exercise saved ownership with fixed grounding and independently labelled pixels."""

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PIL import Image
import pytest

from ai_mask_engine import _annotate_project, normalize_settings
from checks.test_ai_mask_annotate_e2e import _capabilities
from scripts.build_reveal_scene import manual_mask_alpha


def run_case(root, mode, portrait=False):
    width, height = (1080, 1920) if portrait else (1920, 1080)
    sx, sy = width / 1920, height / 1080

    def scale(box):
        return tuple(round(v * (sx if i % 2 == 0 else sy)) for i, v in enumerate(box))

    title = scale((200, 65, 800, 130))
    label = scale((1220, 135, 1360, 165) if mode == "inside_template" else (1220, 165, 1360, 220))
    card = scale((1220, 400, 1360, 520))
    divider = scale((190, 218, 1130, 224))
    truth = {"title": [title], "body": [card]}
    if mode != "normal":
        truth["body"].append(label)
    if mode == "divider":
        truth["title"].append(divider)
    pixels = {}
    for gid, boxes in truth.items():
        pixels[gid] = np.zeros((height, width), dtype=bool)
        for x1, y1, x2, y2 in boxes:
            pixels[gid][y1:y2, x1:x2] = True
    ink = pixels["title"] | pixels["body"]
    slide_dir = root / "slides" / "s1"
    slide_dir.mkdir(parents=True)
    Image.fromarray(np.where(ink, 20, 255).astype("uint8")).convert("RGB").save(slide_dir / "visual_draft.png")
    groups = [{"id": "title", "role": "content_body" if mode == "titleless" else "title", "visible_text": "主题"},
              {"id": "body", "role": "content_body", "visible_text": "正文"}]
    beats = [{"id": f"b_{g['id']}", "group_id": g["id"], "spoken_text": g["visible_text"]} for g in groups]
    slide = {"slide_id": "s1", "show_title": mode != "titleless", "visual_groups": groups, "narration_beats": beats}
    (root / "planning").mkdir()
    (root / "planning" / "visual_contract.json").write_text(json.dumps({"slides": [slide]}))
    manifest = root / "reveal_manifest.json"
    manifest.write_text(json.dumps({"slides": [{"slide_id": "s1", "groups": groups}]}))
    boxes = {gid: list(items) for gid, items in truth.items()}
    if mode == "wrong_box":
        boxes["title"].append(boxes["body"].pop())
    if mode == "divider":
        boxes["title"].remove(divider)
    grounded = {"found_group_count": 2, "groups": [
        {"group_id": gid, "confidence": 0.95, "narration_beat_id": f"b_{gid}",
         "regions": [{"bbox_px": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}}
                     for x1, y1, x2, y2 in box_list]}
        for gid, box_list in boxes.items()
    ]}
    cap = replace(_capabilities([]), get_setting=lambda k, default="": "controlled" if k == "llm_api_key" else default)
    with patch("ai_mask_engine.run_vlm_grounding", return_value=grounded) as mocked:
        result = _annotate_project(
            cap, SimpleNamespace(run_dir=str(root), id="title-boundary"),
            normalize_settings({"grounding_mode": "grounding", "segmentation_device_mode": "cpu"}), "", "", None,
        )
    actual = {}
    for group in json.loads(manifest.read_text(encoding="utf-8"))["slides"][0]["groups"]:
        alpha = manual_mask_alpha(group.get("manual_mask"), width, height)
        actual[group["id"]] = np.asarray(alpha) > 0 if alpha else np.zeros_like(ink)
    return {
        "mode": mode, "portrait": portrait,
        "wrong_title_pixels": int((actual["title"] & pixels["body"]).sum()),
        "missing_title_pixels": int((pixels["title"] & ~actual["title"]).sum()),
        "uncovered_pixels": int((ink & ~(actual["title"] | actual["body"])).sum()),
        "overlap_pixels": int((actual["title"] & actual["body"]).sum()),
        "issues": [i["type"] for i in result["review_issues"]],
        "grounding_calls": mocked.call_count,
    }


@pytest.mark.parametrize("portrait", [False, True], ids=["wide", "portrait"])
@pytest.mark.parametrize("mode", ["normal", "upper_body", "inside_template", "wrong_box", "divider", "titleless"])
def test_title_boundary(tmp_path, mode, portrait):
    result = run_case(tmp_path, mode, portrait)
    assert result["missing_title_pixels"] == 0
    assert result["uncovered_pixels"] == 0
    assert result["overlap_pixels"] == 0
    assert result["grounding_calls"] == 1
    if mode == "wrong_box":
        assert result["wrong_title_pixels"] > 0
        assert "detached_title_grounding" in result["issues"]
    else:
        assert result["wrong_title_pixels"] == 0
        assert "dynamic_group_owns_title_region_pixels" not in result["issues"]
