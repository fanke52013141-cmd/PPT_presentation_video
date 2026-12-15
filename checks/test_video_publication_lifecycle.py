"""Web video routes with real job storage and an injected offline renderer."""

from concurrent.futures import Future
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from database import Project, SessionLocal
import generation_control
from remotion_runner import RemotionRenderResult
from video_artifact_service import VideoArtifactDependencies, VideoArtifactService
from video_contracts import VideoRenderConfig
from video_render_service import VideoRenderDependencies, VideoRenderService, get_video_render_service
from video_routes import router


class ControlledExecutor:
    def __init__(self):
        self.pending = []

    def submit(self, call, *args):
        future = Future()
        self.pending.append((future, call, args))
        return future

    def run_next(self):
        future, call, args = self.pending.pop(0)
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(call(*args))
        except Exception as exc:
            future.set_exception(exc)
            raise


@pytest.fixture
def local_video(tmp_path, monkeypatch):
    project_id = "test-" + uuid.uuid4().hex
    run_dir = tmp_path / project_id
    (run_dir / "planning").mkdir(parents=True)
    (run_dir / "planning/visual_contract.json").write_text('{"slides":[{"slide_id":"s01"},{"slide_id":"s02"}]}')
    voice = run_dir / "slides/s01/voice.mp3"
    voice.parent.mkdir(parents=True)
    voice.write_text("A")
    with SessionLocal() as db:
        db.add(Project(id=project_id, name="Audit synthetic lesson", run_dir=str(run_dir)))
        db.commit()
    artifacts = VideoArtifactService(VideoArtifactDependencies(
        runs_root=tmp_path, pipeline_version="test", render_timeout_sec=15,
        read_visual_settings=lambda _project: {"video_background": "#FFFFFF", "subtitle_style": {}},
        normalize_color=lambda value, fallback: value or fallback,
        normalize_subtitle_style=lambda value: value or {},
        resolve_media_tool=lambda _name: None,
    ))
    generated = []

    def render(_project, *, output_dir, set_stage, slide_id=None):
        set_stage("rendering")
        prefix = f"preview_{slide_id}" if slide_id else "render_lesson"
        output = output_dir / f"{prefix}_{uuid.uuid4().hex[:8]}.mp4"
        output.parent.mkdir(parents=True, exist_ok=True)
        marker = voice.read_text()
        output.write_text(f"{slide_id or 'full'}:{marker}")
        generated.append(output)
        return RemotionRenderResult(output, output.name, {})

    service = VideoRenderService(VideoRenderDependencies(
        session_factory=SessionLocal,
        artifact_service=artifacts,
        remotion_runner=SimpleNamespace(run=render),
        config=VideoRenderConfig(
            repo_root=tmp_path, runs_root=tmp_path, pipeline_version="test",
            reveal_visual_lead_sec=0.2, bind_timeout_sec=1, build_props_timeout_sec=1,
            npm_install_timeout_sec=1, render_timeout_sec=15, color_process_timeout_sec=1,
        ),
    ))
    worker = ControlledExecutor()
    service._render_executor = worker
    monkeypatch.setattr(service, "validate_submission", lambda _project, **kw: None)
    monkeypatch.setattr(service, "_read_contract_slide_ids", lambda _root: ["s01", "s02"])
    monkeypatch.setattr(service, "_export_video_cover_png", lambda _project, _result: None)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_video_render_service] = lambda: service
    client = TestClient(app, raise_server_exceptions=False)
    return SimpleNamespace(
        service=service, worker=worker, artifacts=artifacts, client=client, run_dir=run_dir,
        project_id=project_id, generated=generated, voice=voice,
        api=f"/api/projects/{project_id}",
    )


