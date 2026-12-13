"""Contract tests for the versioned, credential-reference-only registry."""

from __future__ import annotations

from datetime import datetime
from dataclasses import replace
from pathlib import Path
import sys
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import model_connection_routes as routes  # noqa: E402
import model_connection_service as service  # noqa: E402
from model_connection_models import (  # noqa: E402
    ModelConnectionCopy,
    ModelConnectionCreate,
    ModelConnectionStateUpdate,
    ModelConnectionUpdate,
)


@pytest.fixture()
def registry() -> dict[str, Any]:
    stored: dict[str, Any] = {}
    identifiers = iter(("text-1", "text-2", "tts-1"))
    previous = service._dependencies
    service.configure_model_connection_dependencies(
        service.ModelConnectionDependencies(
            read_registry=lambda: stored.get("value"),
            write_registry=lambda value: stored.__setitem__("value", value),
            now=lambda: datetime(2026, 9, 4, 9, 30, 0),
            new_id=lambda: next(identifiers),
        )
    )
    try:
        yield stored
    finally:
        service._dependencies = previous


def _text_connection(**changes: Any) -> ModelConnectionCreate:
    data = {
        "name": "文章模型",
        "kind": "text",
        "provider": "openai_compatible",
        "model": "writing-v1",
        "endpoint": "https://models.example.test/v1",
        "credential_ref": "credential://team-a/text-primary",
        "public_config": {"temperature": 0.4, "region": "cn"},
    }
    data.update(changes)
    return ModelConnectionCreate(**data)


def test_create_response_never_exposes_credential_reference_or_secret(
    registry: dict[str, Any],
) -> None:
    result = service.create_model_connection(_text_connection())

    assert result["id"] == "text-1"
    assert result["revision"]["credential_configured"] is True
    assert "credential_ref" not in repr(result)
    assert "team-a/text-primary" not in repr(result)
    assert "credential_ref" in repr(registry["value"])

    with pytest.raises(ValueError, match="credential_ref"):
        service.create_model_connection(
            _text_connection(public_config={"api_key": "do-not-store"})
        )


def test_edit_replaces_the_single_current_configuration(
    registry: dict[str, Any],
) -> None:
    created = service.create_model_connection(_text_connection())
    updated = service.update_model_connection(
        created["id"],
        ModelConnectionUpdate(model="writing-v2", public_config={"temperature": 0.8}),
    )

    assert updated["current_revision"] == 1
    assert updated["revision"]["model"] == "writing-v2"
    historic = service.resolve_model_connection(created["id"], revision=1)
    latest = service.resolve_model_connection(created["id"])
    assert historic.model == "writing-v2"
    assert historic.credential_ref == "credential://team-a/text-primary"
    assert latest.revision == 1
    assert latest.model == "writing-v2"
    assert len(registry["value"]["connections"][created["id"]]["revisions"]) == 1
    assert registry["value"]["connections"][created["id"]]["revisions"][0]["model"] == "writing-v2"


def test_capacity_controls_are_public_configuration_not_credentials(
    registry: dict[str, Any],
) -> None:
    created = service.create_model_connection(
        _text_connection(
            public_config={
                "temperature": 0.35,
                "context_window_tokens": 128000,
                "max_tokens": 24000,
            }
        )
    )

    assert created["revision"]["public_config"] == {
        "temperature": 0.35,
        "context_window_tokens": 128000,
        "max_tokens": 24000,
    }
    resolved = service.resolve_model_connection(created["id"])
    assert resolved.public_config["max_tokens"] == 24000


def test_copy_has_a_distinct_connection_and_first_revision(
    registry: dict[str, Any],
) -> None:
    created = service.create_model_connection(_text_connection())
    copied = service.copy_model_connection(
        created["id"], ModelConnectionCopy(name="文章模型副本")
    )

    assert copied["id"] == "text-2"
    assert copied["current_revision"] == 1
    assert copied["revision"]["model"] == created["revision"]["model"]
    assert service.resolve_model_connection(copied["id"]).credential_ref == "credential://team-a/text-primary"


def test_disabled_and_archived_connections_cannot_be_newly_bound_but_existing_snapshot_resolves(
    registry: dict[str, Any],
) -> None:
    created = service.create_model_connection(_text_connection())
    disabled = service.set_model_connection_state(
        created["id"], ModelConnectionStateUpdate(state="disabled")
    )
    assert disabled["state"] == "disabled"
    with pytest.raises(service.ModelConnectionUnavailableError):
        service.bind_model_connection(created["id"])
    assert service.resolve_model_connection(created["id"]).model == "writing-v1"

    archived = service.set_model_connection_state(
        created["id"], ModelConnectionStateUpdate(state="archived")
    )
    assert archived["archived_at"]
    assert service.list_model_connections() == []
    assert service.list_model_connections(include_archived=True)[0]["id"] == created["id"]
    with pytest.raises(service.ModelConnectionUnavailableError):
        service.bind_model_connection(created["id"])
    with pytest.raises(service.ModelConnectionUnavailableError):
        service.copy_model_connection(created["id"], ModelConnectionCopy(name="不允许"))


