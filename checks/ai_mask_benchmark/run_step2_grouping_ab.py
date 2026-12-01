#!/usr/bin/env python3
"""Isolated Before/After A/B benchmark for Step 2 visual grouping & Step 3 prompt margins.

Safety guarantee:
- Reads LLM credentials from data/projects.db via read-only sqlite3 BEFORE
  configuring PPT_STUDIO_DB_PATH / PPT_STUDIO_RUNS_DIR to a temporary directory.
- Never writes to real data/projects.db or runs/.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple


ROOT = Path(__file__).resolve().parents[2]
REAL_DB_PATH = ROOT / "data" / "projects.db"
REAL_RUNS_DIR = ROOT / "runs"
DEFAULT_OUT_DIR = ROOT / "outputs" / "ab_vlm_sam3_20261201"

BENCHMARK_PROJECTS: Tuple[Tuple[str, int], ...] = (
    ("70087afe_214547", 3),
    ("03dcaa6c_210217", 4),
    ("5841d4aa_220036", 5),
)

# Arm-invariant audit patterns: detect single body elements that still pack
# clearly separable parallel items or side-by-side contrasts into one group.
_AUDIT_UNIFIED_EXCEPTION = re.compile(
    r"(?:同一(?:个)?(?:连续|完整)(?:外框|容器)|single\s+unified\s+frame)",
    flags=re.IGNORECASE,
)
_AUDIT_MULTI_ISLAND_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "left_right_split_in_one_group",
        re.compile(
            r"(?:左右(?:分|两侧|两栏|对比)|(?:左侧|左边).{0,120}(?:右侧|右边))",
            flags=re.DOTALL,
        ),
    ),
    (
        "top_bottom_split_in_one_group",
        re.compile(
            r"(?:上下(?:分|两栏|对比)|(?:上方|上半部分).{0,120}(?:下方|下半部分))",
            flags=re.DOTALL,
        ),
    ),
    (
        "enumerated_parallel_cards_or_scenes",
        re.compile(
            r"(?<!第)(?:[二两三四五六]|[2-6])(?:个|张|组)(?:并列|独立|不同|分别)?(?:的)?"
            r"(?:场景|卡片|示例|面板|模块|视觉岛|区域|方案|用途)|"
            r"第一(?:张|个|组|种).{0,100}第二(?:张|个|组|种)",
            flags=re.DOTALL,
        ),
    ),
)


def _read_llm_settings_readonly() -> Dict[str, Any]:
    """Read configured LLM API settings directly from SQLite in read-only mode."""
    if not REAL_DB_PATH.exists():
        raise RuntimeError(f"Real DB not found at {REAL_DB_PATH}")
    uri = f"file:{REAL_DB_PATH.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
    finally:
        conn.close()
    api_key = str(rows.get("llm_api_key") or os.environ.get("OPENAI_API_KEY") or "").strip()
    base_url = str(rows.get("llm_base_url") or os.environ.get("OPENAI_BASE_URL") or "").strip() or None
    model = str(rows.get("llm_model") or "gpt-4o-mini").strip()
    try:
        temp = min(float(rows.get("llm_temperature") or 0.2), 0.2)
    except (TypeError, ValueError):
        temp = 0.2
    if not api_key:
        raise RuntimeError("No llm_api_key configured in data/projects.db")
    return {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "temperature": temp,
        "max_tokens": 4096,
    }


def _load_real_script_plans() -> List[Dict[str, Any]]:
    plans: List[Dict[str, Any]] = []
    for project_id, max_slides in BENCHMARK_PROJECTS:
        script_path = REAL_RUNS_DIR / project_id / "planning" / "slide_script_plan.json"
        if not script_path.exists():
            raise RuntimeError(f"Missing real script plan: {script_path}")
        raw = json.loads(script_path.read_text(encoding="utf-8-sig"))
        slides = (raw.get("slides") or [])[:max_slides]
        plans.append(
            {
                "project_id": project_id,
                "script_plan": {
                    "title": str(raw.get("title") or project_id),
                    "slides": slides,
                },
            }
        )
    return plans


def _configure_isolation() -> Path:
    temp_dir = Path(tempfile.mkdtemp(prefix="step2_grouping_ab_"))
    os.environ["PPT_STUDIO_DB_PATH"] = str(temp_dir / "isolated.db")
    os.environ["PPT_STUDIO_RUNS_DIR"] = str(temp_dir / "runs")
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    return temp_dir


def _audit_body_description(description: str) -> List[str]:
    text = " ".join(str(description or "").split())
    if not text or _AUDIT_UNIFIED_EXCEPTION.search(text):
        return []
    return [name for name, pat in _AUDIT_MULTI_ISLAND_PATTERNS if pat.search(text)]


def _count_clauses(text: str) -> int:
    parts = [p.strip() for p in re.split(r"[。！？；!?;]+", str(text or "")) if p.strip()]
    return len(parts)


def _call_step2_visual_llm(
    *,
    llm_cfg: Dict[str, Any],
    system_prompt: str,
    user_prompt: str,
) -> Tuple[Dict[str, Any], float]:
    from openai import OpenAI
    from llm_provider_options import non_thinking_vendor_options

    def _strip_json_fences(raw: str) -> str:
        s = str(raw or "").strip()
        if s.startswith("```"):
            s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
            s = re.sub(r"\s*```$", "", s)
        return s.strip()

    client = OpenAI(
        api_key=llm_cfg["api_key"],
        base_url=llm_cfg["base_url"],
        timeout=180.0,
        max_retries=0,
    )
    vendor_opts = non_thinking_vendor_options(llm_cfg["model"], llm_cfg["base_url"])
    t0 = time.monotonic()
    try:
        resp = client.chat.completions.create(
            model=llm_cfg["model"],
            temperature=llm_cfg["temperature"],
            max_tokens=llm_cfg["max_tokens"],
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            **vendor_opts,
        )
        content = resp.choices[0].message.content or ""
        parsed = json.loads(_strip_json_fences(content))
        return parsed, time.monotonic() - t0
    finally:
        client.close()


def _raw_exact_narration_matches(
    raw_plan: Dict[str, Any],
    script_plan: Dict[str, Any],
) -> Dict[str, bool]:
    from storyboard_planning import clean_planning_text

    src_by_id = {
        str(s.get("slide_id") or ""): clean_planning_text(s.get("narration") or "")
        for s in (script_plan.get("slides") or [])
        if isinstance(s, dict)
    }
    res: Dict[str, bool] = {}
    for slide in (raw_plan.get("slides") or []):
        if not isinstance(slide, dict):
            continue
        sid = str(slide.get("slide_id") or "")
        ves = slide.get("visual_elements") or []
        non_empty = all(clean_planning_text(e.get("narration") or "") for e in ves if isinstance(e, dict))
        joined = clean_planning_text(
            "".join(str(e.get("narration") or "") for e in ves if isinstance(e, dict))
        )
        res[sid] = bool(non_empty and joined == src_by_id.get(sid, ""))
    return res


def _evaluate_slide(
    *,
    project_id: str,
    script_slide: Dict[str, Any],
    visual_slide: Dict[str, Any],
    contract_slide: Dict[str, Any],
    profile: Dict[str, Any],
    raw_exact_match: bool = True,
) -> Dict[str, Any]:
    from storyboard_planning import clean_planning_text
    from scripts.visual_group_semantics import visual_group_atomicity_issues
    from image_workflow_service import (
        compose_step3_single_slide_prompt,
        default_step3_image_system_content,
    )

    elements = visual_slide.get("visual_elements") or []
    bodies = [e for e in elements if e.get("role") == "body"]
    title_el = next((e for e in elements if e.get("role") == "title"), {})
    src_nar = clean_planning_text(script_slide.get("narration") or "")
    joined_nar = clean_planning_text("".join(str(e.get("narration") or "") for e in elements))
    body_nar = clean_planning_text("".join(str(e.get("narration") or "") for e in bodies))
    exact_match = joined_nar == src_nar

    audit_signals: List[str] = []
    for b in bodies:
        audit_signals.extend(_audit_body_description(str(b.get("visual_description") or "")))
    prod_atomicity = visual_group_atomicity_issues(contract_slide)

    step3_prompt = compose_step3_single_slide_prompt(
        "简洁教学手绘信息图风格",
        contract_slide,
        default_step3_image_system_content(),
        "",
        None,
    )
    has_title_white_band = (
        ("隔离带" in step3_prompt or "纯白水平" in step3_prompt or "y=210..235" in step3_prompt)
        and "y=60..210" in step3_prompt
    )
    has_element_gap_rule = (
        ("body_elements" in step3_prompt and ("24px" in step3_prompt or "独立视觉岛" in step3_prompt))
    )

    return {
        "project_id": project_id,
        "slide_id": script_slide["slide_id"],
        "slide_title": script_slide.get("slide_title") or "",
        "narration_len": len(src_nar),
        "body_narration_len": len(body_nar),
        "body_clause_count": _count_clauses(body_nar),
        "body_count": len(bodies),
        "is_single_body": len(bodies) == 1,
        "is_multi_clause_single_body": len(bodies) == 1 and (_count_clauses(body_nar) >= 2 or len(body_nar) >= 48),
        "exact_narration_match": exact_match,
        "raw_exact_narration_match": bool(raw_exact_match),
        "audit_collapsed_signals": sorted(set(audit_signals)),
        "prod_atomicity_issues": [i.get("signals", []) for i in prod_atomicity],
        "title_narration": title_el.get("narration") or "",
        "body_descriptions": [str(b.get("visual_description") or "") for b in bodies],
        "body_narrations": [str(b.get("narration") or "") for b in bodies],
        "step3_body_elements_count": len(contract_slide.get("visual_groups") or []) - 1,
        "step3_has_title_white_band": has_title_white_band,
        "step3_has_element_gap_rule": has_element_gap_rule,
    }


def run_arm(arm: str, out_dir: Path) -> Path:
    llm_cfg = _read_llm_settings_readonly()
    real_plans = _load_real_script_plans()
    temp_dir = _configure_isolation()
    try:
        from storyboard_prompt_templates import (
            compose_step2_system_prompt,
            default_step2_prompts,
            normalized_prompt_hash,
        )
        from storyboard_planning import (
            PlanningError,
            build_step2_visual_repair_user_prompt,
            build_step2_visual_user_prompt,
            compose_visual_contract_from_plans,
            normalize_slide_visual_plan,
        )
        from scripts.pipeline_profiles import read_pipeline_profile
        from scripts.validate_visual_contract import ContractError, validate_contract
        from scripts.visual_group_semantics import visual_group_atomicity_issues
        from image_workflow_service import (
            default_step3_image_system_content,
            step3_non_overridable_rules_prompt,
        )

        prompts = default_step2_prompts()
        system_prompt = compose_step2_system_prompt(
            prompts["visual_system"], prompts["visual_output_example"]
        )
        profile = read_pipeline_profile()

        slide_records_first_pass: List[Dict[str, Any]] = []
        slide_records_final: List[Dict[str, Any]] = []
        project_summaries: List[Dict[str, Any]] = []
        total_llm_sec = 0.0
        total_repair_calls = 0

        for item in real_plans:
            project_id = item["project_id"]
            script_plan = item["script_plan"]
            user_prompt = build_step2_visual_user_prompt(script_plan)
            raw_plan, elapsed = _call_step2_visual_llm(
                llm_cfg=llm_cfg,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            total_llm_sec += elapsed
            raw_exact_first = _raw_exact_narration_matches(raw_plan, script_plan)
            norm_plan = normalize_slide_visual_plan(raw_plan, script_plan)
            contract = compose_visual_contract_from_plans(
                script_plan, norm_plan, project_id, script_plan["title"]
            )

            # Evaluate first-pass output
            vis_by_id = {s["slide_id"]: s for s in norm_plan["slides"]}
            con_by_id = {s["slide_id"]: s for s in contract["slides"]}
            first_pass_atomicity_errs: List[str] = []
            for s_slide in script_plan["slides"]:
                sid = s_slide["slide_id"]
                rec = _evaluate_slide(
                    project_id=project_id,
                    script_slide=s_slide,
                    visual_slide=vis_by_id[sid],
                    contract_slide=con_by_id[sid],
                    profile=profile,
                    raw_exact_match=raw_exact_first.get(sid, False),
                )
                slide_records_first_pass.append(rec)
                issues = visual_group_atomicity_issues(con_by_id[sid])
                if issues:
                    first_pass_atomicity_errs.append(
                        f"Visual group {issues[0]['group_id']} in {sid} describes multiple independent visual islands ({', '.join(issues[0]['signals'])})"
                    )

            # Mirror production 1-shot atomicity repair if first-pass fails validate_contract
            final_plan = norm_plan
            final_contract = contract
            raw_exact_final = dict(raw_exact_first)
            repaired = False
            repair_elapsed = 0.0
            try:
                validate_contract(contract, 1, 10, profile, enforce_reveal_atomicity=True)
                first_pass_valid = True
            except ContractError as exc:
                first_pass_valid = False
                if "multiple independent visual islands" in str(exc):
                    total_repair_calls += 1
                    repair_prompt = build_step2_visual_repair_user_prompt(
                        script_plan, norm_plan, str(exc)
                    )
                    raw_repaired, repair_elapsed = _call_step2_visual_llm(
                        llm_cfg=llm_cfg,
                        system_prompt=system_prompt,
                        user_prompt=repair_prompt,
                    )
                    total_llm_sec += repair_elapsed
                    try:
                        final_plan = normalize_slide_visual_plan(raw_repaired, script_plan)
                        final_contract = compose_visual_contract_from_plans(
                            script_plan, final_plan, project_id, script_plan["title"]
                        )
                        raw_exact_final = _raw_exact_narration_matches(raw_repaired, script_plan)
                        repaired = True
                    except PlanningError:
                        pass

            try:
                validate_contract(final_contract, 1, 10, profile, enforce_reveal_atomicity=True)
                final_valid = True
                final_err = ""
            except ContractError as exc:
                final_valid = False
                final_err = str(exc)

            f_vis_by_id = {s["slide_id"]: s for s in final_plan["slides"]}
            f_con_by_id = {s["slide_id"]: s for s in final_contract["slides"]}
            for s_slide in script_plan["slides"]:
                sid = s_slide["slide_id"]
                slide_records_final.append(
                    _evaluate_slide(
                        project_id=project_id,
                        script_slide=s_slide,
                        visual_slide=f_vis_by_id[sid],
                        contract_slide=f_con_by_id[sid],
                        profile=profile,
                        raw_exact_match=raw_exact_final.get(sid, False),
                    )
                )

            project_summaries.append(
                {
                    "project_id": project_id,
                    "slide_count": len(script_plan["slides"]),
                    "first_pass_sec": round(elapsed, 2),
                    "first_pass_valid": first_pass_valid,
                    "first_pass_atomicity_errors": first_pass_atomicity_errs,
                    "repaired": repaired,
                    "repair_sec": round(repair_elapsed, 2),
                    "final_valid": final_valid,
                    "final_error": final_err,
                }
            )
            print(
                f"[{arm}] {project_id}: slides={len(script_plan['slides'])} "
                f"t={elapsed:.2f}s first_valid={first_pass_valid} repaired={repaired} final_valid={final_valid}"
            )

        def _agg(records: List[Dict[str, Any]]) -> Dict[str, Any]:
            n = len(records)
            body_counts = [r["body_count"] for r in records]
            return {
                "total_slides": n,
                "single_body_slides": sum(1 for r in records if r["is_single_body"]),
                "single_body_rate": round(sum(1 for r in records if r["is_single_body"]) / n, 4),
                "multi_clause_single_body_slides": sum(
                    1 for r in records if r["is_multi_clause_single_body"]
                ),
                "avg_body_groups": round(statistics.mean(body_counts), 2),
                "median_body_groups": round(statistics.median(body_counts), 2),
                "total_body_groups": sum(body_counts),
                "exact_narration_match_slides": sum(
                    1 for r in records if r["exact_narration_match"]
                ),
                "raw_exact_narration_match_slides": sum(
                    1 for r in records if r.get("raw_exact_narration_match", True)
                ),
                "audit_collapsed_multi_island_slides": sum(
                    1 for r in records if r["audit_collapsed_signals"]
                ),
                "prod_atomicity_flagged_slides": sum(
                    1 for r in records if r["prod_atomicity_issues"]
                ),
                "step3_title_white_band_slides": sum(
                    1 for r in records if r["step3_has_title_white_band"]
                ),
                "step3_element_gap_rule_slides": sum(
                    1 for r in records if r["step3_has_element_gap_rule"]
                ),
            }

        payload = {
            "arm": arm,
            "model": llm_cfg["model"],
            "temperature": llm_cfg["temperature"],
            "prompt_hashes": {
                "visual_system": normalized_prompt_hash(prompts["visual_system"]),
                "visual_output_example": normalized_prompt_hash(prompts["visual_output_example"]),
                "step3_image_system": normalized_prompt_hash(default_step3_image_system_content()),
                "step3_non_overridable_rules": normalized_prompt_hash(step3_non_overridable_rules_prompt()),
            },
            "total_llm_sec": round(total_llm_sec, 2),
            "total_repair_calls": total_repair_calls,
            "summary_first_pass": _agg(slide_records_first_pass),
            "summary_final": _agg(slide_records_final),
            "projects": project_summaries,
            "slides_first_pass": slide_records_first_pass,
            "slides_final": slide_records_final,
        }

        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"step2_grouping_{arm}.json"
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved {out_path}")
        print(json.dumps(payload["summary_final"], ensure_ascii=False, indent=2))
        return out_path
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def compare_arms(out_dir: Path) -> Path:
    before_path = out_dir / "step2_grouping_before.json"
    after_path = out_dir / "step2_grouping_after.json"
    before = json.loads(before_path.read_text(encoding="utf-8"))
    after = json.loads(after_path.read_text(encoding="utf-8"))

    bf = before["summary_final"]
    af = after["summary_final"]
    bf1 = before["summary_first_pass"]
    af1 = after["summary_first_pass"]

    lines: List[str] = [
        "# Step 2 上游分组与 Step 3 标题留白优化 A/B 实测对比",
        "",
        f"- 模型：`{after['model']}`（`temperature={after['temperature']}`，非思考模式，与生产完全一致）",
        f"- 测试集：3 个真实项目共 **{af['total_slides']} 页**真实演讲稿（`70087afe_214547` 3 页、`03dcaa6c_210217` 4 页、`5841d4aa_220036` 前 5 页）",
        "",
        "## 核心指标对比（Final 输出）",
        "",
        "| 指标 | Before（优化前） | After（优化后） | 变化 |",
        "| --- | ---: | ---: | ---: |",
        f"| 单一正文组页面数（`body_count == 1`） | {bf['single_body_slides']}/{bf['total_slides']} ({bf['single_body_rate']*100:.1f}%) | {af['single_body_slides']}/{af['total_slides']} ({af['single_body_rate']*100:.1f}%) | {af['single_body_slides']-bf['single_body_slides']:+d} |",
        f"| 多句塌缩单组页数（长旁白/多句仍只分 1 组） | {bf['multi_clause_single_body_slides']}/{bf['total_slides']} | {af['multi_clause_single_body_slides']}/{af['total_slides']} | {af['multi_clause_single_body_slides']-bf['multi_clause_single_body_slides']:+d} |",
        f"| 页均正文视觉组数（avg body groups） | {bf['avg_body_groups']:.2f} | {af['avg_body_groups']:.2f} | {af['avg_body_groups']-bf['avg_body_groups']:+.2f} |",
        f"| 正文视觉组总数 | {bf['total_body_groups']} | {af['total_body_groups']} | {af['total_body_groups']-bf['total_body_groups']:+d} |",
        f"| 统一审计器检出「多岛塞单组」页数（Final） | {bf['audit_collapsed_multi_island_slides']}/{bf['total_slides']} | {af['audit_collapsed_multi_island_slides']}/{af['total_slides']} | {af['audit_collapsed_multi_island_slides']-bf['audit_collapsed_multi_island_slides']:+d} |",
        f"| 首轮即触发原子性门控拦截页数 | {bf1['prod_atomicity_flagged_slides']} (修复 {before['total_repair_calls']} 次) | {af1['prod_atomicity_flagged_slides']} (修复 {after['total_repair_calls']} 次) | - |",
        f"| 演讲稿逐字精确还原率（模型原样直出，零回退切字） | {bf.get('raw_exact_narration_match_slides', bf['exact_narration_match_slides'])}/{bf['total_slides']} | {af.get('raw_exact_narration_match_slides', af['exact_narration_match_slides'])}/{af['total_slides']} | - |",
        f"| Step 3 注入标题纯白隔离带硬规则 | {bf['step3_title_white_band_slides']}/{bf['total_slides']} | {af['step3_title_white_band_slides']}/{af['total_slides']} | {af['step3_title_white_band_slides']-bf['step3_title_white_band_slides']:+d} |",
        f"| Step 3 注入多元素纯白间隙硬规则 | {bf['step3_element_gap_rule_slides']}/{bf['total_slides']} | {af['step3_element_gap_rule_slides']}/{af['total_slides']} | {af['step3_element_gap_rule_slides']-bf['step3_element_gap_rule_slides']:+d} |",
        f"| Step 2 总 LLM 耗时 | {before['total_llm_sec']:.2f}s | {after['total_llm_sec']:.2f}s | {after['total_llm_sec']-before['total_llm_sec']:+.2f}s |",
        "",
        "## 逐页明细对比",
        "",
        "| 项目 / Slide | 标题 | Before 正文组数 | Before 审计告警 | After 正文组数 | After 审计告警 |",
        "| --- | --- | ---: | --- | ---: | --- |",
    ]

    for bs, as_ in zip(before["slides_final"], after["slides_final"]):
        b_sig = ", ".join(bs["audit_collapsed_signals"]) or "无"
        a_sig = ", ".join(as_["audit_collapsed_signals"]) or "无"
        lines.append(
            f"| `{bs['project_id']}/{bs['slide_id']}` | {bs['slide_title']} | {bs['body_count']} | {b_sig} | {as_['body_count']} | {a_sig} |"
        )

    lines.extend(["", "## 典型单页前后拆分实例", ""])
    highlight_keys = {
        ("03dcaa6c_210217", "slide_002"),
        ("03dcaa6c_210217", "slide_004"),
        ("70087afe_214547", "slide_002"),
        ("5841d4aa_220036", "slide_001"),
    }
    for bs, as_ in zip(before["slides_final"], after["slides_final"]):
        if (bs["project_id"], bs["slide_id"]) not in highlight_keys:
            continue
        lines.append(f"### `{bs['project_id']}/{bs['slide_id']}` — {bs['slide_title']}")
        lines.append(f"- **Before（{bs['body_count']} 个正文组）**：")
        for idx, (desc, nar) in enumerate(zip(bs["body_descriptions"], bs["body_narrations"]), 1):
            lines.append(f"  {idx}. 「{nar}」→ {desc}")
        lines.append(f"- **After（{as_['body_count']} 个正文组）**：")
        for idx, (desc, nar) in enumerate(zip(as_["body_descriptions"], as_["body_narrations"]), 1):
            lines.append(f"  {idx}. 「{nar}」→ {desc}")
        lines.append("")

    report_path = out_dir / "step2_grouping_ab.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote comparison report to {report_path}")
    return report_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=["before", "after", "compare"], required=True)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    if args.arm == "compare":
        compare_arms(out_dir)
    else:
        run_arm(args.arm, out_dir)


if __name__ == "__main__":
    main()
