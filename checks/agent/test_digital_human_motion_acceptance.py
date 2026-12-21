"""Agent acceptance for live footage, typed config, and presenter readiness."""
from __future__ import annotations

from pathlib import Path


from checks.agent.test_full_workflow_mocked import api as api, invoke


def _project(api, name: str) -> str:
    created = invoke(api, "project.create", {"name": name})
    assert created.status_code == 200, created.text
    return created.json()["project"]["project_id"]


def _run_dir(project_id: str) -> Path:
    from database import Project, SessionLocal

    with SessionLocal() as db:
        return Path(db.get(Project, project_id).run_dir)




def _write_config(project_id: str, **overrides) -> dict:
    from digital_human_contracts import config_path, default_config
    from pipeline_lifecycle import write_json_atomic

    run_dir = _run_dir(project_id)
    (run_dir / "planning").mkdir(parents=True, exist_ok=True)
    config = default_config()
    config.update(overrides)
    write_json_atomic(config_path(run_dir), config)
    return config


def test_footage_upload_roundtrip_reuses_same_source(api, monkeypatch):
    import digital_human_routes
    from types import SimpleNamespace
    from unittest.mock import Mock

    upload = Mock(return_value={"success": True, "avatar_id": "av_test", "duration": 120.0})
    monkeypatch.setattr(digital_human_routes, "get_digital_human_client",
                        lambda: SimpleNamespace(upload_avatar=upload))
    project_id = _project(api, "Agent footage upload")
    base = f"/api/agent/v1/projects/{project_id}/digital-human/avatars/upload"
    for _ in range(2):
        response = api.post(base, files={"file": ("footage.mp4", b"example", "video/mp4")})
        assert response.status_code == 200, response.text
        assert response.json()["avatar_id"] == "av_test"
    upload.assert_called_once()
    assert response.json()["reused"] is True


def test_footage_upload_transport_is_declared_non_invocable(api):
    project_id = _project(api, "Agent footage transport")
    detail = api.get("/api/agent/v1/capabilities/digital_human.avatars.upload")
    assert detail.status_code == 200, detail.text
    described = detail.json()
    assert described["response_kind"] == "file_upload"
    assert described["invocable"] is False
    assert described["mcp_enabled"] is False
    assert described["required_scopes"] == ["project:write"]

    invoked = invoke(api, "digital_human.avatars.upload", {"project_id": project_id})
    assert invoked.status_code == 422, invoked.text
    assert invoked.json()["error"]["code"] == "UNSUPPORTED_TRANSPORT"


def _def_name(property_schema: dict) -> str:
    """Return the referenced definition name from an anyOf/$ref property."""
    for option in property_schema.get("anyOf") or [property_schema]:
        if "$ref" in option:
            return option["$ref"].rsplit("/", 1)[-1]
    raise AssertionError(f"no $ref in {property_schema!r}")


def test_config_patch_schema_is_discoverable(api):
    detail = api.get("/api/agent/v1/capabilities/digital_human.config.update")
    assert detail.status_code == 200, detail.text
    schema = detail.json()["input_schema"]
    patch = schema["$defs"]["DigitalHumanConfigPatch"]
    properties = patch["properties"]
    expected = {
        "enabled", "mode", "engine", "upload_start_sec",
        "upload_short_video_policy", "shape", "matting_mode", "matting_color",
        "matting_similarity", "matting_blend", "avatar_id", "sync_mode",
        "position", "border", "circle", "video",
    }
    assert expected <= set(properties)
    assert schema["$defs"][_def_name(properties["mode"])]["enum"] == [
        "latentsync", "upload",
    ]
    assert schema["$defs"][_def_name(properties["engine"])]["enum"] == [
        "auto", "musetalk", "latentsync",
    ]
    assert schema["$defs"][_def_name(properties["matting_mode"])]["enum"] == [
        "auto", "chromakey", "ai",
    ]
    assert schema["$defs"][_def_name(properties["upload_short_video_policy"])]["enum"] == ["reject", "loop"]
    assert properties["enabled"]["description"]
    assert properties["upload_start_sec"]["anyOf"][0]["minimum"] == 0

    config_get = api.get("/api/agent/v1/capabilities/digital_human.config.get").json()
    view = config_get["output_schema"]["$defs"]["DigitalHumanConfigView"]
    assert "upload_short_video_policy" in view["properties"]


