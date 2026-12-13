"""Explicit annotation runtime wiring for the application composition root."""

from __future__ import annotations

import os
from pathlib import Path


def _annotation_ocr_api_key(get_setting=None) -> str:
    # 设置页密钥优先;未配置时回退环境变量(旧部署兼容)。
    try:
        if get_setting is None:
            from config_store import get_setting
        stored = (get_setting("annotation_ocr_baidu_api_key") or "").strip()
        if stored:
            return stored
    except Exception:  # 数据库不可用时仍允许环境变量兜底
        pass
    return os.environ.get("PPT_ANNOTATION_BAIDU_OCR_KEY", "").strip()


def configure_annotation_runtime(app, write_json_atomic, read_json_file, reveal_lock_for):
    from annotation_routes import router as annotation_router
    from annotation_job_store import AnnotationJobStore
    from annotation_jobs import AnnotationJobDependencies, AnnotationJobManager
    from annotation_alignment_worker import run_alignment
    from annotation_planner import AnnotationPlanner, AnnotationPlannerDependencies
    from annotation_prompt_templates import AnnotationPromptStore
    from database import SessionLocal as DatabaseSessionLocal
    from json_llm_service import generate_json_with_configured_llm as _annotation_llm_call
    from annotation_service import (
        AnnotationServiceDependencies,
        configure_annotation_service,
    )
    from annotation_store import (
        AnnotationStoreDependencies,
        configure_annotation_store,
        get_annotation_store,
    )
    from annotation_text_layout import TextLayoutBuilder, TextLayoutDependencies

    import annotation_ocr_baidu as _annotation_ocr
    import annotation_ocr_vision as vision_ocr
    from config_store import get_setting
    from project_annotation_models import ocr_configuration_error, resolve_vision, text_binding
    from project_config_runtime import ProjectConfigBindingError

    def _project_vision(project):
        try:
            return resolve_vision(project, get_setting)
        except ProjectConfigBindingError:
            # A valid Baidu connection is sufficient for OCR. In this case do
            # not leak an image to an unrelated global fallback on failure.
            if _annotation_ocr_api_key():
                return None
            raise

    def _annotation_ocr_config():
        secret = (get_setting("annotation_ocr_baidu_secret_key") or os.environ.get("PPT_ANNOTATION_BAIDU_OCR_SECRET", "")).strip()
        return _annotation_ocr.BaiduOcrEngineConfig(api_key=_annotation_ocr_api_key(), secret_key=secret)

    configure_annotation_store(
        AnnotationStoreDependencies(write_json_atomic=write_json_atomic)
    )
    _annotation_layout_builder = TextLayoutBuilder(
        TextLayoutDependencies(
            write_json_atomic=write_json_atomic,
            # runtime_support.read_json_file 的签名是 (path, fallback);
            # 布局层约定缺文件返回 None。
            read_json_file=lambda path: read_json_file(path, None),
            ocr_config_provider=_annotation_ocr_config,
            fallback_cache_identity=vision_ocr.cache_identity,
        )
    )
    _annotation_prompt_store = AnnotationPromptStore(
        read_json_file=lambda path: read_json_file(path, None),
        write_json_atomic=write_json_atomic,
        prompts_path_for=lambda run_dir: Path(run_dir) / "planning" / "annotation_prompts.json",
        project_config_path_for=lambda run_dir: Path(run_dir) / "planning" / "project_config.json",
    )

    def _annotation_llm_generate(**kwargs):
        # Prefer the text model connection selected in the project's creation
        # package. Legacy projects without a binding retain the global model.
        binding = None
        db = DatabaseSessionLocal()
        try:
            from account_context import get_current_account_id
            from database import Project

            project = db.query(Project).filter(
                Project.run_dir == str(kwargs.get("run_dir") or ""),
                Project.account_id == get_current_account_id(),
            ).first()
            if project is None:
                raise ProjectConfigBindingError("当前账号的勾画项目不存在，请重新打开项目")
            binding = text_binding(project, "annotation_planning")
        finally:
            db.close()
        return _annotation_llm_call(**kwargs, model_binding=binding, request_timeout=180.0, max_tokens_limit=4096, max_tokens_default=4096, disable_thinking=True)

    _annotation_planner = AnnotationPlanner(
        AnnotationPlannerDependencies(
            prompt_store=_annotation_prompt_store,
            llm_generate=_annotation_llm_generate,
        )
    )
    annotation_job_store = AnnotationJobStore(DatabaseSessionLocal)
    _annotation_job_manager = AnnotationJobManager(
        AnnotationJobDependencies(
            job_store=annotation_job_store,
            session_factory=DatabaseSessionLocal,
            text_layout_builder=_annotation_layout_builder,
            recognize=_annotation_ocr.recognize_text_lines,
            recognize_fallback=vision_ocr.recognize_text_lines,
            ocr_fallback_ready=vision_ocr.ready,
            project_vision=_project_vision,
            annotation_store=get_annotation_store(),
            planner=_annotation_planner,
            align_audio=run_alignment,
            lock_for=reveal_lock_for,
        )
    )
    configure_annotation_service(
        AnnotationServiceDependencies(
            store=get_annotation_store(),
            lock_for=reveal_lock_for,
            text_layout_builder=_annotation_layout_builder,
            job_manager=_annotation_job_manager,
            ocr_ready=lambda: bool(_annotation_ocr_api_key()),
            project_ocr_error=lambda project: ocr_configuration_error(project, get_setting),
            prompt_store=_annotation_prompt_store,
            prepare_playback=_annotation_prepare_playback,
        )
    )
    app.include_router(annotation_router)
    return annotation_job_store


def _annotation_prepare_playback(project, slide_id):
    """Prepare derived Reveal visuals without changing the confirmed audio clock."""
    from mask_manifest_service import build_current_reveal_assets
    from scripts.bind_reveal_timeline import bind_slide
    from tts_service import REVEAL_VISUAL_LEAD_SEC
    from project_storage import slide_dir
    directory = Path(slide_dir(project.run_dir, slide_id))
    if not (directory / "audio_timeline.json").is_file():
        return
    if not (Path(project.run_dir) / "reveal_manifest.json").is_file():
        return
    from project_runtime_service import reveal_lock_for

    with reveal_lock_for(project):
        build_current_reveal_assets(project, slide_id=slide_id)
        bind_slide(directory, REVEAL_VISUAL_LEAD_SEC, False, preserve_audio_timeline=True)
