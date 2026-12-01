#!/usr/bin/env python3
"""Isolated End-to-End Step 2/3 Real Image Generation + Step 4 AI Mask A/B Benchmark.

Compares on 3 representative real slides (each with its exact original style & references):
- Before arm: original visual_contract + original visual_draft.png -> production AI Mask engine
- After arm:  optimized Step 2 visual_contract + new Step 3 prompt rules -> real production
              image generation (gpt-image-2) -> production AI Mask engine

Safety guarantee:
- Reads settings & source files read-only BEFORE isolating PPT_STUDIO_DB_PATH & PPT_STUDIO_RUNS_DIR.
- Never writes to real data/projects.db or runs/.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[2]
REAL_DB_PATH = ROOT / "data" / "projects.db"
REAL_RUNS_DIR = ROOT / "runs"
AB_DIR = ROOT / "outputs" / "ab_vlm_sam3_20261201"
OUT_DIR = AB_DIR / "step3_e2e_ab"
STEP2_AFTER_PATH = AB_DIR / "step2_grouping_after.json"

TARGETS: Tuple[Tuple[str, str], ...] = (
    ("03dcaa6c_210217", "slide_002"),
    ("5841d4aa_220036", "slide_001"),
    ("70087afe_214547", "slide_002"),
)

OVERLAY_COLORS: Tuple[Tuple[int, int, int], ...] = (
    (238, 93, 54),   # title / group 0 (orange)
    (37, 99, 235),   # body 1 (blue)
    (16, 185, 129),  # body 2 (emerald)
    (168, 85, 247),  # body 3 (purple)
    (245, 158, 11),  # body 4 (amber)
)


def _read_settings_readonly() -> Dict[str, str]:
    uri = f"file:{REAL_DB_PATH.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM settings").fetchall() if v is not None}
    finally:
        conn.close()


def _load_after_slide_plan(project_id: str, slide_id: str) -> Dict[str, Any]:
    """Reconstruct the optimized Step 2 visual_plan + script_plan for one slide."""
    after_data = json.loads(STEP2_AFTER_PATH.read_text(encoding="utf-8"))
    rec = next(
        s for s in after_data["slides_final"]
        if s["project_id"] == project_id and s["slide_id"] == slide_id
    )
    script_raw = json.loads(
        (REAL_RUNS_DIR / project_id / "planning" / "slide_script_plan.json").read_text(encoding="utf-8-sig")
    )
    script_slide = next(s for s in script_raw["slides"] if s["slide_id"] == slide_id)
    visual_elements: List[Dict[str, Any]] = [
        {
            "element_id": "el_001",
            "role": "title",
            "visual_type": "text",
            "visual_description": script_slide["slide_title"],
            "narration": rec["title_narration"],
        }
    ]
    for idx, (desc, nar) in enumerate(zip(rec["body_descriptions"], rec["body_narrations"]), start=2):
        # Match Step 2 visual_type heuristic: short pure label -> text, rich visual -> picture
        is_short_label = len(desc) <= 28 and "视觉岛" not in desc and "示意" not in desc
        visual_elements.append(
            {
                "element_id": f"el_{idx:03d}",
                "role": "body",
                "visual_type": "text" if is_short_label else "picture",
                "visual_description": desc,
                "narration": nar,
            }
        )
    return {
        "title": str(script_raw.get("title") or project_id),
        "script_plan": {"title": str(script_raw.get("title") or project_id), "slides": [script_slide]},
        "visual_plan": {"slides": [{"slide_id": slide_id, "visual_elements": visual_elements}]},
    }


def _decode_group_mask(group: Dict[str, Any], width: int, height: int) -> np.ndarray:
    mask = np.zeros((height, width), dtype=bool)
    mm = group.get("manual_mask") or {}
    rle = mm.get("rle") or {}
    runs = rle.get("runs") or []
    for run in runs:
        if len(run) == 3:
            y, x0, x1 = int(run[0]), int(run[1]), int(run[2])
            if 0 <= y < height:
                xa = max(0, min(width, x0))
                xb = max(0, min(width, x1 + 1))
                if xb > xa:
                    mask[y, xa:xb] = True
    return mask


def _bbox_of_mask(mask: np.ndarray) -> Optional[Tuple[int, int, int, int]]:
    ys, xs = np.nonzero(mask)
    if ys.size == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


def _box_gap_px(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> int:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    dx = max(0, max(bx0 - ax1 - 1, ax0 - bx1 - 1))
    dy = max(0, max(by0 - ay1 - 1, ay0 - by1 - 1))
    return max(dx, dy) if (dx > 0 or dy > 0) else -1


def _pixel_and_mask_metrics(
    *,
    image_path: Path,
    manifest_path: Path,
    slide_id: str,
    mask_result: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Tuple[str, str, np.ndarray]]]:
    rgb = np.asarray(Image.open(image_path).convert("RGB"))
    h, w, _ = rgb.shape
    ink = rgb.min(axis=2) < 245

    # Horizontal isolation band y=210..235, x=80..1840
    iso_band_ink = int(ink[210:235, 80:1840].sum())
    subtitle_ink = int(ink[930:1080, :].sum())
    edge_ink = int(
        ink[:12, :].sum() + ink[-12:, :].sum() + ink[:, :12].sum() + ink[:, -12:].sum()
    )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    slide_entry = next(
        (s for s in (manifest.get("slides") or []) if str(s.get("slide_id") or "") == slide_id),
        {},
    )
    groups = slide_entry.get("groups") or []
    masks_info: List[Tuple[str, str, np.ndarray]] = []
    title_boxes: List[Tuple[int, int, int, int]] = []
    body_boxes: List[Tuple[int, int, int, int]] = []
    pixel_owner_count = np.zeros((h, w), dtype=np.int32)

    for g in groups:
        gid = str(g.get("id") or "")
        role = str(g.get("role") or "")
        m = _decode_group_mask(g, w, h)
        pixel_owner_count += m.astype(np.int32)
        masks_info.append((gid, role, m))
        box = _bbox_of_mask(m & ink) or _bbox_of_mask(m)
        if box is not None:
            if role == "title":
                title_boxes.append(box)
            elif role != "decoration":
                body_boxes.append(box)

    slide_report = (mask_result.get("slides") or [{}])[0]
    q = slide_report.get("quality") or {}
    overlap_px = int(q.get("overlap_pixel_count") or (pixel_owner_count > 1).sum())
    fg_total = int(ink.sum())
    fg_covered = int((ink & (pixel_owner_count >= 1)).sum())
    fg_coverage = round(
        float(q.get("foreground_coverage_ratio") or (fg_covered / fg_total if fg_total > 0 else 1.0)),
        4,
    )

    # Vertical gap between title bottom and highest body top
    title_body_vgap: Optional[int] = None
    if title_boxes and body_boxes:
        title_bottom = max(b[3] for b in title_boxes)
        body_top = min(b[1] for b in body_boxes)
        title_body_vgap = int(body_top - title_bottom - 1)

    # Min separation gap among body group bounding boxes
    min_body_gap: Optional[int] = None
    if len(body_boxes) >= 2:
        gaps = []
        for i in range(len(body_boxes)):
            for j in range(i + 1, len(body_boxes)):
                gaps.append(_box_gap_px(body_boxes[i], body_boxes[j]))
        min_body_gap = int(min(gaps))

    review_issues = slide_report.get("review_issues") or []
    issue_codes = [
        str(i.get("type") or i.get("code") or i) if isinstance(i, dict) else str(i)
        for i in review_issues
    ]
    needs_review = bool(slide_report.get("review_required"))

    metrics = {
        "image_size": f"{w}x{h}",
        "body_groups": sum(1 for _, role, _ in masks_info if role not in {"title", "subtitle", "decoration"}),
        "title_isolation_band_ink_px": iso_band_ink,
        "subtitle_zone_ink_px": subtitle_ink,
        "outer_edge_ink_px": edge_ink,
        "title_body_vgap_px": title_body_vgap,
        "min_body_to_body_gap_px": min_body_gap,
        "foreground_coverage": fg_coverage,
        "overlap_pixels": overlap_px,
        "needs_review": needs_review,
        "review_issues_count": len(issue_codes),
        "review_issues": issue_codes,
    }
    return metrics, masks_info


def _render_mask_overlay(
    image_path: Path,
    masks_info: List[Tuple[str, str, np.ndarray]],
    out_path: Path,
) -> None:
    base = np.asarray(Image.open(image_path).convert("RGB"), dtype=np.float32)
    h, w, _ = base.shape
    canvas = base.copy()
    # Draw faint guide lines for y=210 and y=235 (title isolation band)
    canvas[210:212, 80:1840] = np.array([255, 80, 80], dtype=np.float32)
    canvas[234:236, 80:1840] = np.array([255, 80, 80], dtype=np.float32)
    for idx, (gid, role, m) in enumerate(masks_info):
        color = np.array(OVERLAY_COLORS[idx % len(OVERLAY_COLORS)], dtype=np.float32)
        canvas[m] = canvas[m] * 0.68 + color * 0.32
    img = Image.fromarray(np.clip(canvas, 0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(img)
    for idx, (gid, role, m) in enumerate(masks_info):
        box = _bbox_of_mask(m)
        if box:
            color = OVERLAY_COLORS[idx % len(OVERLAY_COLORS)]
            draw.rectangle(box, outline=color, width=3)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)


def _init_reveal_manifest(run_dir: str) -> None:
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "write_reveal_manifest_template.py"),
            "--run-dir",
            str(run_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def _setup_isolated_project(
    *,
    db: Any,
    ProjectModel: Any,
    temp_runs_root: Path,
    src_project_id: str,
    slide_id: str,
    arm: str,
    single_slide_contract: Dict[str, Any],
    copy_original_image: bool,
) -> Any:
    new_pid = f"e2e_{arm}_{src_project_id}_{slide_id}"
    run_dir = temp_runs_root / new_pid
    planning_dir = run_dir / "planning"
    slide_dir = run_dir / "slides" / slide_id
    planning_dir.mkdir(parents=True, exist_ok=True)
    slide_dir.mkdir(parents=True, exist_ok=True)

    src_planning = REAL_RUNS_DIR / src_project_id / "planning"
    for fname in (
        "canvas_profile.json",
        "step3_image_style.json",
        "project_image_style_snapshot.json",
        "project_profile.json",
        "project_style_references.json",
        "project_config.json",
    ):
        src_f = src_planning / fname
        if src_f.exists():
            shutil.copy2(src_f, planning_dir / fname)

    # Pin isolated project to the active ToAPIs image connection (gpt-image-2-vip)
    pc_path = planning_dir / "project_config.json"
    if pc_path.exists():
        pc = json.loads(pc_path.read_text(encoding="utf-8-sig"))
    else:
        pc = {"version": 1, "payload": {}}
    payload = pc.setdefault("payload", {})
    mb = payload.setdefault("model_bindings", {})
    mb["image_generation"] = {
        "connection_id": "6e71db0de68f4873839e4721818d066c",
        "revision": 1,
    }
    pc_path.write_text(json.dumps(pc, ensure_ascii=False, indent=2), encoding="utf-8")
    src_refs = src_planning / "style_references"
    if src_refs.exists():
        shutil.copytree(src_refs, planning_dir / "style_references", dirs_exist_ok=True)

    (planning_dir / "visual_contract.json").write_text(
        json.dumps(single_slide_contract, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if copy_original_image:
        src_slide_dir = REAL_RUNS_DIR / src_project_id / "slides" / slide_id
        for fname in ("visual_draft.png", "visual_draft.raw.png", "visual_draft.raw.sha256"):
            src_f = src_slide_dir / fname
            if src_f.exists():
                shutil.copy2(src_f, slide_dir / fname)

    project = ProjectModel(
        id=new_pid,
        name=f"{src_project_id}_{slide_id}_{arm}",
        run_dir=str(run_dir),
        mask_enabled=1,
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def main() -> None:
    real_settings = _read_settings_readonly()
    temp_dir = Path(tempfile.mkdtemp(prefix="step3_e2e_ab_"))
    temp_db = temp_dir / "isolated.db"
    temp_runs = temp_dir / "runs"
    temp_runs.mkdir(parents=True, exist_ok=True)

    os.environ["PPT_STUDIO_DB_PATH"] = str(temp_db)
    os.environ["PPT_STUDIO_RUNS_DIR"] = str(temp_runs)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    try:
        import server  # initializes DB migrations and wires all service deps
        import database
        import config_store
        from ai_mask_service import get_ai_mask_task_service
        import image_workflow_service
        from storyboard_planning import compose_visual_contract_from_plans

        # Seed isolated settings DB with real API credentials
        config_store.update_settings(real_settings)
        ai_mask_svc = get_ai_mask_task_service()

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        results: List[Dict[str, Any]] = []

        db = database.SessionLocal()
        try:
            for src_pid, sid in TARGETS:
                print(f"\n================ {src_pid}/{sid} ================")
                # 1. BEFORE contract (original 1-slide slice)
                orig_contract = json.loads(
                    (REAL_RUNS_DIR / src_pid / "planning" / "visual_contract.json").read_text(encoding="utf-8-sig")
                )
                orig_slide = next(s for s in orig_contract["slides"] if s["slide_id"] == sid)
                before_contract = dict(orig_contract)
                before_contract["slides"] = [orig_slide]

                # 2. AFTER contract (from step2_grouping_after.json)
                after_bundle = _load_after_slide_plan(src_pid, sid)
                after_contract = compose_visual_contract_from_plans(
                    after_bundle["script_plan"],
                    after_bundle["visual_plan"],
                    src_pid,
                    after_bundle["title"],
                )
                after_slide = after_contract["slides"][0]

                # --- Run BEFORE arm (original PNG -> current production AI Mask) ---
                proj_before = _setup_isolated_project(
                    db=db,
                    ProjectModel=database.Project,
                    temp_runs_root=temp_runs,
                    src_project_id=src_pid,
                    slide_id=sid,
                    arm="before",
                    single_slide_contract=before_contract,
                    copy_original_image=True,
                )
                _init_reveal_manifest(proj_before.run_dir)
                server.sync_reveal_manifest_to_contract(proj_before)
                t0 = time.monotonic()
                before_mask_res = ai_mask_svc.annotate_project(
                    proj_before,
                    {"slide_ids": [sid], "force_redetect": True},
                )
                before_mask_sec = round(time.monotonic() - t0, 2)
                before_png = Path(proj_before.run_dir) / "slides" / sid / "visual_draft.png"
                before_manifest = Path(proj_before.run_dir) / "reveal_manifest.json"
                before_metrics, before_masks = _pixel_and_mask_metrics(
                    image_path=before_png,
                    manifest_path=before_manifest,
                    slide_id=sid,
                    mask_result=before_mask_res,
                )
                before_metrics["mask_elapsed_sec"] = before_mask_sec
                shutil.copy2(before_png, OUT_DIR / f"{src_pid}_{sid}_before.png")
                _render_mask_overlay(
                    before_png,
                    before_masks,
                    OUT_DIR / f"{src_pid}_{sid}_before_overlay.png",
                )
                print(f"[BEFORE] {before_metrics}")

                # --- Run AFTER arm (new Step 2+3 prompt -> real image gen -> production AI Mask) ---
                proj_after = _setup_isolated_project(
                    db=db,
                    ProjectModel=database.Project,
                    temp_runs_root=temp_runs,
                    src_project_id=src_pid,
                    slide_id=sid,
                    arm="after",
                    single_slide_contract=after_contract,
                    copy_original_image=False,
                )
                style_prompt = image_workflow_service.profile_style_prompt(proj_after)
                system_content = image_workflow_service.default_step3_image_system_content()
                full_prompt = image_workflow_service.compose_step3_single_slide_prompt(
                    style_prompt,
                    after_slide,
                    system_content,
                    "",
                    proj_after,
                )
                (OUT_DIR / f"{src_pid}_{sid}_after_prompt.txt").write_text(full_prompt, encoding="utf-8")

                reuse_after = "--reuse-after-images" in sys.argv
                saved_after_png = OUT_DIR / f"{src_pid}_{sid}_after.png"
                if reuse_after and saved_after_png.exists():
                    target_after_png = Path(proj_after.run_dir) / "slides" / sid / "visual_draft.png"
                    shutil.copy2(saved_after_png, target_after_png)
                    img_sec = 0.0
                    gen_res = {"reference_status": "reused_from_previous_e2e"}
                    print(f"[AFTER IMG] reused {saved_after_png.name} (0s, zero API cost)")
                else:
                    t_img = time.monotonic()
                    gen_res = image_workflow_service.generate_slide_image(
                        proj_after.id,
                        sid,
                        full_prompt,
                        False,
                        db,
                    )
                    img_sec = round(time.monotonic() - t_img, 2)
                    print(
                        f"[AFTER IMG] generated in {img_sec}s | ref_status={gen_res.get('reference_status')} | model=toapis/gpt-image-2-vip"
                    )

                _init_reveal_manifest(proj_after.run_dir)
                server.sync_reveal_manifest_to_contract(proj_after)
                t_mask = time.monotonic()
                after_mask_res = ai_mask_svc.annotate_project(
                    proj_after,
                    {"slide_ids": [sid], "force_redetect": True},
                )
                after_mask_sec = round(time.monotonic() - t_mask, 2)
                after_png = Path(proj_after.run_dir) / "slides" / sid / "visual_draft.png"
                after_manifest = Path(proj_after.run_dir) / "reveal_manifest.json"
                after_metrics, after_masks = _pixel_and_mask_metrics(
                    image_path=after_png,
                    manifest_path=after_manifest,
                    slide_id=sid,
                    mask_result=after_mask_res,
                )
                after_metrics["image_gen_elapsed_sec"] = img_sec
                after_metrics["mask_elapsed_sec"] = after_mask_sec
                after_metrics["reference_status"] = gen_res.get("reference_status")
                shutil.copy2(after_png, OUT_DIR / f"{src_pid}_{sid}_after.png")
                _render_mask_overlay(
                    after_png,
                    after_masks,
                    OUT_DIR / f"{src_pid}_{sid}_after_overlay.png",
                )
                print(f"[AFTER MASK] {after_metrics}")

                results.append(
                    {
                        "project_id": src_pid,
                        "slide_id": sid,
                        "title": orig_slide.get("main_title") or after_slide.get("main_title") or "",
                        "before": before_metrics,
                        "after": after_metrics,
                    }
                )
        finally:
            db.close()

        # Aggregate summary & write report
        summary = {
            "slides": len(results),
            "image_model": "toapis/gpt-image-2-vip (1k, low)",
            "vision_model": real_settings.get("vision_model"),
            "before_total_body_groups": sum(r["before"]["body_groups"] for r in results),
            "after_total_body_groups": sum(r["after"]["body_groups"] for r in results),
            "before_total_iso_band_ink_px": sum(r["before"]["title_isolation_band_ink_px"] for r in results),
            "after_total_iso_band_ink_px": sum(r["after"]["title_isolation_band_ink_px"] for r in results),
            "before_total_subtitle_ink_px": sum(r["before"]["subtitle_zone_ink_px"] for r in results),
            "after_total_subtitle_ink_px": sum(r["after"]["subtitle_zone_ink_px"] for r in results),
            "before_total_review_issues": sum(r["before"]["review_issues_count"] for r in results),
            "after_total_review_issues": sum(r["after"]["review_issues_count"] for r in results),
            "before_needs_review_slides": sum(1 for r in results if r["before"]["needs_review"]),
            "after_needs_review_slides": sum(1 for r in results if r["after"]["needs_review"]),
            "before_avg_coverage": round(sum(r["before"]["foreground_coverage"] for r in results) / len(results), 4),
            "after_avg_coverage": round(sum(r["after"]["foreground_coverage"] for r in results) / len(results), 4),
            "before_total_overlap_px": sum(r["before"]["overlap_pixels"] for r in results),
            "after_total_overlap_px": sum(r["after"]["overlap_pixels"] for r in results),
        }

        payload = {"summary": summary, "results": results}
        (OUT_DIR / "step3_e2e_ab.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        lines = [
            "# Step 2/3 上游优化 → 真生图 + AI Mask 端到端 A/B 实测报告",
            "",
            f"- 生图模型：`{summary['image_model']}`（真实调用生产 `generate_slide_image` 链路，保持各项目原风格与参考图不变）",
            f"- AI Mask 视觉模型：`{summary['vision_model']}`（Before 与 After 均通过同一套最新生产 AI Mask 引擎评测）",
            "",
            "## 3 页汇总对比",
            "",
            "| 端到端指标 | Before（原分镜 + 原图） | After（新分镜 + 新生图） | 变化 |",
            "| --- | ---: | ---: | ---: |",
            f"| 正文视觉组总数（3 页合计） | {summary['before_total_body_groups']} | {summary['after_total_body_groups']} | {summary['after_total_body_groups']-summary['before_total_body_groups']:+d} |",
            f"| 标题隔离带 (`y=210..235`) 侵入非白像素合计 | {summary['before_total_iso_band_ink_px']} px | {summary['after_total_iso_band_ink_px']} px | {summary['after_total_iso_band_ink_px']-summary['before_total_iso_band_ink_px']:+d} px |",
            f"| 字幕安全区 (`y=930..1080`) 侵入非白像素合计 | {summary['before_total_subtitle_ink_px']} px | {summary['after_total_subtitle_ink_px']} px | {summary['after_total_subtitle_ink_px']-summary['before_total_subtitle_ink_px']:+d} px |",
            f"| AI Mask 审阅告警总数 (`review_issues`) | {summary['before_total_review_issues']} | {summary['after_total_review_issues']} | {summary['after_total_review_issues']-summary['before_total_review_issues']:+d} |",
            f"| 触发 `needs_review` 页数 | {summary['before_needs_review_slides']}/3 | {summary['after_needs_review_slides']}/3 | {summary['after_needs_review_slides']-summary['before_needs_review_slides']:+d} |",
            f"| 平均前景覆盖率 (`foreground_coverage`) | {summary['before_avg_coverage']*100:.2f}% | {summary['after_avg_coverage']*100:.2f}% | {(summary['after_avg_coverage']-summary['before_avg_coverage'])*100:+.2f}% |",
            f"| 跨组像素重叠总数 (`overlap_pixels`) | {summary['before_total_overlap_px']} px | {summary['after_total_overlap_px']} px | {summary['after_total_overlap_px']-summary['before_total_overlap_px']:+d} px |",
            "",
            "## 逐页实测明细",
            "",
            "| 页面 | 臂 | 正文组数 | 隔离带侵入(px) | 标题-正文纵距(px) | 正文岛最小间距(px) | 前景覆盖率 | 重叠(px) | `review_issues` |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
        for r in results:
            label = f"`{r['project_id']}/{r['slide_id']}`"
            for arm_name in ("before", "after"):
                m = r[arm_name]
                issues_str = ", ".join(m["review_issues"]) or "无"
                vgap = str(m["title_body_vgap_px"]) if m["title_body_vgap_px"] is not None else "-"
                bgap = str(m["min_body_to_body_gap_px"]) if m["min_body_to_body_gap_px"] is not None else "-"
                lines.append(
                    f"| {label} | **{arm_name.upper()}** | {m['body_groups']} | {m['title_isolation_band_ink_px']} | {vgap} | {bgap} | {m['foreground_coverage']*100:.2f}% | {m['overlap_pixels']} | {issues_str} |"
                )

        md_path = OUT_DIR / "step3_e2e_ab.md"
        md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\nSaved E2E A/B report to {md_path}")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
