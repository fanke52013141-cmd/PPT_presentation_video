"""One-click execution of optional handwritten annotation."""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger("PPTStudio.OneClick")


class AnnotationPausedByUser(RuntimeError):
    """Raised when the user requests pause while an annotation job is running."""


def _default_poll_timeout_sec() -> float:
    try:
        import generation_governor

        return max(600.0, float(generation_governor.get_generation_governor().max_wait_sec))
    except Exception:
        return 1800.0


def _poll_annotation_job_until_terminal(
    ann_service: Any,
    db: Any,
    project_id: str,
    job_id: str,
    *,
    timeout_sec: float | None = None,
    pause_requested: Any = None,
) -> dict[str, Any]:
    effective_timeout = _default_poll_timeout_sec() if timeout_sec is None else float(timeout_sec)
    deadline = time.monotonic() + effective_timeout
    while True:
        if callable(pause_requested) and pause_requested():
            try:
                ann_service.cancel_job(db, project_id, job_id)
            except Exception:
                pass
            raise AnnotationPausedByUser("用户已请求暂停，已取消当前勾画标注任务")
        job = ann_service.get_job(db, project_id, job_id)
        state = str(job.get("status") or "").strip().lower()
        if state == "succeeded" or (state == "failed" and (job.get("result") or {}).get("slides")):
            return job
        if state in {"failed", "error", "cancelled", "interrupted"}:
            detail = str(job.get("error") or job.get("error_detail") or state)
            raise RuntimeError(f"勾画标注任务失败({job.get('job_type')}): {detail}")
        if time.monotonic() >= deadline:
            ann_service.cancel_job(db, project_id, job_id)
            raise RuntimeError(f"勾画标注任务超时({job.get('job_type')}): {job_id}")
        time.sleep(0.5)


