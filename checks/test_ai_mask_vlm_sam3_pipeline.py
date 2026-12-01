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
    seg_mod.reset_backend_state()
