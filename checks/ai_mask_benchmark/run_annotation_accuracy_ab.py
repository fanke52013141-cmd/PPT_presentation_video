#!/usr/bin/env python3
"""Isolated Before/After A/B Benchmark for Step 6 Annotation Accuracy.

Measures 3 real accuracy dimensions on 5 real slides across 2 real projects:
1. Spatial accuracy: title false-highlight rate, wrong/future visual-group highlight rate,
   and beat-to-mask-group alignment rate.
2. Recall / anchor accuracy: quote_mismatch drop count when quote exists in spoken_text.
3. Geometric tightness: wasted whitespace ratio & vertical padding excess inside OCR
   polygons vs actual rendered glyph ink pixels.

Safety guarantee:
- Reads settings & source files read-only BEFORE isolating PPT_STUDIO_DB_PATH & PPT_STUDIO_RUNS_DIR.
- Caches Baidu OCR text_layout.json and AI Mask reveal_manifest.json in outputs/ so Before
  and After arms run on 100% identical OCR + Mask inputs.
- Never writes to real data/projects.db or runs/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[2]
REAL_DB_PATH = ROOT / "data" / "projects.db"
REAL_RUNS_DIR = ROOT / "runs"
OUT_DIR = ROOT / "outputs" / "ab_vlm_sam3_20261201" / "annotation_ab"
CACHE_DIR = OUT_DIR / "cache"

TARGETS: Tuple[Tuple[str, str], ...] = (
    ("03dcaa6c_210217", "slide_001"),
    ("03dcaa6c_210217", "slide_003"),
    ("5841d4aa_220036", "slide_002"),
    ("5841d4aa_220036", "slide_003"),
    ("5841d4aa_220036", "slide_005"),
)


def _read_settings_readonly() -> Dict[str, str]:
    uri = f"file:{REAL_DB_PATH.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return {
            str(k): str(v)
            for k, v in conn.execute("SELECT key, value FROM settings").fetchall()
            if v is not None
        }
    finally:
        conn.close()


def _decode_rle_mask(group: Dict[str, Any], w: int, h: int) -> np.ndarray:
    mask = np.zeros((h, w), dtype=bool)
    rle = ((group.get("manual_mask") or {}).get("rle") or {})
    for run in (rle.get("runs") or []):
        if len(run) == 3:
            y, x0, x1 = int(run[0]), int(run[1]), int(run[2])
            if 0 <= y < h:
                xa = max(0, min(w, x0))
                xb = max(0, min(w, x1 + 1))
                if xb > xa:
                    mask[y, xa:xb] = True
    return mask


def _poly_bbox(poly: Any) -> Optional[Tuple[int, int, int, int]]:
    if not poly or len(poly) < 3:
        return None
    xs = [int(round(p[0])) for p in poly]
    ys = [int(round(p[1])) for p in poly]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _ink_tight_stats(rgb: np.ndarray, polygons: Sequence[Any]) -> Tuple[float, float]:
    """Measure wasted whitespace ratio & excess vertical px inside polygons vs tight glyph ink."""
    h, w, _ = rgb.shape
    waste_ratios: List[float] = []
    v_excess_list: List[float] = []
    for poly in polygons:
        box = _poly_bbox(poly)
        if not box:
            continue
        x0, y0, x1, y1 = max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3])
        if x1 - x0 < 3 or y1 - y0 < 3:
            continue
        crop = rgb[y0:y1, x0:x1]
        # Background estimate from outer 1px border of the crop
        border = np.concatenate(
            [crop[0, :], crop[-1, :], crop[:, 0], crop[:, -1]], axis=0
        )
        bg = np.median(border, axis=0)
        diff = np.max(np.abs(crop.astype(np.int16) - bg.astype(np.int16)), axis=2)
        ink = (crop.min(axis=2) < 235) & (diff > 22)
        if not np.any(ink):
            # Fallback for light text on dark banner
            ink = diff > 25
        ys, xs = np.nonzero(ink)
        if ys.size < 4:
            continue
        ix0, ix1 = int(xs.min()), int(xs.max()) + 1
        iy0, iy1 = int(ys.min()), int(ys.max()) + 1
        orig_area = float((x1 - x0) * (y1 - y0))
        tight_area = float((ix1 - ix0) * (iy1 - iy0))
        waste_ratios.append(max(0.0, 1.0 - tight_area / max(1.0, orig_area)))
        v_excess_list.append(float((y1 - y0) - (iy1 - iy0)))
    if not waste_ratios:
        return 0.0, 0.0
    return round(float(np.mean(waste_ratios)), 4), round(float(np.mean(v_excess_list)), 2)


def _ensure_cached_inputs(
    *,
    real_settings: Dict[str, str],
    temp_runs: Path,
    server_mod: Any,
    database_mod: Any,
    ai_mask_svc: Any,
) -> Dict[Tuple[str, str], Dict[str, Path]]:
    """Cache real Baidu OCR text_layout.json and real AI Mask reveal_manifest.json once."""
    from annotation_ocr_baidu import BaiduOcrEngineConfig, recognize_text_lines
    from annotation_text_layout import build_layout_payload_from_ocr

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ocr_cfg = BaiduOcrEngineConfig(
        api_key=real_settings.get("annotation_ocr_baidu_api_key", ""),
        secret_key=real_settings.get("annotation_ocr_baidu_secret_key", ""),
    )

    cached: Dict[Tuple[str, str], Dict[str, Path]] = {}
    db = database_mod.SessionLocal()
    try:
        for pid, sid in TARGETS:
            cdir = CACHE_DIR / f"{pid}_{sid}"
            cdir.mkdir(parents=True, exist_ok=True)
            src_rdir = REAL_RUNS_DIR / pid
            src_png = src_rdir / "slides" / sid / "visual_draft.png"
            dst_png = cdir / "visual_draft.png"
            if not dst_png.exists():
                shutil.copy2(src_png, dst_png)

            # 1. text_layout.json
            layout_path = cdir / "text_layout.json"
            if not layout_path.exists():
                existing_layout = src_rdir / "slides" / sid / "text_layout.json"
                if existing_layout.exists():
                    shutil.copy2(existing_layout, layout_path)
                    print(f"[CACHE] {pid}/{sid}: copied existing real text_layout.json")
                else:
                    img_bytes = dst_png.read_bytes()
                    img_hash = hashlib.sha256(img_bytes).hexdigest()
                    print(f"[CACHE] {pid}/{sid}: calling Baidu OCR...")
                    ocr_res = recognize_text_lines(img_bytes, ocr_cfg)
                    layout = build_layout_payload_from_ocr(
                        slide_id=sid,
                        image_hash=img_hash,
                        image_size=(1920, 1080),
                        ocr_result=ocr_res,
                        layout_revision=1,
                        cache_key=img_hash,
                    )
                    layout_path.write_text(json.dumps(layout, ensure_ascii=False, indent=2), encoding="utf-8")
                    print(f"[CACHE] {pid}/{sid}: OCR lines={len(layout.get('lines') or [])}")

            # 2. reveal_manifest.json (single-slide AI Mask ground truth)
            manifest_path = cdir / "reveal_manifest.json"
            if not manifest_path.exists():
                print(f"[CACHE] {pid}/{sid}: running production AI Mask once...")
                tmp_pid = f"ann_cache_{pid}_{sid}"
                run_dir = temp_runs / tmp_pid
                (run_dir / "planning").mkdir(parents=True, exist_ok=True)
                (run_dir / "slides" / sid).mkdir(parents=True, exist_ok=True)
                orig_vc = json.loads((src_rdir / "planning" / "visual_contract.json").read_text(encoding="utf-8-sig"))
                orig_slide = next(s for s in orig_vc["slides"] if s["slide_id"] == sid)
                vc_single = dict(orig_vc)
                vc_single["slides"] = [orig_slide]
                (run_dir / "planning" / "visual_contract.json").write_text(
                    json.dumps(vc_single, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                for fn in ("canvas_profile.json", "project_profile.json"):
                    sf = src_rdir / "planning" / fn
                    if sf.exists():
                        shutil.copy2(sf, run_dir / "planning" / fn)
                for fn in ("visual_draft.png", "visual_draft.raw.png", "visual_draft.raw.sha256"):
                    sf = src_rdir / "slides" / sid / fn
                    if sf.exists():
                        shutil.copy2(sf, run_dir / "slides" / sid / fn)
                proj = database_mod.Project(id=tmp_pid, name=tmp_pid, run_dir=str(run_dir), mask_enabled=1)
                db.add(proj)
                db.commit()
                subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "write_reveal_manifest_template.py"), "--run-dir", str(run_dir)],
                    check=True, capture_output=True, text=True, encoding="utf-8", timeout=120,
                )
                server_mod.sync_reveal_manifest_to_contract(proj)
                ai_mask_svc.annotate_project(proj, {"slide_ids": [sid], "force_redetect": True})
                shutil.copy2(run_dir / "reveal_manifest.json", manifest_path)
                print(f"[CACHE] {pid}/{sid}: cached reveal_manifest.json")

            cached[(pid, sid)] = {
                "png": dst_png,
                "layout": layout_path,
                "manifest": manifest_path,
            }
    finally:
        db.close()
    return cached


def _render_annotation_overlay(
    image_path: Path,
    items: List[Any],
    out_path: Path,
) -> None:
    base = Image.open(image_path).convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    colors = [
        (246, 206, 70, 110),
        (59, 130, 246, 110),
        (16, 185, 129, 110),
    ]
    borders = [
        (217, 119, 6, 255),
        (37, 99, 235, 255),
        (5, 150, 105, 255),
    ]
    for idx, item in enumerate(items):
        fill = colors[idx % len(colors)]
        border = borders[idx % len(borders)]
        for poly in item.target.polygons:
            pts = [(int(round(p[0])), int(round(p[1]))) for p in poly]
            if len(pts) >= 3:
                draw.polygon(pts, fill=fill, outline=border)
        # Union bounding box for clarity
        all_pts = [p for poly in item.target.polygons for p in poly]
        if all_pts:
            xs = [p[0] for p in all_pts]
            ys = [p[1] for p in all_pts]
            draw.rectangle([min(xs) - 2, min(ys) - 2, max(xs) + 2, max(ys) + 2], outline=border, width=3)
    merged = Image.alpha_composite(base, overlay).convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    merged.save(out_path)


def _audit_annotation_items(
    *,
    image_path: Path,
    manifest_path: Path,
    slide_id: str,
    contract_slide: Dict[str, Any],
    items: List[Any],
    raw_suggestions: List[Dict[str, Any]],
    issues: List[Any],
    beats: List[Dict[str, Any]],
) -> Dict[str, Any]:
    rgb = np.asarray(Image.open(image_path).convert("RGB"))
    h, w, _ = rgb.shape

    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    mslide = next((s for s in manifest.get("slides", []) if s.get("slide_id") == slide_id), {})
    groups = mslide.get("groups") or []
    group_masks = {str(g["id"]): _decode_rle_mask(g, w, h) for g in groups if g.get("id")}
    group_roles = {str(g["id"]): str(g.get("role") or "").lower() for g in groups if g.get("id")}

    # Beat -> group_id & reveal_order from visual_contract
    beat_to_group: Dict[str, str] = {}
    group_order: Dict[str, int] = {}
    for idx, b in enumerate(contract_slide.get("narration_beats") or []):
        bid = str(b.get("id") or "")
        gid = str(b.get("group_id") or "")
        if bid and gid:
            beat_to_group[bid] = gid
            group_order.setdefault(gid, idx)
    beat_text_map = {str(b["beat_id"]): str(b["spoken_text"]) for b in beats}

    # Count how many quote_mismatch issues had a quote that actually exists in spoken_text!
    recoverable_quote_mismatch = 0
    for issue in issues:
        if getattr(issue, "code", "") == "quote_mismatch":
            m = re.match(r"suggestions\[(\d+)\]", str(getattr(issue, "path", "")))
            if m:
                si = int(m.group(1))
                if 0 <= si < len(raw_suggestions):
                    sug = raw_suggestions[si]
                    spoken = beat_text_map.get(str(sug.get("beat_id") or ""), "")
                    q = str(sug.get("quote") or "")
                    if q and q in spoken:
                        recoverable_quote_mismatch += 1

    title_false_hits = 0
    future_or_wrong_group_hits = 0
    same_or_revealed_body_hits = 0
    waste_ratios: List[float] = []
    v_excess_vals: List[float] = []
    item_details: List[Dict[str, Any]] = []

    for item in items:
        bid = item.anchor.beat_id if item.anchor else ""
        beat_gid = beat_to_group.get(bid, "")
        beat_role = group_roles.get(beat_gid, "")
        beat_ord = group_order.get(beat_gid, 999)

        # Determine which mask group owns the majority of pixels inside item.target.polygons
        scores: Dict[str, int] = {}
        for poly in item.target.polygons:
            box = _poly_bbox(poly)
            if not box:
                continue
            x0, y0, x1, y1 = max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3])
            for gid, gm in group_masks.items():
                px = int(gm[y0:y1, x0:x1].sum())
                if px > 0:
                    scores[gid] = scores.get(gid, 0) + px
        owner_gid = max(scores, key=scores.get) if scores else ""
        owner_role = group_roles.get(owner_gid, "")
        owner_ord = group_order.get(owner_gid, -1)

        is_title_false = (owner_role == "title" and beat_role != "title")
        is_future_or_wrong = False
        if beat_gid and owner_gid and owner_role != "title":
            if owner_ord > beat_ord:
                is_future_or_wrong = True
            elif beat_role != "title" and owner_gid != beat_gid and owner_ord != beat_ord:
                is_future_or_wrong = True

        if is_title_false:
            title_false_hits += 1
        elif is_future_or_wrong:
            future_or_wrong_group_hits += 1
        else:
            same_or_revealed_body_hits += 1

        wr, ve = _ink_tight_stats(rgb, item.target.polygons)
        waste_ratios.append(wr)
        v_excess_vals.append(ve)
        item_details.append(
            {
                "beat_id": bid,
                "beat_group": beat_gid,
                "owner_group": owner_gid,
                "owner_role": owner_role,
                "quote": item.anchor.quote if item.anchor else "",
                "screen_quote": item.target.quote,
                "is_title_false": is_title_false,
                "is_future_or_wrong_group": is_future_or_wrong,
                "whitespace_waste_ratio": wr,
                "vertical_excess_px": ve,
            }
        )

    return {
        "raw_suggestions": len(raw_suggestions),
        "accepted_items": len(items),
        "issue_codes": [getattr(i, "code", str(i)) for i in issues],
        "recoverable_quote_mismatch_drops": recoverable_quote_mismatch,
        "title_false_annotations": title_false_hits,
        "wrong_or_future_group_annotations": future_or_wrong_group_hits,
        "spatially_accurate_annotations": same_or_revealed_body_hits,
        "avg_whitespace_waste_ratio": round(float(np.mean(waste_ratios)), 4) if waste_ratios else 0.0,
        "avg_vertical_excess_px": round(float(np.mean(v_excess_vals)), 2) if v_excess_vals else 0.0,
        "items": item_details,
    }


def run_arm(arm: str) -> Path:
    real_settings = _read_settings_readonly()
    temp_dir = Path(tempfile.mkdtemp(prefix=f"ann_ab_{arm}_"))
    temp_db = temp_dir / "isolated.db"
    temp_runs = temp_dir / "runs"
    temp_runs.mkdir(parents=True, exist_ok=True)
    os.environ["PPT_STUDIO_DB_PATH"] = str(temp_db)
    os.environ["PPT_STUDIO_RUNS_DIR"] = str(temp_runs)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    try:
        import server
        import database
        import config_store
        from ai_mask_service import get_ai_mask_task_service
        from annotation_planner import AnnotationPlanner, AnnotationPlannerDependencies
        from annotation_prompt_templates import AnnotationPromptStore
        from annotation_text_layout import candidate_tokens
        from openai import OpenAI
        from llm_provider_options import non_thinking_vendor_options

        config_store.update_settings(real_settings)
        ai_mask_svc = get_ai_mask_task_service()

        cached = _ensure_cached_inputs(
            real_settings=real_settings,
            temp_runs=temp_runs,
            server_mod=server,
            database_mod=database,
            ai_mask_svc=ai_mask_svc,
        )

        llm_api_key = real_settings.get("llm_api_key", "")
        llm_base_url = real_settings.get("llm_base_url") or None
        llm_model = real_settings.get("llm_model", "doubao-seed-2-1-turbo-260628")

        def _llm_generate(*, system_prompt: str, user_prompt: str, **_kwargs: Any) -> Dict[str, Any]:
            client = OpenAI(api_key=llm_api_key, base_url=llm_base_url, timeout=120.0, max_retries=0)
            vendor_opts = non_thinking_vendor_options(llm_model, llm_base_url)
            try:
                resp = client.chat.completions.create(
                    model=llm_model,
                    temperature=0.2,
                    max_tokens=2048,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    **vendor_opts,
                )
                raw = (resp.choices[0].message.content or "").strip()
                if raw.startswith("```"):
                    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
                    raw = re.sub(r"\s*```$", "", raw)
                return json.loads(raw)
            finally:
                client.close()

        prompt_store = AnnotationPromptStore(
            read_json_file=lambda _p: None,
            write_json_atomic=lambda _p, _d: None,
            prompts_path_for=lambda rd: str(Path(rd) / "planning" / "annotation_prompts.json"),
        )
        planner = AnnotationPlanner(
            AnnotationPlannerDependencies(prompt_store=prompt_store, llm_generate=_llm_generate)
        )

        # Optional spatial enrichment helper (present in After arm)
        enrich_fn = None
        try:
            from annotation_spatial import enrich_candidates_with_mask_groups
            enrich_fn = enrich_candidates_with_mask_groups
        except ImportError:
            enrich_fn = None

        slide_results: List[Dict[str, Any]] = []
        total_sec = 0.0
        for pid, sid in TARGETS:
            c = cached[(pid, sid)]
            # Build an isolated single-slide run_dir with visual_draft.png + reveal_manifest.json + visual_contract.json
            run_dir = temp_runs / f"plan_{arm}_{pid}_{sid}"
            (run_dir / "slides" / sid).mkdir(parents=True, exist_ok=True)
            (run_dir / "planning").mkdir(parents=True, exist_ok=True)
            shutil.copy2(c["png"], run_dir / "slides" / sid / "visual_draft.png")
            shutil.copy2(c["manifest"], run_dir / "reveal_manifest.json")
            src_vc = json.loads((REAL_RUNS_DIR / pid / "planning" / "visual_contract.json").read_text(encoding="utf-8-sig"))
            contract_slide = next(s for s in src_vc["slides"] if s["slide_id"] == sid)
            vc_single = dict(src_vc)
            vc_single["slides"] = [contract_slide]
            (run_dir / "planning" / "visual_contract.json").write_text(
                json.dumps(vc_single, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            layout = json.loads(c["layout"].read_text(encoding="utf-8-sig"))
            candidates = candidate_tokens(layout)
            beats = [
                {
                    "beat_id": str(b.get("id")),
                    "spoken_text": str(b.get("spoken_text") or ""),
                    **({"group_id": str(b.get("group_id"))} if b.get("group_id") else {}),
                }
                for b in (contract_slide.get("narration_beats") or [])
            ]
            if enrich_fn is not None:
                beats, candidates = enrich_fn(str(run_dir), sid, candidates, beats)

            t0 = time.monotonic()
            items, snapshot, issues = planner.plan_slide(
                str(run_dir),
                sid,
                beats,
                candidates,
                None,
                emphasis="strong",
                image_hash="h" * 64,
                narration_hash="n" * 64,
                now_iso="2026-12-02T00:00:00",
            )
            elapsed = round(time.monotonic() - t0, 2)
            total_sec += elapsed
            raw_sugs = snapshot.get("suggestions") if isinstance(snapshot.get("suggestions"), list) else []

            _render_annotation_overlay(
                c["png"],
                items,
                OUT_DIR / f"{pid}_{sid}_{arm}_ann.png",
            )
            audit = _audit_annotation_items(
                image_path=c["png"],
                manifest_path=c["manifest"],
                slide_id=sid,
                contract_slide=contract_slide,
                items=items,
                raw_suggestions=raw_sugs,
                issues=issues,
                beats=beats,
            )
            audit["project_id"] = pid
            audit["slide_id"] = sid
            audit["elapsed_sec"] = elapsed
            slide_results.append(audit)
            print(
                f"[{arm}] {pid}/{sid}: raw={audit['raw_suggestions']} acc={audit['accepted_items']} "
                f"title_err={audit['title_false_annotations']} grp_err={audit['wrong_or_future_group_annotations']} "
                f"quote_drop={audit['recoverable_quote_mismatch_drops']} waste={audit['avg_whitespace_waste_ratio']*100:.1f}% "
                f"v_ex={audit['avg_vertical_excess_px']}px ({elapsed}s)"
            )

        tot_raw = sum(r["raw_suggestions"] for r in slide_results)
        tot_acc = sum(r["accepted_items"] for r in slide_results)
        tot_title_err = sum(r["title_false_annotations"] for r in slide_results)
        tot_grp_err = sum(r["wrong_or_future_group_annotations"] for r in slide_results)
        tot_spatial_ok = sum(r["spatially_accurate_annotations"] for r in slide_results)
        tot_qdrop = sum(r["recoverable_quote_mismatch_drops"] for r in slide_results)
        non_empty_waste = [r["avg_whitespace_waste_ratio"] for r in slide_results if r["accepted_items"] > 0]
        non_empty_vex = [r["avg_vertical_excess_px"] for r in slide_results if r["accepted_items"] > 0]

        summary = {
            "arm": arm,
            "slides": len(slide_results),
            "model": llm_model,
            "total_raw_suggestions": tot_raw,
            "total_accepted_items": tot_acc,
            "acceptance_rate": round(tot_acc / max(1, tot_raw), 4),
            "recoverable_quote_mismatch_drops": tot_qdrop,
            "title_false_annotations": tot_title_err,
            "wrong_or_future_group_annotations": tot_grp_err,
            "spatially_accurate_annotations": tot_spatial_ok,
            "spatial_accuracy_rate": round(tot_spatial_ok / max(1, tot_acc), 4),
            "avg_whitespace_waste_ratio": round(float(np.mean(non_empty_waste)), 4) if non_empty_waste else 0.0,
            "avg_vertical_excess_px": round(float(np.mean(non_empty_vex)), 2) if non_empty_vex else 0.0,
            "total_llm_sec": round(total_sec, 2),
        }
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out_path = OUT_DIR / f"annotation_ab_{arm}.json"
        out_path.write_text(json.dumps({"summary": summary, "slides": slide_results}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved {out_path}")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return out_path
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def compare_arms() -> Path:
    before = json.loads((OUT_DIR / "annotation_ab_before.json").read_text(encoding="utf-8"))
    after = json.loads((OUT_DIR / "annotation_ab_after.json").read_text(encoding="utf-8"))
    bs, as_ = before["summary"], after["summary"]

    lines = [
        "# 勾画标注（Step 6）准确度 3 件套 A/B 实测报告",
        "",
        f"- 评测集：**5 页真实项目页面**（`03dcaa6c_210217/slide_001, 003`、`5841d4aa_220036/slide_002, 003, 005`），Before 与 After 使用 **100% 相同的真实百度 OCR `text_layout.json` 与真实 AI Mask `reveal_manifest.json`**。",
        f"- 模型：`{as_['model']}`（`temperature=0.2`，`emphasis=strong`，每页最多 3 条建议）。",
        "",
        "## 5 页核心准确度对比",
        "",
        "| 准确度指标 | Before（优化前） | After（优化后） | 变化 |",
        "| --- | ---: | ---: | ---: |",
        f"| 空间准确标注数 / 采纳总数（准确率） | {bs['spatially_accurate_annotations']}/{bs['total_accepted_items']} ({bs['spatial_accuracy_rate']*100:.1f}%) | {as_['spatially_accurate_annotations']}/{as_['total_accepted_items']} ({as_['spatial_accuracy_rate']*100:.1f}%) | {(as_['spatial_accuracy_rate']-bs['spatial_accuracy_rate'])*100:+.1f}% |",
        f"| 误勾主标题条目数（正文语块勾到标题） | {bs['title_false_annotations']} | {as_['title_false_annotations']} | {as_['title_false_annotations']-bs['title_false_annotations']:+d} |",
        f"| 跨组 / 勾到未出现视觉组条目数 | {bs['wrong_or_future_group_annotations']} | {as_['wrong_or_future_group_annotations']} | {as_['wrong_or_future_group_annotations']-bs['wrong_or_future_group_annotations']:+d} |",
        f"| 有效原文 `quote_mismatch` 索引误杀丢弃数 | {bs['recoverable_quote_mismatch_drops']} | {as_['recoverable_quote_mismatch_drops']} | {as_['recoverable_quote_mismatch_drops']-bs['recoverable_quote_mismatch_drops']:+d} |",
        f"| 有效建议采纳率（采纳 / 模型原始建议） | {bs['total_accepted_items']}/{bs['total_raw_suggestions']} ({bs['acceptance_rate']*100:.1f}%) | {as_['total_accepted_items']}/{as_['total_raw_suggestions']} ({as_['acceptance_rate']*100:.1f}%) | {(as_['acceptance_rate']-bs['acceptance_rate'])*100:+.1f}% |",
        f"| 字框内部冗余白边占比（越低越贴字） | {bs['avg_whitespace_waste_ratio']*100:.1f}% | {as_['avg_whitespace_waste_ratio']*100:.1f}% | {(as_['avg_whitespace_waste_ratio']-bs['avg_whitespace_waste_ratio'])*100:+.1f}% |",
        f"| 字框纵向多余白边高度（px，越低越防压邻行） | {bs['avg_vertical_excess_px']:.2f} px | {as_['avg_vertical_excess_px']:.2f} px | {as_['avg_vertical_excess_px']-bs['avg_vertical_excess_px']:+.2f} px |",
        f"| 5 页总规划耗时 | {bs['total_llm_sec']:.2f}s | {as_['total_llm_sec']:.2f}s | {as_['total_llm_sec']-bs['total_llm_sec']:+.2f}s |",
        "",
        "## 逐页明细对比",
        "",
        "| 页面 | 臂 | 采纳/原始 | 误勾标题 | 跨组误勾 | 索引误杀 | 空间准确 | 冗余白边占比 | 纵向多余(px) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for br, ar in zip(before["slides"], after["slides"]):
        label = f"`{br['project_id']}/{br['slide_id']}`"
        for name, r in (("BEFORE", br), ("AFTER", ar)):
            lines.append(
                f"| {label} | **{name}** | {r['accepted_items']}/{r['raw_suggestions']} | {r['title_false_annotations']} | {r['wrong_or_future_group_annotations']} | {r['recoverable_quote_mismatch_drops']} | {r['spatially_accurate_annotations']}/{r['accepted_items']} | {r['avg_whitespace_waste_ratio']*100:.1f}% | {r['avg_vertical_excess_px']:.1f} |"
            )

    md_path = OUT_DIR / "annotation_ab.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {md_path}")
    return md_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=["before", "after", "compare"], required=True)
    args = parser.parse_args()
    if args.arm == "compare":
        compare_arms()
    else:
        run_arm(args.arm)


if __name__ == "__main__":
    main()
