"""Project-bound OCR and planning through the public Agent and one-click endpoints."""

from __future__ import annotations

from dataclasses import replace
import json
import time
from types import SimpleNamespace

import pytest

from checks.agent.test_full_workflow_mocked import api, invoke, _png_bytes  # noqa: F401
from checks.test_annotation_routes import _make_project, _make_audio

SECRET = "test-only-key-do-not-persist"
MODEL = "my-private-vlm-alias"
ENDPOINT = "https://project.invalid/v1"


def _snapshot(root, *, role="annotation_planning", enabled=True):
    payload = {"schema_version": "creation_config_v1",
               "model_bindings": {role: {"connection_id": "my-model", "revision": 1}},
               "automation": {"annotation_annotation": enabled}}
    (root / "planning/project_config.json").write_text(json.dumps({"payload": payload}), encoding="utf-8")


def _connection(monkeypatch, *, model=MODEL, key=SECRET, config=None, missing=False):
    def resolve(connection_id, revision):
        assert connection_id == "my-model"
        if missing:
            raise ValueError("not found")
        return SimpleNamespace(kind="text", revision=2, provider="openai_compatible",
                               model=model, endpoint=ENDPOINT, credential_ref="mock-ref", public_config=config or {})

    monkeypatch.setattr("model_connection_service.resolve_model_connection", resolve)
    monkeypatch.setattr("credential_store.get_credential", lambda _ref: {"api_key": key})


def _poll(get, states=("failed", "succeeded", "interrupted", "cancelled", "paused")):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        status = get()
        if status.get("status") in states:
            return status
        time.sleep(0.04)
    raise AssertionError(status)


@pytest.mark.parametrize("options,reason", [
    ({"key": ""}, "API Key"), ({"missing": True}, "不可用"),
    ({"model": ""}, "模型名称"), ({"config": {"supports_vision": False}}, "不支持读图"),
    ({"config": {"input_modalities": ["text"]}}, "不支持读图"),
])
def test_invalid_project_ocr_blocks_before_any_paid_work(api, monkeypatch, options, reason):
    import one_click_orchestrator as pipeline

    pid, root = _make_project()
    _snapshot(root)
    article = root / "inputs/article.md"
    article.parent.mkdir(exist_ok=True)
    article.write_text("应在调用上游前停止", encoding="utf-8")
    _connection(monkeypatch, **options)
    calls = []
    settings = {"llm_api_key": "not-the-project-key", "llm_model": "legacy", "vision_model": "gpt-4o",
                "tts_api_key": "test", "image_api_key": "test"}

    class ForbiddenProviders:
        def __getattr__(self, operation):
            calls.append(operation)
            raise AssertionError("No billable service expected")

    deps = replace(pipeline.get_one_click_dependencies(), get_setting=settings.get,
                   pipeline_service_factory=lambda *_: ForbiddenProviders())
    monkeypatch.setattr(pipeline, "_DEPENDENCIES", deps)
    monkeypatch.delenv("PPT_ANNOTATION_BAIDU_OCR_KEY", raising=False)
    url = f"/api/projects/{pid}/one-click-generate"
    started = api.post(url, json={"mode": "restart"})
    assert started.status_code == 200, started.text
    status = _poll(lambda: api.get(url + "/status").json()["status"])
    assert status["current_stage"] == "preflight", status
    assert "OCR" in str(status) and reason in str(status) and "不使用批注" in str(status), status
    assert SECRET not in str(status) and "not-the-project-key" not in str(status)
    assert not calls
    assert not (root / "slides/slide_001/voice.mp3").exists()


def test_project_vision_and_planning_use_same_connection_and_cache(api, monkeypatch):
    from annotation_service import get_annotation_service

    pid, root = _make_project()
    _make_audio(root)
    _snapshot(root)
    _connection(monkeypatch)
    (root / "slides/slide_001/visual_draft.png").write_bytes(_png_bytes(1920, 1080))
    monkeypatch.setattr(get_annotation_service(), "_ocr_ready", lambda: False)
    calls = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["api_key"] == SECRET and kwargs["base_url"] == ENDPOINT
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

        def close(self):
            pass

        def create(self, *, model, messages, **kwargs):
            assert model == MODEL
            is_ocr = isinstance(messages[0]["content"], list)
            calls.append("ocr" if is_ocr else "plan")
            body = ({"lines": [{"text": "报名", "bbox": [100, 150, 260, 250]}]} if is_ocr else
                    {"schema_version": "annotation_plan_v2", "suggestions": []})
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
                message=SimpleNamespace(content=json.dumps(body)))])

    monkeypatch.setattr("annotation_ocr_vision.get_openai_client", Client)
    monkeypatch.setattr("json_llm_service.get_openai_client", Client)

    def run(operation):
        submitted = invoke(api, "annotation.jobs.submit", {"project_id": pid, "payload": {
            "operation": operation, "slide_ids": ["slide_001"],
        }})
        assert submitted.status_code == 200, submitted.text
        result = _poll(lambda: invoke(api, "annotation.jobs.get", {
            "project_id": pid, "job_id": submitted.json()["job_id"],
        }).json())
        assert result["status"] == "succeeded", result
        assert SECRET not in str(result)
        return result

    run("detect_text")
    run("detect_text")
    run("plan")
    assert calls == ["ocr", "plan"]
    assert all(SECRET not in path.read_text(encoding="utf-8") for path in root.rglob("*.json"))


def test_baidu_can_supply_ocr_but_not_planning_and_explicit_skip_wins(api, tmp_path, monkeypatch):
    from one_click_preflight import project_provider_errors

    (tmp_path / "planning").mkdir()
    _snapshot(tmp_path)
    _connection(monkeypatch, config={"supports_vision": False})
    project = SimpleNamespace(run_dir=str(tmp_path), account_id="default")
    assert not project_provider_errors(project, {"annotation_ocr_baidu_api_key": "mock-baidu"}.get)
    _connection(monkeypatch, missing=True)
    errors = project_provider_errors(project, {"annotation_ocr_baidu_api_key": "mock-baidu"}.get)
    assert any("规划" in item for item in errors) and all("OCR" not in item for item in errors)
    (tmp_path / "planning/annotation_settings.json").write_text(
        json.dumps({"version": 1, "enabled": False, "revision": 1, "decision": "no_annotations"}), encoding="utf-8")
    assert not project_provider_errors(project, {}.get)


def test_legacy_and_gateway_alias_resolve_without_mutating_global_settings(api, tmp_path, monkeypatch):
    from project_annotation_models import resolve_vision

    project = SimpleNamespace(run_dir=str(tmp_path), account_id="default")
    legacy = {"llm_api_key": "legacy", "vision_model": "gpt-4o", "llm_base_url": "https://legacy.invalid"}
    assert resolve_vision(project, legacy.get).model == "gpt-4o"
    (tmp_path / "planning").mkdir()
    _snapshot(tmp_path, role="ai_mask")
    _connection(monkeypatch, model="deepseek-chat", config={"supports_vision": True})
    resolved = resolve_vision(project, legacy.get, role="ai_mask")
    settings = resolved.settings(legacy.get)
    assert settings("llm_api_key") == SECRET and settings("llm_base_url") == ENDPOINT
    assert settings("vision_model") == "deepseek-chat" and legacy["vision_model"] == "gpt-4o"
    assert SECRET not in repr(resolved)
