from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
import pytest

import article_service as service
from route_inventory import iter_effective_routes
import server


def _dependencies(
    *,
    settings: dict[str, Any],
    client: Any = None,
    requests: list[dict[str, Any]] | None = None,
    logs: list[tuple[Any, ...]] | None = None,
    article_imports: list[int] | None = None,
    invalidations: list[int] | None = None,
    resolve_model_connection: Any = None,
    get_credential: Any = None,
) -> service.ArticleDependencies:
    request_log = requests if requests is not None else []
    event_log = logs if logs is not None else []
    invalidation_log = (
        invalidations if invalidations is not None else []
    )
    article_import_log = (
        article_imports if article_imports is not None else []
    )

    def get_client(**kwargs: Any) -> Any:
        request_log.append({"client": kwargs})
        return client

    return service.ArticleDependencies(
        get_setting=lambda key, default=None: settings.get(key, default),
        update_settings=lambda payload: settings.update(payload),
        get_openai_client=get_client,
        parse_int_setting=lambda value, *_args: int(value),
        is_timeout_exception=lambda exc: isinstance(exc, TimeoutError),
        write_project_log=lambda project, event, **fields: event_log.append(
            (project, event, fields)
        ),
        begin_storyboard_after_article_import=(
            lambda _project, _db: article_import_log.append(2)
        ),
        invalidate_after_upstream_edit=(
            lambda _project, step, _db: invalidation_log.append(step)
        ),
        llm_timeout_sec=12.0,
        resolve_model_connection=resolve_model_connection,
        get_credential=get_credential,
    )


def test_article_routes_are_source_owned_and_unique() -> None:
    expected = {
        ("GET", "/api/settings/article-generation"),
        ("PUT", "/api/settings/article-generation"),
        (
            "POST",
            "/api/projects/{project_id}/steps/1/generate-article",
        ),
        ("POST", "/api/projects/{project_id}/steps/1/import"),
        ("GET", "/api/projects/{project_id}/steps/1/result"),
        ("PUT", "/api/projects/{project_id}/steps/1/result"),
    }
    keys = Counter(
        (method, route.path)
        for route in iter_effective_routes(server.app)
        for method in (getattr(route, "methods", set()) or set())
        if method not in {"HEAD", "OPTIONS"}
    )
    assert all(keys[key] == 1 for key in expected)

    root = Path(__file__).resolve().parents[1]
    server_source = (root / "server.py").read_text(encoding="utf-8")
    route_source = (root / "article_routes.py").read_text(
        encoding="utf-8"
    )
    service_source = (root / "article_service.py").read_text(
        encoding="utf-8"
    )
    assert "router = APIRouter()" in route_source
    assert "app.include_router(article_router)" in server_source
    assert "APIRouter" not in service_source
    assert "Depends(" not in service_source
    assert "get_db" not in service_source
    assert "import server" not in service_source
    assert "server_module" not in service_source
    assert '@app.post("/api/projects/{project_id}/steps/1/' not in (
        server_source
    )
    assert '@app.get("/api/settings/article-generation")' not in (
        server_source
    )


def test_article_generation_preserves_runtime_prompt_contract(
    tmp_path: Path,
) -> None:
    calls: list[dict[str, Any]] = []
    logs: list[tuple[Any, ...]] = []

    class Completions:
        @staticmethod
        def create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="```markdown\n# 标题\n正文\n```"
                        )
                    )
                ]
            )

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=Completions())
    )
    original = service._dependencies
    service.configure_article_dependencies(
        _dependencies(
            settings={
                "llm_api_key": "test-key",
                "llm_model": "test-model",
                "llm_base_url": "https://example.test/v1",
                "llm_temperature": "0.9",
                "llm_max_tokens": "4096",
            },
            client=client,
            requests=calls,
            logs=logs,
        )
    )
    project = SimpleNamespace(
        id="article-generation",
        name="Article",
        run_dir=str(tmp_path),
    )
    try:
        result = service.generate_article_from_topic(
            project,
            {"topic": "  测试主题  ", "ignored": "not sent"},
        )
    finally:
        service._dependencies = original

    assert result == {
        "success": True,
        "topic": "测试主题",
        "content": "# 标题\n正文",
    }
    assert not (tmp_path / "inputs" / "article.md").exists()
    assert calls[0] == {
        "client": {
            "api_key": "test-key",
            "base_url": "https://example.test/v1",
            "timeout": 12.0,
            "max_retries": 0,
        }
    }
    request = calls[1]
    assert request["model"] == "test-model"
    assert request["temperature"] == 0.7
    assert request["max_tokens"] == 4096
    assert request["timeout"] == 12.0
    assert request["messages"] == [
        {
            "role": "system",
            "content": service.DEFAULT_ARTICLE_GENERATION_SYSTEM_CONTENT,
        },
        {
            "role": "user",
            "content": json.dumps(
                {"topic": "测试主题"},
                ensure_ascii=False,
            ),
        },
    ]
    assert logs[0][1] == "step1_article_generated"
    assert logs[0][2]["character_count"] == len("# 标题\n正文")


