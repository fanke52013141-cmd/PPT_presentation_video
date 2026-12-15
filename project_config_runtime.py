"""Safe access to a project's current reusable creation configuration.

Active packages follow their current values plus explicit project overrides.
Archived packages are no longer selectable; existing projects use their saved
effective snapshot. An unreadable snapshot for a bound project is an explicit
configuration error, never a switch to unrelated global provider settings.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


PROJECT_CONFIG_FILENAME = "project_config.json"
PROJECT_VISUAL_SETTINGS_FILENAME = "visual_settings.json"
MAX_PROJECT_CONFIG_BYTES = 1024 * 1024


class ProjectConfigBindingError(ValueError):
    """A selected project binding cannot safely be used at runtime."""


class ProjectConfigContractError(ValueError):
    """A project step result does not satisfy its saved output contract."""


@dataclass(frozen=True)
class ResolvedProjectModelBinding:
    """Runtime-only provider details resolved from a project snapshot.

    ``api_key`` is deliberately excluded from ``repr`` so ordinary exceptions
    and debug output cannot disclose a credential.
    """

    connection_id: str
    revision: int
    provider: str
    model: str
    endpoint: str | None
    api_key: str = field(repr=False)
    public_config: Mapping[str, Any] = field(default_factory=dict)


def project_config_path(project: Any) -> Path | None:
    """Return a project's config-snapshot path when it has a usable run dir."""
    run_dir = getattr(project, "run_dir", None)
    if not isinstance(run_dir, str) or not run_dir.strip():
        return None
    return Path(run_dir) / "planning" / PROJECT_CONFIG_FILENAME


def _read_project_snapshot(project: Any) -> dict[str, Any] | None:
    path = project_config_path(project)
    if path is None:
        return None
    try:
        if not path.is_file() or path.stat().st_size > MAX_PROJECT_CONFIG_BYTES:
            return None
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    payload = raw.get("payload")
    return raw if isinstance(payload, dict) and isinstance(payload.get("schema_version"), str) else None


def _legacy_override_delta(base: dict[str, Any], effective: dict[str, Any]) -> dict[str, Any]:
    """Recover a legacy project's overrides when its original source is identifiable."""
    return {
        key: _legacy_override_delta(base[key], value)
        if isinstance(value, dict) and isinstance(base.get(key), dict)
        else value
        for key, value in effective.items() if key not in base or base[key] != value
    }


def load_project_config(project: Any) -> dict[str, Any] | None:
    """Read the effective payload without rewriting the source or project snapshot."""
    raw = _read_project_snapshot(project)
    bound_package = getattr(project, "creation_config_package_id", None)
    package_id = bound_package.strip() if isinstance(bound_package, str) else ""
    if not package_id:
        return deepcopy(raw)
    if raw is None:
        raise ProjectConfigBindingError(
            f"项目的创作配置快照缺失或不可读：{package_id}；请恢复项目配置或重新绑定"
        )
    if raw.get("package_id") not in (None, "", package_id):
        raise ProjectConfigBindingError(f"项目快照与创作配置绑定不匹配：{package_id}")

    from account_context import account_scope
    import creation_config_service

    overrides = raw.get("project_overrides")
    if "project_overrides" in raw and not isinstance(overrides, dict):
        raise ProjectConfigBindingError(f"项目的创作配置覆盖项不可读：{package_id}")
    try:
        account_id = str(getattr(project, "account_id", "default") or "default")
        with account_scope(account_id):
            if isinstance(overrides, dict):
                return deepcopy(creation_config_service.resolve_creation_config(
                    package_id, overrides=overrides,
                ))
            current = creation_config_service.resolve_creation_config(package_id, overrides={})
            source_hash = raw.get("source_content_hash")
            if not source_hash or raw.get("content_hash") == source_hash:
                return deepcopy(current)
            if current.get("source_content_hash") != source_hash:
                # We cannot infer which old values were explicit overrides
                # without the original base. Preserve the frozen working
                # configuration instead of discarding user choices.
                return deepcopy(raw)
            overrides = _legacy_override_delta(current["payload"], raw["payload"])
            return deepcopy(creation_config_service.resolve_creation_config(
                package_id, overrides=overrides,
            ))
    except (creation_config_service.CreationConfigArchived, creation_config_service.CreationConfigNotConfigured):
        return deepcopy(raw)
    except Exception as exc:
        raise ProjectConfigBindingError(f"当前创作设置不可用: {package_id}") from exc


