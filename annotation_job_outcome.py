"""Separate worker termination from page-level business results (including old jobs)."""
from __future__ import annotations

from typing import Any

BATCH_TYPES = {"annotation_detect", "annotation_plan", "annotation_align"}


def annotation_job_outcome(job: Any) -> dict:
    """Project one persisted job onto the same Web, Agent and operation view.

    A worker may have visited every page even though none had the required
    inputs. Keep the existing execution vocabulary; never derive usable pages
    from status/progress alone. Do not leak input text, paths or provider errors.
    """
    if job.job_type not in BATCH_TYPES or job.status in {"queued", "running"}:
        return {}
    payload = job.get_payload()
    rows = (payload.get("result") or {}).get("slides") or []
    by_id = {r["slide_id"]: r for r in rows if isinstance(r, dict) and r.get("slide_id")}
    requested = [r["slide_id"] for r in payload.get("slides", []) if isinstance(r, dict) and r.get("slide_id")]
    retry, blocked, review, pages = [], [], [], []
    for sid in requested or list(by_id):
        row = by_id.get(sid, {})
        status = row.get("status", "not_run")
        if status == "skipped" or row.get("missing"):
            reason = row.get("reason") or "missing_inputs"
            blocked.append(sid)
        elif status == "planned" and (row.get("review_issues") or row.get("needs_review")):
            reason = "review_required"
            review.append(sid)
        elif status in {"detected", "cached", "planned", "aligned"}:
            reason = "completed"
        else:
            reason = status if status in {"stale_input", "failed", "not_run", "cancelled"} else "failed"
            retry.append(sid)
        pages.append({"slide_id": sid, "status": status, "reason": reason,
                      **({"missing": row["missing"]} if row.get("missing") else {})})
    if job.status in {"interrupted", "cancelled"}:
        outcome = job.status
    elif not pages or job.status == "failed":
        outcome = "failed"
    elif len(retry) + len(blocked) + len(review) == 0:
        outcome = "completed"
    elif len(retry) + len(blocked) + len(review) < len(pages):
        outcome = "partial"
    else:
        outcome = "failed" if retry else "blocked"
    return {"outcome": outcome, "retry_slide_ids": retry, "blocked_slide_ids": blocked,
            "review_slide_ids": review, "page_outcomes": pages}