def test_article_import_and_edit_invalidate_only_on_change(
    tmp_path: Path,
) -> None:
    article_imports: list[int] = []
    invalidations: list[int] = []
    original = service._dependencies
    service.configure_article_dependencies(
        _dependencies(
            settings={},
            article_imports=article_imports,
            invalidations=invalidations,
        )
    )
    project = SimpleNamespace(
        id="article-persistence",
        name="Article project",
        run_dir=str(tmp_path),
    )
    try:
        imported = service.import_article(
            project,
            "# 初稿\n正文",
            object(),
        )
        article_path = Path(service.article_source_path(project))
        saved_at = article_path.stat().st_mtime_ns
        repeated_import = service.import_article(project, "# 初稿\n正文", object())
        assert repeated_import == imported
        assert article_path.stat().st_mtime_ns == saved_at
        unchanged = service.update_step1_result(
            project,
            {"content": "# 初稿\n正文"},
            object(),
        )
        updated = service.update_step1_result(
            project,
            {"content": "# 修改稿\n新正文"},
            object(),
        )
    finally:
        service._dependencies = original

    assert imported["brief"]["content"] == "# 初稿\n正文"
    assert unchanged["brief"]["content"] == "# 初稿\n正文"
    assert updated["brief"]["content"] == "# 修改稿\n新正文"
    assert article_imports == [2]
    assert invalidations == [1]
    assert (
        tmp_path / "inputs" / "article.md"
    ).read_text(encoding="utf-8") == "# 修改稿\n新正文"


def test_article_generation_timeout_remains_504(
    tmp_path: Path,
) -> None:
    class Completions:
        @staticmethod
        def create(**_kwargs: Any) -> Any:
            raise TimeoutError("model timeout")

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=Completions())
    )
    original = service._dependencies
    service.configure_article_dependencies(
        _dependencies(
            settings={
                "llm_api_key": "test-key",
                "llm_model": "test-model",
            },
            client=client,
        )
    )
    try:
        with pytest.raises(HTTPException) as captured:
            service.generate_article_from_topic(
                SimpleNamespace(
                    id="article-timeout",
                    name="Article",
                    run_dir=str(tmp_path),
                ),
                {"topic": "测试"},
            )
    finally:
        service._dependencies = original
    assert captured.value.status_code == 504