@pytest.mark.parametrize("boundary", ["first_status", "worker_session", "close_session"])
def test_worker_releases_project_lease_across_initialization_and_cleanup_faults(local_video, monkeypatch, boundary):
    world = local_video
    submitted = world.client.post(world.api + "/steps/8/render")
    assert submitted.status_code == 200
    first_id = submitted.json()["task_id"]
    store = world.service.job_store
    update = store.update
    deps = world.service.dependencies
    if boundary == "first_status":
        monkeypatch.setattr(store, "update", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("injected write failure")))
    elif boundary == "worker_session":
        def fail_open():
            raise OSError("injected session-open failure")
        monkeypatch.setattr(world.service, "dependencies", replace(deps, session_factory=fail_open))
    else:
        def bad_close():
            db = SessionLocal()
            close = db.close
            def leaked_close_error():
                close()
                raise OSError("injected close failure")
            db.close = leaked_close_error
            return db
        monkeypatch.setattr(world.service, "dependencies", replace(deps, session_factory=bad_close))

    world.worker.run_next()
    assert not world.service._project_lock(world.project_id).locked()
    assert generation_control.status(world.project_id, "video")["active"] is False
    terminal = world.client.get(world.api + f"/steps/8/render-status?task_id={first_id}").json()
    assert terminal["status"] == ("success" if boundary == "close_session" else "error")
    if boundary == "first_status":
        # A second request must not reuse the durable orphan while storage is down.
        assert world.client.post(world.api + "/steps/8/render").status_code == 503
        monkeypatch.setattr(store, "update", update)
    monkeypatch.setattr(world.service, "dependencies", deps)

    result = world.client.post(world.api + "/steps/8/render")
    assert result.status_code == 200
    if boundary != "close_session":
        assert result.json()["task_id"] != first_id
        assert store.get(first_id).status == "failed"
        world.worker.run_next()


def test_submission_lookup_fault_and_queued_cancellation_release_lease(local_video, monkeypatch):
    world = local_video
    lookup = world.service._latest_submission
    def fail_lookup(*_args):
        raise RuntimeError("injected lookup failure")
    monkeypatch.setattr(world.service, "_latest_submission", fail_lookup)
    assert world.client.post(world.api + "/steps/8/render").status_code == 500
    assert not world.service._project_lock(world.project_id).locked()

    monkeypatch.setattr(world.service, "_latest_submission", lookup)
    job = world.client.post(world.api + "/steps/8/render").json()
    assert generation_control.request_stop(world.project_id, "video", job["task_id"])["accepted"]
    world.worker.run_next()
    assert not world.service._project_lock(world.project_id).locked()
    assert world.service.job_store.get(job["task_id"]).status == "cancelled"
    assert world.client.post(world.api + "/steps/8/render").json()["task_id"] != job["task_id"]
    world.worker.run_next()


def _submit(world, slide=None):
    endpoint = world.api + "/steps/8/render"
    response = world.client.post(endpoint, params={"slide_id": slide} if slide else None)
    assert response.status_code == 200, response.text
    return response.json()["task_id"]


def _status(world, task_id):
    response = world.client.get(world.api + "/steps/8/render-status", params={"task_id": task_id})
    assert response.status_code == 200, response.text
    return response.json()


def _finish(world, slide=None):
    task_id = _submit(world, slide)
    world.worker.run_next()
    status = _status(world, task_id)
    assert status["status"] == "success", status
    assert status["video"] is not None
    return status


def test_preview_never_completes_or_replaces_the_whole_lesson(local_video):
    from project_impact_service import list_impacts, record_impact

    world = local_video
    full = _finish(world)
    assert world.client.get(world.api + "/video").text == "full:A"
    world.voice.write_text("B")
    record_impact(world.run_dir, reason="mask_content_changed")
    task = _submit(world, "s01")
    assert _submit(world, "s01") == task
    assert world.client.post(world.api + "/steps/8/render").status_code == 409
    assert world.client.post(world.api + "/steps/8/render?slide_id=s02").status_code == 409
    world.worker.run_next()
    preview = _status(world, task)
    assert preview["kind"] == "preview" and preview["video"]["preview_slide_id"] == "s01"
    assert world.client.get(preview["video"]["url"]).text == "s01:B"
    assert world.client.get(world.api + "/video").status_code == 409
    assert world.client.get(full["video"]["url"]).text == "full:A"
    assert world.client.get(world.api + "/video/status").json()["video"]["filename"] == full["video"]["filename"]
    assert "output" in list_impacts(world.run_dir)[0]["affected"]
    assert not (world.run_dir / "out.mp4").exists()


def test_preview_alone_does_not_create_default_video_or_complete_step(local_video):
    world = local_video
    result = _finish(world, "s01")
    assert result["kind"] == "preview"
    assert world.client.get(world.api + "/video/status").json()["exists"] is False
    assert world.client.get(world.api + "/video").status_code == 404
    with SessionLocal() as db:
        assert db.get(Project, world.project_id).get_step_status().get("8") != "completed"