def test_legacy_sensitive_values_are_redacted_from_public_response(
    registry: dict[str, Any],
) -> None:
    registry["value"] = {
        "version": "model_connections_v1",
        "connections": {
            "legacy": {
                "id": "legacy",
                "name": "旧连接",
                "kind": "tts",
                "state": "active",
                "current_revision": 1,
                "created_at": "2026-09-04T09:30:00",
                "updated_at": "2026-09-04T09:30:00",
                "archived_at": None,
                "revisions": [{
                    "revision": 1,
                    "provider": "minimax",
                    "model": "speech-2.8",
                    "endpoint": "https://example.test/tts?api_key=bad",
                    "credential_ref": "credential://private",
                    "public_config": {"secret_key": "bad", "region": "cn"},
                    "created_at": "2026-09-04T09:30:00",
                }],
            }
        },
    }
    public = service.get_model_connection("legacy")

    assert public["revision"]["endpoint"] is None
    assert public["revision"]["public_config"] == {"secret_key": "__REDACTED__", "region": "cn"}
    assert "credential://private" not in repr(public)
    assert "bad" not in repr(public)


def test_routes_translate_archive_conflict_without_exposing_secret(
    registry: dict[str, Any],
) -> None:
    created = routes.create_model_connection(_text_connection())
    routes.update_model_connection_state(
        created["id"], ModelConnectionStateUpdate(state="archived")
    )
    with pytest.raises(routes.HTTPException) as exc_info:
        routes.update_model_connection(
            created["id"], ModelConnectionUpdate(model="should-not-write")
        )
    assert exc_info.value.status_code == 409
    assert "credential" not in str(exc_info.value.detail).lower()


def test_legacy_account_connections_are_migrated_to_one_global_registry(
    registry: dict[str, Any],
) -> None:
    registry["value"] = {
        "version": "model_connections_v1",
        "connections": {
            "legacy-global": {
                "id": "legacy-global",
                "name": "历史共享模型",
                "kind": "text",
                "state": "active",
                "current_revision": 1,
                "created_at": "2026-09-04T09:30:00",
                "updated_at": "2026-09-04T09:30:00",
                "revisions": [{
                    "revision": 1,
                    "provider": "openai_compatible",
                    "model": "writing-v1",
                    "endpoint": None,
                    "credential_ref": None,
                    "public_config": {},
                    "created_at": "2026-09-04T09:30:00",
                }],
                "account_id": "legacy-account",
            }
        },
    }

    assert service.list_model_connections()[0]["id"] == "legacy-global"
    assert registry["value"]["version"] == "model_connections_v1"
    service.migrate_legacy_registry()
    assert registry["value"]["version"] == service.REGISTRY_VERSION
    assert "account_id" not in registry["value"]["connections"]["legacy-global"]


def test_delete_archives_referenced_connection_and_returns_safe_history_result(
    registry: dict[str, Any],
) -> None:
    created = service.create_model_connection(_text_connection())
    dependencies = service._dependencies
    assert dependencies is not None
    service.configure_model_connection_dependencies(replace(
        dependencies,
        list_references=lambda connection_id: [{
            "package_id": "city-blue",
            "package_name": "城市政务纪实蓝",
            "version": 2,
            "account_id": "account-a",
            "credential_ref": "credential://must-not-leak",
        }] if connection_id == created["id"] else [],
    ))

    result = routes.delete_model_connection(created["id"])
    assert result["deleted"] is True
    assert result["state"] == "archived"
    assert result["retained_for_history"] is True
    assert result["references"] == [{
        "package_id": "city-blue",
        "package_name": "城市政务纪实蓝",
        "version": 2,
        "account_id": "account-a",
    }]
    assert "credential" not in repr(result)
    assert service.list_model_connections() == []
    assert service.resolve_model_connection(created["id"]).model == "writing-v1"


def test_delete_archives_unreferenced_connection_for_safe_historical_resolution(registry: dict[str, Any]) -> None:
    created = service.create_model_connection(_text_connection())
    result = service.delete_model_connection(created["id"])
    assert result == {
        "id": created["id"],
        "deleted": True,
        "state": "archived",
        "retained_for_history": True,
        "references": [],
    }
    assert service.list_model_connections() == []
    assert service.resolve_model_connection(created["id"]).model == "writing-v1"


def test_model_history_is_not_rewritten_on_read_and_unknown_version_is_rejected(registry):
    created = service.create_model_connection(_text_connection())
    data = registry["value"]
    item = data["connections"][created["id"]]
    old = item["revisions"][0]
    item["revisions"].append({**old, "revision": 2, "model": "historical-v2"})
    item["current_revision"] = 2
    assert service.get_model_connection(created["id"])["revision"]["model"] == "historical-v2"
    assert len(registry["value"]["connections"][created["id"]]["revisions"]) == 2
    assert service.resolve_model_connection(created["id"], revision=1).model == "writing-v1"
    with pytest.raises(service.ModelConnectionNotFoundError):
        service.resolve_model_connection(created["id"], revision=99)
    updated = service.update_model_connection(created["id"], ModelConnectionUpdate(model="new-current"))
    assert updated["current_revision"] == 2
    assert service.resolve_model_connection(created["id"], revision=1).model == "writing-v1"
    assert service.resolve_model_connection(created["id"]).model == "new-current"


def test_provider_credential_atomic_file_has_owner_only_posix_mode(tmp_path):
    import json
    import os
    import stat

    from pipeline_lifecycle import write_json_atomic

    path = tmp_path / "synthetic-credentials.json"
    contents = {"credentials": {"fixture": {"secret_values": {"key": "offline-synthetic"}}}}
    write_json_atomic(path, contents, owner_only=True)
    assert json.loads(path.read_text()) == contents
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