def _run_auto_annotation_stage(
    project: Any,
    db: Any,
    project_id: str,
    slide_ids: list[str],
    *,
    enabled: bool,
    review_policy: str | None = None,
    pause_requested: Any = None,
) -> str:
    """Execute or record skip decision for visible Step 6 (internal Step 10)."""
    from project_config_runtime import get_config_value

    policy = str(
        review_policy
        if review_policy is not None
        else get_config_value(project, "automation.annotation_review_policy", "pause_on_review")
    ).strip().lower()
    if policy not in {
        "pause_on_review",
        "confirm_clean_skip_review",
        "confirm_clean_items_drop_dirty",
    }:
        policy = "pause_on_review"
    drop_dirty_mode = policy == "confirm_clean_items_drop_dirty"
    try:
        from annotation_service import get_annotation_service

        ann_service = get_annotation_service()
    except RuntimeError as exc:
        if enabled:
            raise RuntimeError("已启用自动勾画，但勾画服务尚未配置") from exc
        return "跳过勾画标注（未配置勾画服务）"

    summary = ann_service.get_summary(db, project_id)
    settings_info = summary.get("settings") if isinstance(summary.get("settings"), dict) else {}
    current_rev = int(settings_info.get("revision", 0) or 0)

    from annotation_auto_state import (
        begin_attempt, current_empty, current_rejection, explicitly_off, finish_attempt, read_scope,
    )
    from fastapi import HTTPException

    if explicitly_off(settings_info):
        return "已按当前项目选择跳过勾画标注，原有内容已保留"
    if not enabled:
        if settings_info.get("enabled") is not True:
            ann_service.update_settings(db, project_id, {
                "expected_revision": current_rev, "enabled": False, "decision": "no_annotations",
            })
        return "已跳过勾画标注（未启用 AI 勾画标注）"
    if not slide_ids:
        return "勾画标注完成（无页面）"

    def active_items(page):
        return [item for item in page.get("items", []) if item.get("status", {}).get("content") != "disabled"]

    def user_owned(item):
        protection = item.get("protection") or {}
        return (protection.get("source") == "manual"
                or bool(protection.get("modified_fields")) or bool(protection.get("locked")))

    run_dir = getattr(project, "run_dir", None)
    previous = read_scope(run_dir).get("pages", {})
    pages = {sid: ann_service.get_slide(db, project_id, sid) for sid in slide_ids}
    invalid = {row.get("slide_id") for row in summary.get("readiness", {}).get("blocking", [])
               if not row.get("reason", "").startswith("auto_")}
    confirmed = {
        sid for sid, page in pages.items() if sid not in invalid and active_items(page)
        and all(item.get("status", {}).get("content") == "confirmed" for item in active_items(page))
    }
    # A fully confirmed project can be resumed without rewriting a single file.
    if (len(confirmed) == len(slide_ids) and settings_info.get("enabled") is True
            and summary.get("readiness", {}).get("can_render", True)):
        return f"AI 勾画标注已确认 {len(confirmed)}/{len(slide_ids)} 页，无勾画 0 页"

    rows = {sid: {"state": "confirmed"} for sid in confirmed}
    need_plan = []
    errors = []
    for sid, page in pages.items():
        if active_items(page):
            continue
        if page.get("items") or (run_dir and page.get("revision", 0)):
            # A user explicitly disabled every item or removed the final one.
            rows[sid] = {"state": "manual_skip"}
        elif current_empty(run_dir, sid, previous.get(sid, {})):
            rows[sid] = previous[sid]
        elif current_rejection(run_dir, sid):
            rows[sid] = {"state": "review", "reason": "review_required"}
            errors.append(f"{sid} 上次建议未通过，请手动勾画或调整讲稿、提示词后继续")
        else:
            need_plan.append(sid)
    guard = begin_attempt(run_dir, current_rev, pages, rows) if run_dir else None
    internal = {"auto_guard": guard} if guard else {}

    def run_job(operation, subset):
        submitted = ann_service.submit_job(db, project_id, {
            "operation": operation, "slide_ids": subset,
        }, **internal)
        job = _poll_annotation_job_until_terminal(
            ann_service, db, project_id, str(submitted["job_id"]),
            pause_requested=pause_requested,
        )
        return {row["slide_id"]: row for row in (job.get("result") or {}).get("slides", [])}

    def problem(sid, reason, message):
        rows[sid] = {"state": "review" if reason in {"review_required", "manual_draft"} else "failed",
                     "reason": reason}
        errors.append(f"{sid} {message}")

    for index in range(0, len(need_plan), 40):
        batch = need_plan[index:index + 40]
        try:
            detected = run_job("detect_text", batch)
            ready = [sid for sid in batch if detected.get(sid, {}).get("status") in {"detected", "cached"}]
            for sid in batch:
                if sid not in ready:
                    problem(sid, "ocr_failed", "文字识别未完成，请检查页面图片和识别服务")
            planned = run_job("plan", ready) if ready else {}
        except (RuntimeError, HTTPException) as exc:
            for sid in batch:
                if sid not in rows:
                    problem(sid, "auto_plan_failed", _failure_message(exc))
            continue
        for sid in ready:
            outcome = planned.get(sid, {})
            if outcome.get("status") != "planned":
                reason = outcome.get("reason") or outcome.get("status") or "not_run"
                message = {"missing_inputs": "缺少讲稿语块或图片，请补齐后继续",
                           "no_text_layout": "缺少文字布局，请重新识别",
                           "stale_input": "页面已修改，请用当前版本继续"}.get(reason, "规划未完成，请重试此页")
                problem(sid, reason, message)
                continue
            page = pages[sid] = ann_service.get_slide(db, project_id, sid)
            if guard:
                if outcome.get("page_revision") != page.get("revision"):
                    problem(sid, "stale_input", "页面已修改，保留原有内容")
                    continue
                guard["revisions"][sid] = page["revision"]
            if active_items(page) and (outcome.get("review_issues") or outcome.get("needs_review")):
                if drop_dirty_mode:
                    dirty_ids = _collect_dirty_item_ids(page, user_owned)
                    if dirty_ids:
                        patched = _disable_dirty_items(ann_service, db, project_id, sid, page, dirty_ids)
                        if patched is not None:
                            page = pages[sid] = patched
                            if guard:
                                guard["revisions"][sid] = page["revision"]
                    if not active_items(page):
                        rows[sid] = {"state": "auto_skipped", "reason": "all_items_dropped_dirty"}
                else:
                    # Some candidates were rejected. A subsequent resume must not
                    # silently reinterpret the surviving subset as fully validated.
                    problem(sid, "review_required", "有候选未通过，请核对保留的勾画后确认")
            elif not active_items(page):
                if outcome.get("review_issues"):
                    problem(sid, "review_required",
                            f"批注建议未通过（{'、'.join(outcome['review_issues'])}），请手动勾画或调整讲稿、提示词后继续")
                elif outcome.get("added") == 0:
                    rows[sid] = {"state": "empty", "inputs": outcome.get("inputs")}
                else:
                    problem(sid, "stale_input", "批注在规划完成后发生变化")

    need_align: list[tuple[str, dict[str, Any]]] = []
    for sid, page in pages.items():
        if sid in rows:
            continue
        if not drop_dirty_mode and (
            previous.get(sid, {}).get("partial_plan")  # legacy incomplete attempts
            or (page.get("ai_suggestion_snapshot") or {}).get("review_issues")
        ):
            problem(sid, "review_required", "有候选未通过，请核对保留的勾画后确认")
            continue
        if any(user_owned(item) for item in active_items(page)):
            problem(sid, "manual_draft", "有手工调整，请确认后再继续")
            continue
        if drop_dirty_mode:
            dirty_ids = _collect_dirty_item_ids(page, user_owned)
            if dirty_ids:
                patched = _disable_dirty_items(ann_service, db, project_id, sid, page, dirty_ids)
                if patched is not None:
                    page = pages[sid] = patched
                    if guard:
                        guard["revisions"][sid] = page["revision"]
            if not active_items(page):
                rows[sid] = {"state": "auto_skipped", "reason": "all_items_dropped_dirty"}
                continue
        payload = {"expected_revision": int(page.get("revision", 0) or 0)}
        try:
            result = ann_service.confirm_slide(db, project_id, sid, payload, **internal)
            if guard:
                guard["revisions"][sid] = result["revision"]
            confirmed.add(sid)
            rows[sid] = {"state": "confirmed"}
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            issues = detail.get("items", [])
            if (detail.get("code") == "annotation_prepare_failed" and issues
                    and all(issue.get("reason") == "anchor_unresolved" for issue in issues)):
                need_align.append((sid, payload))
            elif drop_dirty_mode and issues:
                confirmed_after_drop = _drop_failing_items_and_confirm(
                    ann_service, db, project_id, sid, page, issues, user_owned, guard, internal,
                )
                if confirmed_after_drop == "confirmed":
                    confirmed.add(sid)
                    rows[sid] = {"state": "confirmed"}
                elif confirmed_after_drop == "empty":
                    rows[sid] = {"state": "auto_skipped", "reason": "all_items_dropped_dirty"}
                else:
                    problem(sid, "review_required", _failure_message(exc))
            else:
                problem(sid, "review_required", _failure_message(exc))
        except RuntimeError as exc:
            problem(sid, "review_required", _failure_message(exc))

    # Batch-align all slides with unresolved audio anchors in one job per chunk
    # so WhisperX / ASR loads once instead of once per slide.
    for index in range(0, len(need_align), 40):
        chunk = need_align[index:index + 40]
        chunk_ids = [sid for sid, _ in chunk]
        try:
            aligned = run_job("align", chunk_ids)
        except (RuntimeError, HTTPException) as exc:
            for sid, _ in chunk:
                problem(sid, "review_required", _failure_message(exc))
            continue
        for sid, payload in chunk:
            if aligned.get(sid, {}).get("status") != "aligned":
                problem(sid, "review_required", "音频文字定位未完成")
                continue
            try:
                result = ann_service.confirm_slide(db, project_id, sid, payload, **internal)
                if guard:
                    guard["revisions"][sid] = result["revision"]
                confirmed.add(sid)
                rows[sid] = {"state": "confirmed"}
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                issues = detail.get("items", [])
                if drop_dirty_mode and issues:
                    latest_page = ann_service.get_slide(db, project_id, sid)
                    outcome_state = _drop_failing_items_and_confirm(
                        ann_service, db, project_id, sid, latest_page, issues, user_owned, guard, internal,
                    )
                    if outcome_state == "confirmed":
                        confirmed.add(sid)
                        rows[sid] = {"state": "confirmed"}
                        continue
                    if outcome_state == "empty":
                        rows[sid] = {"state": "auto_skipped", "reason": "all_items_dropped_dirty"}
                        continue
                problem(sid, "review_required", _failure_message(exc))
            except RuntimeError as exc:
                problem(sid, "review_required", _failure_message(exc))

    empty = sum(row["state"] in {"empty", "manual_skip"} for row in rows.values())

    def apply():
        if confirmed and settings_info.get("enabled") is not True:
            ann_service.update_settings(db, project_id, {
                "expected_revision": current_rev, "enabled": True, "decision": "none",
            })

    skip_review_errors = policy in {"confirm_clean_skip_review", "confirm_clean_items_drop_dirty"} and bool(errors)
    if skip_review_errors:
        # Mark skipped pages explicitly as auto_skipped so render readiness and
        # confirmed_output_page cleanly skip their drafts while keeping them in
        # the editor for optional later review.
        for sid, row in list(rows.items()):
            if isinstance(row, dict) and row.get("state") in {"review", "failed"}:
                rows[sid] = {**row, "state": "auto_skipped"}
    should_apply = (not errors) or skip_review_errors
    if guard:
        finish_attempt(run_dir, guard, rows, apply if should_apply else None)
    elif should_apply:
        apply()
    if errors:
        if skip_review_errors:
            logger.warning(
                "One-click annotation confirm_clean_skip_review skipped %d slide(s) for project %s: %s",
                len(errors), project_id, "；".join(errors),
            )
            return (
                f"AI 勾画标注已确认 {len(confirmed)}/{len(slide_ids)} 页，"
                f"跳过需核对 {len(errors)} 页，无勾画 {empty} 页"
            )
        raise RuntimeError(f"已确认 {len(confirmed)} 页，无勾画 {empty} 页。{'；'.join(errors)}")
    return f"AI 勾画标注已确认 {len(confirmed)}/{len(slide_ids)} 页，无勾画 {empty} 页"


