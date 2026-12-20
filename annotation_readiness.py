"""Read-only annotation gate shared by editor, Agent, resume and video export."""
from __future__ import annotations

from annotation_auto_state import current_empty, explicitly_off, read_scope
from annotation_build import (
    AnnotationBuildError, confirmed_output_page, file_hash, stale_anchor_issues, stale_spatial_issues, validate_timeline,
)
from annotation_store import AnnotationStore, AnnotationStoreDependencies
from pipeline_lifecycle import write_json_atomic


def annotation_readiness(store, settings, run_dir, slide_ids, canvas):
    """Only automatic attempts own a coverage requirement.

    Manually annotating slide one never obliges the user to annotate the rest.
    Conversely a failed, empty result for an automatic target isn't approval.
    """
    ready = {"can_render": True, "reason": "", "blocking": []}
    if settings and explicitly_off(settings.to_dict()):
        return ready
    scope = read_scope(run_dir)
    enabled = bool(settings and settings.enabled)
    if not enabled and not scope:
        return ready
    scope_rows = scope.get("pages", {})
    blocking, targets, skipped = [], [], {}
    for sid in slide_ids:
        page = store.read_page(run_dir, sid, canvas=canvas)
        active = [i for i in page.items if i.status.content != "disabled"] if page else []
        row = scope_rows.get(sid)
        auto_skipped = (
            scope.get("phase") == "applied"
            and isinstance(row, dict)
            and row.get("state") == "auto_skipped"
        )
        if row is not None:
            targets.append({"slide_id": sid, "state": row.get("state", "pending"),
                            "reason": row.get("reason", "")})
            if (scope.get("phase") == "processing"
                    and scope.get("settings_revision") == (settings.revision if settings else 0)):
                blocking.append({"slide_id": sid, "reason": "auto_pending"})
            elif (not auto_skipped and not active and not (page and page.revision)
                  and not current_empty(run_dir, sid, row)):
                blocking.append({"slide_id": sid, "reason": row.get("reason") or "auto_not_completed"})
        if not active:
            continue
        if auto_skipped:
            draft_count = sum(1 for i in active if i.status.content == "draft")
            if draft_count == len(active):
                skipped[sid] = draft_count
                continue
        directory = store.page_path(run_dir, sid).parent
        stale = stale_spatial_issues(active, file_hash(directory / "visual_draft.png"))
        if stale:
            blocking.extend({"slide_id": sid, **issue} for issue in stale)
            continue
        stale = stale_anchor_issues(directory, active)
        blocking.extend({"slide_id": sid, **issue} for issue in stale)
        output_page, count = confirmed_output_page(directory, page, scope=scope) if not stale else (page, 0)
        drafts = [i for i in output_page.items if i.status.content == "draft"]
        if drafts:
            mismatched = {issue["annotation_id"] for issue in stale}
            blocking.extend({"slide_id": sid, "annotation_id": i.annotation_id, "reason": "unconfirmed"}
                            for i in drafts if i.annotation_id not in mismatched)
        elif not stale:
            try:
                validate_timeline(directory, output_page, canvas=canvas)
                if count:
                    skipped[sid] = count
            except AnnotationBuildError as exc:
                blocking.extend({"slide_id": sid, **issue} for issue in exc.issues)
    empty_success = (scope.get("phase") == "applied" and all(
        row["state"] in {"empty", "manual_skip", "auto_skipped"} for row in targets))
    if targets and not enabled and not blocking and not empty_success:
        # No explicit opt-out and no successful project-level apply yet.
        blocking.append({"slide_id": targets[0]["slide_id"], "reason": "auto_not_applied"})
    reason = "unconfirmed_items" if any(i["reason"] == "unconfirmed" for i in blocking) else (
        "annotation_not_ready" if blocking else "")
    return {"can_render": not blocking, "reason": reason, "blocking": blocking,
            **({"skipped_ai_drafts": sum(skipped.values()), "skipped_by_slide": skipped} if skipped else {}),
            **({"auto_scope": targets} if targets else {})}


def project_annotation_readiness(project, slide_ids):
    """For non-HTTP callers (render submission and smart resume)."""
    from canvas_profile_service import get_project_canvas

    store = AnnotationStore(AnnotationStoreDependencies(write_json_atomic=write_json_atomic))
    settings = store.read_settings(project.run_dir)
    profile = get_project_canvas(project)
    return annotation_readiness(store, settings, project.run_dir, slide_ids,
                                (profile["width"], profile["height"]))
