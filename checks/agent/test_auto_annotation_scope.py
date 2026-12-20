"""End-to-end page safety: real service, DB jobs and HTTP, deterministic providers."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from checks.agent.test_annotation_job_outcomes import _fixture
from checks.agent.test_full_workflow_mocked import api, invoke  # noqa: F401
from checks.test_annotation_routes import MANUAL_REGION_ITEM


def _setup(monkeypatch):
    from annotation_contracts import AnnotationItem
    from annotation_service import get_annotation_service
    from database import Project, SessionLocal
    from one_click_annotation_stage import _run_auto_annotation_stage

    pid, root, ids, calls = _fixture(monkeypatch)
    service = get_annotation_service()
    builder = service._layout_builder
    monkeypatch.setattr(service, "_ocr_ready", lambda *a: True)
    # OCR provider boundary: reuse the valid typed layout placed by _fixture.
    monkeypatch.setattr(builder, "get_or_detect", lambda run, sid, *a, **k: (builder.load(run, sid), False))
    for sid in ids:
        directory = root / "slides" / sid
        (directory / "narration_beats.json").write_text(json.dumps(
            {"slide_id": sid, "beats": [{"id": "b", "spoken_text": "test narration"}]}))
        (directory / "audio_timeline.json").write_text(json.dumps({
            "slide_id": sid, "audio_content_duration_sec": 8.0, "audio_start_sec": 0.0,
            "segments": [{"id": "b", "beat_id": "b", "start": 0.0, "end": 4.0}]}))

    flags = {"timeout": {ids[1]}, "empty": set()}

    class Planner:
        def plan_slide(self, run_dir, sid, *args, **kwargs):
            calls.append(sid)
            if sid in flags["timeout"]:
                raise TimeoutError("fixture")
            if sid in flags["empty"]:
                return [], {}, []
            issues = []
            item = AnnotationItem.from_payload({
                **MANUAL_REGION_ITEM, "annotation_id": "ann_001",
                "protection": {"source": "ai"}, "inputs": {"image_hash": kwargs["image_hash"]},
            }, issues, canvas=(1920, 1080))
            assert not issues
            if "callback" in flags:
                flags["callback"](sid)
            if sid in flags.get("partial", set()):
                from annotation_contracts import Issue
                return [item], {}, [Issue("suggestions[1]", "invalid_target", "测试候选未定位")]
            return [item], {}, []

    manager = service._job_manager
    monkeypatch.setattr(manager, "_deps", replace(manager._deps, planner=Planner()))

    def run():
        with SessionLocal() as db:
            message = _run_auto_annotation_stage(db.get(Project, pid), db, pid, ids, enabled=True)
            db.commit()
            return message

    return pid, root, ids, calls, flags, run


def test_auto_scope_retry_only_timeout_and_apply_last(api, monkeypatch):
    from annotation_auto_state import needs_auto_planning

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    with pytest.raises(RuntimeError, match="已确认 1 页.*slide_002"):
        run()
    assert not (root / "planning/annotation_settings.json").exists()
    summary = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
    assert not summary["settings"]["enabled"]
    assert summary["module_state"] != "confirmed"
    assert summary["readiness"]["can_render"] is False
    assert [row["slide_id"] for row in summary["readiness"]["blocking"]] == [ids[1]]
    path = root / "slides" / ids[0] / "annotation_timeline.json"
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert needs_auto_planning(root, ids, enabled=True)
    flags["timeout"].clear()
    assert "2/2" in run()
    assert sorted(calls) == [ids[0], ids[1], ids[1]]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    summary = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
    assert summary["settings"]["enabled"] and summary["settings"]["revision"] == 1
    assert summary["module_state"] == "confirmed"
    assert summary["readiness"]["can_render"] is True
    assert not needs_auto_planning(root, ids, enabled=True)
    assert "2/2" in run()
    assert len(calls) == 3


def test_explicit_disable_during_planning_wins_and_survives_resume(api, monkeypatch):
    from annotation_auto_state import needs_auto_planning

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    def disable(sid):
        if sid == ids[0]:
            result = api.put(f"/api/projects/{pid}/annotations/settings",
                             json={"expected_revision": 0, "enabled": False})
            assert result.status_code == 200, result.text
    flags["callback"] = disable
    with pytest.raises(RuntimeError, match="保留"):
        run()
    assert not (root / "slides" / ids[0] / "annotations.json").exists()
    settings = root / "planning/annotation_settings.json"
    before = settings.read_bytes()
    count = len(calls)
    assert json.loads(before)["decision"] == "no_annotations"
    assert not needs_auto_planning(root, ids, enabled=True)
    assert "跳过" in run()
    assert len(calls) == count and settings.read_bytes() == before
    assert invoke(api, "annotation.summary.get", {"project_id": pid}).json()["readiness"]["can_render"]


def test_manual_draft_is_not_confirmed_and_empty_page_is_not_replanned(api, monkeypatch):
    from annotation_auto_state import needs_auto_planning

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    flags["empty"].add(ids[1])
    result = api.patch(f"/api/projects/{pid}/annotations/slides/{ids[0]}", json={
        "expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]})
    assert result.status_code == 200, result.text
    page = root / "slides" / ids[0] / "annotations.json"
    before = page.read_bytes()
    for _ in range(2):
        with pytest.raises(RuntimeError, match="手工调整"):
            run()
        assert page.read_bytes() == before and calls == [ids[1]]
    assert not needs_auto_planning(root, ids, enabled=True)
    (root / "slides" / ids[1] / "narration_beats.json").write_text(
        json.dumps({"beats": [{"id": "b", "spoken_text": "new narration"}]}))
    assert needs_auto_planning(root, ids, enabled=True)
    with pytest.raises(RuntimeError, match="手工调整"):
        run()
    assert calls == [ids[1], ids[1]]


def test_partial_candidate_set_requires_review_even_after_resume(api, monkeypatch):
    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    flags["partial"] = {ids[0]}
    for _ in range(2):
        with pytest.raises(RuntimeError, match="核对保留"):
            run()
        assert sorted(calls) == ids
        summary = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
        assert not summary["readiness"]["can_render"] and not summary["settings"]["enabled"]
        assert summary["slides"][0]["revision"] == 1
    response = api.post(f"/api/projects/{pid}/annotations/slides/{ids[0]}/confirm",
                        json={"expected_revision": 1})
    assert response.status_code == 200, response.text
    assert "2/2" in run()
    assert sorted(calls) == ids
    assert invoke(api, "annotation.summary.get", {"project_id": pid}).json()["readiness"]["can_render"]


def test_valid_empty_auto_scope_is_complete_but_not_an_explicit_opt_out(api, monkeypatch):
    from annotation_auto_state import needs_auto_planning
    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    flags["empty"].update(ids)
    for _ in range(2):
        assert "无勾画 2 页" in run()
        summary = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
        assert summary["module_state"] == "no_annotations"
        assert summary["settings"]["decision"] == "none"
        assert summary["readiness"]["can_render"]
        assert not needs_auto_planning(root, ids, enabled=True)
        assert sorted(calls) == ids
    (root / "slides" / ids[0] / "narration_beats.json").write_text(
        json.dumps({"beats": [{"id": "b", "spoken_text": "new narration"}]}))
    assert needs_auto_planning(root, ids, enabled=True)
    summary = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
    assert not summary["readiness"]["can_render"]
    assert [b["slide_id"] for b in summary["readiness"]["blocking"]] == ids[:1]
    run()
    assert sorted(calls) == [ids[0], ids[0], ids[1]]


def test_auto_ocr_cannot_publish_after_explicit_disable(api, monkeypatch):
    from annotation_service import get_annotation_service

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    builder = get_annotation_service()._layout_builder
    path = root / "slides" / ids[0] / "text_layout.json"
    before = path.read_bytes()

    def recognize(run_dir, sid, *args, publish, **kwargs):
        layout = builder.load(run_dir, sid)
        if sid == ids[0]:
            response = api.put(f"/api/projects/{pid}/annotations/settings",
                               json={"expected_revision": 0, "enabled": False})
            assert response.status_code == 200
            publish({**layout, "layout_revision": 100}, layout)
        return layout, False

    monkeypatch.setattr(builder, "get_or_detect", recognize)
    with pytest.raises(RuntimeError, match="保留"):
        run()
    assert path.read_bytes() == before
    assert calls == []


def test_corrupt_scope_fails_closed_without_disclosing_paths_or_mutating_pages(api, monkeypatch):
    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    path = root / "planning" / "annotation_auto_scope.json"
    damaged = b'{"private_notes":"do-not-return"'
    path.write_bytes(damaged)
    response = api.get(f"/api/projects/{pid}/annotations")
    assert response.status_code == 500
    assert "勾画记录损坏" in response.text
    assert str(root) not in response.text and "do-not-return" not in response.text
    assert not calls and path.read_bytes() == damaged


def test_changing_emphasis_while_disabled_does_not_mark_explicit_opt_out(api, monkeypatch):
    from annotation_auto_state import explicitly_off, needs_auto_planning

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    response = api.put(
        f"/api/projects/{pid}/annotations/settings",
        json={"expected_revision": 0, "enabled": False, "defaults": {"emphasis": "strong"}},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revision"] == 1 and body["enabled"] is False and body["decision"] == "none"
    saved = json.loads((root / "planning/annotation_settings.json").read_text(encoding="utf-8"))
    assert explicitly_off(saved) is False
    assert needs_auto_planning(root, ids, enabled=True) is True
    # Legacy pre-decision settings files without a `decision` key remain opt-out.
    assert explicitly_off({"schema_version": 1, "revision": 1, "enabled": False}) is True
    assert "2/2" in run()
    assert sorted(calls) == ids


def test_summary_counts_distinguish_batch_eligible_and_manual_drafts(api, monkeypatch):
    pid, root, ids, _calls, flags, _run = _setup(monkeypatch)
    flags["timeout"].clear()
    # Slide 1: manual draft -> manual_draft=1, batch_eligible_draft=0.
    r1 = api.patch(
        f"/api/projects/{pid}/annotations/slides/{ids[0]}",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]},
    )
    assert r1.status_code == 200, r1.text
    # Slide 2: untouched AI draft written cleanly via plan -> batch_eligible_draft=1, manual_draft=0.
    from annotation_service import get_annotation_service
    from annotation_auto_state import draft_version
    from annotation_contracts import AnnotationItem, AnnotationPage
    from annotation_build import file_hash
    from project_storage import slide_file
    svc = get_annotation_service()
    image_hash = file_hash(slide_file(str(root), ids[1], "visual_draft.png"))
    narration_hash = file_hash(slide_file(str(root), ids[1], "narration_beats.json"))
    raw = {
        "annotation_id": "ann_001",
        "target": MANUAL_REGION_ITEM["target"],
        "anchor": None,
        "style": MANUAL_REGION_ITEM["style"],
        "timing": MANUAL_REGION_ITEM["timing"],
        "status": {"content": "draft", "spatial": "valid", "temporal": "manual"},
        "protection": {"source": "ai", "modified_fields": [], "locked": False},
        "inputs": {"image_hash": image_hash, "narration_hash": narration_hash, "audio_hash": None},
    }
    issues = []
    ai_item = AnnotationItem.from_payload(raw, issues, canvas=(1920, 1080))
    assert ai_item is not None and not issues
    svc._store.write_page(
        str(root), ids[1],
        AnnotationPage(
            slide_id=ids[1], revision=1, items=(ai_item,),
            ai_suggestion_snapshot={"draft_versions": {"ann_001": draft_version(str(root), ids[1])}},
            updated_at="t1",
        ),
        canvas=(1920, 1080),
    )
    summary = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
    by_id = {row["slide_id"]: row["counts"] for row in summary["slides"]}
    assert by_id[ids[0]]["manual_draft"] == 1 and by_id[ids[0]]["batch_eligible_draft"] == 0
    assert by_id[ids[1]]["manual_draft"] == 0 and by_id[ids[1]]["batch_eligible_draft"] == 1
    # Modifying an AI draft moves it from batch_eligible_draft to manual_draft.
    r2 = api.patch(
        f"/api/projects/{pid}/annotations/slides/{ids[1]}",
        json={"expected_revision": 1, "operations": [{"op": "update", "annotation_id": "ann_001", "patch": {"protection": {"locked": True}}}]},
    )
    assert r2.status_code == 200, r2.text
    summary2 = invoke(api, "annotation.summary.get", {"project_id": pid}).json()
    by_id2 = {row["slide_id"]: row["counts"] for row in summary2["slides"]}
    assert by_id2[ids[1]]["manual_draft"] == 1 and by_id2[ids[1]]["batch_eligible_draft"] == 0
