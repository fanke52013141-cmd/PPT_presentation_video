"""Read-only provider validation before a one-click run can spend generation credits."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import HTTPException

from one_click_resume_policy import slide_ids
from project_annotation_models import ocr_configuration_error, resolve_vision, text_binding
from project_config_runtime import ProjectConfigBindingError, get_config_value


def project_provider_errors(project: Any, get_setting: Callable[..., Any]) -> list[str]:
    """Resolve bindings through the same account-scoped functions used by the workers."""
    from annotation_auto_state import needs_auto_planning
    from annotation_runtime import _annotation_ocr_api_key

    errors: list[str] = []
    bindings = get_config_value(project, "model_bindings", {}) or {}
    if not isinstance(bindings, dict):
        return ["创作包模型绑定格式无效，请到「模型设置」重新选择连接。"]
    roles = {"storyboard": "分镜", "visualization": "可视化"}
    if get_config_value(project, "automation.ai_narration_annotation", False) is True:
        roles["narration_annotation"] = "旁白"
    for role, label in roles.items():
        if role not in bindings:
            continue
        try:
            text_binding(project, role)
        except ProjectConfigBindingError as exc:
            errors.append(f"{label}模型：{exc}。请到「模型设置」修复创作包连接。")

    if "image_generation" in bindings:
        from image_workflow_service import _project_image_runtime

        try:
            runtime = _project_image_runtime(project)
            if not runtime or not runtime.get("model"):
                errors.append("项目图片模型未配置，请到「模型设置」选择图片连接。")
        except HTTPException as exc:
            errors.append(f"图片模型：{exc.detail} 请到「模型设置」修复创作包连接。")
    if get_config_value(project, "tts.connection") is not None or "tts" in bindings:
        from tts_service import _resolve_tts_voice_profile

        try:
            _resolve_tts_voice_profile(project)
        except HTTPException as exc:
            errors.append(f"语音模型：{exc.detail} 请到「模型设置」修复创作包连接。")

    if get_config_value(project, "automation.ai_mask_annotation", False) is True and "ai_mask" in bindings:
        try:
            resolve_vision(project, get_setting, role="ai_mask")
        except ProjectConfigBindingError as exc:
            errors.append(f"AI Mask：{exc}。请在「模型设置」选择可读图的模型，或改用整页显示。")

    if not needs_auto_planning(
        project.run_dir, slide_ids(project),
        enabled=get_config_value(project, "automation.annotation_annotation", False) is True,
    ):
        return errors

    # OCR and planning are independent. A valid Baidu key supplies OCR only.
    if not _annotation_ocr_api_key(get_setting):
        if error := ocr_configuration_error(project, get_setting):
            errors.append(error)
    try:
        binding = text_binding(project, "annotation_planning")
        if binding is None and not (
            str(get_setting("llm_api_key") or "").strip() and str(get_setting("llm_model") or "").strip()
        ):
            raise ProjectConfigBindingError("未配置文字模型或 API Key")
    except ProjectConfigBindingError as exc:
        errors.append(f"自动勾画规划：{exc}。请在「模型设置」修复文本连接，或选择不使用批注。")
    return errors
