"""An accepted render outlives the local polling budget, not its operation ID.

The shared workflow fixture uses real Web/Agent HTTP adapters, isolated SQLite
and status files. Only the production providers and renderer are test doubles.
"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
import pytest

from checks.test_workflow_orchestration_repair import (
    MARKER, agent_invoke, approve, start, status, workflow as base_workflow,  # noqa: F401
)
from checks.test_video_publication_lifecycle import local_video  # noqa: F401
from database import Project, SessionLocal
import one_click_orchestrator as oc


@pytest.fixture
def workflow(base_workflow):
    # Do not share the test client's rate-limit bucket with other suites.
    client, renderer, make_project = base_workflow
    return TestClient(client.app, client=("render-handoff-" + uuid.uuid4().hex, 50000)), renderer, make_project


def invoke(client, project_id, capability, **kwargs):
    response = agent_invoke(client, capability, {"project_id": project_id, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


def handoff(workflow, monkeypatch, *, review=False, initial="queued"):
    client, renderer, make_project = workflow
    project_id = make_project()
    renderer.render_state = initial
    monkeypatch.setattr(oc, "_RENDER_POLL_TIMEOUT_SEC", 0)
    launch = start(client, project_id, mode="restart", start_from="render",
                   stop_at="video_review" if review else "")
    assert launch.status_code == 200, launch.text
    run_id = launch.json()["status"]["run_id"]
    worker = oc._registered_worker(project_id)
    if worker:
        worker.join(timeout=3)
        assert not worker.is_alive()
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        saved = oc._read_run(project, run_id)
        assert saved["status"] == "running" and saved["current_stage"] == "render"
        assert saved["render_task_id"] == renderer.render_task
        assert not saved["run_finished_at"] and not saved["video"]
        assert not oc._stage(saved, "render")["blocking_errors"]
    return client, renderer, project_id, run_id


def test_queue_to_success_keeps_one_operation_through_all_readers(workflow, monkeypatch):
    client, renderer, pid, rid = handoff(workflow, monkeypatch)
    op = "pipeline:" + rid
    for mode in ("resume", "restart"):
        retry = start(client, pid, mode=mode).json()
        assert retry["already_running"] and not retry["started"]
        assert retry["status"]["run_id"] == rid
    retry = invoke(client, pid, "pipeline.resume", idempotency_key=uuid.uuid4().hex)
    assert retry["operation_id"] == op and retry["status"] == "running"
    state = invoke(client, pid, "project.state")
    assert op in state["render_submission"]["active_jobs"]
    assert client.delete(f"/api/projects/{pid}", headers=MARKER).status_code == 409
    polling = invoke(client, pid, "operation.get", operation_id=op)
    assert polling["status"] == "running" and not polling["blocking_errors"]
    assert not polling["finished_at"] and not polling["artifacts"]
    assert "排队" in polling["message"]
    assert invoke(client, pid, "operation.list")["operations"] == [polling]

    def render_progress(task_id):
        assert task_id == renderer.render_task
        return {"task_id": task_id, "kind": "full", "status": "rendering", "stage": "rendering",
                "progress": 67, "stage_label": "逐页渲染 · 已完成 1/2 页", "heartbeat_at": 20, "elapsed_sec": 22}

    with monkeypatch.context() as patch:
        patch.setattr(renderer, "render_video_status", render_progress)
        latest = invoke(client, pid, "pipeline.status")
        assert latest["status"] == "running" and latest["operation_id"] == op
        assert "1/2 页" in latest["message"] and "20 秒" in latest["message"]
        assert oc._stage(latest, "render")["progress"] == 0.67
        batch = client.get("/api/one-click-statuses").json()["items"]
        assert next(entry for entry in batch if entry["project_id"] == pid)["status"] == "running"

    renderer.render_state = "success"
    exact = invoke(client, pid, "operation.get", operation_id=op)
    assert exact["status"] == "succeeded" and exact["progress"] == 100
    assert exact["finished_at"] and exact["artifacts"][0]["url"] == renderer.video["url"]
    assert invoke(client, pid, "operation.list")["operations"] == [exact]
    latest = invoke(client, pid, "pipeline.status")
    assert latest["status"] == "succeeded" and latest["artifacts"] == exact["artifacts"]
    saved = status(client, pid)
    assert saved["run_id"] == rid and saved["video"]["artifact_id"] == "fixture-artifact"
    assert saved["status"] == "completed" and not saved.get("pending_video")
    assert renderer.calls.count("render") == 1 and renderer.old_video["url"] not in str(saved)
    assert op not in invoke(client, pid, "project.state")["render_submission"]["active_jobs"]


def test_reconnected_stream_polls_the_same_task_until_real_completion(workflow, monkeypatch):
    from agent_api.domain_routes.pipeline import _sse_generator

    _, renderer, pid, rid = handoff(workflow, monkeypatch, initial="rendering")
    stream = _sse_generator(pid, SessionLocal, poll_interval=0, max_duration=3)
    first = next(stream).decode()
    assert first.startswith("event: progress")
    assert json.loads(first.split("data: ")[1])["status"] == "running"
    renderer.render_state = "success"
    final = [chunk.decode() for chunk in stream]
    assert len(final) == 2 and final[-1].startswith("event: complete")
    item = json.loads(final[-1].split("data: ")[1])
    assert item["run_id"] == rid and item["status"] == "completed" and item["progress"] == 1
    assert renderer.calls.count("render") == 1


@pytest.mark.parametrize("reader", ["pipeline.resume", "pipeline.run"])
@pytest.mark.parametrize("terminal, expected", [("success", "succeeded"), ("error", "failed")])
def test_retry_itself_can_reconcile_without_resubmitting(workflow, monkeypatch, reader, terminal, expected):
    client, renderer, pid, rid = handoff(workflow, monkeypatch)
    renderer.render_state = terminal
    result = invoke(client, pid, reader, idempotency_key=uuid.uuid4().hex)
    assert result["operation_id"] == "pipeline:" + rid and result["status"] == expected
    assert invoke(client, pid, "pipeline.status")["status"] == expected
    assert renderer.calls.count("render") == 1


def test_review_must_authorize_the_recovered_video_in_the_same_run(workflow, monkeypatch):
    client, renderer, pid, rid = handoff(workflow, monkeypatch, review=True)
    renderer.render_state = "success"
    waiting = invoke(client, pid, "pipeline.status")
    assert waiting["status"] == "waiting_for_review" and waiting["review_checkpoint"] == "video_review"
    assert waiting["candidate_video"]["url"] == renderer.video["url"] and not waiting["artifacts"]
    assert start(client, pid, mode="resume").status_code == 409
    assert approve(client, pid, "video_review", rid, waiting["review_revision"]).status_code == 200
    assert status(client, pid)["status"] == "completed"
    assert renderer.calls.count("render") == 1


@pytest.mark.parametrize("timing", ["before", "after"])
@pytest.mark.parametrize("review", [False, True])
def test_user_pause_survives_handoff_until_explicit_delivery_resume(workflow, monkeypatch, timing, review):
    client, renderer, make_project = workflow
    pid = make_project()
    renderer.render_state = "queued"
    monkeypatch.setattr(oc, "_RENDER_POLL_TIMEOUT_SEC", 0)
    entered, release = threading.Event(), threading.Event()
    if timing == "before":
        def hold():
            entered.set()
            assert release.wait(3)
        renderer.on_render = hold
    try:
        launch = start(client, pid, mode="restart", start_from="render", stop_at="video_review" if review else "")
        rid = launch.json()["status"]["run_id"]
        if timing == "before":
            assert entered.wait(2)
        else:
            assert status(client, pid, lambda row: bool(row.get("render_task_id")))["run_id"] == rid
        pause = client.post(f"/api/projects/{pid}/one-click-pause", headers=MARKER)
        assert pause.json()["pause_requested"]
    finally:
        release.set()
    pending = status(client, pid, lambda row: bool(row.get("pause_after_render_task_id")))
    assert pending["status"] == "running" and pending["pause_after_render_task_id"] == renderer.render_task
    renderer.render_state = "success"
    paused = status(client, pid)
    assert paused["status"] == "paused" and not paused["video"] and paused["pending_video"]
    assert invoke(client, pid, "pipeline.status")["status"] == "waiting_for_user"
    assert status(client, pid)["status"] == "paused"
    resumed = start(client, pid, mode="resume").json()
    assert not resumed["started"] and resumed["status"]["run_id"] == rid
    assert resumed["status"]["status"] == ("waiting_for_review" if review else "completed")
    assert renderer.calls.count("render") == 1


def test_handoff_uses_fresh_project_after_renderer_commits(workflow, monkeypatch):
    client, renderer, pid, rid = handoff(workflow, monkeypatch)
    assert client.post(f"/api/projects/{pid}/one-click-pause", headers=MARKER).json()["pause_requested"]
    with SessionLocal() as reader, SessionLocal() as writer:
        stale = reader.get(Project, pid)
        published = writer.get(Project, pid)
        before = int(stale.revision or 0)
        published.revision = before + 1
        writer.commit()
        assert int(stale.revision or 0) == before
        renderer.render_state = "success"
        paused = oc.get_one_click_status(stale)["status"]
        assert paused["status"] == "paused" and paused["pending_video"]
        assert int(stale.revision or 0) == before + 1
    resumed = start(client, pid, mode="resume")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"]["run_id"] == rid
    assert resumed.json()["status"]["status"] == "completed"
    assert renderer.calls.count("render") == 1


@pytest.mark.parametrize("change", ["inputs", "output"])
def test_paused_result_cannot_be_reused_after_changes(workflow, monkeypatch, change):
    client, renderer, pid, _ = handoff(workflow, monkeypatch)
    assert client.post(f"/api/projects/{pid}/one-click-pause", headers=MARKER).json()["pause_requested"]
    renderer.render_state = "success"
    assert status(client, pid)["status"] == "paused"
    if change == "inputs":
        with SessionLocal() as db:
            root = Path(db.get(Project, pid).run_dir)
        (root / "inputs").mkdir(exist_ok=True)
        (root / "inputs/article.md").write_text("new input", encoding="utf-8")
    else:
        renderer.video = {"url": "/different.mp4"}
    assert start(client, pid, mode="resume").status_code == 409
    assert status(client, pid)["status"] == "paused" and renderer.calls.count("render") == 1


@pytest.mark.parametrize("change, expected", [
    ({"task_id": "wrong-task"}, "interrupted"), ({"kind": "preview"}, "interrupted"),
    ({"video": None}, "failed"), ({"video": {"kind": "speed", "url": "/other.mp4"}}, "failed"),
    ({"video": {"artifact_id": "wrong-artifact", "url": "/other.mp4"}}, "failed"),
    ({"video": {"artifact_state": "stale", "url": "/other.mp4"}}, "failed"),
    ({"status": "interrupted"}, "interrupted"), ({"status": "cancelled"}, "failed"),
])
def test_late_non_output_must_not_be_reported_as_success(workflow, monkeypatch, change, expected):
    client, renderer, pid, rid = handoff(workflow, monkeypatch)
    renderer.render_state = "success"
    original = renderer.render_video_status
    monkeypatch.setattr(renderer, "render_video_status", lambda task_id: {**original(task_id), **change})
    result = invoke(client, pid, "operation.get", operation_id="pipeline:" + rid)
    assert result["status"] == expected and not result["artifacts"]
    assert renderer.calls.count("render") == 1


def test_unavailable_read_keeps_the_accepted_job_and_retries_with_fresh_session(workflow, monkeypatch):
    _, renderer, _ = workflow
    with monkeypatch.context() as patch:
        def offline(_task_id):
            raise OSError("transient status read failure")
        patch.setattr(renderer, "render_video_status", offline)
        client, renderer, pid, rid = handoff(workflow, patch)
        retry = start(client, pid, mode="resume").json()
        assert retry["already_running"] and retry["status"]["run_id"] == rid
    renderer.render_state = "success"
    assert status(client, pid)["status"] == "completed"
    assert renderer.calls.count("render") == 1


@pytest.mark.parametrize("same_task", [True, False])
def test_recover_only_precise_legacy_timeout_for_this_job(workflow, same_task):
    client, renderer, make_project = workflow
    pid = make_project()
    with SessionLocal() as db:
        project = db.get(Project, pid)
        old = oc._initial_status(pid, "legacy_deadline")
        old["render_task_id"] = renderer.render_task
        oc._start_stage(project, old, "render")
        key = renderer.render_task if same_task else "another-task"
        oc._fail_stage(project, old, "render", f"Step 8 render failed: 视频渲染等待超过 30 分钟仍未完成（任务 {key}）")
    latest = invoke(client, pid, "pipeline.status")
    assert latest["status"] == ("succeeded" if same_task else "failed")
    assert bool(latest["blocking_errors"]) is not same_task
    assert renderer.calls.count("render") == 0
    assert renderer.calls.count("render_status") == int(same_task)


@pytest.mark.parametrize("changed", [False, True])
def test_real_job_store_reconciliation_after_losing_in_memory_cache(workflow, local_video, monkeypatch, changed):
    """Real render queue, SQLite publication and file routes; stub encoded bytes only."""
    client, _, _ = workflow
    world = local_video
    pid = world.project_id
    monkeypatch.setattr(oc, "_RENDER_POLL_TIMEOUT_SEC", 0)
    deps = replace(
        oc.get_one_click_dependencies(),
        pipeline_service_factory=lambda db, project_id: SimpleNamespace(
            render_video=lambda: world.service.start_render(db, project_id),
            render_video_status=lambda task_id: world.service.render_status(db, project_id, task_id=task_id),
        ),
    )
    monkeypatch.setattr(oc, "_DEPENDENCIES", deps)
    response = start(client, pid, mode="restart", start_from="render")
    assert response.status_code == 200, response.text
    # The task ID is durably recorded *before* the worker's first queue read.
    # Wait for the queue snapshot, not a response issued between those writes.
    waiting = status(client, pid, lambda row: "排队" in oc._stage(row, "render")["message"])
    task_id = waiting["render_task_id"]
    assert world.service.job_store.get(task_id, project_id=pid).status == "queued"
    assert oc._stage(waiting, "render")["progress"] == 0
    assert "排队" in oc._stage(waiting, "render")["message"]
    assert start(client, pid, mode="restart").json()["already_running"]
    assert len(world.worker.pending) == 1
    world.worker.run_next()
    committed = world.service.job_store.get(task_id, project_id=pid)
    assert committed.status == "succeeded" and committed.result_artifact_id
    world.service._tasks.clear()
    if changed:
        world.voice.write_text("B")
    runs = invoke(client, pid, "operation.list")["operations"]
    assert {r["operation_id"] for r in runs} == {"pipeline:" + waiting["run_id"], "job:" + task_id}
    if changed:
        pipeline = next(row for row in runs if row["operation_type"] == "pipeline_run")
        assert pipeline["status"] == "failed" and not pipeline["artifacts"]
        assert len(world.generated) == 1
        return
    assert all(r["status"] == "succeeded" for r in runs)
    finished = status(client, pid)
    assert finished["video"]["artifact_id"] == committed.result_artifact_id
    assert world.client.get(finished["video"]["url"]).text == "full:A"
    path = world.run_dir / "videos" / finished["video"]["filename"]
    moved = path.rename(path.with_suffix(".offline"))
    try:
        assert world.client.get(finished["video"]["url"]).status_code == 404
        missing = status(client, pid)
        assert missing["status"] == "paused" and missing["video"] is None
        operation = invoke(client, pid, "operation.get", operation_id="pipeline:" + waiting["run_id"])
        assert operation["status"] == "failed" and not operation["artifacts"]
        assert "移走或删除" in operation["message"]
        with SessionLocal() as db:
            assert oc._read_run(db.get(Project, pid), waiting["run_id"])["status"] == "completed"
    finally:
        moved.rename(path)
    assert status(client, pid)["video"] == finished["video"]
    assert len(world.generated) == 1
