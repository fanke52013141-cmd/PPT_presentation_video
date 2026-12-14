"""Regression scenarios for workflow orchestration through real local HTTP adapters.

All production providers and video/audio builders below are in-process fakes;
pytest's isolated database and runs fixtures are the only persistence used.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import pytest

import generation_control
import one_click_orchestrator as run
import server
import tts_service
from database import LocalJob, Project, SessionLocal


MARKER = {"X-PPT-Studio-Request": "1"}


class Production:
    def __init__(self):
        self.calls = []
        self.written_scene = False
        self.on_synthesize = lambda: None
        self.on_narration = lambda: None
        self.on_build = lambda: None
        self.on_storyboard = lambda: None
        self.on_render = lambda: None
        self.render_task = "fixture-render"
        self.render_state = "success"
        self.video = {"url": "/fixture-current.mp4"}
        self.old_video = {"url": "/fixture-historical.mp4"}

    def storyboard_script(self):
        self.calls.append("script")
        self.on_storyboard()
        return {"success": True}

    def storyboard_visual(self):
        self.calls.append("visual")
        return {"success": True}

    def storyboard_compose(self):
        self.calls.append("compose")
        return {"success": True}

    def image_prompts(self):
        self.calls.append("prompts")
        return {"success": True, "prompts": []}

    def confirm_images(self):
        self.calls.append("confirm_images")
        return {"success": True}

    def mask_manifest(self):
        return {"success": True, "manifest": {"slides": [{"slide_id": "slide_001"}]}}

    def build_mask_assets(self, _manifest):
        self.on_build()
        self.calls.append("scene")
        self.written_scene = True
        return {"success": True}

    def narration(self):
        return {"success": False, "message": "尚未生成"}

    def init_narration(self):
        self.on_narration()
        self.calls.append("narration")
        return {"success": True, "beats": {"slide_001": []}}

    def save_narration(self, _beats):
        return {"success": True}

    def synthesize_audio(self, *, bind_timeline, operation_id):
        assert bind_timeline is False
        assert operation_id
        self.calls.append("synthesize")
        self.on_synthesize()
        return {"success": True}

    def confirm_audio(self, *, operation_id):
        assert operation_id
        assert self.written_scene, "binding must wait for all visual timelines"
        self.calls.append("bind_and_confirm")
        return {"success": True}

    def render_video(self):
        self.calls.append("render")
        self.on_render()
        return {"success": True, "task_id": self.render_task, "kind": "full"}

    def render_video_status(self, task_id):
        assert task_id == self.render_task
        self.calls.append("render_status")
        return {"status": self.render_state, "task_id": task_id, "kind": "full",
                "video": self.video, "videos": [self.old_video], "result_artifact_id": "fixture-artifact"}


@pytest.fixture()
def workflow(monkeypatch):
    provider = Production()
    dependencies = replace(
        run.get_one_click_dependencies(),
        pipeline_service_factory=lambda *_: provider,
        write_project_log=lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(run, "_DEPENDENCIES", dependencies)
    monkeypatch.setattr(run, "_preflight_errors", lambda *_, **_scope: [])
    monkeypatch.setattr(run, "_should_annotate_ai_mask", lambda *_: False)
    monkeypatch.setattr(run, "_should_annotate_narration", lambda *_: False)
    monkeypatch.setattr(run, "_run_auto_annotation_stage", lambda *_a, **_kw: "skipped")
    monkeypatch.setattr(run, "_slides_requiring_images", lambda *_: [])
    monkeypatch.setattr(run, "_RENDER_POLL_INTERVAL_SEC", 0.001)
    client = TestClient(server.app)
    active_ids = []

    def make_project(*, policy="none", pause="[]"):
        response = client.post("/api/projects", json={"name": "Workflow fixture"}, headers=MARKER)
        assert response.status_code == 200, response.text
        project_id = response.json()["project"]["id"]
        active_ids.append(project_id)
        with SessionLocal() as db:
            project = db.get(Project, project_id)
            project.review_policy = policy
            project.manual_pause_steps = pause
            db.commit()
            root = Path(project.run_dir)
            planning = root / "planning"
            planning.mkdir(parents=True, exist_ok=True)
            (planning / "visual_contract.json").write_text('{"slides":[{"slide_id":"slide_001"}]}', encoding="utf-8")
        return project_id

    yield client, provider, make_project

    for project_id in active_ids:
        worker = run._registered_worker(project_id)
        if worker is not None:
            worker.join(timeout=3)
            assert not worker.is_alive()


def start(client, project_id, **payload):
    return client.post(f"/api/projects/{project_id}/one-click-generate", json=payload, headers=MARKER)


def status(client, project_id, predicate=lambda item: item["status"] != "running"):
    for _ in range(200):
        response = client.get(f"/api/projects/{project_id}/one-click-generate/status")
        assert response.status_code == 200, response.text
        item = response.json()["status"]
        if predicate(item) and run._registered_worker(project_id) is None:
            return item
        time.sleep(0.005)
    pytest.fail(f"no expected terminal state: {item}")


def agent_invoke(client, capability, args):
    detail = client.get(f"/api/agent/v1/capabilities/{capability}")
    assert detail.status_code == 200, detail.text
    return client.post("/api/agent/v1/invoke", json={
        "capability_id": capability, "expected_contract_revision": detail.json()["contract_revision"],
        "arguments": args,
    })


def approve(client, project_id, checkpoint, run_id, revision, **kwargs):
    return agent_invoke(client, "checkpoint.approve", {
        "project_id": project_id, "checkpoint": checkpoint, "operation_id": f"pipeline:{run_id}",
        "review_revision": revision, **kwargs,
    })


@pytest.mark.parametrize("policy", ["images_and_video", "all_stages"])
def test_every_policy_checkpoint_is_reviewed_and_finalized_in_same_run(workflow, policy):
    client, production, make_project = workflow
    project_id = make_project(policy=policy)
    launch = start(client, project_id, mode="restart", start_from="storyboard")
    assert launch.status_code == 200, launch.text
    run_id = launch.json()["status"]["run_id"]
    for checkpoint in run._POLICY_CHECKPOINTS[policy]:
        waiting = status(client, project_id)
        assert waiting["status"] == "waiting_for_review", waiting
        assert waiting["review_checkpoint"] == checkpoint
        assert waiting["run_id"] == run_id
        agent_status = agent_invoke(client, "pipeline.status", {"project_id": project_id}).json()
        assert agent_status["review_checkpoint"] == checkpoint
        assert agent_status["review_revision"] == waiting["review_revision"]
        approved = approve(client, project_id, checkpoint, run_id, waiting["review_revision"])
        assert approved.status_code == 200, approved.text
        assert approved.json()["operation_id"] == f"pipeline:{run_id}"
    done = status(client, project_id)
    assert done["status"] == "completed"
    assert done["video"]["url"] == production.video["url"]
    assert done["approved_checkpoints"] == run._POLICY_CHECKPOINTS[policy]
    assert production.calls.count("render") == 1
    assert production.calls.count("bind_and_confirm") == 1
    duplicate = approve(client, project_id, "video_review", run_id, agent_status["review_revision"])
    assert duplicate.status_code == 409, duplicate.text


def test_approval_requires_exact_pending_run_revision_and_output(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    refused = approve(client, project_id, "video_review", "obsolete", 0)
    assert refused.status_code == 409, refused.text
    assert not production.calls
    launch = start(client, project_id, mode="restart", start_from="render", stop_at="video_review")
    assert launch.status_code == 200, launch.text
    waiting = status(client, project_id)
    current = waiting["run_id"]
    revision = waiting["review_revision"]
    assert approve(client, project_id, "video_review", "wrong", revision).status_code == 409
    assert approve(client, project_id, "video_review", current, revision + 1).status_code == 409
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        project.revision += 1
        db.commit()
    assert approve(client, project_id, "video_review", current, revision).status_code == 409
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        project.revision = revision
        db.commit()
    with SessionLocal() as db:
        article = Path(db.get(Project, project_id).run_dir) / "inputs" / "article.md"
    article.parent.mkdir(parents=True, exist_ok=True)
    article.write_text("Changed after a reviewer opened the current approval", encoding="utf-8")
    assert approve(client, project_id, "video_review", current, revision).status_code == 409
    article.unlink()
    old_video = production.video
    production.video = None
    assert approve(client, project_id, "video_review", current, revision).status_code == 409
    assert status(client, project_id)["status"] == "waiting_for_review"
    assert production.calls.count("render") == 1
    production.video = old_video
    final = approve(client, project_id, "video_review", current, revision)
    assert final.status_code == 200, final.text
    assert final.json()["next_stage"] == "finalize"


def test_manual_image_pause_stops_before_confirmation(workflow):
    client, production, make_project = workflow
    project_id = make_project(pause='["images"]')
    launch = start(client, project_id, mode="restart", start_from="images")
    assert launch.status_code == 200, launch.text
    waiting = status(client, project_id)
    assert waiting["status"] == "waiting_for_user"
    assert waiting["manual_pause_module"] == "images"
    assert not production.calls
    assert start(client, project_id, mode="resume").status_code == 200
    assert status(client, project_id)["status"] == "completed"
    assert production.calls.count("confirm_images") == 1


def test_pause_does_not_let_other_parallel_branch_start_new_tts(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    narration_entered = threading.Event()
    allow_narration = threading.Event()
    scene_entered = threading.Event()
    allow_scene = threading.Event()

    def hold_narration():
        narration_entered.set()
        assert allow_narration.wait(3)

    def hold_scene():
        scene_entered.set()
        assert allow_scene.wait(3)

    production.on_narration = hold_narration
    production.on_build = hold_scene
    try:
        assert start(client, project_id, mode="restart", start_from="images").status_code == 200
        assert narration_entered.wait(2) and scene_entered.wait(2)
        requested = client.post(f"/api/projects/{project_id}/one-click-pause", headers=MARKER)
        assert requested.json()["pause_requested"] is True
        allow_scene.set()
        for _ in range(100):
            if "scene" in production.calls:
                break
            time.sleep(0.005)
        assert "scene" in production.calls and "synthesize" not in production.calls
        still_running = client.get(f"/api/projects/{project_id}/one-click-generate/status").json()["status"]
        assert still_running["status"] == "running"
    finally:
        allow_scene.set()
        allow_narration.set()
    assert status(client, project_id)["status"] == "paused"
    assert "synthesize" not in production.calls
    assert "render" not in production.calls


def test_parallel_audio_can_finish_first_but_only_binds_once_after_scene(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    audio_written = threading.Event()
    production.on_synthesize = audio_written.set
    production.on_build = lambda: audio_written.wait(2)
    assert start(client, project_id, mode="restart", start_from="images").status_code == 200
    assert status(client, project_id)["status"] == "completed"
    assert production.calls.count("bind_and_confirm") == 1
    assert production.calls.index("synthesize") < production.calls.index("scene") < production.calls.index("bind_and_confirm")
    assert not generation_control.status(project_id, "tts")["active"]


def test_missing_current_output_does_not_accept_previous_video(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    production.video = None
    assert start(client, project_id, mode="restart", start_from="render").status_code == 200
    paused = status(client, project_id)
    assert paused["status"] == "paused"
    assert not paused["video"]
    assert paused["render_task_id"] == production.render_task
    assert "/fixture-historical.mp4" not in str(paused)


def test_status_can_follow_the_exact_renderer_without_the_parent_worker(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        original = run._initial_status(project_id, "legacy-exact")
        original.update({"status": "completed", "current_stage": "", "render_task_id": production.render_task})
        run._save_status(project, original)
    production.render_state = "rendering"
    for _ in range(3):
        fetched = client.get(f"/api/projects/{project_id}/one-click-generate/status").json()["status"]
        assert fetched["status"] == "running" and not fetched.get("interrupted")
    production.render_state = "success"
    assert status(client, project_id)["video"]["url"] == production.video["url"]


def test_pending_one_click_without_local_job_blocks_deletion(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    entered = threading.Event()
    release = threading.Event()

    def hold():
        entered.set()
        assert release.wait(3)

    production.on_storyboard = hold
    try:
        assert start(client, project_id, mode="restart", start_from="storyboard").status_code == 200
        assert entered.wait(2)
        with SessionLocal() as db:
            assert db.query(LocalJob).filter(LocalJob.project_id == project_id).count() == 0
        denied = client.delete(f"/api/projects/{project_id}", headers=MARKER)
        assert denied.status_code == 409, denied.text
        info = agent_invoke(client, "project.state", {"project_id": project_id})
        assert info.status_code == 200, info.text
        assert any(item.startswith("pipeline:") for item in info.json()["render_submission"]["active_jobs"])
    finally:
        release.set()
    assert status(client, project_id)["status"] == "completed"
    assert client.delete(f"/api/projects/{project_id}", headers=MARKER).status_code == 200


def test_manual_async_cannot_duplicate_active_synchronous_tts(workflow, monkeypatch):
    client, _production, make_project = workflow
    project_id = make_project()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def synth(*_args, **_kwargs):
        calls.append("synth")
        entered.set()
        assert release.wait(3)
        return {"success": True}

    monkeypatch.setattr(tts_service, "synthesize_tts_resumable", synth)
    result = []
    worker = threading.Thread(target=lambda: result.append(client.post(
        f"/api/projects/{project_id}/steps/7/synthesize", headers=MARKER,
    )))
    worker.start()
    try:
        assert entered.wait(2)
        denied = client.post(f"/api/projects/{project_id}/steps/7/synthesize-async", json={}, headers=MARKER)
        assert denied.status_code == 409, denied.text
        with SessionLocal() as db:
            assert db.query(LocalJob).filter(LocalJob.project_id == project_id).count() == 0
    finally:
        release.set()
        worker.join(3)
    assert result[0].status_code == 200
    assert calls == ["synth"]


def test_resume_uses_one_plan_written_before_start(workflow, monkeypatch):
    client, production, make_project = workflow
    project_id = make_project()
    completed = run._initial_status(project_id, "finished-before")
    completed.update({"status": "completed", "current_stage": "", "video": production.old_video})
    with SessionLocal() as db:
        run._save_status(db.get(Project, project_id), completed)
    seen = []

    def fake_plan(_project, previous_failed):
        seen.append(previous_failed)
        return {"effective_start_stage": previous_failed, "revalidation": []}

    monkeypatch.setattr(run, "build_resume_plan", fake_plan)
    first = start(client, project_id, mode="resume")
    assert first.json()["status"]["effective_start_stage"] == "render"
    assert status(client, project_id)["status"] == "completed"
    assert production.calls.count("render") == 1
    assert "prompts" not in production.calls and seen == ["render"]


def test_web_and_agent_invalid_launch_do_not_write_production_mode(workflow):
    client, _production, make_project = workflow
    project_id = make_project()
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        project.production_mode = "stepwise"
        project.presentation_mode = "reveal"
        project.mask_enabled = 1
        db.commit()
    refused = start(client, project_id, mode="garbage")
    assert refused.status_code == 400, refused.text
    refused = agent_invoke(client, "pipeline.run", {"project_id": project_id, "mode": "garbage"})
    assert refused.status_code == 422, refused.text
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        assert (project.production_mode, project.presentation_mode, project.mask_enabled) == ("stepwise", "reveal", 1)


def test_full_frame_resume_does_not_require_disabled_ai_annotation(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import one_click_resume_policy as policy

    enabled = False
    monkeypatch.setattr(policy, "get_config_value", lambda *_args: enabled)
    project = SimpleNamespace(run_dir=str(tmp_path), get_step_status=lambda: {"5": "pending"})
    (tmp_path / "planning").mkdir()
    (tmp_path / "slides" / "slide_001").mkdir(parents=True)
    payload = '{"slides":[{"slide_id":"slide_001"}]}'
    (tmp_path / "planning" / "visual_contract.json").write_text(payload, encoding="utf-8")
    (tmp_path / "reveal_manifest.json").write_text(payload, encoding="utf-8")
    for fname in ("scene.json", "reveal_report.json"):
        (tmp_path / "slides" / "slide_001" / fname).write_text("{}", encoding="utf-8")
    (tmp_path / "slides" / "slide_001" / "animation_timeline.json").write_text('{"events":[]}', encoding="utf-8")
    for stage in ("preflight", "storyboard", "images", "narration"):
        monkeypatch.setitem(policy.VALIDATORS, stage, lambda _project: [])
    assert policy.build_resume_plan(project, "tts")["effective_start_stage"] == "tts"
    enabled = True
    assert policy.build_resume_plan(project, "tts")["effective_start_stage"] == "ai_mask"
    enabled = False
    (tmp_path / "slides" / "slide_001" / "animation_timeline.json").unlink()
    assert policy.build_resume_plan(project, "tts")["effective_start_stage"] == "confirm_images"


def test_archived_stage_ids_migrate_before_reset(workflow, monkeypatch):
    client, production, make_project = workflow
    project_id = make_project()
    legacy = run._initial_status(project_id, "fixture-legacy")
    legacy.update({"status": "completed", "current_stage": "", "video": production.old_video,
                   "version": "one_click_orchestrator_v1"})
    legacy["stages"] = [item for item in legacy["stages"] if item["id"] != "annotation"]
    for item in legacy["stages"]:
        item["status"] = "done"
        if item["id"] == "ai_mask":
            item["id"] = "mask"
    legacy["stages"].append({"id": "historical-extra", "status": "done"})
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        run._save_status(project, legacy)
        loaded = run.get_one_click_run(project, "fixture-legacy")
        assert [item["id"] for item in loaded["stages"]] == [item[0] for item in run.STAGES]
        assert loaded["legacy_stages"] == [{"id": "historical-extra", "status": "done"}]
        assert run._stage(loaded, "ai_mask")["status"] == "done"
    monkeypatch.setattr(run, "build_resume_plan", lambda _p, stage: {"effective_start_stage": stage, "revalidation": []})
    launched = start(client, project_id, mode="resume").json()["status"]
    assert run._stage(launched, "render")["status"] == "pending"
    assert run._stage(launched, "ai_mask")["status"] == "done"
    assert status(client, project_id)["status"] == "completed"


def test_video_review_uses_project_state_committed_by_other_worker(workflow):
    client, production, make_project = workflow
    project_id = make_project()

    def commit_render_step_in_separate_session():
        # The real render pipeline publishes its artifact and commits Step 8
        # from another SQLAlchemy session while the parent keeps its ORM row.
        with SessionLocal() as db:
            project = db.get(Project, project_id)
            steps = project.get_step_status()
            steps["8"] = "completed"
            project.set_step_status(steps)
            db.commit()

    production.on_render = commit_render_step_in_separate_session
    response = start(client, project_id, mode="restart", start_from="render", stop_at="video_review")
    assert response.status_code == 200, response.text
    waiting = status(client, project_id)
    accepted = approve(client, project_id, "video_review", waiting["run_id"], waiting["review_revision"])
    assert accepted.status_code == 200, accepted.text
    assert status(client, project_id)["status"] == "completed"


def test_a_rejected_checkpoint_cannot_be_approved_by_an_old_request(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    payload = {"mode": "restart", "start_from": "render", "stop_at": "video_review"}
    assert start(client, project_id, **payload).status_code == 200
    waiting = status(client, project_id)
    rejection = approve(
        client, project_id, "video_review", waiting["run_id"], waiting["review_revision"], approved=False,
    )
    assert rejection.status_code == 200, rejection.text
    assert approve(client, project_id, "video_review", waiting["run_id"], waiting["review_revision"]).status_code == 409
    assert start(client, project_id, mode="resume").status_code == 409
    assert production.calls.count("render") == 1
    assert start(client, project_id, **payload).status_code == 200
    latest = status(client, project_id)
    assert latest["run_id"] != waiting["run_id"] and latest["review_decision"] == "pending"
    assert production.calls.count("render") == 2


def test_one_click_mode_change_is_cas_visible_without_invalidating_its_review(workflow):
    client, production, make_project = workflow
    project_id = make_project()
    with SessionLocal() as db:
        original = db.get(Project, project_id).revision

    launch = start(client, project_id, mode="restart", start_from="render", stop_at="video_review")
    assert launch.status_code == 200, launch.text
    waiting = status(client, project_id)
    assert waiting["review_revision"] == original + 1
    assert waiting["review_input_stamp"]
    stale_editor = agent_invoke(client, "project.update", {
        "project_id": project_id, "production_mode": "guided", "expected_revision": original,
    })
    assert stale_editor.status_code == 409 and stale_editor.json()["error"]["code"] == "REVISION_CONFLICT"

    approval = approve(client, project_id, "video_review", waiting["run_id"], waiting["review_revision"])
    assert approval.status_code == 200, approval.text
    assert status(client, project_id)["status"] == "completed"
    assert production.calls.count("render") == 1
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        assert project.revision == original + 1
        assert project.production_mode == "one_click"

    no_mode_change = start(client, project_id, mode="restart", start_from="render", stop_at="video_review")
    assert no_mode_change.status_code == 200, no_mode_change.text
    replacement_waiting = status(client, project_id)
    assert replacement_waiting["review_revision"] == original + 1
    assert replacement_waiting["run_id"] != waiting["run_id"]
