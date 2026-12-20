"""Read-only checks before a one-click run can spend generation credits."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from one_click_resume_policy import (
    STAGE_IDS, automatic_ai_mask_enabled, read_json, run_dir, slide_ids, slides_requiring_images,
    storyboard_rebuild_reasons, storyboard_script_resume_action,
)
from project_annotation_models import ocr_configuration_error, resolve_vision, text_binding
from project_config_runtime import ProjectConfigBindingError, get_config_value, project_subtitles_enabled
from project_storage import slide_file
from render_runtime import remotion_runtime_errors, slide_cache_allowed, static_frames_allowed, static_slide_layout


def required_model_roles(project: Any, planned: set[str], *, restart: bool) -> set[str]:
    """Mirror provider use, including a reused script/contract and existing images."""
    from annotation_auto_state import needs_auto_planning

    roles = set()
    rebuild = "storyboard" in planned and (restart or bool(storyboard_rebuild_reasons(project)))
    if rebuild:
        if restart or storyboard_script_resume_action(project) == "regenerate":
            roles.add("storyboard")
        # Legacy packages reuse the storyboard connection for visualization.
        roles.add("visualization" if get_config_value(project, "model_bindings.visualization") is not None
                  else "storyboard")
    if "images" in planned and (rebuild or not slide_ids(project) or slides_requiring_images(project)):
        roles.add("image_generation")
    if "ai_mask" in planned and automatic_ai_mask_enabled(project):
        roles.add("ai_mask")
    if "narration" in planned and get_config_value(project, "automation.ai_narration_annotation", False) is True:
        roles.add("narration_annotation")
    if "tts" in planned:
        roles.add("tts")
    if "annotation" in planned and get_config_value(project, "automation.annotation_annotation", False) is True:
        # Rebuilding the contract can introduce new pages even when all current
        # ones have marks. An explicit per-project opt-out still wins.
        if needs_auto_planning(project.run_dir, [] if rebuild else slide_ids(project), enabled=True):
            roles.add("annotation_planning")
    return roles


def project_provider_errors(
    project: Any, get_setting: Callable[..., Any], *, required: set[str] | None = None,
) -> list[str]:
    """Resolve bindings through the same account-scoped functions used by the workers."""
    from annotation_runtime import _annotation_ocr_api_key

    if required is None:
        required = required_model_roles(project, set(STAGE_IDS), restart=False)
    if not required:
        return []
    errors: list[str] = []
    bindings = get_config_value(project, "model_bindings", {}) or {}
    if not isinstance(bindings, dict):
        return ["创作包模型绑定格式无效，请到「模型设置」重新选择连接。"]
    roles = {"storyboard": "分镜", "visualization": "可视化", "narration_annotation": "旁白"}
    for role, label in roles.items():
        if role not in required or role not in bindings:
            continue
        try:
            text_binding(project, role)
        except ProjectConfigBindingError as exc:
            errors.append(f"{label}模型：{exc}。请到「模型设置」修复创作包连接。")

    if "image_generation" in required and "image_generation" in bindings:
        from image_workflow_service import _project_image_runtime

        try:
            runtime = _project_image_runtime(project)
            if not runtime or not runtime.get("model"):
                errors.append("项目图片模型未配置，请到「模型设置」选择图片连接。")
        except HTTPException as exc:
            errors.append(f"图片模型：{exc.detail} 请到「模型设置」修复创作包连接。")
    if "tts" in required and (get_config_value(project, "tts.connection") is not None or "tts" in bindings):
        from tts_service import _resolve_tts_voice_profile

        try:
            _resolve_tts_voice_profile(project)
        except HTTPException as exc:
            errors.append(f"语音模型：{exc.detail} 请到「模型设置」修复创作包连接。")

    if "ai_mask" in required and "ai_mask" in bindings:
        try:
            resolve_vision(project, get_setting, role="ai_mask")
        except ProjectConfigBindingError as exc:
            errors.append(f"AI Mask：{exc}。请在「模型设置」选择可读图的模型，或改用整页显示。")

    if "annotation_planning" not in required:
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


def _requires_remotion(project: Any, planned: set[str], required: set[str]) -> bool:
    """Predict the frame path; the runner checks the actual compiled slides again."""
    from annotation_auto_state import explicitly_off
    from scripts.build_remotion_props import read_audio_mix_config

    if not static_frames_allowed(subtitles=project_subtitles_enabled(project)):
        return True
    if required.intersection({"ai_mask", "annotation_planning"}):
        return True
    root = run_dir(project)
    mix = read_audio_mix_config(root, get_config_value(project, "audio_mix", None))
    # prepare_audio_mix_assets disables BGM if no real project track was supplied.
    track = str(mix.get("bgm_path") or "").strip()
    if not slide_cache_allowed(project, bgm_enabled=bool(mix["bgm_enabled"] and track and Path(track).is_file())):
        return True

    ids = slide_ids(project)
    settings = read_json(root / "planning/annotation_settings.json", {})
    if not isinstance(settings, dict):
        return True
    auto = "annotation" in planned and get_config_value(project, "automation.annotation_annotation", False) is True
    include_marks = not explicitly_off(settings) and (settings.get("enabled") is True or auto)
    for sid in ids:
        # Fresh, full-page projects have no artifacts yet. Existing manual
        # layers, delayed narration and enabled pen marks still need a browser.
        slide = {
            name: read_json(slide_file(root, sid, name + ".json"), {})
            for name in ("scene", "animation_timeline", "audio_timeline")
        }
        if include_marks:
            slide["annotation_timeline"] = read_json(slide_file(root, sid, "annotation_timeline.json"), {})
            page = read_json(slide_file(root, sid, "annotations.json"), {})
            if isinstance(page, dict):
                for item in page.get("items") or []:
                    state = item.get("status") if isinstance(item, dict) else None
                    if not isinstance(state, dict) or state.get("content") != "disabled":
                        return True
        if not static_slide_layout(slide):
            return True
    return False


def project_render_errors(project: Any, repo_root: Path, *, planned: set[str], required: set[str]) -> list[str]:
    """Check prerequisites the pipeline cannot supply itself, never generate presenter assets."""
    from digital_human_contracts import load_config
    from digital_human_source_service import presenter_blocking_message, presenter_readiness
    from one_click_digital_human_stage import digital_human_stage_enabled

    errors = []
    readiness = presenter_readiness(project.run_dir)
    dh_planned = "digital_human" in planned
    if readiness["enabled"] and not readiness["ready"]:
        # Do not reject a newly shortened narration using yesterday's timeline.
        # Step 8 checks the final timing and audio fingerprint again.
        deferred = {"upload_video_too_short", "presenter_audio_stale"} if "tts" in planned else set()
        try:
            dh_mode = str(load_config(project.run_dir).get("mode") or "latentsync")
        except Exception:
            dh_mode = ""
        if dh_planned and dh_mode == "latentsync":
            # The optional digital_human stage will export full audio and run
            # LatentSync before render; only missing footage / invalid config blocks upfront.
            deferred.update({"presenter_video_missing", "presenter_audio_stale", "presenter_source_stale"})
        issues = [issue for issue in readiness["issues"] if issue not in deferred]
        if issues:
            errors.append(presenter_blocking_message({"issues": issues}) + "也可关闭数字人，或设置在第 7 步前暂停。")
    elif dh_planned and not readiness["enabled"] and digital_human_stage_enabled(project):
        # Package opted into digital_human_generation, but project has no digital_human.json yet.
        pkg_dh = get_config_value(project, "digital_human", None)
        avatar_id = str((pkg_dh or {}).get("avatar_id") or "").strip() if isinstance(pkg_dh, dict) else ""
        if not avatar_id:
            errors.append(
                "已启用数字人自动生成，但创作包和项目均未指定真人实拍底片；"
                "请返回第 7 步上传并选择实拍底片，或在创作包中关闭数字人自动生成。"
            )
    if _requires_remotion(project, planned, required):
        errors.extend(remotion_runtime_errors(repo_root / "scripts/remotion"))
    return errors