def _collect_dirty_item_ids(page: dict[str, Any], user_owned: Any) -> list[str]:
    """Identify non-user-owned active items that failed spatial/review checks."""
    dirty: list[str] = []
    for item in page.get("items", []) or []:
        if not isinstance(item, dict):
            continue
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        if status.get("content") == "disabled" or user_owned(item):
            continue
        aid = str(item.get("annotation_id") or "")
        if not aid:
            continue
        timing = item.get("timing") if isinstance(item.get("timing"), dict) else {}
        if (
            status.get("spatial") not in {"valid", None}
            or bool(item.get("review_issues"))
            or bool(timing.get("calibration_stale"))
        ):
            dirty.append(aid)
    return dirty


def _disable_dirty_items(
    ann_service: Any,
    db: Any,
    project_id: str,
    slide_id: str,
    page: dict[str, Any],
    dirty_ids: list[str],
) -> dict[str, Any] | None:
    if not dirty_ids:
        return page
    ops = [
        {"op": "update", "annotation_id": aid, "patch": {"status": {"content": "disabled"}}}
        for aid in dict.fromkeys(dirty_ids)
    ]
    try:
        patched = ann_service.patch_slide(
            db,
            project_id,
            slide_id,
            {
                "expected_revision": int(page.get("revision", 0) or 0),
                "operations": ops,
            },
        )
        return patched if isinstance(patched, dict) else ann_service.get_slide(db, project_id, slide_id)
    except Exception:
        return None


