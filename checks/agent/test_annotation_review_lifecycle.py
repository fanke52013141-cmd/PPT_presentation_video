"""Real Web/Agent operations and storage, deterministic annotation providers."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from checks.agent.test_auto_annotation_scope import _setup
from checks.agent.test_full_workflow_mocked import api, invoke  # noqa: F401
from checks.test_annotation_routes import MANUAL_REGION_ITEM
from checks.test_annotation_w3_routes import _wait_terminal


def _plan(api, pid, ids):
    base = f"/api/projects/{pid}/annotations/jobs"
    response = api.post(base, json={"operation": "plan", "slide_ids": ids})
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    job = _wait_terminal(api, pid, job_id)
    for name, args in (
        ("annotation.jobs.get", {"project_id": pid, "job_id": job_id}),
        ("operation.get", {"project_id": pid, "operation_id": "job:" + job_id}),
    ):
        response = invoke(api, name, args)
        assert response.status_code == 200, response.text
        for key in ("outcome", "review_slide_ids", "blocked_slide_ids", "retry_slide_ids", "page_outcomes"):
            assert response.json()[key] == job[key]
    return job


def _wrap_planner(monkeypatch, transform):
    from annotation_service import get_annotation_service

    planner = get_annotation_service()._job_manager._deps.planner
    first = planner.plan_slide

    def run(directory, sid, beats, candidates, page, **kwargs):
        items, snapshot, issues = first(directory, sid, beats, candidates, page, **kwargs)
        return transform(sid, page, items, snapshot, issues)

    monkeypatch.setattr(planner, "plan_slide", run)


def test_repeat_plan_keeps_pending_and_retry_only_failed_preserving_manual(api, monkeypatch):
    pid, root, ids, calls, flags, _run = _setup(monkeypatch)
    base = f"/api/projects/{pid}/annotations"
    url = f"{base}/slides/{ids[0]}"
    response = api.patch(url, json={
        "expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]})
    assert response.status_code == 200, response.text
    manual = response.json()["items"][0]

    def review_or_duplicate(sid, page, items, snapshot, issues):
        if sid == ids[0]:
            if any(i.protection.source == "ai" for i in page.items):
                return [], snapshot, issues  # duplicate suggestion already on page
            items = [replace(items[0], review_issues=({"code": "ambiguous"},))]
        return items, snapshot, issues

    _wrap_planner(monkeypatch, review_or_duplicate)
    first = _plan(api, pid, ids)
    assert first["review_slide_ids"] == ids[:1] and first["retry_slide_ids"] == ids[1:]
    saved = root / "slides" / ids[0] / "annotations.json"
    before = saved.read_bytes()
    flags["timeout"].clear()
    retry = _plan(api, pid, first["retry_slide_ids"])
    assert retry["outcome"] == "completed"
    assert sorted(calls) == [ids[0], ids[1], ids[1]]
    repeat = _plan(api, pid, ids[:1])
    assert repeat["result"]["slides"][0]["added"] == 0
    assert repeat["outcome"] == "blocked" and repeat["review_slide_ids"] == ids[:1]
    assert not repeat["retry_slide_ids"] and saved.read_bytes() == before
    assert api.get(url).json()["items"][0] == manual
    assert api.get(base).json()["slides"][0]["counts"]["needs_review"] == 1
    for op in ("confirm", "disable"):
        if op == "confirm":
            response = api.post(url + "/confirm", json={"expected_revision": 2, "accepted_review": ["ann_002"]})
        else:
            response = api.patch(url, json={"expected_revision": 3, "operations": [{"op": "update",
                "annotation_id": "ann_002", "patch": {"status": {"content": "disabled"}}}]})
        assert response.status_code == 200, response.text
        assert _plan(api, pid, ids[:1])["outcome"] == "completed"
        assert not api.get(base).json()["slides"][0]["counts"]["needs_review"]


@pytest.mark.parametrize("change", ["prompt", "package", "image", "narration", "unrelated"])
def test_plan_checks_inputs_during_worker_not_just_auto_pass(api, monkeypatch, change):
    pid, root, ids, _, flags, _run = _setup(monkeypatch)
    base = f"/api/projects/{pid}/annotations"
    directory = root / "slides" / ids[0]

    def mutate(_sid):
        if change == "prompt":
            result = api.put(base + "/prompts", json={"expected_revision": 0, "system_prompt": "改为只圈结论"})
            assert result.status_code == 200, result.text
        elif change in {"package", "unrelated"}:
            module = "annotation_planning" if change == "package" else "other_task"
            (root / "planning/project_config.json").write_text(json.dumps({
                "payload": {"prompts": {module: {"system_content": "全新指令"}}}}))
        elif change == "image":
            (directory / "visual_draft.png").write_bytes(b"new")
        else:
            (directory / "narration_beats.json").write_text(json.dumps({
                "beats": [{"id": "b", "spoken_text": "new"}]}))

    flags["callback"] = mutate
    job = _plan(api, pid, ids[:1])
    if change == "unrelated":
        assert job["outcome"] == "completed"
        return
    assert job["page_outcomes"][0]["reason"] == "stale_input", job
    assert job["retry_slide_ids"] == ids[:1]
    assert not (directory / "annotations.json").exists()


@pytest.mark.parametrize("change", ["prompt", "narration"])
def test_old_draft_cannot_auto_confirm_even_if_new_plan_added_another_item(api, monkeypatch, change):
    pid, root, ids, _, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    flags["empty"].add(ids[1])
    base = f"/api/projects/{pid}/annotations"
    url = f"{base}/slides/{ids[0]}"
    assert _plan(api, pid, ids[:1])["outcome"] == "completed"
    directory = root / "slides" / ids[0]
    if change == "prompt":
        response = api.put(base + "/prompts", json={"system_prompt": "只圈日期", "expected_revision": 0})
        assert response.status_code == 200
    else:
        (directory / "narration_beats.json").write_text(json.dumps({
            "beats": [{"id": "b", "spoken_text": "test narration again"}]}))
    second = _plan(api, pid, ids[:1])
    assert second["result"]["slides"][0]["added"] == 1
    assert second["review_slide_ids"] == ids[:1]
    assert api.get(base).json()["slides"][0]["counts"]["needs_review"] == 1
    saved = (directory / "annotations.json").read_bytes()
    page = api.get(url).json()
    assert page["items"][0]["review_issues"][0]["code"] == "stale_plan"
    assert not page["items"][1]["review_issues"]
    assert "只圈日期" not in json.dumps(page, ensure_ascii=False)
    with pytest.raises(RuntimeError, match="核对"):
        run()
    assert not (directory / "annotation_timeline.json").exists()
    response = api.post(url + "/confirm", json={"expected_revision": 2})
    assert response.status_code == 422 and response.json()["detail"]["code"] == "review_required"
    assert (directory / "annotations.json").read_bytes() == saved
    response = api.post(url + "/confirm", json={"expected_revision": 2, "accepted_review": ["ann_001"]})
    assert response.status_code == 200, response.text
    assert "1/2" in run()
    assert not api.get(base).json()["slides"][0]["counts"]["needs_review"]


def test_prompt_edit_during_confirmation_does_not_publish_old_timeline(api, monkeypatch):
    from annotation_service import get_annotation_service

    pid, root, ids, _, flags, run = _setup(monkeypatch)
    flags["timeout"].clear()
    flags["empty"].add(ids[1])
    service = get_annotation_service()
    original = service.prepare_slide
    base = f"/api/projects/{pid}/annotations"

    def prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        changed = api.put(base + "/prompts", json={"system_prompt": "只圈易错项", "expected_revision": 0})
        assert changed.status_code == 200
        return result

    monkeypatch.setattr(service, "prepare_slide", prepare)
    with pytest.raises(RuntimeError):
        run()
    assert not (root / "slides" / ids[0] / "annotation_timeline.json").exists()
    assert api.get(f"{base}/slides/{ids[0]}").json()["items"][0]["status"]["content"] == "draft"
    scope = json.loads((root / "planning/annotation_auto_scope.json").read_text())
    assert scope["phase"] == "incomplete"


def test_corrupt_page_does_not_turn_healthy_sibling_into_retry(api, monkeypatch):
    pid, root, ids, calls, flags, _run = _setup(monkeypatch)
    flags["timeout"].clear()
    damaged = root / "slides" / ids[1] / "annotations.json"
    damaged.write_bytes(b'{"sensitive":"do-not-return"')
    result = _plan(api, pid, ids)
    assert result["outcome"] == "partial" and result["retry_slide_ids"] == ids[1:]
    assert calls == ids[:1] and "do-not-return" not in json.dumps(result)
    valid = root / "slides" / ids[0] / "annotations.json"
    before = valid.read_bytes()
    damaged.unlink()
    assert _plan(api, pid, result["retry_slide_ids"])["outcome"] == "completed"
    assert calls == ids and valid.read_bytes() == before


def test_one_click_retries_provider_failure_not_rejected_target_until_inputs_change(api, monkeypatch):
    from annotation_auto_state import needs_auto_planning
    from annotation_contracts import Issue

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    reject = {ids[0]}

    def rejected_or_new(sid, page, items, snapshot, issues):
        if sid in reject:
            return [], snapshot, [Issue("target", "ambiguous_target", "多处相同")]
        return items, snapshot, issues

    _wrap_planner(monkeypatch, rejected_or_new)
    with pytest.raises(RuntimeError, match="建议未通过"):
        run()
    assert sorted(calls) == ids and needs_auto_planning(root, ids, enabled=True)
    flags["timeout"].clear()
    reject.clear()
    with pytest.raises(RuntimeError, match="上次建议未通过"):
        run()
    assert sorted(calls) == [ids[0], ids[1], ids[1]]
    assert not needs_auto_planning(root, ids, enabled=True)
    assert not (root / "slides" / ids[0] / "annotations.json").exists()
    (root / "slides" / ids[0] / "narration_beats.json").write_text(json.dumps({
        "beats": [{"id": "b", "spoken_text": "more context"}]}))
    assert needs_auto_planning(root, ids, enabled=True)
    assert "2/2" in run() and calls[-1] == ids[0] and len(calls) == 4


def test_rejected_plan_survives_refresh_without_ink_and_clears_on_success(api, monkeypatch):
    from annotation_contracts import Issue

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    sid = ids[0]
    base = f"/api/projects/{pid}/annotations"
    url = f"{base}/slides/{sid}"
    directory = root / "slides" / sid
    sidecar = directory / "annotation_plan_issues.json"
    reject = {sid}

    def transform(slide_id, page, items, snapshot, issues):
        if slide_id in reject:
            return [], {"suggestions": ["do not persist this"]}, [
                Issue("target", "ambiguous_target", "private quote") for _ in range(2)]
        return items, snapshot, issues

    _wrap_planner(monkeypatch, transform)
    job = _plan(api, pid, [sid])
    assert job["review_slide_ids"] == [sid] and not job["retry_slide_ids"]
    first = (sidecar.read_bytes(), sidecar.stat().st_mtime_ns)
    assert b"private quote" not in first[0] and b"do not persist" not in first[0]
    for page in (api.get(url).json(), invoke(api, "annotation.slide.get", {
            "project_id": pid, "slide_id": sid}).json()):
        assert page["ai_suggestion_snapshot"] == {"review_issues": ["ambiguous_target"]}
        assert page["revision"] == 0 and not page["items"]
    for summary in (api.get(base).json(), invoke(api, "annotation.summary.get", {"project_id": pid}).json()):
        assert summary["module_state"] == "editing"
        row = summary["slides"][0]
        assert row["plan_review_issues"] == ["ambiguous_target"]
        assert row["counts"]["total"] == row["counts"]["needs_review"] == 0
    assert _plan(api, pid, [sid])["review_slide_ids"] == [sid]
    assert first == (sidecar.read_bytes(), sidecar.stat().st_mtime_ns)
    flags["timeout"].add(sid)
    assert _plan(api, pid, [sid])["retry_slide_ids"] == [sid]
    assert first == (sidecar.read_bytes(), sidecar.stat().st_mtime_ns)
    flags["timeout"].clear()
    flags["empty"].add(ids[1])
    with pytest.raises(RuntimeError, match="上次建议未通过"):
        run()
    assert calls.count(sid) == 3
    assert not (directory / "annotations.json").exists()
    assert not api.get(base).json()["readiness"]["can_render"]
    assert api.put(base + "/prompts", json={"expected_revision": 0, "system_prompt": "新提示"}).status_code == 200
    assert api.get(url).json()["ai_suggestion_snapshot"]["review_issues"] == ["stale_plan"]
    reject.clear()
    assert _plan(api, pid, [sid])["outcome"] == "completed"
    assert "plan_review_issues" not in api.get(base).json()["slides"][0]
    assert "review_issues" not in api.get(url).json()["ai_suggestion_snapshot"]
    assert "1/2" in run()


def test_rejected_duplicate_cannot_autoconfirm_existing_draft_until_valid_replan(api, monkeypatch):
    from annotation_contracts import Issue

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    sid = ids[0]
    directory = root / "slides" / sid
    path = directory / "annotations.json"
    flags["timeout"].clear()
    flags["empty"].add(ids[1])
    assert _plan(api, pid, [sid])["outcome"] == "completed"
    before = path.read_bytes()
    reject = {sid}

    def duplicate(slide_id, page, items, snapshot, issues):
        if slide_id in reject:
            issues.append(Issue("target", "invalid_occurrence", "候选不存在"))
        return [], snapshot, issues

    _wrap_planner(monkeypatch, duplicate)
    assert _plan(api, pid, [sid])["review_slide_ids"] == [sid]
    with pytest.raises(RuntimeError, match="核对保留"):
        run()
    assert calls.count(sid) == 2
    assert path.read_bytes() == before and not (directory / "annotation_timeline.json").exists()
    reject.clear()
    assert _plan(api, pid, [sid])["outcome"] == "completed"
    assert path.read_bytes() == before and not (directory / "annotation_plan_issues.json").exists()
    assert "1/2" in run()
    assert (directory / "annotation_timeline.json").exists()


def test_rejected_plan_never_rewrites_confirmed_manual_ink(api, monkeypatch):
    from annotation_contracts import Issue

    pid, root, ids, calls, flags, run = _setup(monkeypatch)
    sid = ids[0]
    base = f"/api/projects/{pid}/annotations"
    url = f"{base}/slides/{sid}"
    directory = root / "slides" / sid
    assert api.patch(url, json={
        "expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]}).status_code == 200
    assert api.post(url + "/confirm", json={"expected_revision": 1}).status_code == 200
    saved = [directory / name for name in ("annotations.json", "annotation_timeline.json")]
    before = [p.read_bytes() for p in saved]
    _wrap_planner(monkeypatch, lambda *_: ([], {}, [Issue("target", "ambiguous_anchor", "重复")]))
    assert _plan(api, pid, [sid])["review_slide_ids"] == [sid]
    assert before == [p.read_bytes() for p in saved]
    assert api.get(base).json()["slides"][0]["plan_review_issues"] == ["ambiguous_anchor"]
    assert api.patch(url, json={
        "expected_revision": 2, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]}).status_code == 200
    assert "plan_review_issues" not in api.get(base).json()["slides"][0]
