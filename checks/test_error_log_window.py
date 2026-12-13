"""Verify the same diagnostic timeline and single failure record from both clients."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import error_log_service
import server
from agent_api.domain_routes import outputs
from video_artifact_service import VideoArtifactService
from video_routes import get_video_render_service


def _line(identifier: str) -> bytes:
    return json.dumps({"id": identifier}).encode("ascii") + b"\n"


def test_cross_midnight_and_malformed_lines_are_consistent_for_web_agent_and_dynamic(tmp_path, monkeypatch):
    monkeypatch.setattr(error_log_service, "ERROR_LOG_DIR", str(tmp_path))
    (tmp_path / "error_log_20261211.jsonl").write_bytes(_line("y-old") + _line("y-last") + b"[]\n")
    (tmp_path / "error_log_20261212.jsonl").write_bytes(_line("t-first") + b"{bad\n\xff\n" + _line("t-last"))
    (tmp_path / "not-managed.jsonl").write_bytes(_line("wrong-file"))
    client = TestClient(server.app)
    for url in ("/api/error-log", "/api/agent/v1/error-log"):
        response = client.get(url, params={"limit": 3})
        assert response.status_code == 200, response.text
        result = response.json()
        assert [row["id"] for row in result["entries"]] == ["t-last", "t-first", "y-last"]
        assert result["skipped_invalid_lines"] == 3
        assert result["total"] == 3
        for invalid in (0, 501, -1, "yes"):
            assert client.get(url, params={"limit": invalid}).status_code == 422
    capability = client.get("/api/agent/v1/capabilities/diagnostics.error_log")
    assert capability.status_code == 200, capability.text
    invocation = client.post("/api/agent/v1/invoke", json={
        "capability_id": "diagnostics.error_log",
        "expected_contract_revision": capability.json()["contract_revision"],
        "arguments": {"limit": 1},
    })
    assert invocation.status_code == 200, invocation.text
    assert [row["id"] for row in invocation.json()["entries"]] == ["t-last"]
    assert invocation.json()["skipped_invalid_lines"] == 2
    assert error_log_service.read_recent_error_logs(8, directory=tmp_path / "missing")["entries"] == []


def test_logging_permissions_and_serialization_failure_do_not_raise(tmp_path, monkeypatch):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("sentinel", encoding="utf-8")
    monkeypatch.setattr(error_log_service, "ERROR_LOG_DIR", str(blocked / "errors"))
    assert error_log_service.log_pipeline_error(step="speed", error_message="true error") is None
    assert blocked.read_text(encoding="utf-8") == "sentinel"
    monkeypatch.setattr(error_log_service, "ERROR_LOG_DIR", str(tmp_path / "fresh"))
    assert error_log_service.log_pipeline_error(
        step="speed", error_message="true error", details={"non_json": object()},
    ) is None
    assert not (tmp_path / "fresh").exists()


@pytest.mark.parametrize("client_type", ["web", "agent"])
def test_timeout_from_speed_writes_exactly_one_detailed_event(tmp_path, monkeypatch, client_type):
    destination = tmp_path / "errors"
    monkeypatch.setattr(error_log_service, "ERROR_LOG_DIR", str(destination))
    run = tmp_path / "runs" / "proj"
    source = run / "videos" / "clip.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic source")
    source_sidecar = source.with_name(f"{source.name}.render.json")
    source_sidecar.write_text(
        json.dumps({"reveal_pipeline_version": server.REVEAL_PIPELINE_VERSION}),
        encoding="utf-8",
    )
    deps = replace(
        server.video_render_service.artifacts.dependencies,
        runs_root=run.parent, resolve_media_tool=lambda _name: "fake-ffmpeg",
    )
    artifacts = VideoArtifactService(deps)
    monkeypatch.setattr(artifacts, "get_project", lambda _db, _pid: SimpleNamespace(id="proj", name="测试", run_dir=str(run)))

    def timeout(command, **kwargs):
        Path(command[-1]).write_bytes(b"synthetic partial")
        raise subprocess.TimeoutExpired(command, kwargs["timeout_sec"])

    monkeypatch.setattr("video_artifact_service.run_subprocess_killable", timeout)
    monkeypatch.setattr(outputs, "get_video_render_service", lambda: artifacts)
    server.app.dependency_overrides[get_video_render_service] = lambda: artifacts
    try:
        client = TestClient(server.app)
        endpoint = "/api/projects/proj/videos/clip.mp4/speed"
        if client_type == "agent":
            endpoint = endpoint.replace("/api/", "/api/agent/v1/", 1)
        response = client.post(
            endpoint, json={"payload": {"speed": 1.25}} if client_type == "agent" else {"speed": 1.25},
            headers={"X-PPT-Studio-Request": "1"},
        )
        assert response.status_code == 504, response.text
        assert "生成调速视频超时" in response.text
        rows = error_log_service.read_recent_error_logs(10)["entries"]
        assert len(rows) == 1
        assert rows[0]["error_type"] == "TimeoutExpired"
        assert rows[0]["details"]["source_file"] == "clip.mp4"
        assert rows[0]["details"]["speed"] == 1.25
        assert len(rows[0]["event_id"]) == 32
        assert set(source.parent.iterdir()) == {source, source_sidecar}
        assert not list(run.glob("output/.video-staging/**/*.mp4"))
    finally:
        server.app.dependency_overrides.pop(get_video_render_service, None)
