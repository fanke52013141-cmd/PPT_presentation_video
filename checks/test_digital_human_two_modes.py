"""Cross-entry source storage, no-op writes and stale-result protection."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
import pytest

import digital_human_routes as routes
import digital_human_source_service as sources
from checks.test_digital_human_impact import FakeProject, FakeSession






def test_invalid_motion_replacement_keeps_previous_source(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "probe_video_metadata", lambda path: None)
    path = sources.motion_path(tmp_path, "custom")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"previous-motion")
    with pytest.raises(ValueError, match="无法解码"):
        sources.save_motion_video(tmp_path, b"not-video")
    assert path.read_bytes() == b"previous-motion"


def test_changed_footage_rejects_old_completed_job_before_download(tmp_path, monkeypatch):
    project, db = FakeProject(tmp_path), FakeSession()
    monkeypatch.setattr(routes, "_project_or_404", lambda session, project_id: project)
    cfg = routes.update_digital_human_config(project, {"mode": "latentsync", "avatar_id": "av_original"})
    old_source = sources.generation_source_fingerprint(tmp_path, cfg)
    cfg.update(avatar_id="av_replacement", slides={"full": {
        "job_id": "old-job", "status": "processing", "source_sha256": old_source,
    }})
    routes._save_config(project, cfg)
    def download(*args):
        pytest.fail("a completed old source must never be downloaded over the current result")
    monkeypatch.setattr(routes, "get_digital_human_client", lambda: SimpleNamespace(
        get_job=lambda job_id: {"status": "done", "slide_id": "full"}, download_result=download))
    assert routes.get_dh_job(project.id, "old-job", db)["job"]["stale"]


@pytest.mark.parametrize("payload", [{"mode": "portrait"}, {"upload_start_sec": float("nan")},
                                    {"upload_start_sec": -1}, {"upload_short_video_policy": "stretch"}])
def test_invalid_source_configuration_has_no_side_effects(tmp_path, payload):
    with pytest.raises(HTTPException) as error:
        routes.update_digital_human_config(FakeProject(tmp_path), payload)
    assert error.value.status_code == 400
    assert not (tmp_path / "planning/digital_human.json").exists()


def test_publication_failure_reports_recoverable_status(tmp_path, monkeypatch):
    project, db = FakeProject(tmp_path), FakeSession()
    cfg = routes.update_digital_human_config(project, {"mode": "latentsync", "avatar_id": "av_original"})
    cfg["slides"] = {"full": {"job_id": "job_test", "status": "processing", "audio_sha256": "audio"}}
    routes._save_config(project, cfg)
    monkeypatch.setattr(routes, "_project_or_404", lambda *args: project)
    monkeypatch.setattr(routes, "presenter_source_stale", lambda *args, **kwargs: False)
    monkeypatch.setattr(routes, "_digi_audio_hash", lambda *args: "audio")
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(routes, "get_digital_human_client", lambda: SimpleNamespace(
        get_job=lambda job_id: {"status": "done", "slide_id": "full"}, download_result=fail))
    result = routes.get_dh_job(project.id, "job_test", db)["job"]
    assert result["status"] == "publication_failed"
    assert result["publication_pending"]
    assert "保存失败" in result["publication_error"]


def test_lost_submission_replay_is_published_without_an_open_workspace(tmp_path, monkeypatch):
    """Real Web submission/status routes; the local inference daemon is a stub."""
    import uuid
    from pathlib import Path
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from database import Project, SessionLocal
    from digital_human_contracts import load_config
    from digital_human_result_monitor import monitor_once
    from digital_human_routes import router
    from digital_human_source_service import register_project_avatar
    from pipeline_lifecycle import write_json_atomic

    project_id = "presenter-" + uuid.uuid4().hex
    run_dir = tmp_path / project_id
    media = run_dir / "planning/digital_human"
    media.mkdir(parents=True)
    (media / "audio_full.mp3").write_bytes(b"test narration")
    register_project_avatar(run_dir, "test_avatar", "footage-v2:local-only")
    write_json_atomic(run_dir / "planning/digital_human.json", {"mode": "latentsync", "avatar_id": "test_avatar"})
    with SessionLocal() as db:
        db.add(Project(id=project_id, name="Test presenter", run_dir=str(run_dir)))
        db.commit()
    attempts, downloads = [], []

    def create_job(*, payload):
        attempts.append(payload)
        if len(attempts) == 1:
            raise TimeoutError("simulated response loss")
        return {"job_id": "job_" + payload["request_id"], "status": "done"}

    def get_job(identity):
        if not attempts or identity != "job_" + attempts[-1]["request_id"]:
            raise AssertionError("unexpected external job lookup")
        return {"job_id": identity, "slide_id": "full", "status": "done"}

    def download_result(identity, path):
        downloads.append(identity)
        Path(path).write_bytes(b"offline video sentinel")

    monkeypatch.setattr("digital_human_routes.get_digital_human_client", lambda: SimpleNamespace(
        create_job=create_job, get_job=get_job, download_result=download_result,
    ))
    monkeypatch.setattr("digital_human_audio_service.full_audio_current", lambda *args, **kw: True)
    monkeypatch.setattr("tts_artifacts.is_audio_confirmed", lambda *args, **kw: True)
    monkeypatch.setattr("digital_human_routes.probe_video_metadata", lambda *args, **kw: {"width": 100, "height": 100})
    app = FastAPI()
    app.include_router(router)
    api = TestClient(app, raise_server_exceptions=False)
    prefix = f"/api/projects/{project_id}/digital-human"

    first = api.post(prefix + "/generate-full", json={})
    assert first.status_code == 500, first.text
    assert load_config(run_dir)["slides"]["full"]["status"] == "submission_unknown"
    replay = api.post(prefix + "/generate-full", json={})
    assert replay.json()["status"] == "publishing"
    assert attempts[0] == attempts[1]
    assert not (media / "digi_full.mp4").exists()
    monitor_once(SessionLocal)
    binding = load_config(run_dir)["slides"]["full"]
    assert binding["status"] == "done"
    assert binding["published"]["job_id"] == replay.json()["job_id"]
    assert "pending_request" not in binding
    assert (media / "digi_full.mp4").read_bytes() == b"offline video sentinel"
    assert len(downloads) == 1
    assert api.get(prefix + "/jobs/" + replay.json()["job_id"]).json()["job"]["video_exists"] is True

    # The historical false terminal state must also reconcile after restart.
    write_json_atomic(run_dir / "planning/digital_human.json", {
        "mode": "latentsync", "avatar_id": "test_avatar",
        "slides": {"full": {**binding, "published": {}, "pending_request": attempts[-1]}},
    })
    monitor_once(SessionLocal)
    assert load_config(run_dir)["slides"]["full"]["published"]["job_id"] == binding["job_id"]
    assert len(downloads) == 2
    config_response = api.get(prefix + "/config").json()
    assert config_response["slides"]["full"]["status"] == "done"

    # A genuine upstream 404 is classified separately from unavailable
    # transport. After the grace period no automatic polling is needed.
    import httpx
    config = load_config(run_dir)
    missing_job = "job_" + "f" * 32
    config["slides"]["full"] = {"job_id": missing_job, "status": "submission_unknown", "submitted_at": 1}
    write_json_atomic(run_dir / "planning/digital_human.json", config)
    request = httpx.Request("GET", "http://127.0.0.1/jobs/fixture")
    def missing(_identity):
        response = httpx.Response(404, request=request)
        response.raise_for_status()
    monkeypatch.setattr("digital_human_routes.get_digital_human_client", lambda: SimpleNamespace(get_job=missing))
    missing_result = api.get(prefix + "/jobs/" + missing_job).json()["job"]
    assert missing_result["status"] == "awaiting_retry"
    from digital_human_job_submission import should_poll_presenter
    assert not should_poll_presenter(load_config(run_dir)["slides"]["full"])
