import base64
import uuid

from checks.agent.test_full_workflow_mocked import api, invoke, workflow, _png_bytes  # noqa: F401


def test_default_config_is_validated_in_target_account_on_both_transports(api):
    import creation_config_service
    from account_context import account_scope
    from creation_config_defaults import default_creation_config_payload

    account = api.post("/api/agent/v1/accounts", json={"name": "Default binding " + uuid.uuid4().hex})
    assert account.status_code == 200, account.text
    account_id = account.json()["account"]["id"]
    with account_scope(account_id):
        package_id = creation_config_service.create_creation_config(
            name="Target config", payload=default_creation_config_payload(),
        )["id"]
    foreign = creation_config_service.create_creation_config(
        name="Foreign config", payload=default_creation_config_payload(),
    )["id"]

    path = f"/api/agent/v1/accounts/{account_id}/default-config"
    body = {"package_id": package_id, "version": 1}
    accepted = api.put(path, json=body)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["account"]["default_creation_config"]["package_id"] == package_id
    denied = invoke(api, "accounts.default_config.update", {"account_id": account_id, "package_id": foreign})
    assert denied.status_code == 422, denied.text

    inherited = api.post("/api/agent/v1/projects", headers={"X-PPT-Account-Id": account_id}, json={"name": "Inherited"})
    assert inherited.status_code == 200, inherited.text
    assert inherited.json()["project"]["creation_config"]["package_id"] == package_id

    with account_scope(account_id):
        creation_config_service.archive_creation_config(package_id, archived=True)
    denied = api.put(path, json=body)
    assert denied.status_code == 422, denied.text
    cleared = invoke(api, "accounts.default_config.update", {"account_id": account_id, "package_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["account"]["default_creation_config"] is None


def test_image_conflict_after_provider_submission_does_not_reclaim_key(api, workflow, monkeypatch):
    import image_workflow_service as images

    sent = 0
    monkeypatch.setenv("PPT_STUDIO_STEP3_OCR_QA", "0")
    monkeypatch.setattr(images, "visual_slide_contract_hash", lambda *_: f"contract-{sent}")

    def fake_upstream(**kwargs):
        nonlocal sent
        sent += 1
        return {"data": [{"b64_json": base64.b64encode(_png_bytes()).decode("ascii")}]}

    monkeypatch.setattr(images, "generate_image_response", fake_upstream)
    pid = workflow["project_id"]
    arguments = {
        "project_id": pid, "slide_id": "slide_002", "prompt": "offline",
        "preview": True, "idempotency_key": uuid.uuid4().hex,
    }
    initial = invoke(api, "image.generate", arguments)
    assert initial.status_code == 409, initial.text
    assert initial.json()["error"]["code"] == "IMAGE_GENERATION_ALREADY_SUBMITTED"
    assert initial.json()["error"]["details"]["executed"] is True
    replay = api.post(f"/api/agent/v1/projects/{pid}/images/generate", json={
        key: value for key, value in arguments.items() if key != "project_id"
    })
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "OPERATION_OUTCOME_UNKNOWN"
    assert sent == 1


def test_project_overrides_survive_updates_and_archival(api):
    from pathlib import Path

    import creation_config_service as config
    import narration_service
    import project_config_runtime as runtime
    import pytest
    from account_context import account_scope
    from creation_config_defaults import default_creation_config_payload
    from database import Project, SessionLocal

    account_id = api.post("/api/accounts", json={"name": f"Override {uuid.uuid4().hex}"}).json()["account"]["id"]
    headers = {"X-PPT-Account-Id": account_id}
    payload = default_creation_config_payload()
    payload["prompts"]["narration_annotation"]["system_content"] = "shared-original"
    payload["prompts"]["narration_annotation"]["output_example"] = "shared-example"
    with account_scope(account_id):
        package = config.create_creation_config(name="Reusable", payload=payload)
    package_id = package["id"]
    assert api.put(f"/api/accounts/{account_id}/default-config", headers=headers, json={
        "package_id": package_id, "version": 1,
    }).status_code == 200
    created = api.post("/api/projects", headers=headers, json={
        "name": "Scoped overrides",
        "creation_config_overrides": {
            "prompts": {"narration_annotation": {"system_content": "project-override"}},
        },
    })
    assert created.status_code == 200, created.text
    pid = created.json()["project"]["id"]
    with SessionLocal() as db:
        project = db.get(Project, pid)
        assert narration_service.read_narration_annotation_prompts(project) == ("project-override", "shared-example")
        creation_hash = project.creation_config_hash
        payload["prompts"]["narration_annotation"]["system_content"] = "shared-changed"
        payload["prompts"]["narration_annotation"]["output_example"] = "new-example"
        with account_scope(account_id):
            config.update_creation_config(package_id, payload=payload)
        assert narration_service.read_narration_annotation_prompts(project) == ("project-override", "new-example")
        assert runtime.load_project_config(project)["content_hash"] != creation_hash
        archived = api.put(f"/api/creation-configs/{package_id}/archive", headers=headers, json={"archived": True})
        assert archived.status_code == 200, archived.text
        assert archived.json()["default_cleared"] is True
        assert narration_service.read_narration_annotation_prompts(project) == ("project-override", "shared-example")
        assert runtime.load_project_config(project)["content_hash"] == creation_hash
        assert api.post("/api/projects", headers=headers, json={"name": "After archive"}).status_code == 200

        snapshot = Path(project.run_dir) / "planning" / "project_config.json"
        snapshot.unlink()
        with pytest.raises(runtime.ProjectConfigBindingError, match="快照缺失"):
            narration_service.read_narration_annotation_prompts(project)


def test_ai_mode_revision_is_shared_with_browser_project_edits(api):
    created = api.post("/api/agent/v1/projects", json={"name": "Revision"})
    assert created.status_code == 200, created.text
    project = created.json()["project"]
    pid, base = project["project_id"], project["revision"]
    browser = api.put(f"/api/projects/{pid}", json={"name": "Browser editor"})
    assert browser.status_code == 200 and browser.json()["project"]["revision"] == base + 1

    arguments = {"project_id": pid, "ai_mode": "manual", "expected_revision": base}
    conflict = invoke(api, "project.ai_mode.update", arguments)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "REVISION_CONFLICT"
    assert conflict.json()["error"]["details"]["current_revision"] == base + 1

    changed = invoke(api, "project.ai_mode.update", {**arguments, "expected_revision": base + 1})
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"success": True, "ai_mode": "manual", "revision": base + 2}
    unchanged = api.put(f"/api/projects/{pid}/ai-mode", json={"ai_mode": "manual", "expected_revision": base + 2})
    assert unchanged.status_code == 200 and unchanged.json()["revision"] == base + 2
    stale_web = api.put(f"/api/projects/{pid}/ai-mode", json={"ai_mode": "auto", "expected_revision": base + 1})
    assert stale_web.status_code == 409


def test_create_configuration_inheritance_and_fingerprint(api):
    from creation_config_defaults import default_creation_config_payload
    import creation_config_service as config

    payload = default_creation_config_payload()
    payload["automation"]["mode"] = "manual"
    payload["automation"]["manual_pause_steps"] = ["narration"]
    package_id = config.create_creation_config(name="Manual template", payload=payload)["id"]
    args = {"name": "Inherit template", "config_package_id": package_id, "idempotency_key": uuid.uuid4().hex}
    made = invoke(api, "project.create", args)
    assert made.status_code == 200, made.text
    p = made.json()["project"]
    assert p["ai_mode"] == "manual" and p["manual_pause_steps"] == ["narration"]

    replay = api.post("/api/agent/v1/projects", json=args)
    assert replay.headers.get("X-Agent-Idempotency-Replay") == "true"
    different = invoke(api, "project.create", {**args, "manual_pause_steps": None})
    assert different.status_code == 409 and different.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    different = invoke(api, "project.create", {**args, "automation_mode": "auto"})
    assert different.status_code == 409 and different.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    cleared = invoke(api, "project.create", {**args, "manual_pause_steps": None, "idempotency_key": None})
    assert cleared.status_code == 200 and cleared.json()["project"]["manual_pause_steps"] == []
    invalid = api.post("/api/agent/v1/projects", json={"name": "Invalid", "automation_mode": "agent"})
    assert invalid.status_code == 422
    reveal = api.post("/api/agent/v1/projects", json={"name": "Reveal", "mask_enabled": True})
    assert reveal.status_code == 200 and reveal.json()["project"]["presentation_mode"] == "reveal"
    impossible = api.post("/api/agent/v1/projects", json={
        "name": "Impossible", "production_mode": "one_click", "presentation_mode": "reveal",
    })
    assert impossible.status_code == 400


def test_pipeline_fingerprint_preserves_explicit_preflight(api, monkeypatch):
    import one_click_orchestrator

    pid = invoke(api, "project.create", {"name": "Pipeline key"}).json()["project"]["project_id"]
    calls = []

    def mock_start(project, values, *, db=None):
        calls.append(values)
        return {"status": {"run_id": "offline", "status": "running", "current_stage": "tts"}}

    monkeypatch.setattr(one_click_orchestrator, "start_one_click", mock_start)
    args = {"project_id": pid, "idempotency_key": uuid.uuid4().hex}
    initial = invoke(api, "pipeline.run", args)
    assert initial.status_code == 200, initial.text
    changed = invoke(api, "pipeline.run", {**args, "start_from": "preflight"})
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    replay = invoke(api, "pipeline.run", {**args, "start_from": None})
    assert replay.headers.get("X-Agent-Idempotency-Replay") == "true"
    assert calls == [{"mode": "resume"}]


def test_direct_and_invoke_bind_matching_routes_and_filters(api):
    pid = invoke(api, "project.create", {"name": "Route parity"}).json()["project"]["project_id"]
    reordered = api.patch("/api/agent/v1/projects/reorder", json={"payload": {"ordered_ids": [pid]}})
    assert reordered.status_code == 200, reordered.text
    direct = api.get("/api/agent/v1/projects", params={"status_filter": "completed"})
    via = invoke(api, "project.list", {"status_filter": "completed"})
    assert direct.status_code == via.status_code == 200 and direct.json() == via.json()
    assert pid not in {project["project_id"] for project in direct.json()["projects"]}

    direct = api.get("/api/agent/v1/model-connections")
    via = invoke(api, "connections.list", {})
    assert direct.status_code == via.status_code == 200 and direct.json() == via.json()
    assert isinstance(direct.json()["connections"], list)
    direct = api.get("/api/agent/v1/runtime/diagnostics")
    via = invoke(api, "diagnostics.runtime", {})
    assert direct.status_code == via.status_code == 200 and direct.json() == via.json()

    for capability, resource, field in (
        ("config.list", "/api/agent/v1/creation-configs", "include_archived"),
        ("credentials.list", "/api/agent/v1/credentials", "include_disabled"),
    ):
        for enabled in (True, False):
            direct = api.get(resource, params={field: enabled})
            via = invoke(api, capability, {field: enabled})
            assert direct.status_code == via.status_code == 200, (direct.text, via.text)
            assert direct.json() == via.json()
    deletion = api.get("/api/agent/v1/capabilities/image.delete_all")
    assert deletion.status_code == 200 and deletion.json()["bindings"]["payload"] == "body"


def test_configuration_import_rolls_back_accounts_settings_and_files_on_interruption(api, monkeypatch):
    from dataclasses import replace
    from pathlib import Path

    import config_portability_service as portability
    from config_store import get_setting
    from database import Account, SessionLocal

    dependencies = portability._deps()
    assert dependencies.import_database_transaction is not None
    model_path = Path(dependencies.model_connections_path)
    previous_registry = model_path.read_bytes() if model_path.is_file() else None
    filename = Path(dependencies.step2_prompt_templates_path)
    before_settings = get_setting("llm_model")
    account_id = "acct_import_" + uuid.uuid4().hex[:12]
    received = []
    original_write = dependencies.write_json_atomic

    def fail_after_registry(path, value):
        if Path(path) == filename:
            received.append(Path(path))
            raise ValueError("synthetic template disk error")
        return original_write(path, value)

    bundle = {
        "version": 3,
        "settings": {"llm_model": "never-submit-config-test-only"},
        "accounts": [{"id": account_id, "name": "Imported fixture", "status": "active"}],
        "reusable_config": {"models": {"version": "model_connections_v2", "connections": {
            "transient": {"id": "transient", "kind": "text", "credential_ref": None},
        }}},
        "step2_prompt_templates": [],
    }
    monkeypatch.setattr(portability, "_dependencies", replace(dependencies, write_json_atomic=fail_after_registry))
    rejected = api.post("/api/config/import", json=bundle)
    assert rejected.status_code == 400 and received == [filename], rejected.text
    assert get_setting("llm_model") == before_settings
    assert (model_path.read_bytes() if model_path.is_file() else None) == previous_registry
    with SessionLocal() as db:
        assert db.get(Account, account_id) is None

    monkeypatch.setattr(portability, "_dependencies", dependencies)
    bundle["reusable_config"]["models"]["connections"]["transient"].update({
        "name": "Fixture transient", "state": "active", "current_revision": 1,
        "revisions": [{"revision": 1, "model": "no-live-provider"}],
    })
    accepted = api.post("/api/config/import", json=bundle)
    assert accepted.status_code == 200, accepted.text
    with SessionLocal() as db:
        assert db.get(Account, account_id).status == "active"


def test_account_provision_validates_before_publishing_new_account(api):
    import creation_config_service as config
    from creation_config_defaults import default_creation_config_payload
    from database import Account, SessionLocal

    pid = config.create_creation_config(name="Provision source", payload=default_creation_config_payload())["id"]
    name = "Fixable " + uuid.uuid4().hex
    body = {
        "name": name, "source_package_id": pid, "source_package_version": 1,
        "package_name": " ", "voice_id": "test", "image_style_template_id": "handdrawn",
        "storyboard_system_content": "Fixture content",
    }
    failed = api.post("/api/accounts/provision-from-current", json=body)
    assert failed.status_code == 400, failed.text
    with SessionLocal() as db:
        assert db.query(Account).filter(Account.name == name).count() == 0

    success = api.post("/api/accounts/provision-from-current", json={**body, "package_name": "Valid"})
    assert success.status_code == 200, success.text
    with SessionLocal() as db:
        assert db.query(Account).filter(Account.name == name, Account.status == "active").count() == 1


def test_project_health_uses_the_real_authenticated_account_on_both_transports(api, monkeypatch):
    from types import SimpleNamespace

    import digital_human_client
    from account_context import get_current_account_id
    from account_service import create_agent_token
    from database import SessionLocal

    account = api.post("/api/accounts", json={"name": f"Health {uuid.uuid4().hex}"}).json()["account"]
    account_id = account["id"]
    project = api.post("/api/projects", headers={"X-PPT-Account-Id": account_id}, json={"name": "Health"})
    assert project.status_code == 200, project.text
    project_id = project.json()["project"]["id"]
    with SessionLocal() as db:
        token = create_agent_token(db, account_id, scopes=["project:read"])["token"]
    observed = []

    def health():
        observed.append(get_current_account_id())
        return {"latentsync_ready": True, "inference_backend": "mock"}

    monkeypatch.setattr(digital_human_client, "get_digital_human_client", lambda: SimpleNamespace(health=health))
    auth = {"X-Agent-Token": token}
    direct = api.get(f"/api/agent/v1/projects/{project_id}/digital-human/health", headers=auth)
    spec = api.get("/api/agent/v1/capabilities/digital_human.health", headers=auth).json()
    indirect = api.post("/api/agent/v1/invoke", headers=auth, json={
        "capability_id": "digital_human.health", "expected_contract_revision": spec["contract_revision"],
        "arguments": {"project_id": project_id},
    })
    assert direct.status_code == indirect.status_code == 200
    assert direct.json() == indirect.json() and direct.json()["model_ready"] is True
    assert observed == [account_id, account_id]
