"""Only untouched, current AI proposals can be omitted from confirmed output."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from annotation_auto_state import draft_version
from annotation_service import get_annotation_service
from checks.test_annotation_routes import (  # noqa: F401
    _prepare_confirmed_project, client, project,
)
from scripts.build_remotion_props import BuildError, _load_annotation_timeline_for_render


def _attach_suggestion(directory):
    """Simulate the planner appending a second item without changing the confirmed timeline."""
    page_path = directory / "annotations.json"
    page = json.loads(page_path.read_text())
    suggestion = copy.deepcopy(page["items"][0])
    suggestion["annotation_id"] = "ann_002"
    suggestion["protection"] = {"source": "ai", "modified_fields": [], "locked": False}
    suggestion["status"].update(content="draft", spatial="needs_review")
    suggestion["confirmed_inputs"] = None
    suggestion["review_issues"] = [{"code": "ambiguous", "message": "重复值需核对"}]
    suggestion["timing"]["manual_start_sec"] = .1
    page["revision"] += 1
    page["items"].append(suggestion)
    page["ai_suggestion_snapshot"] = {"draft_versions": {
        "ann_002": draft_version(directory.parent.parent, directory.name),
    }}
    page_path.write_text(json.dumps(page))
    return page_path, page


def _event_ids(timeline):
    return [event["annotation_id"] for event in timeline["events"]]


def _preview_manager(monkeypatch):
    service = get_annotation_service()
    store = SimpleNamespace(
        create=lambda *a, **kw: SimpleNamespace(id="test-preview"),
        mark_running=lambda *a: None, mark_succeeded=lambda *a: None, mark_failed=lambda *a: None,
    )
    manager = SimpleNamespace(_deps=SimpleNamespace(job_store=store))
    monkeypatch.setattr(service, "_job_manager", manager)
    return manager


def test_download_missing_browser_has_actionable_error(client, project, monkeypatch):
    from annotation_preview_export import PreviewRuntimeUnavailable

    def missing_browser(*args):
        raise PreviewRuntimeUnavailable("请设置渲染浏览器")

    base, timeline_path = _prepare_confirmed_project(client, project)
    url = base + "/slides/slide_001/export-preview"
    revision = json.loads((timeline_path.parent / "annotations.json").read_text())["revision"]
    manager = _preview_manager(monkeypatch)
    failed = []
    manager._deps.job_store.mark_failed = lambda job, message: failed.append((job, message))
    monkeypatch.setattr("annotation_preview_export.export_preview", missing_browser)
    response = client.post(url, json={"expected_revision": revision})
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "请设置渲染浏览器"
    assert failed == [("test-preview", "请设置渲染浏览器")]


def test_defaults_and_download_use_confirmed_ink_without_losing_drafts(client, project, monkeypatch):
    base, timeline_path = _prepare_confirmed_project(client, project)
    page_url = base + "/slides/slide_001"
    directory = timeline_path.parent
    path, page = _attach_suggestion(directory)
    before = path.read_bytes(), timeline_path.read_bytes()
    readiness = client.get(base).json()["readiness"]
    assert readiness["can_render"] and readiness["skipped_ai_drafts"] == 1
    assert readiness["skipped_by_slide"] == {"slide_001": 1}
    assert _event_ids(_load_annotation_timeline_for_render(directory, "slide_001")) == ["ann_001"]
    body = {"expected_revision": page["revision"]}
    prepared = client.post(page_url + "/prepare", json=body)
    assert prepared.status_code == 200, prepared.text
    result = prepared.json()
    assert result["skipped_ai_drafts"] == 1 and _event_ids(result["timeline"]) == ["ann_001"]
    explicit = {**body, "include_ai_drafts": True}
    full = client.post(page_url + "/prepare", json=explicit)
    assert full.status_code == 200, full.text
    assert set(_event_ids(full.json()["timeline"])) == {"ann_001", "ann_002"}
    # Polling checks the filtered snapshot, not the full editor's hash.
    manager = _preview_manager(monkeypatch)
    manager.get_job = lambda _: SimpleNamespace(
        id="out", job_type="annotation_preview", project_id=project[0], status="succeeded",
        stage="done", progress=100, error=None, created_at="", finished_at="",
        get_payload=lambda: {"slide_id": "slide_001", "result": result},
    )
    polled = client.get(base + "/jobs/out")
    assert polled.status_code == 200, polled.text
    assert polled.json()["result"]["skipped_ai_drafts"] == 1
    exports = []

    def export(source, prepared, _subtitle):
        exports.append(_event_ids(prepared["timeline"]))
        return "f" * 32

    monkeypatch.setattr("annotation_preview_export.export_preview", export)
    monkeypatch.setattr("artifact_registry.record_artifact", lambda *a, **kw: None)
    response = client.post(page_url + "/export-preview", json=explicit)
    assert response.status_code == 200, response.text
    assert exports == [["ann_001"]] and response.json()["skipped_ai_drafts"] == 1
    assert before == (path.read_bytes(), timeline_path.read_bytes())
    # A user can still explicitly accept the pending item; the subset
    # preview is never silently substituted for the approval candidate.
    applied = client.post(page_url + "/confirm", json={**body, "accepted_review": ["ann_002"]})
    assert applied.status_code == 200 and applied.json()["confirmed"] == 2, applied.text
    assert "skipped_ai_drafts" not in client.get(base).json()["readiness"]


def test_protected_stale_and_unpublished_items_are_never_silently_skipped(client, project, monkeypatch):
    base, timeline_path = _prepare_confirmed_project(client, project)
    page_url = base + "/slides/slide_001"
    directory = timeline_path.parent
    path, page = _attach_suggestion(directory)
    _preview_manager(monkeypatch)
    for field, value in [
        ("source", "manual"), ("modified_fields", ["style"]), ("locked", True),
        ("spatial", "stale"), ("temporal", "failed"), ("temporal", "stale"),
        ("draft_versions", {}), ("image_hash", "0" * 64), ("only_drafts", True),
    ]:
        current = copy.deepcopy(page)
        suggestion = current["items"][-1]
        if field == "draft_versions":
            current["ai_suggestion_snapshot"][field] = value
        elif field == "only_drafts":
            current["items"] = [suggestion]
        elif field == "image_hash":
            suggestion["inputs"][field] = value
        elif field in {"spatial", "temporal"}:
            suggestion["status"][field] = value
        else:
            suggestion["protection"][field] = value
        path.write_text(json.dumps(current))
        readiness = client.get(base).json()["readiness"]
        assert not readiness["can_render"] and "skipped_ai_drafts" not in readiness, field
        with pytest.raises(BuildError):
            _load_annotation_timeline_for_render(directory, "slide_001")
        blocked = client.post(page_url + "/export-preview", json={
            "expected_revision": page["revision"], "include_ai_drafts": True})
        assert blocked.status_code == 422, (field, blocked.text)
    path.write_text(json.dumps(page))
    scope = directory.parent.parent / "planning" / "annotation_auto_scope.json"
    scope.write_text(json.dumps({"version": 1, "phase": "incomplete", "pages": {
        "slide_001": {"state": "review", "partial_plan": True}}}))
    assert not client.get(base).json()["readiness"]["can_render"]
    scope.unlink()
    timeline_path.unlink()
    readiness = client.get(base).json()["readiness"]
    assert not readiness["can_render"] and "skipped_ai_drafts" not in readiness
    assert readiness["blocking"][0]["reason"] == "timeline_missing"
