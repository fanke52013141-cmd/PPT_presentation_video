# -*- coding: utf-8 -*-
"""End-to-end isolated verification for Stages 1, 2 & 3 AI Mask & AI Annotation upgrades."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from PIL import Image, ImageDraw, ImageFont


def _bbox_px(x1: int, y1: int, x2: int, y2: int) -> dict[str, int]:
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": max(1, x2 - x1), "h": max(1, y2 - y1)}


def test_stage1_protected_rerun_zero_overlap():
    from ai_mask_manifest_apply import _apply

    w, h = 640, 360
    runs_protected = [[y, 100, 220] for y in range(100, 200)]
    runs_ai = [[y, 160, 380] for y in range(100, 200)]
    manifest = {
        "slides": [{
            "slide_id": "s1",
            "groups": [{
                "id": "g_locked",
                "group_id": "g_locked",
                "visual_group_id": "g_locked",
                "review_status": "locked",
                "source": "manual",
                "box": {"x": 100, "y": 100, "w": 120, "h": 100},
                "manual_mask": {
                    "source": "manual",
                    "color": "#E84A5F",
                    "bounds": {"x": 100, "y": 100, "w": 120, "h": 100},
                    "rle": {"encoding": "row_runs_v1", "width": w, "height": h, "runs": runs_protected},
                    "strokes": [],
                },
            }],
            "semantic_blocks": [],
        }]
    }
    elements = {
        "canvas": {"width": w, "height": h},
        "elements": [{
            "element_id": "el_001",
            "mask_rle": {"encoding": "row_runs_v1", "width": w, "height": h, "runs": runs_ai},
            "raw_bbox": {"x": 160, "y": 100, "w": 220, "h": 100},
            "bbox": {"x": 160, "y": 100, "w": 220, "h": 100},
        }],
        "residual_elements": [],
    }
    match = {
        "matches": [{
            "group_id": "g_ai",
            "element_ids": ["el_001"],
            "confidence": 0.92,
            "assignment_source": "vision",
            "narration_beat_id": "b2",
        }],
        "quality": {
            "foreground_coverage_ratio": 1.0,
            "unassigned_component_count": 0,
            "overlap_pixel_count": 0,
            "semantic_quality_passed": True,
            "passed": True,
        },
        "unmatched_groups": [],
    }
    slide = {"slide_id": "s1", "visual_groups": [{"id": "g_locked"}, {"id": "g_ai"}]}
    _apply(manifest, slide, elements, match, {"overwrite_existing_ai_mask": True})
    assert match["quality"]["overlap_pixel_count"] == 0
    assert match["quality"]["passed"] is True
    g_ai = next(g for g in manifest["slides"][0]["groups"] if g["id"] == "g_ai")
    assert g_ai["manual_mask"]["bounds"]["x"] == 220


def test_stage1_prompt_cap_scales_with_dense_beats():
    from annotation_contracts import effective_max_suggestions
    from annotation_prompt_templates import BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT, compose_plan_prompts

    beats = [{"beat_id": f"b{i}", "spoken_text": f"要点 {i}"} for i in range(6)]
    out = compose_plan_prompts(
        system_prompt=BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT,
        beats=beats,
        candidates=[],
        protected_items=[],
        emphasis="moderate",
    )
    payload = json.loads(out["user"])
    assert payload["max_suggestions"] == effective_max_suggestions("moderate", 6) == 4


def test_stage2_slide_elements_service_and_path_guard(tmp_path):
    import pytest
    from mask_manifest_service import MaskManifestError, get_step5_slide_elements

    run_dir = tmp_path / "run_demo"
    slide_dir = run_dir / "slides" / "slide_001"
    slide_dir.mkdir(parents=True)
    img = Image.new("RGB", (640, 360), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([60, 60, 260, 240], fill=(35, 90, 170))
    draw.rectangle([360, 60, 560, 240], fill=(180, 75, 45))
    img.save(slide_dir / "visual_draft.png")

    project = SimpleNamespace(run_dir=str(run_dir))
    res = get_step5_slide_elements(project, "slide_001")
    assert res["success"] is True
    assert res["element_count"] >= 2
    assert all(el["mask_rle"]["runs"] for el in res["elements"])
    # Second call hits cache
    res2 = get_step5_slide_elements(project, "slide_001")
    assert res2["cache_hit"] is True

    with pytest.raises(MaskManifestError) as exc_info:
        get_step5_slide_elements(project, "../evil")
    assert exc_info.value.status_code == 400


def test_stage3_rapidocr_native_char_boxes(tmp_path):
    from annotation_ocr_rapidocr import ready, recognize_text_lines_rapidocr

    assert ready() is True
    img = Image.new("RGB", (1280, 720), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = None
    for fp in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
        if Path(fp).is_file():
            font = ImageFont.truetype(fp, 48)
            break
    draw.text((120, 240), "核心增长率 25%", fill=(20, 20, 20), font=font)
    path = tmp_path / "slide.png"
    img.save(path)

    res = recognize_text_lines_rapidocr(path.read_bytes())
    assert res.granularity == "char"
    assert len(res.lines) >= 1
    assert any(len(line.chars) >= 5 for line in res.lines)
    joined = "".join(line.text for line in res.lines)
    assert "25%" in joined or "增长" in joined


def test_stage3_polyphone_mapping_and_language_detection():
    from annotation_alignment import resolve_anchor_times
    from annotation_alignment_worker import normalized_transcript
    from checks.eval_annotation_alignment_bench import qwen_tokenize
    from scripts.align_annotation_audio import _detect_alignment_language, map_tokens

    beat = {"id": "b1", "spoken_text": "重庆的增长率达到百分之二十", "tts_text": "虫庆的增长率达到百分之二十"}
    transcript, mapping = normalized_transcript([beat])
    words = qwen_tokenize(transcript)
    items = [{"text": w, "start": round(0.1 + i * 0.12, 3), "end": round(0.1 + (i + 1) * 0.12, 3)} for i, w in enumerate(words)]
    tokens = map_tokens(transcript, mapping, items, [], 0.5 + len(words) * 0.12)
    ann = SimpleNamespace(
        annotation_id="a1",
        anchor=SimpleNamespace(beat_id="b1", quote="重庆", range_start=0, range_end=2),
    )
    resolved = resolve_anchor_times([ann], {"tokens": tokens})
    assert "a1" in resolved

    assert _detect_alignment_language("Revenue grew by 25 percent year over year") == "English"
    assert _detect_alignment_language("本页展示核心增长率达到百分之二十五") == "Chinese"


def test_stage3_drop_dirty_items_and_confirm_clean():
    from one_click_annotation_stage import _run_auto_annotation_stage

    class FakeAnnService:
        def __init__(self) -> None:
            self.settings = {"enabled": False, "revision": 1, "decision": "none"}
            self.page = {
                "slide_id": "s1",
                "revision": 3,
                "items": [
                    {"annotation_id": "ann_001", "status": {"content": "draft", "spatial": "valid"}, "protection": {"source": "ai", "modified_fields": [], "locked": False}, "review_issues": []},
                    {"annotation_id": "ann_002", "status": {"content": "draft", "spatial": "needs_review"}, "protection": {"source": "ai", "modified_fields": [], "locked": False}, "review_issues": [{"code": "ambiguous_target"}]},
                    {"annotation_id": "ann_003", "status": {"content": "draft", "spatial": "valid"}, "protection": {"source": "ai", "modified_fields": [], "locked": False}, "review_issues": []},
                ],
                "ai_suggestion_snapshot": {"review_issues": ["ambiguous_target"]},
            }
            self.confirmed_ids: list[str] = []

        def get_summary(self, _db, _pid):
            return {"settings": dict(self.settings), "readiness": {"blocking": [], "can_render": False}}

        def get_slide(self, _db, _pid, _sid):
            return json.loads(json.dumps(self.page))

        def patch_slide(self, _db, _pid, _sid, payload):
            for op in payload["operations"]:
                for item in self.page["items"]:
                    if item["annotation_id"] == op["annotation_id"]:
                        item["status"]["content"] = op["patch"]["status"]["content"]
            self.page["revision"] += 1
            return self.get_slide(_db, _pid, _sid)

        def confirm_slide(self, _db, _pid, _sid, payload, **_kw):
            active = [i for i in self.page["items"] if i["status"]["content"] != "disabled"]
            bad = [i for i in active if i["status"]["spatial"] != "valid" or i["review_issues"]]
            if bad:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "review_required", "items": [{"annotation_id": i["annotation_id"], "reason": "review"} for i in bad]},
                )
            for item in active:
                item["status"]["content"] = "confirmed"
            self.confirmed_ids = [i["annotation_id"] for i in active]
            self.page["revision"] += 1
            return {"revision": self.page["revision"], "confirmed": len(active), "timeline_built": True}

        def update_settings(self, _db, _pid, payload):
            self.settings["enabled"] = payload["enabled"]
            self.settings["revision"] += 1
            return dict(self.settings)

    import annotation_service as ann_mod
    fake = FakeAnnService()
    orig_getter = ann_mod.get_annotation_service
    ann_mod.get_annotation_service = lambda: fake
    try:
        msg = _run_auto_annotation_stage(
            SimpleNamespace(run_dir=None),
            None,
            "proj_test",
            ["s1"],
            enabled=True,
            review_policy="confirm_clean_items_drop_dirty",
        )
    finally:
        ann_mod.get_annotation_service = orig_getter

    assert "已确认 1/1 页" in msg
    assert fake.confirmed_ids == ["ann_001", "ann_003"]
    assert next(i for i in fake.page["items"] if i["annotation_id"] == "ann_002")["status"]["content"] == "disabled"


def test_stage3_mask_m2_m3_m5(tmp_path):
    from ai_mask_component_detection import detect_elements
    from ai_mask_engine import DEFAULT_SETTINGS
    from ai_mask_pixel_snap import snap_grounding_and_masks
    from one_click_orchestrator import _ai_mask_quality_errors

    # M2: Portrait 9:16 mid-canvas title must not steal top body card
    w, h = 1080, 1920
    s2 = tmp_path / "m2"
    s2.mkdir()
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([120, 120, 960, 360], fill=(220, 235, 250), outline=(40, 90, 160), width=6)
    draw.rectangle([180, 520, 900, 620], fill=(30, 30, 30))
    draw.rectangle([120, 760, 960, 1400], fill=(250, 240, 210), outline=(180, 120, 40), width=6)
    p2 = s2 / "visual_draft.png"
    img.save(p2)
    settings = {**DEFAULT_SETTINGS, "fine_grained_detection": True}
    det = detect_elements(p2, s2, settings)
    slide = {
        "slide_id": "s2",
        "visual_groups": [
            {"id": "g_body_top", "role": "body_content", "reveal_order": 1},
            {"id": "g_title", "role": "title", "reveal_order": 2},
            {"id": "g_body_bot", "role": "body_content", "reveal_order": 3},
        ],
    }
    grounding = {
        "canvas": {"width": w, "height": h},
        "groups": [
            {"group_id": "g_body_top", "regions": [{"bbox_px": _bbox_px(110, 110, 970, 370)}], "confidence": 0.92},
            {"group_id": "g_title", "regions": [{"bbox_px": _bbox_px(170, 510, 910, 630)}], "confidence": 0.95},
            {"group_id": "g_body_bot", "regions": [{"bbox_px": _bbox_px(110, 750, 970, 1410)}], "confidence": 0.92},
        ],
    }
    updated, raw_match, _ = snap_grounding_and_masks(slide, det, grounding, {}, settings)
    by_eid = {e["element_id"]: e for e in updated["elements"] + updated["residual_elements"]}
    title_match = next(m for m in raw_match["matches"] if m["group_id"] == "g_title")
    for eid in title_match["element_ids"]:
        assert by_eid[eid]["raw_bbox"]["y"] >= 450

    # M3: CPU touching cards split cleanly
    w3, h3 = 1920, 1080
    s3 = tmp_path / "m3"
    s3.mkdir()
    img3 = Image.new("RGB", (w3, h3), (255, 255, 255))
    d3 = ImageDraw.Draw(img3)
    d3.rectangle([420, 220, 920, 900], fill=(230, 240, 255), outline=(40, 80, 150), width=4)
    d3.rectangle([920, 220, 1420, 900], fill=(255, 240, 225), outline=(180, 100, 40), width=4)
    p3 = s3 / "visual_draft.png"
    img3.save(p3)
    det3 = detect_elements(p3, s3, settings)
    slide3 = {
        "slide_id": "s3",
        "visual_groups": [
            {"id": "g_left", "role": "body_content", "reveal_order": 1},
            {"id": "g_right", "role": "body_content", "reveal_order": 2},
        ],
    }
    grounding3 = {
        "canvas": {"width": w3, "height": h3},
        "groups": [
            {"group_id": "g_left", "regions": [{"bbox_px": _bbox_px(415, 215, 918, 905)}], "confidence": 0.92},
            {"group_id": "g_right", "regions": [{"bbox_px": _bbox_px(922, 215, 1425, 905)}], "confidence": 0.92},
        ],
    }
    _, raw3, diag3 = snap_grounding_and_masks(slide3, det3, grounding3, {}, settings)
    matched_gids = {m["group_id"] for m in raw3["matches"]}
    assert matched_gids == {"g_left", "g_right"}
    assert diag3["split_atom_count"] >= 1

    # M5: Low confidence stays honest & deterministic_fallback is flagged
    grounding_low = {
        "canvas": {"width": w3, "height": h3},
        "groups": [{"group_id": "g_left", "regions": [{"bbox_px": _bbox_px(415, 215, 918, 905)}], "confidence": 0.35}],
    }
    _, raw_low, _ = snap_grounding_and_masks(slide3, det3, grounding_low, {}, settings)
    assert raw_low["matches"][0]["confidence"] == 0.35
    errs = _ai_mask_quality_errors({
        "complete": True,
        "processed_slide_count": 1,
        "updated_group_count": 1,
        "slides": [{
            "slide_id": "s1",
            "unmatched_group_count": 0,
            "vision_status": "deterministic_fallback",
            "quality": {"passed": False, "foreground_coverage_ratio": 1.0, "overlap_pixel_count": 0, "unassigned_component_count": 0},
            "semantic_quality": {"passed": False, "blocking_errors": [{"type": "dynamic_group_owns_title_region_pixels"}]},
        }],
    })
    assert len(errs) >= 1