def _drop_failing_items_and_confirm(
    ann_service: Any,
    db: Any,
    project_id: str,
    slide_id: str,
    page: dict[str, Any],
    issues: list[Any],
    user_owned: Any,
    guard: Any,
    internal: dict[str, Any],
) -> str:
    """Drop only the failing items reported by confirm_slide and confirm surviving clean items."""
    by_id = {
        str(item.get("annotation_id") or ""): item
        for item in (page.get("items") or [])
        if isinstance(item, dict)
    }
    failing_ids = [
        str(issue.get("annotation_id") or "")
        for issue in issues
        if isinstance(issue, dict) and issue.get("annotation_id")
    ]
    droppable = [
        aid for aid in dict.fromkeys(failing_ids)
        if aid in by_id and not user_owned(by_id[aid])
    ]
    if not droppable:
        return "failed"
    patched = _disable_dirty_items(ann_service, db, project_id, slide_id, page, droppable)
    if patched is None:
        return "failed"
    if guard:
        guard["revisions"][slide_id] = patched["revision"]
    surviving = [
        item for item in (patched.get("items") or [])
        if isinstance(item, dict) and (item.get("status") or {}).get("content") != "disabled"
    ]
    if not surviving:
        return "empty"
    try:
        result = ann_service.confirm_slide(
            db,
            project_id,
            slide_id,
            {"expected_revision": int(patched.get("revision", 0) or 0)},
            **internal,
        )
        if guard:
            guard["revisions"][slide_id] = result["revision"]
        return "confirmed"
    except Exception:
        return "failed"


def _failure_message(exc):
    """Keep raw provider errors and Python dictionaries out of the editor."""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return {
            "review_required": "候选文字或位置需核对，请打开本页确认",
            "spatial_review_required": "图片位置已变化，请重新选中标注区域",
            "annotation_prepare_failed": "请检查标注触发词与音频时间",
            "annotation_attempt_stale": "项目选择已更改，保留了最新修改",
            "revision_conflict": "页面已修改，请刷新后继续",
        }.get(detail.get("code"), "勾画未完成，请打开本页检查")
    if getattr(exc, "status_code", None) == 503:
        return "勾画服务未配置，请检查模型设置或选择不使用勾画"
    return "勾画任务未完成，请检查本页素材后重试"
