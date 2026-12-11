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
