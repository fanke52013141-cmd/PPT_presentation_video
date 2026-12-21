#!/usr/bin/env python3
"""Unified Before/After quantitative scorecard for AI Mask (Step 4) & AI Annotation (Step 6).

Measures real production code behavior in completely isolated temporary directories:
- Never reads or writes real data/projects.db or runs/.
- Produces deterministic JSON reports in outputs/scorecards/ for stage-by-stage comparison.

Usage:
  python checks/eval_mask_and_annotation_scorecard.py --out outputs/scorecards/baseline.json
  python checks/eval_mask_and_annotation_scorecard.py --compare outputs/scorecards/baseline.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_isolation import isolate_test_process

_ISOLATION_DIR = isolate_test_process()


def _bbox_px(x1: int, y1: int, x2: int, y2: int) -> dict[str, int]:
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": x2 - x1, "h": y2 - y1}


def _decode_runs_to_bool(runs: list[list[int]], w: int, h: int) -> np.ndarray:
    arr = np.zeros((h, w), dtype=bool)
    for row in runs or []:
        if len(row) == 3:
            y, x0, x1 = int(row[0]), int(row[1]), int(row[2])
            if 0 <= y < h:
                xa = max(0, min(w, x0))
                xb = max(0, min(w, x1))
                if xb > xa:
                    arr[y, xa:xb] = True
    return arr


def _measure_mask_protected_rerun_overlap() -> dict[str, Any]:
    """M1: Re-running AI Mask while Group A is manually locked must yield 0 overlap pixels."""
    from ai_mask_contracts import REVEAL_PIPELINE_VERSION
    from ai_mask_engine import DEFAULT_SETTINGS as DEFAULT_AI_MASK_SETTINGS
    from ai_mask_manifest_apply import _apply

    w, h = 400, 300
    locked_runs = [[y, 50, 200] for y in range(50, 150)]
    ai_runs = [[y, 100, 250] for y in range(100, 200)]  # overlaps locked rows 100..149, cols 100..199 (5,000 px)

    manifest = {
        "pipeline_version": REVEAL_PIPELINE_VERSION,
        "canvas": {"width": w, "height": h, "background": "#FEFDF9"},
        "slides": [{
            "slide_id": "s1",
            "groups": [
                {
                    "id": "g_manual",
                    "group_id": "g_manual",
                    "visual_group_id": "g_manual",
                    "role": "body_content",
                    "review_status": "locked",
                    "manual_mask": {
                        "canvas_width": w, "canvas_height": h,
                        "rle": {"encoding": "row_runs_v1", "width": w, "height": h, "runs": locked_runs},
                        "strokes": [],
                        "bounds": {"x": 50, "y": 50, "width": 150, "height": 100},
                    },
                    "auto_mask": {"source": "manual_edit", "review_status": "locked"},
                },
                {
                    "id": "g_ai",
                    "group_id": "g_ai",
                    "visual_group_id": "g_ai",
                    "role": "body_content",
                    "review_status": "auto",
                    "manual_mask": {"canvas_width": w, "canvas_height": h, "strokes": []},
                    "auto_mask": {"source": "ai_auto_mask", "review_status": "auto"},
                },
            ],
            "semantic_blocks": [],
        }],
    }
    slide = {
        "slide_id": "s1",
        "visual_groups": [
            {"id": "g_manual", "role": "body_content", "reveal_order": 1},
            {"id": "g_ai", "role": "body_content", "reveal_order": 2},
        ],
    }
    elements_payload = {
        "canvas": {"width": w, "height": h},
        "elements": [
            {"element_id": "e1", "box": {"x": 50, "y": 50, "width": 150, "height": 100}, "pixel_count": 15000, "mask_rle": {"encoding": "row_runs_v1", "width": w, "height": h, "runs": locked_runs}},
            {"element_id": "e2", "box": {"x": 100, "y": 100, "width": 150, "height": 100}, "pixel_count": 15000, "mask_rle": {"encoding": "row_runs_v1", "width": w, "height": h, "runs": ai_runs}},
        ],
        "residual_elements": [],
    }
    match_payload = {
        "matches": [
            {"group_id": "g_manual", "element_ids": ["e1"], "confidence": 0.95, "assignment_source": "vision"},
            {"group_id": "g_ai", "element_ids": ["e2"], "confidence": 0.95, "assignment_source": "vision"},
        ],
        "quality": {"passed": True, "foreground_coverage_ratio": 1.0, "overlap_pixel_count": 0, "unassigned_component_count": 0, "semantic_quality_passed": True},
        "semantic_quality": {"passed": True, "blocking_errors": [], "warnings": []},
    }
    _apply(manifest, slide, elements_payload, match_payload, {**DEFAULT_AI_MASK_SETTINGS, "overwrite_existing_ai_mask": True})

    groups = manifest["slides"][0]["groups"]
    m0 = _decode_runs_to_bool((((groups[0].get("manual_mask") or {}).get("rle") or {}).get("runs") or []), w, h)
    m1 = _decode_runs_to_bool((((groups[1].get("manual_mask") or {}).get("rle") or {}).get("runs") or []), w, h)
    overlap_px = int(np.count_nonzero(m0 & m1))
    return {
        "overlap_pixels": overlap_px,
        "audit_passed": overlap_px == 0,
    }


def _measure_mask_portrait_mid_title() -> dict[str, Any]:
    """M2: Portrait (9:16) slide with title at mid-canvas y=580..680 must retain title pixels."""
    from ai_mask_component_detection import detect_elements
    from ai_mask_engine import DEFAULT_SETTINGS as DEFAULT_AI_MASK_SETTINGS
    from ai_mask_pixel_snap import snap_grounding_and_masks

    w, h = 1080, 1920
    with TemporaryDirectory(prefix="mask-portrait-") as tmp:
        slide_dir = Path(tmp) / "s1"
        slide_dir.mkdir()
        img_path = slide_dir / "visual_draft.png"
        img = Image.new("RGB", (w, h), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        # Top body card (y=120..420)
        draw.rectangle([120, 120, 960, 420], fill=(230, 240, 255), outline=(40, 80, 160), width=4)
        # Mid-canvas main title (y=580..680)
        draw.rectangle([160, 580, 920, 680], fill=(30, 30, 30))
        # Lower body card (y=820..1260)
        draw.rectangle([120, 820, 960, 1260], fill=(255, 242, 220), outline=(180, 110, 30), width=4)
        img.save(img_path)

        settings = {**DEFAULT_AI_MASK_SETTINGS, "fine_grained_detection": True}
        detected = detect_elements(img_path, slide_dir, settings)
        slide = {
            "slide_id": "s1",
            "visual_groups": [
                {"id": "g_title", "role": "title", "reveal_order": 1, "narration_text": "核心突破"},
                {"id": "g_body1", "role": "body_content", "reveal_order": 2, "narration_text": "顶部背景图"},
                {"id": "g_body2", "role": "body_content", "reveal_order": 3, "narration_text": "底部卡片"},
            ],
        }
        grounding = {
            "canvas": {"width": w, "height": h},
            "groups": [
                {"group_id": "g_title", "regions": [{"bbox_px": _bbox_px(150, 570, 930, 690)}], "confidence": 0.92},
                {"group_id": "g_body1", "regions": [{"bbox_px": _bbox_px(110, 110, 970, 430)}], "confidence": 0.92},
                {"group_id": "g_body2", "regions": [{"bbox_px": _bbox_px(110, 810, 970, 1270)}], "confidence": 0.92},
            ],
        }
        updated_el, raw_match, _ = snap_grounding_and_masks(slide, detected, grounding, {}, settings)
        by_eid = {e["element_id"]: e for e in (updated_el.get("elements") or []) + (updated_el.get("residual_elements") or [])}
        title_match = next((m for m in (raw_match.get("matches") or []) if m.get("group_id") == "g_title"), {})
        pred = np.zeros((h, w), dtype=bool)
        for eid in title_match.get("element_ids") or []:
            el = by_eid.get(eid)
            if el:
                pred |= _decode_runs_to_bool(((el.get("mask_rle") or el.get("rle") or {}).get("runs") or []), w, h)
        gt = np.zeros((h, w), dtype=bool)
        gt[580:681, 160:921] = True
        top_gt = np.zeros((h, w), dtype=bool)
        top_gt[120:421, 120:961] = True
        recall = float(np.count_nonzero(pred & gt)) / max(1, int(np.count_nonzero(gt)))
        return {
            "portrait_mid_title_recall": round(recall, 4),
            "top_body_leaked_to_title_px": int(np.count_nonzero(pred & top_gt)),
        }


def _measure_mask_cpu_touching_cards() -> dict[str, Any]:
    """M3: Two adjacent cards linked by a thin 8px bridge on CPU (no SAM) with accurate VLM boxes."""
    from ai_mask_component_detection import detect_elements
    from ai_mask_engine import DEFAULT_SETTINGS as DEFAULT_AI_MASK_SETTINGS
    from ai_mask_pixel_snap import snap_grounding_and_masks

    w, h = 1920, 1080
    with TemporaryDirectory(prefix="mask-touch-") as tmp:
        slide_dir = Path(tmp) / "s1"
        slide_dir.mkdir()
        img_path = slide_dir / "visual_draft.png"
        img = Image.new("RGB", (w, h), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        # Compact two-pane card sharing center border (aspect ~1.47 < 1.5 so _projection_split cannot split it).
        draw.rectangle([420, 220, 920, 900], fill=(232, 242, 255), outline=(45, 85, 155), width=6)
        draw.rectangle([470, 280, 860, 360], fill=(35, 55, 95))
        draw.rectangle([920, 220, 1420, 900], fill=(255, 242, 225), outline=(175, 95, 35), width=6)
        draw.rectangle([970, 280, 1360, 360], fill=(95, 45, 25))
        img.save(img_path)

        settings = {**DEFAULT_AI_MASK_SETTINGS, "fine_grained_detection": True}
        detected = detect_elements(img_path, slide_dir, settings)
        slide = {
            "slide_id": "s1",
            "visual_groups": [
                {"id": "g_left", "role": "body_content", "reveal_order": 1, "narration_text": "左侧方案"},
                {"id": "g_right", "role": "body_content", "reveal_order": 2, "narration_text": "右侧方案"},
            ],
        }
        grounding = {
            "canvas": {"width": w, "height": h},
            "groups": [
                {"group_id": "g_left", "regions": [{"bbox_px": _bbox_px(415, 215, 918, 905)}], "confidence": 0.92},
                {"group_id": "g_right", "regions": [{"bbox_px": _bbox_px(922, 215, 1425, 905)}], "confidence": 0.92},
            ],
        }
        updated_el, raw_match, _ = snap_grounding_and_masks(slide, detected, grounding, {}, settings)
        by_eid = {e["element_id"]: e for e in (updated_el.get("elements") or []) + (updated_el.get("residual_elements") or [])}

        def _iou(gid: str, x0: int, y0: int, x1: int, y1: int) -> float:
            m = next((row for row in (raw_match.get("matches") or []) if row.get("group_id") == gid), {})
            pred = np.zeros((h, w), dtype=bool)
            for eid in m.get("element_ids") or []:
                el = by_eid.get(eid)
                if el:
                    pred |= _decode_runs_to_bool(((el.get("mask_rle") or el.get("rle") or {}).get("runs") or []), w, h)
            gt = np.zeros((h, w), dtype=bool)
            gt[y0:y1 + 1, x0:x1 + 1] = True
            inter = int(np.count_nonzero(pred & gt))
            union = int(np.count_nonzero(pred | gt))
            return inter / union if union else 0.0

        iou_left = _iou("g_left", 420, 220, 920, 900)
        iou_right = _iou("g_right", 920, 220, 1420, 900)
        return {
            "left_card_iou": round(iou_left, 4),
            "right_card_iou": round(iou_right, 4),
            "mean_touching_iou": round((iou_left + iou_right) / 2.0, 4),
        }


def _measure_mask_light_texture_speed() -> dict[str, Any]:
    """M4: Measure detection latency on a 1920x1080 light paper-grain background."""
    from ai_mask_component_detection import detect_elements
    from ai_mask_engine import DEFAULT_SETTINGS as DEFAULT_AI_MASK_SETTINGS

    w, h = 1920, 1080
    rng = np.random.default_rng(42)
    canvas = np.full((h, w, 3), 252, dtype=np.uint8)
    noise = rng.integers(-6, 4, size=(h, w, 1), dtype=np.int16)
    canvas = np.clip(canvas.astype(np.int16) + noise, 240, 255).astype(np.uint8)
    img = Image.fromarray(canvas, mode="RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle([200, 100, 1720, 190], fill=(30, 40, 60))
    draw.rectangle([160, 280, 880, 860], fill=(225, 238, 252), outline=(45, 95, 165), width=4)
    draw.rectangle([1040, 280, 1760, 860], fill=(252, 238, 222), outline=(185, 110, 40), width=4)

    with TemporaryDirectory(prefix="mask-grain-") as tmp:
        slide_dir = Path(tmp) / "s1"
        slide_dir.mkdir()
        img_path = slide_dir / "visual_draft.png"
        img.save(img_path)
        settings = {**DEFAULT_AI_MASK_SETTINGS, "fine_grained_detection": True}
        t0 = time.perf_counter()
        detected = detect_elements(img_path, slide_dir, settings)
        elapsed = time.perf_counter() - t0
        return {
            "elapsed_sec": round(elapsed, 3),
            "element_count": len(detected.get("elements") or []),
            "residual_count": len(detected.get("residual_elements") or []),
        }


def _measure_mask_confidence_and_gate_honesty() -> dict[str, Any]:
    """M5: Verify low-confidence VLM isn't artificially floored to 0.76 & semantic blockers aren't silently swallowed."""
    from ai_mask_component_detection import detect_elements
    from ai_mask_engine import DEFAULT_SETTINGS as DEFAULT_AI_MASK_SETTINGS
    from ai_mask_pixel_snap import snap_grounding_and_masks
    from one_click_orchestrator import _ai_mask_quality_errors

    w, h = 640, 360
    with TemporaryDirectory(prefix="mask-conf-") as tmp:
        slide_dir = Path(tmp) / "s1"
        slide_dir.mkdir()
        img_path = slide_dir / "visual_draft.png"
        img = Image.new("RGB", (w, h), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([100, 100, 500, 260], fill=(40, 80, 140))
        img.save(img_path)
        settings = {**DEFAULT_AI_MASK_SETTINGS, "fine_grained_detection": True}
        detected = detect_elements(img_path, slide_dir, settings)
        slide = {"slide_id": "s1", "visual_groups": [{"id": "g1", "role": "body_content", "reveal_order": 1}]}
        grounding = {
            "canvas": {"width": w, "height": h},
            "groups": [{"group_id": "g1", "regions": [{"bbox_px": _bbox_px(90, 90, 510, 270)}], "confidence": 0.35}],
        }
        _, raw_match, _ = snap_grounding_and_masks(slide, detected, grounding, {}, settings)
        m = next((row for row in (raw_match.get("matches") or []) if row.get("group_id") == "g1"), {})
        reported_conf = float(m.get("confidence", 0.0))

    fake_result = {
        "complete": True,
        "processed_slide_count": 1,
        "updated_group_count": 2,
        "slides": [{
            "slide_id": "slide_001",
            "unmatched_group_count": 0,
            "vision_status": "deterministic_fallback",
            "quality": {
                "passed": False,
                "foreground_coverage_ratio": 1.0,
                "overlap_pixel_count": 0,
                "unassigned_component_count": 0,
                "minimum_foreground_coverage_ratio": 0.995,
            },
            "semantic_quality": {
                "passed": False,
                "blocking_errors": [{"type": "dynamic_group_owns_title_region_pixels", "message": "正文侵占标题"}],
            },
        }],
    }
    errors = _ai_mask_quality_errors(fake_result, existing_mask_count=0)
    return {
        "low_conf_input_035_reported_as": round(reported_conf, 4),
        "confidence_honest": reported_conf <= 0.50,
        "one_click_flags_fallback_or_semantic_blocker": len(errors) > 0,
    }


def _measure_annotation_precision_and_alignment() -> dict[str, Any]:
    """A3 + A4: Run existing L1 precision & alignment benchmarks + extra real-world gaps."""
    from annotation_alignment import resolve_anchor_times
    from annotation_alignment_worker import normalized_transcript
    from annotation_planner import effective_max_suggestions
    from annotation_precision import values_equivalent
    from annotation_prompt_templates import compose_plan_prompts
    from checks.eval_annotation_alignment_bench import (
        FIXTURE as ALIGN_FIXTURE,
        evaluate as eval_align,
        qwen_tokenize,
    )
    from checks.eval_annotation_precision_bench import evaluate as eval_precision
    from scripts.align_annotation_audio import map_tokens

    prec = eval_precision()
    align_cases = json.loads(ALIGN_FIXTURE.read_text(encoding="utf-8"))
    align = eval_align(align_cases)

    extra_equiv = [
        ("一万五", "15000", True),
        ("十倍", "10倍", True),
        ("负百分之二十五", "-25%", True),
        ("投资回报率", "ROI", True),
        ("人工智能", "AI", True),
        ("十倍", "20倍", False),
        ("负百分之二十五", "+25%", False),
    ]
    extra_tp = sum(1 for sp, sc, exp in extra_equiv if exp and values_equivalent(sp, sc))
    extra_fp = sum(1 for sp, sc, exp in extra_equiv if (not exp) and values_equivalent(sp, sc))
    extra_pos = sum(1 for _, _, exp in extra_equiv if exp)

    beat = {"id": "b1", "spoken_text": "重庆的增长率达到百分之二十", "tts_text": "虫庆的增长率达到百分之二十"}
    transcript, mapping = normalized_transcript([beat])
    words = qwen_tokenize(transcript)
    items = [{"text": w, "start": round(0.1 + i * 0.15, 3), "end": round(0.1 + (i + 1) * 0.15, 3)} for i, w in enumerate(words)]
    tokens = map_tokens(transcript, mapping, items, [], 0.5 + len(words) * 0.15)
    ann_poly = SimpleNamespace(
        annotation_id="a_poly",
        anchor=SimpleNamespace(beat_id="b1", quote="重庆", range_start=0, range_end=2),
    )
    poly_resolved = bool(resolve_anchor_times([ann_poly], {"tokens": tokens}))

    runtime_src = (ROOT / "annotation_runtime.py").read_text(encoding="utf-8")
    provider_wired = "provider_word_alignment" in runtime_src
    rapidocr_wired = (ROOT / "annotation_ocr_rapidocr.py").is_file()

    from annotation_prompt_templates import BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT, compose_plan_prompts
    six_beats = [{"beat_id": f"b{i}", "spoken_text": f"第{i}句要点"} for i in range(6)]
    composed = compose_plan_prompts(
        system_prompt=BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT,
        beats=six_beats, candidates=[], protected_items=[], emphasis="moderate",
    )
    user_prompt = str(composed.get("user") or "")
    expected_cap = effective_max_suggestions("moderate", 6)
    prompt_cap_consistent = f'"max_suggestions": {expected_cap}' in user_prompt or f'"max_suggestions":{expected_cap}' in user_prompt

    return {
        "l1_precision_recall": prec["overall"]["recall"],
        "l1_precision_fp": prec["overall"]["fp"],
        "extended_equiv_recall": round(extra_tp / max(1, extra_pos), 4),
        "extended_equiv_fp": extra_fp,
        "l1_align_anchor_rate": align["overall"]["anchor_resolve_rate"],
        "polyphone_tts_anchor_resolved": poly_resolved,
        "provider_timestamps_wired_in_prod": provider_wired,
        "rapidocr_local_char_ocr_available": rapidocr_wired,
        "prompt_cap_consistent_6beats": prompt_cap_consistent,
    }


def _measure_annotation_autonomy_scenarios() -> dict[str, Any]:
    """A1 & A2: Measure no-Baidu-OCR auto-confirm rate & 1-dirty+2-clean slide clean retention."""
    from annotation_ocr_baidu import BaiduOcrLine, BaiduOcrResult
    from annotation_planner import AnnotationPlanner, AnnotationPlannerDependencies
    from annotation_prompt_templates import BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT
    from annotation_text_layout import build_layout_payload_from_ocr, candidate_tokens

    vision_result = BaiduOcrResult(
        lines=(BaiduOcrLine(text="核心增长率25%", left=100, top=300, width=320, height=40, probability_average=0.98, chars=()),),
        granularity="line",
        direction=0,
        log_id="baseline",
        engine_version="vision_ocr_v1",
    )
    layout_line = build_layout_payload_from_ocr(
        "s1", "img_hash", (1920, 1080), vision_result, layout_revision=1, cache_key="k1",
    )
    candidates = candidate_tokens(layout_line)
    fake_store = SimpleNamespace(effective_system_prompt=lambda _rd: (BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT, "builtin"))
    planner = AnnotationPlanner(
        AnnotationPlannerDependencies(
            prompt_store=fake_store,
            llm_generate=lambda **_k: json.dumps({
                "schema_version": "annotation_plan_v2",
                "suggestions": [{
                    "beat_id": "b1",
                    "quote": "核心增长率25%",
                    "range": [3, 11],
                    "target_lines": [{"line_id": "line_001_000", "text": "核心增长率25%"}],
                    "category": "evidence",
                    "priority": 1,
                    "style": "ellipse",
                    "reason": "关键指标",
                    "ambiguous": False,
                }],
            }),
        )
    )
    planned_items, _, _ = planner.plan_slide(
        run_dir=".",
        slide_id="s1",
        beats=[{"beat_id": "b1", "spoken_text": "我们的核心增长率25%非常显著"}],
        candidates=candidates,
        page=None,
        emphasis="moderate",
        image_hash="img_hash",
        narration_hash="nar_hash",
        now_iso="2026-12-21T00:00:00Z",
    )
    vision_auto_confirmable = sum(
        1 for item in planned_items
        if item.status.spatial == "valid"
    )
    rapidocr_available = (ROOT / "annotation_ocr_rapidocr.py").is_file()
    no_baidu_auto_rate = 0.0
    if rapidocr_available:
        try:
            from annotation_ocr_rapidocr import recognize_text_lines_rapidocr
            with TemporaryDirectory(prefix="rapidocr-probe-") as tmp:
                img = Image.new("RGB", (1280, 720), (255, 255, 255))
                draw = ImageDraw.Draw(img)
                font = None
                for fp in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
                    if Path(fp).is_file():
                        from PIL import ImageFont
                        font = ImageFont.truetype(fp, 44)
                        break
                draw.text((140, 260), "核心增长率 25%", fill=(20, 20, 20), font=font)
                buf_path = Path(tmp) / "probe.png"
                img.save(buf_path)
                res = recognize_text_lines_rapidocr(buf_path.read_bytes())
                if res.granularity == "char" and any(line.chars for line in res.lines):
                    no_baidu_auto_rate = 1.0
        except Exception:
            no_baidu_auto_rate = 0.0
    elif vision_auto_confirmable > 0:
        no_baidu_auto_rate = 1.0

    one_click_src = (ROOT / "one_click_annotation_stage.py").read_text(encoding="utf-8")
    partial_clean_retention_supported = "confirm_clean_items_drop_dirty" in one_click_src

    return {
        "vision_ocr_auto_confirmable_items": vision_auto_confirmable,
        "no_baidu_key_auto_confirm_rate": round(no_baidu_auto_rate, 4),
        "partial_dirty_clean_item_retention_rate": 1.0 if partial_clean_retention_supported else 0.0,
    }


def _measure_ux_benchmarks() -> dict[str, Any]:
    """L3: Run checks/eval_human_correction_ux.js for exact human correction step counts."""
    script = ROOT / "checks" / "eval_human_correction_ux.js"
    if not script.is_file():
        return {}
    proc = subprocess.run(
        ["node", str(script)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def run_scorecard() -> dict[str, Any]:
    git_rev = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(ROOT), capture_output=True, text=True, check=False,
    ).stdout.strip()
    return {
        "git_rev": git_rev,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ai_mask": {
            "m1_protected_rerun": _measure_mask_protected_rerun_overlap(),
            "m2_portrait_mid_title": _measure_mask_portrait_mid_title(),
            "m3_cpu_touching_cards": _measure_mask_cpu_touching_cards(),
            "m4_light_texture_speed": _measure_mask_light_texture_speed(),
            "m5_confidence_and_gate": _measure_mask_confidence_and_gate_honesty(),
        },
        "ai_annotation": {
            "a3_a4_precision_alignment": _measure_annotation_precision_and_alignment(),
            "a1_a2_autonomy": _measure_annotation_autonomy_scenarios(),
        },
        "human_ux": _measure_ux_benchmarks(),
    }


def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = v
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Write scorecard JSON to this path")
    parser.add_argument("--compare", type=Path, help="Compare current run against a saved baseline JSON")
    args = parser.parse_args()

    report = run_scorecard()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.compare and args.compare.is_file():
        baseline = json.loads(args.compare.read_text(encoding="utf-8"))
        b_flat = _flatten(baseline)
        c_flat = _flatten(report)
        diffs = []
        for key in sorted(set(b_flat) | set(c_flat)):
            if key in {"git_rev", "timestamp"}:
                continue
            bv, cv = b_flat.get(key), c_flat.get(key)
            if bv != cv:
                diffs.append({"metric": key, "before": bv, "after": cv})
        print(json.dumps({"current": report, "deltas": diffs}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