def test_article_generation_uses_project_snapshot_prompt_and_connection(
    tmp_path: Path,
) -> None:
    calls: list[dict[str, Any]] = []
    logs: list[tuple[Any, ...]] = []
    secret = "article-secret-must-not-be-logged"
    (tmp_path / "planning").mkdir()
    (tmp_path / "planning" / "project_config.json").write_text(
        json.dumps(
            {
                "package_id": "science",
                "version": 2,
                "payload": {
                    "schema_version": "creation_config_v1",
                    "prompts": {
                        "article_generation": {
                            "system_content": "PROJECT ARTICLE PROMPT"
                        }
                    },
                    "model_bindings": {
                        "article_generation": {
                            "connection_id": "text-science",
                            "revision": 3,
                        }
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class Completions:
        @staticmethod
        def create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="# 文章"))]
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    original = service._dependencies
    service.configure_article_dependencies(
        _dependencies(
            settings={
                "llm_api_key": "legacy-key",
                "llm_model": "legacy-model",
                "llm_base_url": "https://legacy.example.test/v1",
                "llm_temperature": "0.2",
                "llm_max_tokens": "2048",
            },
            client=client,
            requests=calls,
            logs=logs,
            resolve_model_connection=lambda connection_id, revision: SimpleNamespace(
                connection_id=connection_id,
                revision=revision,
                kind="text",
                provider="openai_compatible",
                model="project-writing-model",
                endpoint="https://project.example.test/v1",
                credential_ref="credential://science/text",
                public_config={},
            ),
            get_credential=lambda reference: {"api_key": secret},
        )
    )
    project = SimpleNamespace(id="snapshot-article", name="Snapshot", run_dir=str(tmp_path))
    try:
        service.generate_article_from_topic(project, {"topic": "快照测试"})
    finally:
        service._dependencies = original

    assert calls[0]["client"] == {
        "api_key": secret,
        "base_url": "https://project.example.test/v1",
        "timeout": 12.0,
        "max_retries": 0,
    }
    assert calls[1]["model"] == "project-writing-model"
    assert calls[1]["messages"][0]["content"] == "PROJECT ARTICLE PROMPT"
    assert secret not in repr(logs)


def test_identical_article_retry_finishes_previously_failed_state_update(tmp_path, monkeypatch):
    project = SimpleNamespace(id="article", name="Test", run_dir=str(tmp_path))
    attempts = []

    def migrate(project, db):
        attempts.append("transition")
        if len(attempts) == 1:
            raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(service, "_deps", lambda: SimpleNamespace(
        begin_storyboard_after_article_import=migrate, get_setting=lambda key, default:default,
    ))
    with pytest.raises(RuntimeError):
        service.import_article(project, "# changed", None)
    assert service.get_step1_result(project)["commit_pending"]
    second = service.import_article(project, "# changed", None)
    assert second["success"] and len(attempts) == 2
    assert not service.get_step1_result(project)["commit_pending"]
    service.import_article(project, "# changed", None)
    assert len(attempts) == 2


def test_blank_update_and_empty_canonical_file_do_not_restore_old_article(tmp_path):
    project = SimpleNamespace(id="article", name="Test", run_dir=str(tmp_path))
    plans = tmp_path / "planning"
    plans.mkdir()
    (plans / "article_brief.json").write_text(json.dumps({"content":"old"}), encoding="utf-8")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    target = inputs / "article.md"
    target.write_text("", encoding="utf-8")
    assert service.read_project_article_source(project, required=False)["content"] == ""
    with pytest.raises(HTTPException) as err:
        service.update_step1_result(project, {"content":"  "}, None)
    assert err.value.status_code == 400
    assert target.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("configured, scope, editable", [
    ("Project prompt", "project_snapshot", False),
    (None, "global_default", True),
])
def test_result_exposes_the_actual_generation_prompt_even_before_import(tmp_path, monkeypatch, configured, scope, editable):
    project = SimpleNamespace(id="article", name="Test", run_dir=str(tmp_path))
    monkeypatch.setattr(service, "get_config_value", lambda *args:configured)
    monkeypatch.setattr(service, "read_article_generation_system_content", lambda:"Global prompt")
    result = service.get_step1_result(project)
    assert not result["success"]
    assert result["article_generation"] == {
        "source":scope, "editable":editable, "system_content":configured or "Global prompt",
    }
    assert result["article_generation"]["system_content"] == service.read_project_article_generation_system_content(project)


@pytest.mark.parametrize(
    ("key", "model", "missing"),
    [("", "sample", "API 密钥"), ("demo", "  ", "模型名称"), ("", "", "API 密钥、模型名称")],
)
def test_text_generation_requires_model_and_key_before_request(
    monkeypatch, tmp_path, key, model, missing
):
    import storyboard_service

    requests = []
    settings = {"llm_api_key": key, "llm_model": model}
    monkeypatch.setattr(service, "_dependencies", _dependencies(settings=settings, requests=requests))
    monkeypatch.setattr(storyboard_service, "get_setting", settings.get)
    project = SimpleNamespace(id=21, name="测试", run_dir=str(tmp_path))
    with pytest.raises(HTTPException) as article:
        service.generate_article_from_topic(project, {"topic": "合成测试"})
    with pytest.raises(HTTPException) as script:
        storyboard_service.configured_step2_llm()
    for response in (article, script):
        assert response.value.status_code == 400
        assert missing in response.value.detail
        assert "模型设置" in response.value.detail
        assert "系统设置" not in response.value.detail
    assert requests == []
