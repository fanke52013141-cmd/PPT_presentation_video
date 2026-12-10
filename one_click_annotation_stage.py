"""One-click execution of optional handwritten annotation."""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger("PPTStudio.OneClick")


def _poll_annotation_job_until_terminal(
    ann_service: Any,
    db: Any,
    project_id: str,
    job_id: str,
    *,
    timeout_sec: float = 600.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while True:
        job = ann_service.get_job(db, project_id, job_id)
        state = str(job.get("status") or "").strip().lower()
        if state == "succeeded":
            return job
        if state in {"failed", "error", "cancelled", "interrupted"}:
            detail = str(job.get("error") or job.get("error_detail") or state)
            raise RuntimeError(f"勾画标注任务失败({job.get('job_type')}): {detail}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"勾画标注任务超时({job.get('job_type')}): {job_id}")
        time.sleep(0.5)


def _run_auto_annotation_stage(
    project: Any,
    db: Any,
    project_id: str,
    slide_ids: list[str],
    *,
    enabled: bool,
) -> str:
    """Execute or record skip decision for visible Step 6 (internal Step 10)."""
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

    if not enabled:
        # Record an explicit "no_annotations" decision if not already enabled by user,
        # so visible Step 6 is cleanly decided and never blocks Step 8 export.
        if settings_info.get("enabled") is not True and settings_info.get("decision") != "no_annotations":
            try:
                ann_service.update_settings(
                    db,
                    project_id,
                    {"expected_revision": current_rev, "enabled": False, "decision": "no_annotations"},
                )
            except Exception as exc:
                logger.debug("Auto-annotation skip decision skipped for %s: %s", project_id, exc)
        return "已跳过勾画标注（未启用 AI 勾画标注）"

    if settings_info.get("enabled") is not True or settings_info.get("decision") == "no_annotations":
        updated = ann_service.update_settings(
            db,
            project_id,
            {"expected_revision": current_rev, "enabled": True, "decision": "none"},
        )
        current_rev = int(updated.get("revision", current_rev) or current_rev)
        summary = ann_service.get_summary(db, project_id)

    if not slide_ids:
        return "勾画标注完成（无页面）"

    from fastapi import HTTPException

    def run_job(operation, pages):
        submitted = ann_service.submit_job(db, project_id, {"operation": operation, "slide_ids": pages})
        job = _poll_annotation_job_until_terminal(ann_service, db, project_id, str(submitted["job_id"]))
        return {row["slide_id"]: row for row in (job.get("result") or {}).get("slides", [])}

    def active_items(page):
        return [item for item in page.get("items", []) if item.get("status", {}).get("content") != "disabled"]

    pages = {sid: ann_service.get_slide(db, project_id, sid) for sid in slide_ids}
    invalid = {row.get("slide_id") for row in summary.get("readiness", {}).get("blocking", [])}
    confirmed = {
        sid for sid, page in pages.items() if sid not in invalid and active_items(page)
        and all(item.get("status", {}).get("content") == "confirmed" for item in active_items(page))
    }
    need_plan = [sid for sid, page in pages.items() if not active_items(page)]
    empty = set()
    errors = []
    for index in range(0, len(need_plan), 40):
        batch = need_plan[index:index + 40]
        try:
            detected = run_job("detect_text", batch)
            ready = [sid for sid in batch if detected.get(sid, {}).get("status") in {"detected", "cached"}]
            errors.extend(f"{sid} 文字识别未完成" for sid in batch if sid not in ready)
            planned = run_job("plan", ready) if ready else {}
        except RuntimeError as exc:
            errors.append(f"{'、'.join(batch)} {exc}")
            continue
        for sid in ready:
            outcome = planned.get(sid, {})
            if outcome.get("status") != "planned":
                errors.append(f"{sid} 批注规划未完成（{outcome.get('status') or '缺少结果'}）")
                continue
            pages[sid] = ann_service.get_slide(db, project_id, sid)
            if not active_items(pages[sid]):
                if outcome.get("review_issues"):
                    errors.append(f"{sid} 批注建议未通过（{'、'.join(outcome['review_issues'])}）")
                elif outcome.get("added") == 0:
                    empty.add(sid)
                else:
                    errors.append(f"{sid} 的批注在规划完成后发生变化")

    for sid, page in pages.items():
        if sid in confirmed or not active_items(page):
            continue
        payload = {"expected_revision": int(page.get("revision", 0) or 0)}
        try:
            try:
                ann_service.confirm_slide(db, project_id, sid, payload)
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                issues = detail.get("items", [])
                if (detail.get("code") != "annotation_prepare_failed" or not issues
                        or any(issue.get("reason") != "anchor_unresolved" for issue in issues)):
                    raise
                aligned = run_job("align", [sid])
                if aligned.get(sid, {}).get("status") != "aligned":
                    raise RuntimeError("音频文字定位未完成")
                ann_service.confirm_slide(db, project_id, sid, payload)
            confirmed.add(sid)
        except (HTTPException, RuntimeError) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            errors.append(f"{sid} {detail}")

    if errors:
        raise RuntimeError(f"已确认 {len(confirmed)} 页，无勾画 {len(empty)} 页。{'；'.join(errors)}")
    if len(empty) == len(slide_ids):
        ann_service.update_settings(db, project_id, {
            "expected_revision": current_rev, "enabled": False, "decision": "no_annotations",
        })
    return f"AI 勾画标注已确认 {len(confirmed)}/{len(slide_ids)} 页，无勾画 {len(empty)} 页"