def test_config_patch_roundtrip_and_typed_validation(api):
    project_id = _project(api, "Agent config patch")
    updated = invoke(api, "digital_human.config.update", {
        "project_id": project_id,
        "config": {
            "enabled": True,
            "mode": "latentsync",
            "engine": "musetalk",
            "shape": "cutout",
            "matting_mode": "chromakey",
            "matting_color": "#00FF00",
            "upload_start_sec": 1.5,
            "upload_short_video_policy": "loop",
        },
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["config"]["mode"] == "latentsync"
    assert updated.json()["config"]["engine"] == "musetalk"
    assert updated.json()["config"]["shape"] == "cutout"

    fetched = invoke(api, "digital_human.config.get", {"project_id": project_id}).json()["config"]
    assert fetched["enabled"] is True
    assert fetched["mode"] == "latentsync"
    assert fetched["engine"] == "musetalk"
    assert fetched["shape"] == "cutout"
    assert fetched["matting_mode"] == "chromakey"
    assert fetched["matting_color"] == "#00FF00"
    assert fetched["upload_start_sec"] == 1.5
    assert fetched["upload_short_video_policy"] == "loop"

    for invalid in ({"mode": "nope"}, {"engine": "nope"}, {"matting_mode": "nope"},
                    {"motion_source": "nope"},
                    {"upload_short_video_policy": "stretch"}, {"upload_start_sec": -1},
                    {"unexpected_field": True}):
        response = invoke(api, "digital_human.config.update",
                          {"project_id": project_id, "config": invalid})
        assert response.status_code == 422, (invalid, response.text)
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_presenter_source_preconditions_use_typed_errors(api):
    project_id = _project(api, "Agent presenter preconditions")
    assert invoke(api, "digital_human.config.update", {
        "project_id": project_id,
        "config": {"enabled": True, "mode": "latentsync"},
    }).status_code == 200

    missing_avatar = invoke(api, "digital_human.slide.generate", {
        "project_id": project_id, "slide_id": "slide_001", "payload": {},
    })
    assert missing_avatar.status_code == 400, missing_avatar.text
    assert missing_avatar.json()["error"]["code"] == "VALIDATION_ERROR"

    assert invoke(api, "digital_human.config.update", {
        "project_id": project_id, "config": {"mode": "upload"},
    }).status_code == 200
    upload_mode = invoke(api, "digital_human.slide.generate", {
        "project_id": project_id, "slide_id": "slide_001", "payload": {},
    })
    assert upload_mode.status_code == 409, upload_mode.text
    assert upload_mode.json()["error"]["code"] == "CONFLICT"


def test_project_state_exposes_presenter_readiness(api):
    project_id = _project(api, "Agent presenter readiness")
    run_dir = _run_dir(project_id)
    _write_config(
        project_id,
        enabled=True,
        mode="latentsync",
        slides={"full": {
            "job_id": "old-job",
            "status": "done",
            "published": {"source_sha256": "stale-source", "audio_sha256": ""},
        }},
    )
    digi = run_dir / "planning" / "digital_human"
    digi.mkdir(parents=True, exist_ok=True)
    (digi / "digi_full.mp4").write_bytes(b"previous-presenter-video")

    state = invoke(api, "project.state", {"project_id": project_id})
    assert state.status_code == 200, state.text
    payload = state.json()
    stage = next(item for item in payload["stages"] if item["id"] == "digital_human")
    assert stage["skipped"] is False
    assert stage["module_state"] == "blocked"
    assert "presenter_source_stale" in stage["checks"]["presenter"]
    assert "presenter_audio_stale" in stage["checks"]["audio"]

    readiness = payload["render_submission"]["presenter_readiness"]
    assert readiness["enabled"] is True and readiness["ready"] is False
    assert "presenter_source_stale" in readiness["issues"]


def test_project_state_marks_disabled_presenter_skipped(api):
    project_id = _project(api, "Agent presenter disabled")
    state = invoke(api, "project.state", {"project_id": project_id}).json()
    stage = next(item for item in state["stages"] if item["id"] == "digital_human")
    assert stage["skipped"] is True
    assert stage["module_state"] == "disabled"
    assert stage["checks"] == {}
    assert state["render_submission"]["presenter_readiness"]["ready"] is True


def test_agent_export_and_direct_download_reject_unverified_audio(api):
    """An old full MP3 on disk must not bypass missing page evidence."""
    from pipeline_lifecycle import write_json_atomic

    project_id = _project(api, "Agent voice verification")
    root = _run_dir(project_id)
    write_json_atomic(root / "planning/visual_contract.json", {"slides": [{"slide_id": "slide_015"}]})
    folder = root / "planning/digital_human"
    folder.mkdir(exist_ok=True, parents=True)
    (folder / "audio_full.mp3").write_bytes(b"obsolete")
    config = invoke(api, "digital_human.config.get", {"project_id": project_id}).json()
    assert "第 1 页" in config["audio_export_issue"]
    assert config["audio_ready_count"] == 0
    response = invoke(api, "digital_human.audio.export", {"project_id": project_id, "payload": {}})
    download = api.get(f"/api/agent/v1/projects/{project_id}/digital-human/export-audio/content")
    for result in (response, download):
        assert result.status_code == 409, result.text
        error = result.json()["error"]
        assert error["code"] == "CONFLICT" and "补齐音频" in error["message"]