def get_config_value(
    project: Any,
    path: str | Iterable[str],
    default: Any = None,
) -> Any:
    """Read a nested value from the selected package's current payload.

    ``path`` accepts a dot-delimited string or iterable of keys.  Missing keys,
    malformed paths, and absent snapshots return ``default``.  Values are deep
    copied to prevent accidental in-memory mutation from changing another
    caller's view of the snapshot.
    """
    snapshot = load_project_config(project)
    if snapshot is None:
        return default
    if isinstance(path, str):
        keys = tuple(part for part in path.split(".") if part)
    else:
        try:
            keys = tuple(str(part) for part in path)
        except TypeError:
            return default
    if not keys:
        return default
    value: Any = snapshot["payload"]
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return default
        value = value[key]
    return deepcopy(value)


def project_subtitles_enabled(project: Any, default: bool = True) -> bool:
    """Return the effective video-caption switch for a project.

    A creation package establishes the project default, while
    ``visual_settings.json`` is the explicit project-level override used by
    the renderer.  Image generation and Mask reconciliation must use the same
    precedence so their canvas never disagrees with the rendered subtitles.
    Invalid or missing values retain the safe historical default.
    """
    from project_subtitle_policy import inherited_subtitle_override
    package_value = get_config_value(project, "subtitle.enabled", default)
    enabled = _coerce_bool(package_value, default)
    run_dir = getattr(project, "run_dir", None)
    if not isinstance(run_dir, str) or not run_dir.strip():
        return enabled
    path = Path(run_dir) / PROJECT_VISUAL_SETTINGS_FILENAME
    try:
        if not path.is_file() or path.stat().st_size > MAX_PROJECT_CONFIG_BYTES:
            return enabled
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return enabled
    style = inherited_subtitle_override(project, payload) if isinstance(payload, dict) else None
    if not isinstance(style, dict) or "enabled" not in style:
        return enabled
    return _coerce_bool(style.get("enabled"), enabled)


ALLOWED_REVEAL_PRESETS = frozenset(
    {
        "crop_fade_up",
        "wipe_left_to_right",
        "scratch_reveal",
        "brush_wipe_left_to_right",
        "crop_slide_in_left",
        "crop_soft_zoom_in",
        "sticker_pop",
        "stamp_in",
        "paper_drop",
    }
)


def project_slide_title_enabled(project: Any, default: bool = True) -> bool:
    """Return whether slides render a visible on-canvas main title.

    Mirrors ``project_subtitles_enabled`` precedence:
    1. Explicit project override in ``visual_settings.json`` (``slide_title.enabled``).
    2. Creation configuration package default (``slide_title.enabled``).
    3. Safe historical default (``True``) so all existing projects stay unchanged.
    """
    package_value = get_config_value(project, "slide_title.enabled", default)
    enabled = _coerce_bool(package_value, default)
    run_dir = getattr(project, "run_dir", None)
    if not isinstance(run_dir, str) or not run_dir.strip():
        return enabled
    path = Path(run_dir) / PROJECT_VISUAL_SETTINGS_FILENAME
    try:
        if not path.is_file() or path.stat().st_size > MAX_PROJECT_CONFIG_BYTES:
            return enabled
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return enabled
    if not isinstance(payload, dict):
        return enabled
    slide_title = payload.get("slide_title")
    if isinstance(slide_title, dict) and "enabled" in slide_title:
        return _coerce_bool(slide_title.get("enabled"), enabled)
    return enabled


ALLOWED_LAYOUT_MODES = frozenset({"classic_ppt", "open_canvas"})
ALLOWED_LAYOUT_DENSITIES = frozenset({"standard", "dense"})


def normalize_layout_mode(value: Any, fallback: str = "classic_ppt") -> str:
    raw = str(value or "").strip().lower()
    if raw in ALLOWED_LAYOUT_MODES:
        return raw
    return fallback if fallback in ALLOWED_LAYOUT_MODES else "classic_ppt"


def normalize_layout_density(value: Any, fallback: str = "standard") -> str:
    raw = str(value or "").strip().lower()
    if raw in ALLOWED_LAYOUT_DENSITIES:
        return raw
    return fallback if fallback in ALLOWED_LAYOUT_DENSITIES else "standard"


