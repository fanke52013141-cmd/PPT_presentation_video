"""Credential reference storage for model connections.

The default adapter is deliberately injected and local.  Production deployments
can replace it with an OS keyring or secret manager without changing connection
or project payloads.  Secrets are returned only to an internal runtime caller;
the HTTP layer exposes the stable ``credential://`` reference and metadata.
"""

from __future__ import annotations

from local_configuration_lock import configuration_lock

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4
from account_context import get_current_account_id


STORE_VERSION = "credential_store_v1"


class CredentialError(ValueError):
    pass


class CredentialNotFound(CredentialError):
    pass


class CredentialUnavailable(CredentialError):
    pass


@dataclass(frozen=True)
class CredentialDependencies:
    read_store: Callable[[], Any]
    write_store: Callable[[dict[str, Any]], Any]
    now: Callable[[], str] = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    new_id: Callable[[], str] = lambda: uuid4().hex


_dependencies: CredentialDependencies | None = None
_lock = configuration_lock


def configure_credential_dependencies(dependencies: CredentialDependencies) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> CredentialDependencies:
    if _dependencies is None:
        raise RuntimeError("Credential dependencies have not been configured")
    return _dependencies


def _store() -> dict[str, Any]:
    raw = _deps().read_store()
    if raw is None:
        return {"version": STORE_VERSION, "credentials": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("credentials"), dict):
        raise CredentialError("凭据存储格式不正确")
    if raw.get("version", STORE_VERSION) != STORE_VERSION:
        raise CredentialError("凭据存储版本不受支持")
    return deepcopy(raw)


def _clean(value: Any, field: str, limit: int) -> str:
    result = str(value or "").strip()
    if not result:
        raise CredentialError(f"{field} 不能为空")
    if len(result) > limit:
        raise CredentialError(f"{field} 不能超过 {limit} 个字符")
    return result


def _clean_secrets(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise CredentialError("secret_values 必须是非空对象")
    result: dict[str, str] = {}
    for key, raw in value.items():
        name = _clean(key, "secret_values 字段名", 80)
        if not isinstance(raw, str) or not raw.strip():
            raise CredentialError("secret_values 只能包含非空字符串")
        if len(raw) > 10000:
            raise CredentialError("凭据值过长")
        result[name] = raw
    return result


def _metadata(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "credential_ref": str(item["credential_ref"]),
        "provider": str(item["provider"]),
        "label": str(item["label"]),
        "state": str(item.get("state") or "active"),
        "configured": bool(item.get("secret_values")),
        "created_at": str(item["created_at"]),
        "updated_at": str(item["updated_at"]),
        "account_id": str(item.get("account_id") or "default"),
    }


def _is_global(item: Mapping[str, Any]) -> bool:
    """A global credential is only created by a global model binding."""
    return str(item.get("scope") or "account") == "global"


def create_credential(*, provider: Any, label: Any, secret_values: Any) -> dict[str, Any]:
    with _lock:
        store = _store()
        credential_id = _clean(_deps().new_id(), "credential_id", 200)
        reference = f"credential://{credential_id}"
        if reference in store["credentials"]:
            raise CredentialError("凭据引用冲突，请重试")
        timestamp = _deps().now()
        item = {
            "credential_ref": reference,
            "provider": _clean(provider, "provider", 80),
            "label": _clean(label, "label", 120),
            "secret_values": _clean_secrets(secret_values),
            "state": "active",
            "created_at": timestamp,
            "updated_at": timestamp,
            "account_id": get_current_account_id(),
        }
        store["credentials"][reference] = item
        _deps().write_store(store)
        return _metadata(item)


def list_credentials(*, include_disabled: bool = False) -> list[dict[str, Any]]:
    with _lock:
        items = [
            _metadata(item) for item in _store()["credentials"].values()
            if str(item.get("account_id") or "default") == get_current_account_id()
        ]
    return sorted(
        (item for item in items if include_disabled or item["state"] == "active"),
        key=lambda item: (item["provider"].casefold(), item["label"].casefold()),
    )


def get_credential(credential_ref: str) -> dict[str, Any]:
    with _lock:
        item = _store()["credentials"].get(str(credential_ref))
        if not isinstance(item, dict) or (
            not _is_global(item)
            and str(item.get("account_id") or "default") != get_current_account_id()
        ):
            raise CredentialNotFound("凭据不存在")
        if item.get("state") != "active":
            raise CredentialUnavailable("凭据已停用")
        return deepcopy(item.get("secret_values") or {})


def global_credential_is_configured(credential_ref: str) -> bool:
    """Metadata-only readiness check for a credential used by a shared model."""
    with _lock:
        item = _store()["credentials"].get(credential_ref)
        return (
            isinstance(item, dict)
            and _is_global(item)
            and item.get("state") == "active"
            and bool(item.get("secret_values"))
        )


def promote_credential_for_global_connection(credential_ref: str) -> None:
    """Allow runtime-only use of one credential by a global model.

    This is deliberately not exposed as an HTTP operation.  The value is not
    listed for other accounts, and only internal provider workers can retrieve
    it through :func:`get_credential` after a model registry binding promotes
    the reference.
    """
    reference = str(credential_ref or "").strip()
    if not reference:
        return
    with _lock:
        store = _store()
        item = store["credentials"].get(reference)
        if not isinstance(item, dict):
            raise CredentialNotFound("模型连接引用的凭据不存在")
        if _is_global(item):
            return
        item["scope"] = "global"
        item["updated_at"] = _deps().now()
        _deps().write_store(store)


def update_credential(
    credential_ref: str,
    *,
    label: Any = None,
    secret_values: Any = None,
    state: str | None = None,
) -> dict[str, Any]:
    with _lock:
        store = _store()
        item = store["credentials"].get(str(credential_ref))
        if not isinstance(item, dict) or str(item.get("account_id") or "default") != get_current_account_id():
            raise CredentialNotFound("凭据不存在")
        if label is not None:
            item["label"] = _clean(label, "label", 120)
        if secret_values is not None:
            item["secret_values"] = _clean_secrets(secret_values)
        if state is not None:
            if state not in {"active", "disabled"}:
                raise CredentialError("state 必须是 active 或 disabled")
            item["state"] = state
        item["updated_at"] = _deps().now()
        _deps().write_store(store)
        return _metadata(item)
