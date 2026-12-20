"""Persistent *intent* of a one-click annotation pass, not a second copy of ink.

A page with no marks can mean "nothing worth highlighting", "deliberately
deleted", or "planning failed". Only the first two satisfy an automatic scope.
Manual projects without this optional file keep the original per-item rule.
"""
from __future__ import annotations

import json
import uuid

from annotation_store import AnnotationStoreError
from artifact_fingerprint import sha256_file, sha256_json
from pipeline_lifecycle import project_artifact_lock, read_json_file, write_json_atomic
from project_storage import planning_path, slide_file

SCOPE_FILE = "annotation_auto_scope.json"
PLAN_REVIEW_FILE = "annotation_plan_issues.json"
# Only machine-readable reason names. Never persist rejected raw model
# outputs or user text in the no-ink recovery record.
_PLAN_REASONS = frozenset("""
    ambiguous_anchor ambiguous_target bad_enum bad_quote bad_range bad_string
    bad_structure bad_type bad_version cross_mask_group_target discontinuous_target
    future_mask_group_target invalid_occurrence invalid_target limit_exceeded
    missing_fields page_item_limit quote_mismatch required target_text_not_found
    title_target_for_body_beat too_long unexpected_fields unknown_beat unknown_token
""".split())


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise AnnotationStoreError("corrupt", f"{path.name} 无法读取") from exc
    if not isinstance(value, dict):
        raise AnnotationStoreError("corrupt", f"{path.name} 格式不正确")
    return value


def explicitly_off(settings):
    if not isinstance(settings, dict):
        return False
    if settings.get("decision") == "no_annotations":
        return True
    # Legacy settings files written before `decision` existed used
    # `enabled=False` with a persisted revision as the only opt-out signal.
    # Modern defaults-only writes (e.g. emphasis) explicitly persist
    # `decision="none"` and must never be mistaken for an opt-out.
    return "decision" not in settings and settings.get("enabled") is False and bool(settings.get("revision"))


def read_scope(run_dir):
    if not run_dir:
        return {}
    data = _read(planning_path(run_dir, SCOPE_FILE))
    if data and (data.get("version") != 1 or not isinstance(data.get("pages"), dict)
                 or any(not isinstance(p, dict) for p in data["pages"].values())):
        raise AnnotationStoreError("corrupt", "自动勾画记录无法读取，请重新检查本项目")
    return data


def planning_prompt_hash(run_dir):
    """Fingerprint only the effective instruction, never log prompt contents or package secrets."""
    from annotation_prompt_templates import ANNOTATION_PROMPTS_FILE, AnnotationPromptStore

    store = AnnotationPromptStore(
        read_json_file=read_json_file,
        write_json_atomic=write_json_atomic,
        prompts_path_for=lambda root: planning_path(root, ANNOTATION_PROMPTS_FILE),
        project_config_path_for=lambda root: planning_path(root, "project_config.json"),
    )
    return sha256_json(store.effective_system_prompt(run_dir))


def draft_version(run_dir, slide_id, *, prompt_hash=None):
    """One version per AI suggestion, not per page: a merge must not bless old ink."""
    return sha256_json([prompt_hash or planning_prompt_hash(run_dir),
                        sha256_file(slide_file(run_dir, slide_id, "narration_beats.json"))])


def draft_versions(page):
    versions = (page.ai_suggestion_snapshot or {}).get("draft_versions") if page else None
    return versions if isinstance(versions, dict) else {}


def stale_plan_ids(run_dir, page):
    """A legacy draft without provenance requires review, never a silent auto-confirm."""
    if not page:
        return set()
    candidates = [i.annotation_id for i in page.items
                  if i.protection.source == "ai" and i.status.content == "draft"]
    if not candidates:
        return set()
    current = draft_version(run_dir, page.slide_id)
    versions = draft_versions(page)
    return {aid for aid in candidates if versions.get(aid) != current}