def project_layout_density(project: Any, default: str = "standard") -> str:
    """Return the effective visual-density mode for a project (standard | dense).

    Precedence mirrors ``project_layout_mode``:
    1. Explicit project override in ``visual_settings.json`` (``layout.density``).
    2. Creation configuration package default (``layout.density``).
    3. Safe default ``"standard"`` so existing 2-5 block projects stay unchanged.
    """
    run_dir = getattr(project, "run_dir", None)
    if isinstance(run_dir, str) and run_dir.strip():
        path = Path(run_dir) / PROJECT_VISUAL_SETTINGS_FILENAME
        try:
            if path.is_file() and path.stat().st_size <= MAX_PROJECT_CONFIG_BYTES:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(payload, dict):
                    layout = payload.get("layout")
                    if isinstance(layout, dict) and layout.get("density"):
                        raw_override = str(layout.get("density") or "").strip().lower()
                        if raw_override in ALLOWED_LAYOUT_DENSITIES:
                            return raw_override
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

    package_density = str(get_config_value(project, "layout.density", "") or "").strip().lower()
    if package_density in ALLOWED_LAYOUT_DENSITIES:
        return package_density

    return normalize_layout_density(default, fallback="standard")


def project_layout_mode(project: Any, default: str | None = None) -> str:
    """Return the effective canvas/layout strategy for a project.

    Precedence mirrors ``project_slide_title_enabled``:
    1. Explicit project override in ``visual_settings.json`` (``layout.mode``).
    2. Creation configuration package default (``layout.mode``).
    3. Backward-compatible fallback: if ``default`` is explicitly supplied,
       use it; otherwise legacy projects with ``slide_title.enabled == False``
       infer ``open_canvas`` while standard projects stay ``classic_ppt``.
    """
    run_dir = getattr(project, "run_dir", None)
    if isinstance(run_dir, str) and run_dir.strip():
        path = Path(run_dir) / PROJECT_VISUAL_SETTINGS_FILENAME
        try:
            if path.is_file() and path.stat().st_size <= MAX_PROJECT_CONFIG_BYTES:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(payload, dict):
                    layout = payload.get("layout")
                    if isinstance(layout, dict) and layout.get("mode"):
                        raw_override = str(layout.get("mode") or "").strip().lower()
                        if raw_override in ALLOWED_LAYOUT_MODES:
                            return raw_override
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

    package_mode = str(get_config_value(project, "layout.mode", "") or "").strip().lower()
    if package_mode in ALLOWED_LAYOUT_MODES:
        return package_mode

    if isinstance(default, str) and default.strip().lower() in ALLOWED_LAYOUT_MODES:
        return default.strip().lower()
    return "open_canvas" if not project_slide_title_enabled(project, default=True) else "classic_ppt"


REVEAL_PRESET_CONFIGS: dict[str, dict[str, Any]] = {
    "crop_fade_up": {"type": "crop_fade_up", "duration": 0.25},
    "wipe_left_to_right": {"type": "wipe_left_to_right", "duration": 0.75},
    "scratch_reveal": {"type": "scratch_reveal", "duration": 1.8, "angle": 100, "feather": 18},
    "brush_wipe_left_to_right": {"type": "brush_wipe_left_to_right", "duration": 0.85, "angle": 90, "feather": 24},
    "crop_slide_in_left": {"type": "crop_slide_in_left", "duration": 0.65},
    "crop_soft_zoom_in": {"type": "crop_soft_zoom_in", "duration": 0.7},
    "sticker_pop": {"type": "sticker_pop", "duration": 0.7, "rotation": -4},
    "stamp_in": {"type": "stamp_in", "duration": 0.6, "rotation": 2},
    "paper_drop": {"type": "paper_drop", "duration": 0.75, "rotation": -3},
}


def project_default_reveal_preset(project: Any, default: str = "crop_fade_up") -> str:
    """Return the configured default Mask reveal animation preset for a project."""
    raw = str(get_config_value(project, "mask.default_reveal", "") or "").strip()
    if raw in ALLOWED_REVEAL_PRESETS:
        return raw
    return default if default in ALLOWED_REVEAL_PRESETS else "crop_fade_up"


def project_default_reveal_config(project: Any, default: str = "crop_fade_up") -> dict[str, Any]:
    """Return the normalized reveal animation dict matching static/mask_reveal.js."""
    preset = project_default_reveal_preset(project, default=default)
    return dict(REVEAL_PRESET_CONFIGS.get(preset, REVEAL_PRESET_CONFIGS["crop_fade_up"]))


def _coerce_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    return fallback


