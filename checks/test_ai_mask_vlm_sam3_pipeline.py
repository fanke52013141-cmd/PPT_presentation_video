"""Unit & integration tests for VLM Grounding + SAM 3.1 + Pixel Evidence Snapping."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

import ai_mask_grounding as grounding_mod
import ai_mask_pixel_snap as snap_mod
import ai_mask_segmentation_backend as seg_mod


def _png_mask_bytes(mask: np.ndarray) -> bytes:
    img = Image.fromarray((mask.astype(np.uint8) * 255), mode="L")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_normalize_grounding_handles_named_and_cross_model_coords() -> None:
    expected = [
        {"group_id": "g1", "narration_beat_id": "b1"},
        {"group_id": "g2", "narration_beat_id": "b2"},
    ]
    raw = {
        "schema_version": "vlm_grounding_v1",
        "groups": [
            {
                "group_id": "g1",
                "confidence": 0.92,
                "regions": [
                    {
                        "kind": "card_with_text",
                        "bbox_1000": {"x1": 100, "y1": 200, "x2": 500, "y2": 600},
                        "concept_prompt": "blue card",
                        "segment_strategy": "box_only",
                    },
                    {
                        "kind": "connector_or_arrow",
                        "bbox_1000": [0.52, 0.30, 0.60, 0.40],
                        "concept_prompt": "orange arrow",
                        "segment_strategy": "box_and_concept",
                    },
                ],
            },
            {
                "group_id": "invented_group",
                "confidence": 0.99,
                "regions": [{"bbox_1000": {"x1": 0, "y1": 0, "x2": 100, "y2": 100}}],
            },
        ],
    }
    norm = grounding_mod.normalize_grounding_response(raw, expected, 1000, 500, model="doubao-seed")
    assert norm["found_group_count"] == 1
    assert norm["missing_group_ids"] == ["g2"]
    assert norm["rejected_group_ids"] == ["invented_group"]
    g1 = norm["groups"][0]
    assert len(g1["regions"]) == 2
    assert g1["regions"][0]["bbox_px"] == {"x1": 100, "y1": 100, "x2": 500, "y2": 300, "w": 400, "h": 200}
    assert g1["regions"][1]["bbox_px"] == {"x1": 520, "y1": 150, "x2": 600, "y2": 200, "w": 80, "h": 50}

    # Gemini array fallback uses [ymin, xmin, ymax, xmax]
    gem_raw = {
        "groups": [
            {"group_id": "g1", "regions": [{"box_2d": [200, 100, 600, 500]}]},
        ]
    }
    gem_norm = grounding_mod.normalize_grounding_response(gem_raw, expected, 1000, 500, model="gemini-2.5-flash")
    assert gem_norm["groups"][0]["regions"][0]["bbox_px"]["x1"] == 100
    assert gem_norm["groups"][0]["regions"][0]["bbox_px"]["y1"] == 100


def test_sample_foreground_points_avoids_hollow_center_and_adds_neighbor_negatives() -> None:
    # Hollow frame in [20..120, 20..120] whose center (70, 70) is blank!
    ink = np.zeros((200, 300), dtype=bool)
    ink[20:28, 20:120] = True
    ink[112:120, 20:120] = True
    ink[20:120, 20:28] = True
    ink[20:120, 112:120] = True
    # Neighboring card in [140..240, 20..120]
    ink[30:110, 150:230] = True

    pos, neg = snap_mod.sample_foreground_points(
        ink,
        {"x1": 20, "y1": 20, "x2": 120, "y2": 120},
        [{"x1": 140, "y1": 20, "x2": 240, "y2": 120}],
    )
    assert len(pos) >= 3
    for pt in pos:
        assert ink[pt["y"], pt["x"]], f"Positive point landed on blank pixel: {pt}"
    assert len(neg) >= 1
    for pt in neg:
        assert ink[pt["y"], pt["x"]]
        assert pt["x"] >= 140


def test_pixel_snap_splits_touching_island_with_zero_overlap_and_nested_child_priority() -> None:
    h, w = 120, 240
    # One merged/touching ink island covering x=20..220, y=30..90
    merged = np.zeros((h, w), dtype=bool)
    merged[30:90, 20:220] = True
    rle = snap_mod.binary_mask_to_rle(merged)

    elements_payload = {
        "canvas": {"width": w, "height": h},
        "elements": [{
            "element_id": "el_auto_000",
            "bbox": {"x": 20, "y": 30, "w": 200, "h": 60},
            "raw_bbox": {"x": 20, "y": 30, "w": 200, "h": 60},
            "area": int(merged.sum()),
            "mask_pixel_count": int(merged.sum()),
            "source_ink_pixel_count": int(merged.sum()),
            "source_ink_rle": rle,
            "mask_rle": rle,
        }],
        "residual_elements": [],
    }
    grounding = {
        "canvas": {"width": w, "height": h},
        "groups": [
            {
                "group_id": "g_left",
                "narration_beat_id": "b1",
                "confidence": 0.92,
                "regions": [{"bbox_px": {"x1": 20, "y1": 30, "x2": 125, "y2": 90, "w": 105, "h": 60}}],
            },
            {
                "group_id": "g_right",
                "narration_beat_id": "b2",
                "confidence": 0.90,
                "regions": [{"bbox_px": {"x1": 115, "y1": 30, "x2": 220, "y2": 90, "w": 105, "h": 60}}],
            },
        ],
    }
    # Deliberately overlapping SAM masks in x=115..125
    sam_left = np.zeros((h, w), dtype=bool)
    sam_left[28:92, 18:125] = True
    sam_right = np.zeros((h, w), dtype=bool)
    sam_right[28:92, 115:222] = True

    updated, raw_match, diag = snap_mod.snap_grounding_and_masks(
        {"slide_id": "s1"},
        elements_payload,
        grounding,
        {"g_left": sam_left, "g_right": sam_right},
    )
    assert diag["split_atom_count"] == 1
    assert len(raw_match["matches"]) == 2
    by_id = {e["element_id"]: e for e in updated["elements"]}
    m_left = snap_mod.rle_to_binary_mask(by_id[raw_match["matches"][0]["element_ids"][0]]["mask_rle"], w, h)
    m_right = snap_mod.rle_to_binary_mask(by_id[raw_match["matches"][1]["element_ids"][0]]["mask_rle"], w, h)
    # Zero cross-group overlap and 100% ink preservation
    assert int((m_left & m_right).sum()) == 0
    assert np.array_equal(m_left | m_right, merged)


def test_sam3_native_probe_and_grounded_segmentation(tmp_path: Path, monkeypatch: Any) -> None:
    seg_mod.reset_backend_state()
    img_path = tmp_path / "slide.png"
    Image.new("RGB", (200, 100), (255, 255, 255)).save(img_path)
    ink = np.zeros((100, 200), dtype=bool)
    ink[20:80, 20:90] = True
    ink[20:80, 110:180] = True

    submitted_workflows: list[dict[str, Any]] = []
    mask_png = _png_mask_bytes(ink)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/system_stats":
            return httpx.Response(200, json={"system": {"devices": [{"name": "NVIDIA RTX 5080", "vram_total": 16 * 1024**3}]}})
        if path == "/object_info":
            return httpx.Response(200, json={
                "CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["sam3.1_multiplex_fp16.safetensors"]]}}},
                "LoadImage": {"input": {"required": {"image": [["a.png"]]}}},
                "SAM3_Detect": {"input": {"required": {"sam3_model": [], "image": [], "prompt": [], "bboxes": [], "positive_coords": [], "negative_coords": [], "threshold": [], "refine_iterations": []}}},
                "Mask To Image": {"input": {"required": {"mask": []}}},
                "SaveImage": {"input": {"required": {"images": []}}},
            })
        if path == "/upload/image":
            return httpx.Response(200, json={"name": "uploaded_slide.png"})
        if path == "/prompt":
            body = json.loads(request.content.decode("utf-8"))
            submitted_workflows.append(body["prompt"])
            return httpx.Response(200, json={"prompt_id": f"pid_{len(submitted_workflows)}"})
        if path.startswith("/history/"):
            pid = path.split("/")[-1]
            return httpx.Response(200, json={
                pid: {
                    "status": {"completed": True, "status_str": "success"},
                    "outputs": {"5": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}},
                }
            })
        if path == "/view":
            return httpx.Response(200, content=mask_png)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        seg_mod,
        "_make_client",
        lambda base_url, timeout=30.0: httpx.Client(base_url=base_url, transport=transport),
    )

    settings = {"comfyui_base_url": "http://192.168.1.20:8188", "segmentation_device_mode": "auto"}
    probe = seg_mod.probe_backend(settings, force=True)
    assert probe["status"] == "available"
    assert probe["engine"] == seg_mod.ENGINE_SAM3
    assert "5080" in probe["device_name"]

    grounding = {
        "groups": [
            {
                "group_id": "g1",
                "regions": [{
                    "bbox_px": {"x1": 20, "y1": 20, "x2": 90, "y2": 80},
                    "segment_strategy": "box_only",
                    "concept_prompt": "chinese text card",
                }],
            },
            {
                "group_id": "g2",
                "regions": [{
                    "bbox_px": {"x1": 110, "y1": 20, "x2": 180, "y2": 80},
                    "segment_strategy": "box_and_concept",
                    "concept_prompt": "blue gear icon",
                }],
            },
        ]
    }
    group_masks, meta = seg_mod.segment_grounded_regions(None, img_path, grounding, ink, settings)
    assert meta["engine"] == seg_mod.ENGINE_SAM3
    assert meta["calls"] == 2
    assert set(group_masks.keys()) == {"g1", "g2"}
    # box_only suppresses English concept_prompt; box_and_concept forwards it
    assert submitted_workflows[0]["3"]["inputs"]["prompt"] == ""
    assert submitted_workflows[0]["3"]["inputs"]["bboxes"] == [[20, 20, 90, 80]]
    assert submitted_workflows[1]["3"]["inputs"]["prompt"] == "blue gear icon"
    assert submitted_workflows[1]["3"]["inputs"]["bboxes"] == [[110, 20, 180, 80]]

    # Smart selection supports box + concept prompt without points
    sel = seg_mod.run_smart_selection(
        img_path,
        [],
        [],
        settings,
        bbox=[110, 20, 180, 80],
        text_prompt="blue gear icon",
    )
    assert sel["success"] is True
    assert sel["engine"] == seg_mod.ENGINE_SAM3
    assert sel["pixel_count"] > 0
    seg_mod.reset_backend_state()


def test_mask_smart_selection_request_accepts_bbox_and_text_prompt() -> None:
    from agent_contract.domains.mask import MaskSmartSelectionRequest
    from mask_editor_routes import _validate_bbox

    req = MaskSmartSelectionRequest(bbox=[10, 20, 200, 180], text_prompt="blue card")
    assert req.positive == []
    assert req.bbox == [10, 20, 200, 180]
    assert req.text_prompt == "blue card"
    assert _validate_bbox([200, 180, 10, 20]) == [10, 20, 200, 180]
    assert _validate_bbox([10, 10, 11, 11]) is None


def test_narrated_title_group_with_completed_strokes_is_not_flagged_as_dynamic_title_intrusion() -> None:
    import ai_mask_assignment as assign

    slide = {
        "slide_id": "slide_001",
        "visual_groups": [
            {"id": "g_title", "role": "title", "visible_text": "主标题", "visual_anchor": "主标题"},
            {"id": "g_body", "role": "content_body", "visible_text": "正文", "visual_anchor": "正文"},
        ],
    }
    elements_payload = {
        "canvas": {"width": 1920, "height": 1080},
        "elements": [
            {
                "element_id": "e_t1",
                "bbox": {"x": 200, "y": 80, "w": 300, "h": 90},
                "pixel_count": 5000,
                "rle": {"width": 1920, "height": 1080, "runs": [[100, 200, 499]]},
            },
            {
                "element_id": "e_t2",
                "bbox": {"x": 510, "y": 95, "w": 20, "h": 20},
                "pixel_count": 200,
                "rle": {"width": 1920, "height": 1080, "runs": [[105, 510, 529]]},
            },
            {
                "element_id": "e_b1",
                "bbox": {"x": 200, "y": 400, "w": 400, "h": 300},
                "pixel_count": 20000,
                "rle": {"width": 1920, "height": 1080, "runs": [[500, 200, 599]]},
            },
        ],
        "residual_elements": [],
        "static_header_elements": [],
    }
    match_payload = {
        "matching_method": "multimodal_with_deterministic_fallback",
        "title_region_policy": "narrated_title_and_subtitle_masks",
        "forced_element_owners": {"e_t1": "g_title"},
        "matches": [
            {
                "group_id": "g_title",
                "element_ids": ["e_t1"],
                "confidence": 0.98,
                "origin": assign.ASSIGNMENT_SOURCE_RULE,
            },
            {
                "group_id": "g_body",
                "element_ids": ["e_b1"],
                "confidence": 0.96,
                "origin": assign.ASSIGNMENT_SOURCE_MODEL,
            },
        ],
    }
    completed = assign._complete_component_coverage(
        match_payload,
        elements_payload,
        slide,
    )
    blocking = [
        err["type"]
        for err in (completed.get("semantic_quality") or {}).get("blocking_errors", [])
    ]
    assert "dynamic_group_owns_title_region_pixels" not in blocking

    # Conversely, a body group owning a title-region element far from the title anchor must still be blocked.
    bad_elements_payload = {
        "canvas": {"width": 1920, "height": 1080},
        "elements": [
            {
                "element_id": "e_t1",
                "bbox": {"x": 200, "y": 80, "w": 300, "h": 90},
                "pixel_count": 5000,
                "rle": {"width": 1920, "height": 1080, "runs": [[100, 200, 499]]},
            },
            {
                "element_id": "e_t2",
                "bbox": {"x": 1500, "y": 95, "w": 200, "h": 80},
                "pixel_count": 2000,
                "rle": {"width": 1920, "height": 1080, "runs": [[105, 1500, 1699]]},
            },
            {
                "element_id": "e_b1",
                "bbox": {"x": 1400, "y": 400, "w": 400, "h": 300},
                "pixel_count": 20000,
                "rle": {"width": 1920, "height": 1080, "runs": [[500, 1400, 1799]]},
            },
        ],
        "residual_elements": [],
        "static_header_elements": [],
    }
    bad_payload = {
        "matching_method": "multimodal_with_deterministic_fallback",
        "title_region_policy": "narrated_title_and_subtitle_masks",
        "forced_element_owners": {"e_t1": "g_title"},
        "matches": [
            {
                "group_id": "g_title",
                "element_ids": ["e_t1"],
                "confidence": 0.98,
                "origin": assign.ASSIGNMENT_SOURCE_RULE,
            },
            {
                "group_id": "g_body",
                "element_ids": ["e_b1", "e_t2"],
                "confidence": 0.96,
                "origin": assign.ASSIGNMENT_SOURCE_MODEL,
            },
        ],
    }
    bad_completed = assign._complete_component_coverage(
        bad_payload,
        bad_elements_payload,
        slide,
    )
    bad_blocking = [
        (err["type"], err["group_id"])
        for err in (bad_completed.get("semantic_quality") or {}).get("blocking_errors", [])
    ]
    assert ("dynamic_group_owns_title_region_pixels", "g_body") in bad_blocking


def test_som_conflict_detector_skips_clean_and_flags_overlap_or_missing() -> None:
    expected = [
        {"group_id": "g_title", "role": "title"},
        {"group_id": "g_left", "role": "content_body"},
        {"group_id": "g_right", "role": "content_body"},
    ]
    clean = {
        "groups": [
            {"group_id": "g_title", "status": "found", "regions": [{"bbox_px": {"x1": 100, "y1": 60, "x2": 900, "y2": 180}}]},
            {"group_id": "g_left", "status": "found", "regions": [{"bbox_px": {"x1": 80, "y1": 250, "x2": 900, "y2": 850}}]},
            {"group_id": "g_right", "status": "found", "regions": [{"bbox_px": {"x1": 1000, "y1": 250, "x2": 1840, "y2": 850}}]},
        ]
    }
    assert grounding_mod._detect_grounding_conflicts(clean, expected)["has_conflict"] is False

    overlapping = {
        "groups": [
            {"group_id": "g_title", "status": "found", "regions": [{"bbox_px": {"x1": 100, "y1": 60, "x2": 900, "y2": 180}}]},
            {"group_id": "g_left", "status": "found", "regions": [{"bbox_px": {"x1": 100, "y1": 250, "x2": 1200, "y2": 850}}]},
            {"group_id": "g_right", "status": "found", "regions": [{"bbox_px": {"x1": 120, "y1": 260, "x2": 1220, "y2": 860}}]},
        ]
    }
    res_ov = grounding_mod._detect_grounding_conflicts(overlapping, expected)
    assert res_ov["has_conflict"] is True
    assert set(res_ov["conflicted_ids"]) == {"g_left", "g_right"}

    missing = {
        "groups": [
            {"group_id": "g_title", "status": "found", "regions": [{"bbox_px": {"x1": 100, "y1": 60, "x2": 900, "y2": 180}}]},
            {"group_id": "g_left", "status": "found", "regions": [{"bbox_px": {"x1": 80, "y1": 250, "x2": 900, "y2": 850}}]},
            {"group_id": "g_right", "status": "missing", "regions": []},
        ]
    }
    res_miss = grounding_mod._detect_grounding_conflicts(missing, expected)
    assert res_miss["has_conflict"] is True
    assert res_miss["missing_body_ids"] == ["g_right"]


def test_estimate_raw_outer_white_floor_adapts_to_offwhite_raw_border():
    from PIL import Image
    from scripts.background_color import estimate_raw_outer_white_floor

    pure_white = Image.new("RGB", (200, 120), (255, 255, 255))
    assert estimate_raw_outer_white_floor(pure_white, default_floor=254) == 254

    offwhite_raw = Image.new("RGB", (200, 120), (252, 252, 252))
    assert estimate_raw_outer_white_floor(offwhite_raw, default_floor=254) == 251

    dark_border = Image.new("RGB", (200, 120), (30, 40, 60))
    assert estimate_raw_outer_white_floor(dark_border, default_floor=254) == 254


def test_dual_state_reveal_qa_passes_clean_cutout_and_flags_outer_bg_slab():
    from PIL import Image, ImageDraw
    from scripts.background_color import estimate_raw_outer_white_floor, masked_outer_white_cutout
    from scripts.build_reveal_scene import evaluate_dual_state_reveal_qa

    src = Image.new("RGB", (200, 120), (252, 252, 252))
    ImageDraw.Draw(src).rectangle([40, 30, 160, 90], fill=(30, 80, 180))

    mask = Image.new("L", (200, 120), 0)
    ImageDraw.Draw(mask).rectangle([10, 10, 190, 110], fill=255)

    # Fixed 254 floor leaves a giant unremoved (252,252,252) outer background slab -> QA flags it!
    bad_layer, _, _ = masked_outer_white_cutout(src, mask, hard_min_channel=254)
    base_cream = Image.new("RGBA", (200, 120), (254, 253, 249, 255))
    bad_qa, bad_warns = evaluate_dual_state_reveal_qa(src, base_cream, [("g1", bad_layer)], (254, 253, 249))
    assert bad_qa["state2_isolated_layers"]["passed"] is False
    assert any(w["type"] == "dual_state_outer_bg_slab" for w in bad_warns)

    # Adaptive floor cleanly removes outer (252,252,252) slab while keeping 0 missing ink!
    floor = estimate_raw_outer_white_floor(src, default_floor=254)
    good_layer, _, _ = masked_outer_white_cutout(src, mask, hard_min_channel=floor)
    good_qa, good_warns = evaluate_dual_state_reveal_qa(src, base_cream, [("g1", good_layer)], (254, 253, 249))
    assert good_qa["passed"] is True
    assert good_qa["state1_recomposition"]["missing_ink_px"] == 0
    assert good_qa["state2_isolated_layers"]["total_outer_bg_slab_px"] == 0
    assert good_warns == []


def test_title_group_never_steals_body_card_and_portrait_safe_zone():
    import ai_mask_assignment as assign_mod

    # Portrait 9:16 lower body (y=1720) must not be falsely classified as subtitle safe zone
    assert assign_mod._layout_region(540, 1720, 1080, 1920) == "content_center"
    # Landscape 16:9 bottom strip (y=960) still triggers subtitle safe zone
    assert assign_mod._layout_region(960, 960, 1920, 1080) == "subtitle"

    def _el(eid, x, y, w, h):
        return {
            "element_id": eid,
            "bbox": {"x": x, "y": y, "w": w, "h": h},
            "raw_bbox": {"x": x, "y": y, "w": w, "h": h},
            "center": {"x": x + w / 2, "y": y + h / 2},
            "area": w * h,
            "mask_rle": {"encoding": "row_runs_v1", "width": 1920, "height": 1080, "runs": [[y, x, x + w]]},
        }

    # Title group has title text plus a stray seed near y=200; unassigned right-card body element
    # at y=300 must go to body group g_body, NEVER stolen by g_title, and single-body-group slide
    # must not emit false group_crosses_left_and_right_regions warning.
    elements_payload = {
        "canvas": {"width": 1920, "height": 1080},
        "elements": [
            _el("e_title", 300, 60, 1200, 90),
            _el("e_left_body", 80, 320, 600, 400),
            _el("e_right_body", 1250, 320, 560, 400),
        ],
        "residual_elements": [],
    }
    slide = {
        "visual_groups": [
            {"id": "g_title", "role": "title"},
            {"id": "g_body", "role": "content_body"},
        ]
    }
    match_payload = {
        "matching_method": "multimodal",
        "matches": [
            {"group_id": "g_title", "element_ids": ["e_title"], "confidence": 0.95},
            {"group_id": "g_body", "element_ids": ["e_left_body"], "confidence": 0.95},
        ],
    }
    out = assign_mod._complete_component_coverage(match_payload, elements_payload, slide)
    by_gid = {m["group_id"]: set(m["element_ids"]) for m in out["matches"]}
    assert "e_right_body" in by_gid["g_body"]
    assert "e_right_body" not in by_gid["g_title"]
