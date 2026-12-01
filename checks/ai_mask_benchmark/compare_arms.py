"""Compare two or more AI Mask benchmark report.json files side-by-side.

Usage:
    python -m checks.ai_mask_benchmark.compare_arms \\
        --baseline outputs/.../arm0/report.json \\
        --candidate outputs/.../arm2/report.json \\
        --out outputs/.../comparison.md
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_metrics(report: dict[str, Any]) -> dict[str, Any]:
    summary = report.get("summary") or {}
    mean = summary.get("mean") or {}
    timing = summary.get("annotate_seconds") or {}
    stage_mean = summary.get("stage_ms_mean") or {}
    stage_pct = summary.get("stage_ms_percentiles") or {}

    cases = report.get("cases") or []
    total_vlm_reqs = 0
    total_tokens = 0
    timeout_count = 0
    engines: dict[str, int] = {}
    for c in cases:
        for s in c.get("slides") or []:
            req = int(s.get("vision_request_count") or 0)
            if req == 0 and str(s.get("matching_method") or "").startswith("multimodal"):
                # Legacy baseline report before explicit request_count telemetry
                req = -1
            if req > 0:
                total_vlm_reqs += req
            total_tokens += int(s.get("vision_total_tokens") or 0)
            if "fallback" in str(s.get("vision_status") or ""):
                timeout_count += 1
            eng = str(s.get("segmentation_engine") or "deterministic")
            engines[eng] = engines.get(eng, 0) + 1

    return {
        "label": report.get("label") or "",
        "case_count": int(summary.get("case_count") or len(cases)),
        "macro_group_recall": mean.get("macro_group_recall"),
        "macro_ownership_iou_on_truth": mean.get("macro_ownership_iou_on_truth"),
        "correct_ink_ownership": mean.get("correct_ink_ownership"),
        "ink_recall": mean.get("ink_recall"),
        "overlap_pixels_all_canvas": mean.get("overlap_pixels_all_canvas"),
        "exterior_mask_pixels": mean.get("exterior_mask_pixels"),
        "cases_requiring_review": int(summary.get("cases_requiring_review") or 0),
        "cases_with_missing_groups": int(summary.get("cases_with_missing_groups") or 0),
        "review_assertions_passed": int(summary.get("cases_passed_review_assertion") or 0),
        "vision_fallbacks": timeout_count,
        "median_seconds": timing.get("median"),
        "p95_seconds": timing.get("p95"),
        "max_seconds": timing.get("max"),
        "vision_ms_mean": stage_mean.get("vision"),
        "vision_ms_p50": (stage_pct.get("vision") or {}).get("p50"),
        "vision_ms_p95": (stage_pct.get("vision") or {}).get("p95"),
        "total_vlm_requests": total_vlm_reqs,
        "total_vlm_tokens": total_tokens,
        "engines": engines,
        "per_case": summary.get("per_case") or {},
    }


def _fmt(value: Any, digits: int = 4, suffix: str = "") -> str:
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return f"{value:.{digits}f}{suffix}"
    return f"{value}{suffix}"


def _delta(base: Any, cand: Any, digits: int = 4, suffix: str = "") -> str:
    if base is None or cand is None:
        return "N/A"
    diff = float(cand) - float(base)
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:.{digits}f}{suffix}"


def _pct_delta(base: Any, cand: Any) -> str:
    if base is None or cand is None or float(base) == 0.0:
        return "N/A"
    pct = (float(cand) - float(base)) / float(base) * 100.0
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def render_comparison(base_report: dict[str, Any], cand_report: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    b = _extract_metrics(base_report)
    c = _extract_metrics(cand_report)

    lines = [
        f"# AI Mask A/B 对比报告：{b['label']} vs {c['label']}",
        "",
        "## 1. 总体指标对比",
        "",
        f"| 指标 | 基线 ({b['label']}) | 优化后 ({c['label']}) | 变化 |",
        "| --- | ---: | ---: | ---: |",
        f"| 样本页数 | {b['case_count']} | {c['case_count']} | — |",
        f"| **Macro Ownership IoU** (主指标) | {_fmt(b['macro_ownership_iou_on_truth'])} | {_fmt(c['macro_ownership_iou_on_truth'])} | {_delta(b['macro_ownership_iou_on_truth'], c['macro_ownership_iou_on_truth'])} |",
        f"| **Correct Ink Ownership** | {_fmt(b['correct_ink_ownership'])} | {_fmt(c['correct_ink_ownership'])} | {_delta(b['correct_ink_ownership'], c['correct_ink_ownership'])} |",
        f"| **Macro Group Recall** | {_fmt(b['macro_group_recall'])} | {_fmt(c['macro_group_recall'])} | {_delta(b['macro_group_recall'], c['macro_group_recall'])} |",
        f"| **Ink Recall** | {_fmt(b['ink_recall'])} | {_fmt(c['ink_recall'])} | {_delta(b['ink_recall'], c['ink_recall'])} |",
        f"| 跨组重叠像素 (红线=0) | {_fmt(b['overlap_pixels_all_canvas'], 1)} | {_fmt(c['overlap_pixels_all_canvas'], 1)} | {_delta(b['overlap_pixels_all_canvas'], c['overlap_pixels_all_canvas'], 1)} |",
        f"| 需人工复核页数 (`needs_review`) | {b['cases_requiring_review']}/{b['case_count']} | {c['cases_requiring_review']}/{c['case_count']} | {_delta(b['cases_requiring_review'], c['cases_requiring_review'], 0)} |",
        f"| VLM 超时/失败回退页数 | {b['vision_fallbacks']}/{b['case_count']} | {c['vision_fallbacks']}/{c['case_count']} | {_delta(b['vision_fallbacks'], c['vision_fallbacks'], 0)} |",
        f"| **单页总耗时 中位数 (P50)** | {_fmt(b['median_seconds'], 2, 's')} | {_fmt(c['median_seconds'], 2, 's')} | {_pct_delta(b['median_seconds'], c['median_seconds'])} |",
        f"| **单页总耗时 P95** | {_fmt(b['p95_seconds'], 2, 's')} | {_fmt(c['p95_seconds'], 2, 's')} | {_pct_delta(b['p95_seconds'], c['p95_seconds'])} |",
        f"| **Vision 阶段平均耗时** | {_fmt(b['vision_ms_mean'], 0, 'ms')} | {_fmt(c['vision_ms_mean'], 0, 'ms')} | {_pct_delta(b['vision_ms_mean'], c['vision_ms_mean'])} |",
        f"| **Vision 阶段 P95 耗时** | {_fmt(b['vision_ms_p95'], 0, 'ms')} | {_fmt(c['vision_ms_p95'], 0, 'ms')} | {_pct_delta(b['vision_ms_p95'], c['vision_ms_p95'])} |",
        f"| VLM 请求总数（优化后实测） | — | {c['total_vlm_requests']} | 每页平均 {c['total_vlm_requests'] / max(1, c['case_count']):.2f} 次 |",
        "",
        "## 2. 逐页明细对比",
        "",
        "| Case | 基线 IoU | 优化后 IoU | ΔIoU | 基线 InkOwn | 优化后 InkOwn | 基线耗时 | 优化后耗时 | 提速 | 基线复核 | 优化后复核 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |",
    ]

    all_case_ids = sorted(set(b["per_case"].keys()) | set(c["per_case"].keys()))
    per_case_diff: dict[str, Any] = {}
    for cid in all_case_ids:
        bc = b["per_case"].get(cid) or {}
        cc = c["per_case"].get(cid) or {}
        b_iou = bc.get("macro_ownership_iou_on_truth")
        c_iou = cc.get("macro_ownership_iou_on_truth")
        b_ink = bc.get("correct_ink_ownership")
        c_ink = cc.get("correct_ink_ownership")
        b_t = bc.get("annotate_seconds")
        c_t = cc.get("annotate_seconds")
        b_rev = "⚠" if bc.get("review_required") else "✓"
        c_rev = "⚠" if cc.get("review_required") else "✓"
        lines.append(
            f"| `{cid}` | {_fmt(b_iou)} | {_fmt(c_iou)} | {_delta(b_iou, c_iou)} "
            f"| {_fmt(b_ink)} | {_fmt(c_ink)} | {_fmt(b_t, 1, 's')} | {_fmt(c_t, 1, 's')} "
            f"| {_pct_delta(b_t, c_t)} | {b_rev} | {c_rev} |"
        )
        per_case_diff[cid] = {
            "baseline_iou": b_iou,
            "candidate_iou": c_iou,
            "delta_iou": round(float(c_iou) - float(b_iou), 6) if (b_iou is not None and c_iou is not None) else None,
            "baseline_seconds": b_t,
            "candidate_seconds": c_t,
            "baseline_review": bool(bc.get("review_required")),
            "candidate_review": bool(cc.get("review_required")),
        }

    return "\n".join(lines) + "\n", {"baseline": b, "candidate": c, "per_case": per_case_diff}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    md, payload = render_comparison(_load(args.baseline), _load(args.candidate))
    print(md)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(md, encoding="utf-8")
        args.out.with_suffix(".json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