def validate_project_step_output(project: Any, step: str, output: Any) -> None:
    """Validate a pipeline result against the project's optional step contract.

    Config snapshots deliberately remain readable by legacy projects.  A
    missing contract is therefore a no-op, whereas a configured contract is a
    real quality gate: callers must stop before handing malformed JSON to the
    next pipeline stage.
    """
    snapshot = load_project_config(project)
    if snapshot is None:
        return
    contracts = snapshot["payload"].get("step_contracts")
    if not isinstance(contracts, Mapping):
        return
    contract = contracts.get(step)
    if not isinstance(contract, Mapping) or not isinstance(contract.get("output_schema"), Mapping):
        return
    # Keep the contract implementation centralized with package validation so
    # save-time and run-time semantics cannot drift.
    from creation_config_service import (  # local import avoids a registry cycle
        CreationConfigValidationError,
        validate_step_output,
    )

    try:
        validate_step_output(dict(contract), output, path=f"{step}.output")
    except CreationConfigValidationError as exc:
        raise ProjectConfigContractError(str(exc)) from exc


def text_model_configuration_error(api_key: Any, model: Any) -> str:
    """The legacy fallback must be as usable as a saved text-model binding."""
    missing = [
        label for label, value in (("API 密钥", api_key), ("模型名称", model))
        if not str(value or "").strip()
    ]
    if not missing:
        return ""
    return f"文本模型未配置{'、'.join(missing)}。请在「模型设置」中补齐，并在「创作配置」中绑定。"


def resolve_project_model_binding(
    project: Any,
    binding_name: str,
    *,
    expected_kind: str,
    resolve_model_connection: Callable[[str, int], Any] | None,
    get_credential: Callable[[str], Any] | None,
) -> ResolvedProjectModelBinding | None:
    """Resolve one snapshot model binding without touching global settings.

    A missing binding returns ``None`` so callers can support legacy global
    settings.  Once a binding is present it must resolve completely; silently
    falling back to another account's global connection would violate the
    project's immutable configuration.
    """
    binding = get_config_value(project, ("model_bindings", binding_name))
    if binding is None:
        return None
    if not isinstance(binding, dict):
        raise ProjectConfigBindingError(
            f"项目模型绑定 {binding_name} 格式无效"
        )
    connection_id = binding.get("connection_id")
    revision = binding.get("revision", 1)
    if (
        not isinstance(connection_id, str)
        or not connection_id.strip()
        or not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision < 1
    ):
        raise ProjectConfigBindingError(
            f"项目模型绑定 {binding_name} 缺少有效连接"
        )
    if resolve_model_connection is None or get_credential is None:
        raise ProjectConfigBindingError("模型连接服务尚未配置")
    try:
        connection = resolve_model_connection(connection_id.strip(), None)
    except Exception as exc:
        raise ProjectConfigBindingError(
            f"项目模型连接不可用: {connection_id}"
        ) from exc
    kind = str(_connection_value(connection, "kind") or "").strip()
    if kind != expected_kind:
        raise ProjectConfigBindingError(
            f"项目模型绑定 {binding_name} 需要 {expected_kind} 连接"
        )
    credential_ref = _connection_value(connection, "credential_ref")
    if not isinstance(credential_ref, str) or not credential_ref.strip():
        raise ProjectConfigBindingError("模型连接未配置凭据")
    try:
        secrets = get_credential(credential_ref)
    except Exception as exc:
        raise ProjectConfigBindingError("模型连接凭据不可用") from exc
    api_key = _api_key_from_secrets(secrets)
    if not api_key:
        raise ProjectConfigBindingError("模型连接凭据缺少 API Key")
    model = str(_connection_value(connection, "model") or "").strip()
    if not model:
        raise ProjectConfigBindingError("模型连接未配置模型名称")
    endpoint = _connection_value(connection, "endpoint")
    public_config = _connection_value(connection, "public_config")
    return ResolvedProjectModelBinding(
        connection_id=connection_id.strip(),
        revision=int(_connection_value(connection, "revision") or 1),
        provider=str(_connection_value(connection, "provider") or "").strip(),
        model=model,
        endpoint=str(endpoint).strip() if endpoint is not None else None,
        api_key=api_key,
        public_config=(
            deepcopy(public_config)
            if isinstance(public_config, Mapping)
            else {}
        ),
    )


def _connection_value(connection: Any, name: str) -> Any:
    if isinstance(connection, Mapping):
        return connection.get(name)
    return getattr(connection, name, None)


def _api_key_from_secrets(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    for key in ("api_key", "apiKey", "key"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    string_values = [
        candidate.strip()
        for candidate in value.values()
        if isinstance(candidate, str) and candidate.strip()
    ]
    return string_values[0] if len(string_values) == 1 else ""
