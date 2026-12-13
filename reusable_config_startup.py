"""Composition helper for credential, model, and creation-config routes."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable


def _creation_package_references(
    *,
    connection_id: str,
    creation_configs_path: Path | str,
    read_json_file: Callable[[Path | str, Any], Any],
) -> list[dict[str, Any]]:
    """Find all package-version bindings without exposing their payloads."""
    raw = read_json_file(creation_configs_path, {"packages": {}})
    packages = raw.get("packages") if isinstance(raw, dict) else None
    if not isinstance(packages, dict):
        return []
    target = str(connection_id or "").strip()
    if not target:
        return []
    references: list[dict[str, Any]] = []
    for package_id, package in packages.items():
        if not isinstance(package, dict):
            continue
        versions = package.get("versions")
        if not isinstance(versions, dict):
            continue
        for key, record in versions.items():
            if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                continue
            payload = record["payload"]
            bound_ids: set[str] = set()
            model_bindings = payload.get("model_bindings")
            if isinstance(model_bindings, dict):
                for binding in model_bindings.values():
                    if isinstance(binding, dict):
                        value = str(binding.get("connection_id") or "").strip()
                        if value:
                            bound_ids.add(value)
            tts = payload.get("tts")
            tts_connection = tts.get("connection") if isinstance(tts, dict) else None
            if isinstance(tts_connection, dict):
                value = str(tts_connection.get("connection_id") or "").strip()
                if value:
                    bound_ids.add(value)
            if target not in bound_ids:
                continue
            version = record.get("version", key)
            if not isinstance(version, int):
                continue
            references.append(
                {
                    "package_id": str(package.get("id") or package_id),
                    "package_name": str(package.get("name") or "创作包"),
                    "version": version,
                    "account_id": str(package.get("account_id") or "default"),
                }
            )
    return references


def configure_reusable_config_routes(
    app: Any,
    *,
    model_connections_path: Path | str,
    creation_configs_path: Path | str,
    credentials_path: Path | str,
    read_json_file: Callable[[Path | str], Any],
    write_json_atomic: Callable[..., Any],
) -> None:
    """Configure injected stores and mount all reusable-config routers."""
    from creation_config_routes import router as creation_config_router
    from creation_config_service import (
        CreationConfigDependencies,
        JsonCreationConfigStore,
        configure_creation_config_dependencies,
        new_creation_config_id,
        utc_timestamp,
    )
    from credential_routes import router as credential_router
    from credential_store import (
        STORE_VERSION as CREDENTIAL_STORE_VERSION,
        CredentialDependencies,
        configure_credential_dependencies,
    )
    from model_connection_routes import router as model_connection_router
    from model_connection_service import (
        ModelConnectionDependencies, configure_model_connection_dependencies, migrate_legacy_registry,
    )

    configure_creation_config_dependencies(CreationConfigDependencies(
        store=JsonCreationConfigStore(creation_configs_path, write_json_atomic=write_json_atomic),
        now=utc_timestamp,
        new_id=new_creation_config_id,
    ))
    if os.name != "nt" and Path(credentials_path).is_file():
        Path(credentials_path).chmod(0o600)
    configure_credential_dependencies(CredentialDependencies(
        # A new installation has no credentials file yet.  The credential
        # service expects its versioned envelope even for an empty store;
        # returning a bare object here makes every credentials read fail with
        # "凭据存储格式不正确" before the first credential can be created.
        read_store=lambda: read_json_file(
            credentials_path,
            {"version": CREDENTIAL_STORE_VERSION, "credentials": {}},
        ),
        write_store=lambda value: write_json_atomic(credentials_path, value, owner_only=True),
    ))
    # Configure credentials before the registry: reading a legacy registry
    # migrates its referenced credentials into internal global runtime scope.
    from credential_store import (
        global_credential_is_configured,
        promote_credential_for_global_connection,
    )
    configure_model_connection_dependencies(ModelConnectionDependencies(
        read_registry=lambda: read_json_file(model_connections_path, {}),
        write_registry=lambda value: write_json_atomic(model_connections_path, value),
        list_references=lambda connection_id: _creation_package_references(
            connection_id=connection_id,
            creation_configs_path=creation_configs_path,
            read_json_file=read_json_file,
        ),
        promote_credential_ref=promote_credential_for_global_connection,
        credential_is_configured=global_credential_is_configured,
    ))
    migrate_legacy_registry()
    app.include_router(model_connection_router)
    app.include_router(creation_config_router)
    app.include_router(credential_router)
