"""Isolated real-project A/B runner for AI Mask (Legacy vs VLM Grounding + Snap).

Copies selected real projects from ``runs/<project_id>`` into a private
temporary database and runs directory (never touching real user data),
rebuilds a clean reveal_manifest template, and runs Legacy vs New AI Mask
head-to-head with the configured remote vision model.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from checks.ai_mask_benchmark.project_fixture import (
    REPO_ROOT,
    configure_isolation,
    load_composition_root,
)


def _read_configured_vision_readonly() -> dict[str, str]:
    """Read active vision settings via raw sqlite3 without importing database/config_store."""
    db_path = REPO_ROOT / "data" / "projects.db"
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path))
    try:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('llm_api_key','llm_base_url','vision_model','llm_model')"
            ).fetchall()
        )
    finally:
        conn.close()
    return {
        "llm_api_key": str(rows.get("llm_api_key") or ""),
        "llm_base_url": str(rows.get("llm_base_url") or ""),
        "vision_model": str(rows.get("vision_model") or rows.get("llm_model") or ""),
    }


def _copy_real_project(
    server_module: Any,
    db: Any,
    source_run_dir: Path,
    runs_root: Path,
    project_id: str,
) -> Any:
    dst_run = (runs_root / project_id).resolve()
    for child in ("inputs", "planning", "slides", "review"):
        (dst_run / child).mkdir(parents=True, exist_ok=True)

    shutil.copyfile(
        source_run_dir / "planning" / "visual_contract.json",
        dst_run / "planning" / "visual_contract.json",
    )
    contract = json.loads((dst_run / "planning" / "visual_contract.json").read_text(encoding="utf-8"))
    for slide in contract.get("slides", []) or []:
        sid = str(slide.get("slide_id") or "")
        src_slide = source_run_dir / "slides" / sid
        dst_slide = dst_run / "slides" / sid
        dst_slide.mkdir(parents=True, exist_ok=True)
        for fname in ("visual_draft.png", "visual_draft.raw.png", "visual_draft.raw.sha256"):
            src_file = src_slide / fname
            if src_file.exists():
                shutil.copyfile(src_file, dst_slide / fname)

    project = server_module.Project(
        id=project_id,
        name=f"real-ab-{project_id}",
        description="Isolated real-project AI Mask A/B test.",
        run_dir=str(dst_run),
        current_step=4,
        status="active",
        step_status=json.dumps({str(i): "pending" for i in range(1, 9)}),
        account_id="default",
    )
    db.add(project)
    db.commit()

    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "write_reveal_manifest_template.py"),
            "--run-dir",
            str(dst_run),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    server_module.sync_reveal_manifest_to_contract(project)
    return project


def _run_arm(
    server_module: Any,
    source_run_dir: Path,
    runs_root: Path,
    arm_name: str,
    settings_override: dict[str, Any],
) -> dict[str, Any]:
    from ai_mask_service import get_ai_mask_task_service
    from database import SessionLocal

    db = SessionLocal()
    try:
        pid = f"{source_run_dir.name}_{arm_name}"
        project = _copy_real_project(server_module, db, source_run_dir, runs_root, pid)
        started = time.perf_counter()
        result = get_ai_mask_task_service().annotate_project(project, settings_override)
        wall_sec = round(time.perf_counter() - started, 2)

        slides_summary: list[dict[str, Any]] = []
        for s in result.get("slides", []) or []:
            q = s.get("quality") or {}
            tms = s.get("timing_ms") or {}
            slides_summary.append({
                "slide_id": s.get("slide_id"),
                "quality_passed": bool(q.get("passed")),
                "coverage": round(float(q.get("foreground_coverage_ratio") or 0.0), 6),
                "unassigned": int(q.get("unassigned_component_count") or 0),
                "overlap": int(q.get("overlap_pixel_count") or 0),
                "review_required": bool(s.get("review_required")),
                "review_issue_types": [
                    str(i.get("type") or "") for i in (s.get("review_issues") or []) if isinstance(i, dict)
                ],
                "matched_groups": int(s.get("matched_group_count") or 0),
                "unmatched_groups": int(s.get("unmatched_group_count") or 0),
                "vision_status": s.get("vision_status"),
                "vlm_requests": int(s.get("vision_request_count") or 0),
                "vlm_tokens": int(s.get("vision_total_tokens") or 0),
                "vision_ms": round(float(tms.get("vision") or 0.0), 1),
                "cpu_ms": round(float(tms.get("foreground") or 0.0) + float(tms.get("components") or 0.0), 1),
                "layout_ms": round(float(tms.get("layout_infer") or 0.0) + float(tms.get("layout_load") or 0.0), 1),
                "matching_method": s.get("matching_method"),
            })
        return {
            "arm": arm_name,
            "project": source_run_dir.name,
            "wall_seconds": wall_sec,
            "quality_status": result.get("quality_status"),
            "quality_passed": bool(result.get("quality_passed")),
            "review_required": bool(result.get("review_required")),
            "review_issue_count": int(result.get("review_issue_count") or 0),
            "slide_count": len(slides_summary),
            "slides": slides_summary,
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects", nargs="+", required=True, help="project ids under runs/")
    parser.add_argument("--out", type=Path, required=True, help="output markdown path")
    parser.add_argument(
        "--reuse-legacy-json",
        type=Path,
        default=None,
        help="reuse frozen legacy arm results from an earlier real_project_ab.json",
    )
    args = parser.parse_args()

    frozen_legacy: dict[str, dict[str, Any]] = {}
    if args.reuse_legacy_json and args.reuse_legacy_json.exists():
        for entry in json.loads(args.reuse_legacy_json.read_text(encoding="utf-8")):
            if isinstance(entry, dict) and entry.get("project") and isinstance(entry.get("legacy"), dict):
                frozen_legacy[str(entry["project"])] = entry["legacy"]

    configured = _read_configured_vision_readonly()
    env = configure_isolation()
    server_module = load_composition_root()
    logging.getLogger().setLevel(logging.WARNING)
    from config_store import update_settings

    if configured.get("llm_api_key"):
        update_settings({
            "llm_api_key": configured["llm_api_key"],
            "llm_base_url": configured["llm_base_url"],
            "vision_model": configured["vision_model"],
            "llm_model": configured["vision_model"],
        })

    rows: list[dict[str, Any]] = []
    try:
        for pid in args.projects:
            src = REPO_ROOT / "runs" / pid
            if not src.is_dir():
                print(f"SKIP missing project: {src}")
                continue
            print(f"=== Project {pid} ===")
            if pid in frozen_legacy:
                legacy = frozen_legacy[pid]
                print(
                    f"  legacy : wall={legacy['wall_seconds']}s status={legacy['quality_status']} "
                    f"review_issues={legacy['review_issue_count']} (frozen)"
                )
            else:
                legacy = _run_arm(
                    server_module,
                    src,
                    env.runs_dir,
                    "legacy",
                    {"grounding_mode": "legacy", "segmentation_device_mode": "cpu"},
                )
                print(
                    f"  legacy : wall={legacy['wall_seconds']}s status={legacy['quality_status']} "
                    f"review_issues={legacy['review_issue_count']}"
                )
            new_arm = _run_arm(
                server_module,
                src,
                env.runs_dir,
                "grounding",
                {"grounding_mode": "grounding", "segmentation_device_mode": "auto"},
            )
            print(
                f"  new    : wall={new_arm['wall_seconds']}s status={new_arm['quality_status']} "
                f"review_issues={new_arm['review_issue_count']}"
            )
            rows.append({"project": pid, "legacy": legacy, "new": new_arm})
    finally:
        shutil.rmtree(env.root, ignore_errors=True)

    lines = [
        "# 真实生成 PPT 项目 AI Mask A/B 实测报告",
        "",
        "| 项目 | 页数 | 旧方案总耗时 | 新方案总耗时 | 提速 | 旧方案状态 / 复核项 | 新方案状态 / 复核项 |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for r in rows:
        leg = r["legacy"]
        nw = r["new"]
        pct = (nw["wall_seconds"] - leg["wall_seconds"]) / max(0.01, leg["wall_seconds"]) * 100.0
        lines.append(
            f"| `{r['project']}` | {nw['slide_count']} | {leg['wall_seconds']:.2f}s | {nw['wall_seconds']:.2f}s "
            f"| {pct:+.1f}% | {leg['quality_status']} ({leg['review_issue_count']}) "
            f"| {nw['quality_status']} ({nw['review_issue_count']}) |"
        )

    lines += [
        "",
        "## 逐页明细",
        "",
        "| 项目 / Slide | 旧 Vision | 新 Vision | 新 CPU | 旧请求 | 新请求 | 旧覆盖率/重叠 | 新覆盖率/重叠 | 旧复核 | 新复核 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- |",
    ]
    for r in rows:
        leg_by = {s["slide_id"]: s for s in r["legacy"]["slides"]}
        for ns in r["new"]["slides"]:
            ls = leg_by.get(ns["slide_id"], {})
            l_rev = ",".join(ls.get("review_issue_types") or []) or "✓"
            n_rev = ",".join(ns.get("review_issue_types") or []) or "✓"
            lines.append(
                f"| `{r['project']}/{ns['slide_id']}` "
                f"| {ls.get('vision_ms', 0)/1000:.1f}s | {ns['vision_ms']/1000:.1f}s | {ns['cpu_ms']:.0f}ms "
                f"| {ls.get('vlm_requests', 0)} | {ns['vlm_requests']} "
                f"| {ls.get('coverage', 0):.4f}/{ls.get('overlap', 0)} | {ns['coverage']:.4f}/{ns['overlap']} "
                f"| {l_rev} | {n_rev} |"
            )

    md = "\n".join(lines) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(md, encoding="utf-8")
    args.out.with_suffix(".json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("\n" + md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
