"""Pure runtime credential helpers; I/O, profile validation and errors stay with callers."""
from __future__ import annotations

from typing import Any


def connection_value(connection: Any, name: str, default: Any = None) -> Any:
    if isinstance(connection, dict):
        return connection.get(name, default)
    return getattr(connection, name, default)


def credential_value(values: Any, *names: str) -> str:
    if not isinstance(values, dict):
        return ""
    normalized = {
        str(key).replace("-", "_").lower(): value
        for key, value in values.items()
    }
    for name in names:
        value = normalized.get(name.replace("-", "_").lower())
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def redact_runtime_secrets(value: Any, secrets: Any) -> str:
    text = str(value)
    if isinstance(secrets, dict):
        for secret in secrets.values():
            if isinstance(secret, str) and secret:
                text = text.replace(secret, "[REDACTED]")
    return text
