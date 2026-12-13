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
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_storage import planning_path, slide_file

SCOPE_FILE = "annotation_auto_scope.json"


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
    # Before decisions were set on every toggle, "disabled / none" with
    # an existing settings file could be the user's only opt-out signal.
    return settings.get("decision") == "no_annotations" or (
        settings.get("enabled") is False and bool(settings.get("revision")))


def read_scope(run_dir):
    if not run_dir:
        return {}
    data = _read(planning_path(run_dir, SCOPE_FILE))
    if data and (data.get("version") != 1 or not isinstance(data.get("pages"), dict)
                 or any(not isinstance(p, dict) for p in data["pages"].values())):
        raise AnnotationStoreError("corrupt", "自动勾画记录无法读取，请重新检查本项目")
    return data


def planning_inputs(run_dir, slide_id):
    """An empty AI decision is reusable only against exactly the same inputs."""
    from annotation_spatial import annotation_planning_context_digest

    return sha256_json({
        "inputs": [sha256_file(slide_file(run_dir, slide_id, name))
                   for name in ("visual_draft.png", "narration_beats.json", "text_layout.json")],
        "context": annotation_planning_context_digest(run_dir, slide_id),
        "prompts": sha256_file(planning_path(run_dir, "annotation_prompts.json")),
        "emphasis": (_read(planning_path(run_dir, "annotation_settings.json")).get("defaults") or {}).get(
            "emphasis", "moderate"),
    })


def current_empty(run_dir, slide_id, row):
    return (row.get("state") == "empty"
            and row.get("inputs") == planning_inputs(run_dir, slide_id))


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
        if not current_empty(run_dir, sid, previous.get(sid, {})):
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
