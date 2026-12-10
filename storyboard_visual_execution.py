"""Generate and repair Step 2B visual plans under bounded parallelism."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from typing import Any, Callable, Dict, List, Optional
import uuid

from fastapi import HTTPException

import generation_control
from storyboard_planning import (
    PlanningError,
    _step2_script_plan_fingerprint,
    build_step2_visual_repair_user_prompt,
    build_step2_visual_user_prompt,
    normalize_slide_visual_plan,
)
from storyboard_prompt_templates import compose_step2_system_prompt

logger = logging.getLogger("PPTStudio.Storyboard")


@dataclass(frozen=True)
class VisualPlanningRuntime:
    read_prompts: Callable[..., Any]
    uses_legacy_prompt: Callable[[str], bool]
    write_json: Callable[..., None]
    log_project: Callable[..., None]
    run_llm: Callable[..., Any]
    apply_reveal_mode: Callable[..., Any]
    planning_error: Callable[..., HTTPException]
    visual_plan_path: Callable[..., str]


def execute_visual_plan(
    project: Any,
    script_plan: Dict[str, Any],
    *,
    runtime: VisualPlanningRuntime,
    repair_validation_error: str = "",
    previous_visual_plan: Optional[Dict[str, Any]] = None,
    _persist: bool = True,
    _allow_chunking: bool = True,
) -> Dict[str, Any]:
    """Generate a visual plan, with chunked parallelism for long articles and
    targeted failing-slides-only atomicity repair."""
    prompts = runtime.read_prompts(project)
    if runtime.uses_legacy_prompt(prompts["visual_system"]):
        raise HTTPException(
            status_code=409,
            detail=(
                "当前 Slides→可视化 Prompt 仍依赖旧字段 body_points/narration_segments，"
                "但 Step 2B 现在只接收 slide_id、slide_title 和完整 narration，不接收页面副标题。"
                "请载入最新内置模板或升级该自定义模板后再生成。"
            ),
        )
    all_script_slides = [
        s for s in (script_plan.get("slides") or []) if isinstance(s, dict)
    ]
    is_targeted_repair = bool(str(repair_validation_error or "").strip())
    chunk_size = max(4, int(os.environ.get("PPT_STUDIO_STEP2B_CHUNK_SIZE", "8") or "8"))
    if _allow_chunking and not is_targeted_repair and len(all_script_slides) > chunk_size:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from account_context import get_current_account_id, reset_current_account_id, set_current_account_id

        account_id = get_current_account_id()
        chunks = [
            {"title": script_plan.get("title", ""), "slides": all_script_slides[i : i + chunk_size]}
            for i in range(0, len(all_script_slides), chunk_size)
        ]

        def _run_chunk(sub_plan: Dict[str, Any]) -> List[Dict[str, Any]]:
            tok = set_current_account_id(account_id)
            try:
                res = execute_visual_plan(
                    project,
                    sub_plan,
                    runtime=runtime,
                    _persist=False,
                    _allow_chunking=False,
                )
                return list((res.get("visual_plan") or {}).get("slides") or [])
            finally:
                reset_current_account_id(tok)

        merged_by_id: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(3, len(chunks)), thread_name_prefix="step2b-chunk") as pool:
            futs = [pool.submit(_run_chunk, chunk) for chunk in chunks]
            for fut in as_completed(futs):
                for s in fut.result():
                    sid = str(s.get("slide_id") or "")
                    if sid:
                        merged_by_id[sid] = s
        ordered_slides = [
            merged_by_id[str(s.get("slide_id") or "")]
            for s in all_script_slides
            if str(s.get("slide_id") or "") in merged_by_id
        ]
        merged_plan: Dict[str, Any] = {
            "slides": ordered_slides,
            "source_script_hash": _step2_script_plan_fingerprint(script_plan),
        }
        if _persist:
            runtime.write_json(runtime.visual_plan_path(project), merged_plan)
            runtime.log_project(
                project,
                "step2_visual_plan_written",
                trace_id=uuid.uuid4().hex[:8],
                slide_count=len(ordered_slides),
                source="chunked_parallel_generation",
                chunk_count=len(chunks),
            )
        return {"success": True, "visual_plan": merged_plan}

    script_slide_ids = [
        str(s.get("slide_id") or "").strip()
        for s in all_script_slides
    ]
    from canvas_profile_service import get_project_canvas
    from project_config_runtime import project_layout_density, project_layout_mode, project_slide_title_enabled
    from scripts.visual_group_semantics import independent_visual_island_signals

    project_canvas = get_project_canvas(project)
    title_enabled = project_slide_title_enabled(project)
    layout_mode = project_layout_mode(project)
    layout_density = project_layout_density(project)
    max_retries = 0 if is_targeted_repair else 2
    last_error: Optional[str] = None
    for attempt in range(1, max_retries + 2):
        generation_control.checkpoint(str(getattr(project, 'id', '')), 'storyboard_visual')
        trace_id = uuid.uuid4().hex[:8]
        system_prompt = compose_step2_system_prompt(
            prompts["visual_system"], prompts["visual_output_example"]
        )
        user_prompt = (
            build_step2_visual_repair_user_prompt(
                script_plan,
                previous_visual_plan or {},
                repair_validation_error,
                canvas_profile=project_canvas,
                title_enabled=title_enabled,
                layout_mode=layout_mode,
                layout_density=layout_density,
            )
            if is_targeted_repair
            else build_step2_visual_user_prompt(
                script_plan,
                canvas_profile=project_canvas,
                title_enabled=title_enabled,
                layout_mode=layout_mode,
                layout_density=layout_density,
            )
        )
        if attempt > 1:
            retry_issue = str(last_error or "")
            title_retry_clause = (
                "每页都要有且仅有一个开头的 title 元素，并至少有一个 role 为 body、visual_description 非空的正文视觉元素。"
                if title_enabled
                else "当前项目已关闭页面主标题，每页不得输出 role 为 title 的元素，须直接以一个或多个 role 为 body、visual_description 非空的正文视觉元素开头。"
            )
            user_prompt += (
                "\n\n上一次可视化规划未通过校验："
                f"{retry_issue}。请重新输出全部页面，{title_retry_clause}"
                "每个元素都要对应非空演讲片段，所有片段按顺序拼接须覆盖该页原演讲稿。"
                f"必须包含这些 slide_id：{', '.join(script_slide_ids)}。"
            )
            runtime.log_project(
                project,
                "step2_visual_plan_retry",
                trace_id=trace_id,
                attempt=attempt,
                reason=last_error or "incomplete",
            )
        raw_plan = runtime.run_llm(
            project=project,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            artifact_prefix="step2_visual_plan",
            schema_hint=prompts["visual_output_example"],
            trace_id=trace_id,
        )
        try:
            plan = runtime.apply_reveal_mode(
                normalize_slide_visual_plan(
                    raw_plan,
                    script_plan,
                    require_title=title_enabled,
                    layout_mode=layout_mode,
                ),
                project,
            )
        except PlanningError as exc:
            last_error = str(exc)
            if attempt <= max_retries:
                logger.warning(
                    "Step 2B visual plan attempt %d/%d failed: %s",
                    attempt, max_retries + 1, last_error,
                )
                continue
            raise runtime.planning_error(exc, 502)
        generation_control.checkpoint(str(getattr(project, 'id', '')), 'storyboard_visual')
        # Catch multi-island violations directly in Step 2B (when Mask is enabled)
        # with at most 1 bounded targeted repair instead of letting them fail at Step 4.
        if not is_targeted_repair and bool(getattr(project, "mask_enabled", True)):
            atomicity_errs: List[str] = []
            failing_slide_ids: set[str] = set()
            for s in plan.get("slides", []) or []:
                if not isinstance(s, dict):
                    continue
                sid = str(s.get("slide_id") or "")
                for el in s.get("visual_elements", []) or []:
                    if not isinstance(el, dict) or str(el.get("role") or "").lower() == "title":
                        continue
                    if str(el.get("reveal_mode") or "").lower() == "together":
                        continue
                    sigs = independent_visual_island_signals(el.get("visual_description"))
                    if sigs:
                        failing_slide_ids.add(sid)
                        atomicity_errs.append(
                            f"{sid}/{el.get('element_id')} 含多个独立视觉岛({','.join(sigs)})，"
                            "请按原文边界拆分为多个独立 body 元素"
                        )
            if atomicity_errs:
                runtime.log_project(
                    project,
                    "step2_visual_plan_atomicity_repair_triggered",
                    trace_id=trace_id,
                    issue_count=len(atomicity_errs),
                    failing_slides=sorted(failing_slide_ids),
                    issues=atomicity_errs[:6],
                )
                try:
                    # Only repair the failing slides instead of re-generating every passing slide
                    sub_script = {
                        "title": script_plan.get("title", ""),
                        "slides": [
                            s for s in all_script_slides
                            if str(s.get("slide_id") or "") in failing_slide_ids
                        ],
                    }
                    sub_prev = {
                        "slides": [
                            s for s in (plan.get("slides") or [])
                            if isinstance(s, dict) and str(s.get("slide_id") or "") in failing_slide_ids
                        ]
                    }
                    repaired_res = execute_visual_plan(
                        project,
                        sub_script,
                        runtime=runtime,
                        repair_validation_error="；".join(atomicity_errs),
                        previous_visual_plan=sub_prev,
                        _persist=False,
                        _allow_chunking=False,
                    )
                    repaired_by_id = {
                        str(s.get("slide_id") or ""): s
                        for s in ((repaired_res.get("visual_plan") or {}).get("slides") or [])
                        if isinstance(s, dict) and s.get("slide_id")
                    }
                    plan["slides"] = [
                        repaired_by_id.get(str(s.get("slide_id") or ""), s)
                        for s in (plan.get("slides") or [])
                        if isinstance(s, dict)
                    ]
                except Exception as repair_exc:
                    logger.warning("Step 2B targeted atomicity repair fell back to initial plan: %s", repair_exc)
        plan["source_script_hash"] = _step2_script_plan_fingerprint(script_plan)
        if _persist:
            runtime.write_json(runtime.visual_plan_path(project), plan)
            runtime.log_project(
                project,
                "step2_visual_plan_written",
                trace_id=trace_id,
                slide_count=len(plan.get("slides", [])),
                source="atomicity_targeted_repair" if is_targeted_repair else "initial_generation",
            )
        return {"success": True, "visual_plan": plan}