def review_item_ids(run_dir, page, image_hash):
    """Counts and job results use the same effective page, including unmodified items."""
    from annotation_build import stale_anchor_issues, stale_spatial_issues

    if not page:
        return set()
    directory = slide_file(run_dir, page.slide_id, "annotations.json").parent
    review = stale_plan_ids(run_dir, page)
    review.update(i["annotation_id"] for i in stale_spatial_issues(page.items, image_hash))
    review.update(i["annotation_id"] for i in stale_anchor_issues(directory, page.items))
    review.update(i.annotation_id for i in page.items if i.status.content != "disabled" and (
        i.timing.calibration_stale or i.status.temporal == "stale"
        or (i.status.content != "confirmed" and (
            i.status.spatial == "needs_review" or bool(i.review_issues)
            or i.status.temporal in ("failed", "sentence_fallback")
        ))
    ))
    return review


def draft_eligibility_counts(run_dir, page, image_hash, *, review_ids=None):
    """Distinguish untouched AI drafts eligible for batch apply from manual/edited drafts."""
    if not page:
        return {"batch_eligible_draft": 0, "manual_draft": 0}
    blocked = review_item_ids(run_dir, page, image_hash) if review_ids is None else review_ids
    eligible = 0
    manual = 0
    for item in page.items:
        if item.status.content != "draft":
            continue
        if item.protection.source != "ai" or item.protection.locked or item.protection.modified_fields:
            manual += 1
            continue
        if (item.annotation_id not in blocked and item.status.spatial == "valid"
                and not item.review_issues and not item.timing.calibration_stale):
            eligible += 1
    return {"batch_eligible_draft": eligible, "manual_draft": manual}


def planning_inputs(run_dir, slide_id):
    """An empty AI decision is reusable only against exactly the same inputs."""
    from annotation_spatial import annotation_planning_context_digest

    return sha256_json({
        "inputs": [sha256_file(slide_file(run_dir, slide_id, name))
                   for name in ("visual_draft.png", "narration_beats.json", "text_layout.json")],
        "context": annotation_planning_context_digest(run_dir, slide_id),
        "prompts": planning_prompt_hash(run_dir),
        "emphasis": (_read(planning_path(run_dir, "annotation_settings.json")).get("defaults") or {}).get(
            "emphasis", "moderate"),
    })


def _safe_codes(codes):
    return list(dict.fromkeys(code if isinstance(code, str) and code in _PLAN_REASONS
                              else "invalid_target" for code in codes))


def record_plan_review(run_dir, slide_id, revision, issues):
    """Under the project lock, bind rejected suggestions to the reviewed revision.

    Writing an empty annotations page would look like a deliberate manual
    deletion and allow one-click to proceed. This record owns no ink or builds.
    """
    path = slide_file(run_dir, slide_id, PLAN_REVIEW_FILE)
    if not issues:
        if path.exists():
            path.unlink(missing_ok=True)
        return
    row = {"version": 1, "revision": revision, "inputs": planning_inputs(run_dir, slide_id),
           "codes": _safe_codes(issue.code for issue in issues)}
    try:
        if _read(path) == row:
            return
    except AnnotationStoreError:
        pass  # A freshly validated replacement can repair a damaged sidecar.
    write_json_atomic(path, row)


def plan_review_codes(run_dir, slide_id, revision):
    if not run_dir:
        return []
    try:
        row = _read(slide_file(run_dir, slide_id, PLAN_REVIEW_FILE))
        if not row or row.get("revision") != revision:
            return []  # A subsequent edit, confirmation or new plan superseded it.
        if (row.get("version") == 1 and isinstance(row.get("codes"), list)
                and row["codes"] and row.get("inputs") == planning_inputs(run_dir, slide_id)):
            return _safe_codes(row["codes"])
    except AnnotationStoreError:
        pass
    return ["stale_plan"]


def current_empty(run_dir, slide_id, row):
    return (row.get("state") == "empty"
            and row.get("inputs") == planning_inputs(run_dir, slide_id)
            and not plan_review_codes(run_dir, slide_id, 0))