def test_queued_input_drift_is_rejected_before_generation_or_reuse(local_video):
    world = local_video
    task = _submit(world)
    world.voice.write_text("B")
    world.worker.run_next()
    assert world.generated == []
    assert "排队期间" in _status(world, task)["error"]
    world.voice.write_text("A")
    new = _finish(world)
    assert new["task_id"] != task
    assert _submit(world) == new["task_id"]
    assert world.worker.pending == []
    # Exact file identity is needed, not just a filename that happens to exist.
    path = world.run_dir / "videos" / new["video"]["filename"]
    path.write_text("tamper")
    assert _submit(world) != new["task_id"]
    world.worker.run_next()
    assert world.client.get(world.api + "/video").text == "full:A"


@pytest.mark.parametrize("failure", ["mid_edit", "edit_then_revert", "commit"])
def test_staging_and_failed_publication_never_leak_into_video_routes(local_video, monkeypatch, failure):
    from database import ArtifactRecord
    from project_impact_service import list_impacts, record_impact

    world = local_video
    old = _finish(world)
    world.voice.write_text("B")
    record_impact(world.run_dir, reason="mask_content_changed")
    task_id = _submit(world)
    render = world.service.runner.run

    def in_flight(*args, **kwargs):
        result = render(*args, **kwargs)
        listed = world.client.get(world.api + "/videos").json()["videos"]
        assert [item["filename"] for item in listed] == [old["video"]["filename"]]
        assert world.client.get(world.api + "/videos/" + result.output_filename).status_code == 404
        if failure in {"mid_edit", "edit_then_revert"}:
            world.voice.write_text("changed-during-render")
            if failure == "edit_then_revert":
                record_impact(world.run_dir, reason="narration_content_changed")
                world.voice.write_text("B")
                record_impact(world.run_dir, reason="narration_content_changed")
        return result

    monkeypatch.setattr(world.service.runner, "run", in_flight)
    if failure == "commit":
        def broken_session():
            db = SessionLocal()
            def fail_commit():
                raise OSError("injected publication commit failure")
            db.commit = fail_commit
            return db
        monkeypatch.setattr(world.service, "dependencies", replace(world.service.dependencies, session_factory=broken_session))

    world.worker.run_next()
    result = _status(world, task_id)
    assert result["status"] == "error" and result["video"] is None
    assert [item["filename"] for item in result["videos"]] == [old["video"]["filename"]]
    assert world.client.get(world.api + "/video").status_code == 409
    assert world.client.get(old["video"]["url"]).text == "full:A"
    assert not world.generated[-1].exists()
    assert len(list((world.run_dir / "videos").glob("*.mp4"))) == 1
    assert "output" in list_impacts(world.run_dir)[0]["affected"]
    with SessionLocal() as db:
        assert db.query(ArtifactRecord).filter_by(project_id=world.project_id, artifact_type="video").count() == 1


def test_corrupt_history_and_deleted_task_output_do_not_break_current_status(local_video):
    world = local_video
    previous = _finish(world)
    previous_name = previous["video"]["filename"]
    sidecar = world.run_dir / "videos" / f"{previous_name}.render.json"
    metadata = json.loads(sidecar.read_text())
    metadata["playback_rate"] = "not-a-number"
    sidecar.write_text(json.dumps(metadata))
    world.voice.write_text("B")
    result = _finish(world)
    assert any(item["filename"] == previous_name and item["artifact_state"] == "invalid" for item in result["videos"])
    assert world.client.get(world.api + "/video").text == "full:B"

    result_name = result["video"]["filename"]
    delete = world.client.delete(world.api + "/videos/" + result_name)
    assert delete.status_code == 200, delete.text
    terminal = _status(world, result["task_id"])
    assert terminal["status"] == "success" and terminal["video"] is None
    assert all(item["filename"] != result_name for item in terminal["videos"])


def test_final_status_and_named_download_share_freshness_and_legacy_fallback(local_video):
    world = local_video
    legacy = world.run_dir / "out.mp4"
    legacy.write_text("legacy")
    assert world.client.get(world.api + "/video/status").json()["video"]["kind"] == "full"
    assert world.client.get(world.api + "/video").status_code == 409
    assert world.client.get(world.api + "/video/status").json()["video_url"] is None
    assert world.client.get(world.api + "/videos/out.mp4").text == "legacy"
    result = _finish(world)
    assert world.client.get(world.api + "/video").text == "full:A"
    assert world.client.get(world.api + "/video/status").json()["video"]["filename"] == result["video"]["filename"]
    (world.run_dir / "planning/digital_human.json").write_text('{"enabled":true,"mode":"upload"}')
    status = world.client.get(world.api + "/video/status").json()
    assert status["stale"] and status["video"]["is_stale"] and status["video_url"] is None
    assert world.client.get(world.api + "/video").status_code == 409
    assert world.client.get(status["video"]["url"]).text == "full:A"


