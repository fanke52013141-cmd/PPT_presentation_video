"""Project-only package recovery through real Web/Agent entry points, no provider."""
import json
from pathlib import Path
import uuid

import pytest

from checks.agent.test_full_workflow_mocked import api, invoke  # noqa: F401


_HEADERS = {"X-PPT-Studio-Request": "1"}


def _create(api, endpoint, payload):
    response = api.post("/api/" + endpoint, json=payload, headers=_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _package(api, text, **payload):
    return _create(api, "creation-configs", {
        "name": text + " " + uuid.uuid4().hex,
        "payload": {"prompts": {"article_generation": {"system_content": text}}, **payload},
    })["package"]


def _project(api, **options):
    pid = _create(api, "projects", {"name": "绑定验收 " + uuid.uuid4().hex, **options})["project"]["id"]
    url = f"/api/projects/{pid}"
    return url, api.get(url).json()


def _bind(pkg, project):
    return {
        "config_package_id": pkg["id"], "expected_config_hash": pkg["content_hash"],
        "expected_revision": project["revision"],
    }


def test_unbound_project_web_recovery_and_independent_bound_project(api):
    from database import Project, SessionLocal
    from project_config_runtime import get_config_value

    url, a = _project(api)
    package = _package(api, "独立模板")
    b_url, b = _project(api, config_package_id=package["id"])
    assert a["creation_config"] is None
    assert a["creation_model_bindings"] == {}
    root = Path(a["run_dir"])
    old_output = root / "inputs" / "article.md"
    old_output.write_text("保存旧文章", encoding="utf-8")
    b_file = Path(b["run_dir"]) / "planning" / "project_config.json"
    original_b = b_file.read_bytes()
    default = api.get("/api/accounts/current").json()["account"].get("default_creation_config")
    command = _bind(package, a)
    assert api.put(url, json={**command, "name": "不可混写"}, headers=_HEADERS).status_code == 400
    response = api.put(url, json=command, headers=_HEADERS)
    assert response.status_code == 200, response.text
    updated = api.get(url).json()
    assert updated["revision"] == a["revision"] + 1
    assert updated["creation_config"]["package_id"] == package["id"]
    assert api.get(b_url).json()["revision"] == b["revision"]
    assert b_file.read_bytes() == original_b
    assert old_output.read_text(encoding="utf-8") == "保存旧文章"
    assert default == api.get("/api/accounts/current").json()["account"].get("default_creation_config")
    with SessionLocal() as db:
        assert get_config_value(db.get(Project, a["id"]), "prompts.article_generation.system_content") == "独立模板"
    snapshot = root / "planning" / "project_config.json"
    before = snapshot.stat().st_mtime_ns
    assert api.put(url, json=command, headers=_HEADERS).status_code == 409
    noop = api.put(url, json=_bind(package, updated), headers=_HEADERS)
    assert noop.status_code == 200 and noop.json()["project"]["revision"] == updated["revision"]
    assert snapshot.stat().st_mtime_ns == before


def test_agent_rebinding_keeps_overrides_and_replays_once(api):
    from database import Project, SessionLocal
    from project_config_runtime import get_config_value
    from project_subtitle_policy import inherited_subtitle_override

    old = _package(api, "旧包", subtitle={"enabled": False, "font_size": 36})
    new = _package(api, "新包", subtitle={"enabled": True, "font_size": 53})
    overrides = {"prompts": {"article_generation": {"system_content": "保留项目提示词"}}}
    url, project = _project(api, config_package_id=old["id"], config_overrides=overrides, ai_mode="manual")
    path = Path(project["run_dir"]) / "planning" / "project_config.json"
    params = {"project_id": project["id"], "idempotency_key": uuid.uuid4().hex, **_bind(new, project)}
    response = invoke(api, "project.update", params)
    assert response.status_code == 200, response.text
    assert response.json()["updated"] is True
    assert response.json()["project"]["creation_config"]["package_id"] == new["id"]
    assert invoke(api, "project.update", params).json() == response.json()
    assert json.loads(path.read_text())["project_overrides"] == overrides
    assert api.get(url).json()["ai_mode"] == "manual"
    with SessionLocal() as db:
        row = db.get(Project, project["id"])
        assert get_config_value(row, "prompts.article_generation.system_content") == "保留项目提示词"
        assert get_config_value(row, "subtitle.enabled") is True
        assert inherited_subtitle_override(row, {"subtitle_style": {"enabled": False, "font_size": 44}}) == {"font_size": 44}


def test_rejects_stale_archived_disabled_and_cross_account_packages(api):
    from account_context import account_scope
    from account_service import create_account
    from creation_config_service import create_creation_config
    from database import SessionLocal

    url, project = _project(api)
    old = _package(api, "旧内容")
    command = _bind(old, project)
    rejected = lambda data: api.put(url, json=data, headers=_HEADERS)
    assert rejected({"config_package_id": old["id"]}).status_code == 400
    from creation_config_service import archive_creation_config, update_creation_config
    update_creation_config(old["id"], name=old["name"], payload={"subtitle": {"enabled": True}})
    assert rejected(command).status_code == 409
    archive_creation_config(old["id"], archived=True)
    assert rejected(command).status_code == 409
    broken = _package(api, "失效连接", model_bindings={"article_generation": {"connection_id": "not-available"}})
    assert rejected(_bind(broken, project)).status_code == 409
    with SessionLocal() as db:
        outsider = create_account(db, name=uuid.uuid4().hex)
    with account_scope(outsider["id"]):
        foreign = create_creation_config(name="private", payload={})
    assert rejected(_bind(foreign, project)).status_code == 409
    assert api.get(url).json()["creation_config"] is None
    assert not (Path(project["run_dir"]) / "planning" / "project_config.json").exists()


def test_rejects_all_associated_active_jobs_and_allows_other_projects(api, monkeypatch):
    import generation_control
    from database import SessionLocal, LocalJob
    from project_execution_guard import track_project_operation
    from image_workflow_service import claim_slide_image_generation, release_slide_image_generation

    url, project = _project(api)
    command = _bind(_package(api, "待应用"), project)
    post = lambda: api.put(url, json=command, headers=_HEADERS)
    pid = project["id"]
    for kind in generation_control.KINDS:
        with generation_control.operation(pid, kind):
            assert post().status_code == 409
    assert claim_slide_image_generation(pid, "slide_001")
    try:
        assert post().status_code == 409
    finally:
        release_slide_image_generation(pid, "slide_001")
    @track_project_operation
    def blocked(project_id):
        assert post().status_code == 409
    blocked(project_id=pid)
    with monkeypatch.context() as patch:
        patch.setattr("one_click_orchestrator.active_one_click_operation_id", lambda _: "pipeline:test")
        assert post().status_code == 409
    with SessionLocal() as db:
        job = LocalJob(id=uuid.uuid4().hex, project_id=pid, job_type="test", status="queued")
        db.add(job)
        db.commit()
        assert post().status_code == 409
        job.status = "completed"
        db.commit()
    assert api.get(url).json()["revision"] == project["revision"]
    with generation_control.operation("different-project", "mask"):
        assert post().status_code == 200


def test_snapshot_restored_on_commit_failure(api, monkeypatch):
    from database import SessionLocal, Project
    from fastapi import HTTPException
    from project_service import ProjectUpdate, get_project_service

    initial = _package(api, "原配置")
    url, project = _project(api, config_package_id=initial["id"])
    command = _bind(_package(api, "新配置"), project)
    path = Path(project["run_dir"]) / "planning" / "project_config.json"
    before = path.read_bytes()
    with SessionLocal() as db:
        def fail():
            raise OSError("fixture: commit failed")
        monkeypatch.setattr(db, "commit", fail)
        with pytest.raises(HTTPException) as caught:
            get_project_service().update(project["id"], ProjectUpdate(**command), db)
        assert caught.value.status_code == 500
        assert db.get(Project, project["id"]).creation_config_package_id == initial["id"]
    assert path.read_bytes() == before
    assert api.get(url).json()["revision"] == project["revision"]

def test_project_read_shows_effective_connection_ids_only(api):
    from creation_config_service import update_creation_config

    refs = {"storyboard": {"connection_id": "main"},
            "ai_mask": {"connection_id": "vision"}}
    pkg = _package(api, "不应泄露的提示词", model_bindings=refs,
                   tts={"connection": {"connection_id": "voice"}})
    url, viewed = _project(api, config_package_id=pkg["id"],
                           config_overrides={"model_bindings": {"storyboard": {"connection_id": "mine"}}})
    assert viewed["creation_model_bindings"] == {
        "storyboard": "mine", "visualization": "mine",
        "ai_mask": "vision", "annotation_planning": "vision", "tts": "voice",
    }
    assert "不应泄露的提示词" not in json.dumps(viewed, ensure_ascii=False)
    update_creation_config(pkg["id"], payload={"model_bindings": {
        **refs, "visualization": {"connection_id": "separate"},
    }})
    after = api.get(url).json()["creation_model_bindings"]
    assert after["storyboard"] == "mine"
    assert after["visualization"] == "separate"
    assert "tts" not in after
