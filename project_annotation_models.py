"""Resolve per-project text/vision connections without writing credentials to job payloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ai_provider_service import resolve_vision_model
from project_config_runtime import (
    ProjectConfigBindingError,
    ResolvedProjectModelBinding,
    get_config_value,
    resolve_project_model_binding,
)


def text_binding(project: Any, role: str) -> ResolvedProjectModelBinding | None:
    from account_context import account_scope, get_current_account_id
    from credential_store import get_credential
    from model_connection_service import resolve_model_connection

    with account_scope(getattr(project, "account_id", None) or get_current_account_id()):
        return resolve_project_model_binding(
            project, role, expected_kind="text",
            resolve_model_connection=resolve_model_connection, get_credential=get_credential,
        )


def _allows_images(model: str, config: Mapping[str, Any]) -> bool:
    """An unrecognised gateway alias is not proof that a model lacks vision."""
    if isinstance(config.get("supports_vision"), bool):
        return config["supports_vision"]
    modalities = config.get("input_modalities")
    if isinstance(modalities, (list, tuple)) and modalities:
        return bool({"image", "images", "image_url", "vision"} & {str(x).lower() for x in modalities})
    # Only reject unambiguous text-only identifiers. Never whitelist model-name
    # prefixes: private deployments routinely use arbitrary names for vision.
    return model.lower() not in {
        "gpt-3.5-turbo", "gpt-3.5-turbo-instruct", "gpt-4", "gpt-4-0613",
        "text-davinci-003", "text-embedding-ada-002", "text-embedding-3-small",
        "text-embedding-3-large", "deepseek-chat", "deepseek-reasoner",
    }


@dataclass(frozen=True)
class VisionRuntime:
    model: str
    endpoint: str | None = field(repr=False)
    api_key: str = field(repr=False)
    provider: str = ""
    connection_id: str = ""
    revision: int = 0

    def settings(self, fallback: Callable[..., Any]) -> Callable[..., Any]:
        # The model name belongs to this endpoint, not to the global vendor.
        overrides = {
            "vision_model": self.model, "llm_model": self.model, "llm_provider": self.provider,
            "llm_base_url": self.endpoint, "llm_api_key": self.api_key,
        }

        def get(key: str, *args: Any) -> Any:
            return overrides[key] if key in overrides else fallback(key, *args)

        return get


def resolve_vision(project: Any, get_setting: Callable[..., Any], *, role: str = "annotation_planning") -> VisionRuntime:
    """Use the bound role first. Old packages can have an AI Mask vision role only."""
    if role == "annotation_planning" and get_config_value(project, "model_bindings.annotation_planning") is None:
        role = "ai_mask"
    binding = text_binding(project, role)
    if binding is not None:
        if not _allows_images(binding.model, binding.public_config):
            raise ProjectConfigBindingError("所选模型不支持读图")
        return VisionRuntime(binding.model, binding.endpoint, binding.api_key, binding.provider,
                             binding.connection_id, binding.revision)

    # Legacy projects may still use global models. Never fall through here if a
    # selected project connection is broken, deleted, or missing a credential.
    model, _ = resolve_vision_model(get_setting)
    key = str(get_setting("llm_api_key") or "").strip()
    if not model or not key:
        raise ProjectConfigBindingError("视觉模型或 API Key 未配置")
    if not _allows_images(model, {}):
        raise ProjectConfigBindingError("所选模型不支持读图")
    return VisionRuntime(model, get_setting("llm_base_url"), key, str(get_setting("llm_provider") or ""))


def ocr_configuration_error(project: Any, get_setting: Callable[..., Any]) -> str:
    from annotation_ocr_rapidocr import ready as rapidocr_ready

    if rapidocr_ready():
        return ""
    try:
        resolve_vision(project, get_setting)
    except ProjectConfigBindingError as exc:
        return (f"自动勾画需要文字识别（OCR）：{exc}。请到「模型设置」修复创作包读图模型或设置百度 OCR，"
                "也可在「勾画标注」选择不使用批注后继续。")
    return ""