def current_rejection(run_dir, slide_id):
    """A current rejection needs review; changed inputs permit a fresh attempt."""
    codes = plan_review_codes(run_dir, slide_id, 0)
    return bool(codes and "stale_plan" not in codes)


def needs_auto_planning(run_dir, slide_ids, *, enabled: bool) -> bool:
    """Same page selection for preflight and one-click; never create artifacts."""
    if not enabled or not run_dir:
        return bool(enabled)
    if explicitly_off(_read(planning_path(run_dir, "annotation_settings.json"))):
        return False
    if not slide_ids:
        return True
    previous = read_scope(run_dir).get("pages", {})
    for sid in slide_ids:
        page = _read(slide_file(run_dir, sid, "annotations.json"))
        if page.get("items") or page.get("revision"):
            continue  # includes manual deletion and disabled-only pages
        row = previous.get(sid, {})
        if not current_empty(run_dir, sid, row) and not current_rejection(run_dir, sid):
            return True
    return False


def current_attempt(run_dir, guard, slide_id=None):
    """Call under the artifact lock before any delayed automatic publication."""
    if not guard:
        return True
    scope = read_scope(run_dir)
    if scope.get("attempt") != guard["attempt"] or scope.get("phase") != "processing":
        return False
    settings = _read(planning_path(run_dir, "annotation_settings.json"))
    if settings.get("revision", 0) != guard["settings_revision"] or explicitly_off(settings):
        return False
    if "prompt_hash" in guard and planning_prompt_hash(run_dir) != guard["prompt_hash"]:
        return False
    if slide_id is not None:
        page = _read(slide_file(run_dir, slide_id, "annotations.json"))
        if page.get("revision", 0) != guard["revisions"].get(slide_id):
            return False
    return True


def begin_attempt(run_dir, settings_revision, pages, empty_pages):
    """Capture current revisions before OCR. Crash/restart never implies success."""
    guard = {"attempt": uuid.uuid4().hex, "settings_revision": settings_revision,
             "revisions": {sid: p["revision"] for sid, p in pages.items()}}
    with project_artifact_lock(run_dir):
        settings = _read(planning_path(run_dir, "annotation_settings.json"))
        if settings.get("revision", 0) != settings_revision or explicitly_off(settings):
            raise RuntimeError("勾画设置已变更，请按当前设置继续")
        guard["prompt_hash"] = planning_prompt_hash(run_dir)
        rows = {sid: empty_pages.get(sid) or {"state": "pending"} for sid in pages}
        write_json_atomic(planning_path(run_dir, SCOPE_FILE), {
            "version": 1, "attempt": guard["attempt"], "phase": "processing",
            "settings_revision": settings_revision, "pages": rows})
    return guard


def finish_attempt(run_dir, guard, rows, apply):
    """Compare settings, prompt and page versions under the same lock as edits.

    The iteration record stays blocking until *after* the settings commit. If
    another pass took ownership we must never overwrite its new scope.
    """
    with project_artifact_lock(run_dir):
        if not current_attempt(run_dir, guard):
            # A changed prompt invalidates the worker, but must not leave an
            # eternally "processing" scope. Never touch a newer attempt.
            scope = read_scope(run_dir)
            if scope.get("attempt") == guard["attempt"] and scope.get("phase") == "processing":
                write_json_atomic(planning_path(run_dir, SCOPE_FILE), {
                    **scope, "phase": "incomplete", "pages": rows,
                })
            raise RuntimeError("本次勾画结果已过期，保留了更新后的项目选择")
        if any(_read(slide_file(run_dir, sid, "annotations.json")).get("revision", 0) != guard["revisions"][sid]
               or (row["state"] == "empty" and not current_empty(run_dir, sid, row))
               for sid, row in rows.items()):
            raise RuntimeError("勾画内容已更新，保留了你的修改，请按当前页面继续")
        if apply is not None:
            apply()
        write_json_atomic(planning_path(run_dir, SCOPE_FILE), {
            "version": 1, "attempt": guard["attempt"],
            "phase": "applied" if apply is not None else "incomplete", "pages": rows})