def test_video_history_uses_one_directory_enumeration_and_one_stat_per_candidate(local_video, monkeypatch):
    world = local_video
    directory = world.run_dir / "videos"
    directory.mkdir()
    for i in range(60):
        path = directory / f"historical_{i:02d}.mp4"
        path.write_bytes(b"fixture")
        Path(str(path) + ".render.json").write_text('{"reveal_pipeline_version":"legacy"}')
    (directory / "ignored.tmp.mp4").write_bytes(b"unfinished")

    scans = 0
    stats = 0
    actual_scan = Path.iterdir
    actual_stat = Path.lstat
    def count_scan(path):
        nonlocal scans
        if path == directory:
            scans += 1
        return actual_scan(path)
    def count_stat(path):
        nonlocal stats
        if path.parent == directory and path.suffix == ".mp4":
            stats += 1
        return actual_stat(path)
    monkeypatch.setattr(Path, "iterdir", count_scan)
    monkeypatch.setattr(Path, "lstat", count_stat)
    listed = world.client.get(world.api + "/videos").json()["videos"]
    assert len(listed) == 60
    assert len({item["download_filename"] for item in listed}) == 60
    assert scans == 1
    # pathlib resolves sidecar paths once in addition to the candidate lstat.
    assert stats <= 60 * 4


def test_real_web_renders_reject_short_upload_before_enqueue(local_video, monkeypatch):
    import shutil
    import subprocess
    import digital_human_routes as presenter_routes

    world = local_video
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg and shutil.which("ffprobe"), "this acceptance check requires offline FFmpeg"
    source = world.run_dir / "planning/digital_human/digi_upload.mp4"
    source.parent.mkdir(parents=True)
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=32x32:r=10:d=2",
                    "-c:v", "libx264", "-threads", "1", str(source)],
                   check=True, capture_output=True, timeout=20)
    for sid in ("s01", "s02"):
        timeline = world.run_dir / "slides" / sid / "audio_timeline.json"
        timeline.parent.mkdir(exist_ok=True)
        timeline.write_text('{"duration_sec":5,"segments":[]}')
    config = world.run_dir / "planning/digital_human.json"
    config.write_text('{"enabled":true,"mode":"upload","upload_start_sec":0}')
    monkeypatch.setattr(world.service, "validate_submission", VideoRenderService.validate_submission.__get__(world.service))
    monkeypatch.setattr("video_render_service.validate_visual_provenance_set", lambda *a: [])
    monkeypatch.setattr("video_render_service.tts_confirmation_status", lambda *a: {"confirmed": True})
    world.client.app.include_router(presenter_routes.router)

    blocked = world.client.post(world.api + "/steps/8/render")
    assert blocked.status_code == 409 and "短于课程" in blocked.json()["detail"]
    assert world.worker.pending == [] and world.generated == []
    readiness = world.client.get(world.api + "/digital-human/config").json()["output_readiness"]
    assert readiness["ready"] is False and "upload_video_too_short" in readiness["issues"]

    save = world.client.put(world.api + "/digital-human/config", json={"upload_short_video_policy": "loop"})
    assert save.status_code == 200, save.text
    task_id = _submit(world)
    assert generation_control.request_stop(world.project_id, "video", task_id)["accepted"]
    world.worker.run_next()
    save = world.client.put(world.api + "/digital-human/config", json={"upload_start_sec": 2})
    assert save.status_code == 200, save.text
    bad_start = world.client.post(world.api + "/steps/8/render")
    assert bad_start.status_code == 409 and "早于视频结束" in bad_start.json()["detail"]
    assert world.worker.pending == []

    config.write_text("{bad-json")
    broken = world.client.post(world.api + "/steps/8/render")
    assert broken.status_code == 409 and "配置损坏" in broken.json()["detail"]
    repair = world.client.put(world.api + "/digital-human/config", json={})
    assert repair.status_code == 200, repair.text
    assert world.client.get(world.api + "/digital-human/config").json()["output_readiness"]["ready"] is True
