import os
import sys

if __name__ == "__main__":
    from start_server import main as start_main

    raise SystemExit(start_main(sys.argv[1:], hold_until_exit=True))

from functools import partial
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from PIL import Image
from database import init_db, Project
from config_store import get_all_settings, update_settings, get_setting, get_bounded_int_setting
from app_middleware import install_static_asset_cache_policy
from application_lifecycle import install_lifecycle, run_configured_recovery
from app_security import configured_allowed_hosts, configured_allowed_origins, install_access_control
from account_context import AccountContextMiddleware
from account_service import (
    get_default_creation_config,
    list_accounts_across_sessions,
    upsert_account_with_explicit_id,
)
from scripts.media_tools import (
    probe_media_duration_sec,
    resolve_media_tool as shared_resolve_media_tool,
)
from pipeline_lifecycle import write_json_atomic
from ai_provider_service import (
    extract_image_bytes_from_response,
    generate_image_response,
    get_openai_client,
    is_seedream_image_model,
    open_validated_image,
    process_and_save_image,
    response_has_image_data,
)
from tts_provider_service import (
    TTS_PROVIDER_DEFAULTS,
    TtsProviderDependencies,
    configure_tts_provider_dependencies,
    configured_tts_api_key,
    configured_tts_secret_key,
    first_non_empty,
    normalize_tts_provider,
    provider_tts_command,
    provider_tts_environment,
    run_tts_command_with_retries,
    tts_provider_defaults,
)
from narration_audio_service import (
    TTS_MARKUP_RE,
    NarrationAudioDependencies,
    beat_tts_text,
    clean_tts_text,
    configure_narration_audio_dependencies,
    ensure_minimax_delivery_markup,
    normalize_minimax_tts_markup,
    persist_narration_beats,
    prepare_narration_payload,
    rewrite_audio_timeline_by_beats,
    sync_narration_beats_to_contract,
    sync_narration_sources_from_contract,
)
from visual_contract_service import (
    contract_slide_ids_from_payload,
    dedupe_narration_beats,
    narration_dedupe_key,
    normalize_visual_contract,
    normalize_visual_type,
    read_contract_slide_ids,
)
from visual_settings_service import (
    DEFAULT_SUBTITLE_STYLE,
    DEFAULT_VIDEO_BACKGROUND,
    OPEN_SOURCE_CHINESE_FONTS,
    VisualSettingsDependencies,
    configure_visual_settings_service,
    normalize_hex_color,
    normalize_subtitle_style,
    read_project_visual_settings,
    sync_project_background_color,
)
from runtime_support import (
    clean_json_markdown,
    is_timeout_exception,
    json_decode_context,
    parse_int_setting,
    parse_json_process_stdout,
    parse_range_text,
    read_json_file,
    run_subprocess_bounded,
    run_subprocess_killable,
    write_debug_text,
)
from project_runtime_service import (
    all_current_slide_images_exist,
    audio_confirmation_path,
    begin_storyboard_after_article_import,
    clear_slide_visual_derivatives,
    ensure_slide_tts_text_file,
    handle_step_navigation,
    invalidate_after_upstream_edit,
    mark_slide_image_changed,
    mark_step_in_progress,
    mark_step_retry_needed,
    nonempty_file,
    project_audio_confirmed,
    read_timeline_duration_sec,
    remove_tts_artifacts,
    reveal_lock_for,
    slide_tts_artifact_paths,
    slide_tts_artifact_status,
    sync_reveal_manifest_to_contract,
    write_project_log,
)
from repository_paths import (
    DATA_DIR,
    CREDENTIALS_PATH,
    CREATION_CONFIGS_PATH,
    HANDDRAWN_STYLE_TOKENS_PATH,
    IMAGE_STYLE_TEMPLATES_DIR,
    IMAGE_STYLE_TEMPLATES_INDEX,
    MODEL_CONNECTIONS_PATH,
    REPO_ROOT,
    RUNS_DIR,
    STEP2_PROMPT_TEMPLATE_FILES,
    STEP2_PROMPT_TEMPLATES_PATH,
    STORYBOARD_TEMPLATES_PATH,
    STYLE_REFERENCE_DIR,
    STYLE_REFERENCE_FILES,
    STYLE_TOKENS_PATH,
)
from global_image_style_service import (
    ensure_active_image_style_storage,
)
from project_path_service import (
    current_slide_file_or_404,
    project_run_dir_or_500,
    read_current_slide_ids_or_404,
)
from project_storage import slide_file as storage_slide_file
from template_utils import normalized_template_name, template_timestamp

# 初始化日志；数据库延迟到取得实例锁后的生命周期。
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("PPTStudio")
startup_steps = [init_db, ensure_active_image_style_storage]

app = FastAPI(title="PPT Visualization Studio", description="本地 PPT 演示视频生成系统（Soft Pastel Studio 界面）")

# 解决跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "If-Match",
        "X-App-Token",
        "X-Agent-Token",
        "X-API-Key",
        "X-PPT-Studio-Request",
        "X-PPT-Account-ID",
    ],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=configured_allowed_hosts())

install_access_control(app)
app.add_middleware(AccountContextMiddleware)
install_static_asset_cache_policy(app)

MAX_CONFIG_IMPORT_BYTES = int(os.environ.get("PPT_STUDIO_MAX_CONFIG_IMPORT_BYTES", str(25 * 1024 * 1024)))
AI_KNOWLEDGE_STEP2_SCRIPT_EXTENSION = """
<AIKnowledgeAudienceOverride>
当前模板专用于中文 AI 知识视频。目标受众是已经接触过 ChatGPT、智能助手或常见 AI 产品，但并非算法专家的职场人。他们更关心机制为什么成立、能力边界在哪里、会怎样影响实际工作，以及应该如何判断和行动。

规划时优先采用“真实困惑或常见误解 → 关键机制 → 例子与边界 → 工作影响 → 判断或行动”的认知旅程，但不得机械套用。不要从“什么是 AI”开始，不堆叠术语，不把类比伪装成技术事实。文章和 generation_requirement 仍然是具体内容与事实边界。
</AIKnowledgeAudienceOverride>
""".strip()
LEGACY_STEP2_PROMPT_HASHES = {
    "script_system": {
        "eb40ad64735f5bf5f2c70477c057f632ec8ad8a238919c08aa2be3679a698042",
        "772bf5f95f6da19a387ff1df76960c5e5a7deebda170bc9f06d66031f0a81609",
    },
    "script_output_example": {"a87e75ff998d2b8a415108ba95b73d8b15a12100171439949d3eaa7d2201d603"},
    "visual_system": {
        "2cd1d2c659883ccb641743d2db0a3b255036c4ebc67e34075ffb918e102647f3",
        "578fd18c3fd65e287e515e35a228c493ca8779dff38dcd6724e4591dc9f441d3",
        "1cee1d76bd4207ba73e393867c7eebc33ae97bf660049fe981aa136b5c697a98",
        "7aa678df54bcb39caa3f3aae3ec4bee82e4a32ef508c96a2abeccc4b70583b0f",
        "c8b6d8c7bbeeb4fb9a2221f1f39c2ec8f5f0adb31b02cd4deb8e7d798e8c9853",
        "5c2b7d1fbaaa81006eddaba2e3046e95eb0868e0ad80e8214e27eb66a00fc56d",
        "feb75fbd1580fb953d991bdb0a6d5f61cd3669ff51c12e66da4ac60f7f6ce354",
    },
    "visual_output_example": {
        "d61dc2dfdd60cddd4be3bc13cfe4848ee5b119964ad726ec8ff214840cd7e9fa",
        "38a958b1fbaf27e878904c96ad317b3ca007009196f65e9c8e2eeb4f6a83d494",
        "8339a3a5fdd0263db9527e8b332fb38f53b563ea6437bb0febaa57ab18d28f1f",
    },
}
LEGACY_INTERVIEW_SCRIPT_PROMPT_HASH = "7e6f9fbd452f9c94bc02b3c5226edcde21a4bb69d87d5ede8089eb8b28f7bef9"
from ai_mask_contracts import REVEAL_PIPELINE_VERSION




STEP2_LLM_TIMEOUT_SEC = 240.0
STEP5_REVEAL_BUILD_TIMEOUT_SEC = float(os.environ.get("PPT_STUDIO_REVEAL_BUILD_TIMEOUT_SEC", "300"))
STEP7_BIND_TIMEOUT_SEC = 90
STEP8_RENDER_TIMEOUT_SEC = 3600
STEP8_BUILD_PROPS_TIMEOUT_SEC = 180
STEP8_NPM_INSTALL_TIMEOUT_SEC = 600
STEP8_COLOR_PROCESS_TIMEOUT_SEC = 300
REVEAL_VISUAL_LEAD_SEC = 0.45

from json_llm_service import (
    parse_json_or_repair_with_llm,
)

from generation_governor import (
    GovernorDependencies as GenerationGovernorDependencies,
    configure_generation_governor,
)

# 上游额度是**网关全局**的（生图 500 请求/分钟、语音 10 请求/分钟），而各项目的
# 并发配置是按项目的。这里把"限流键"从项目改成"（资源种类, 网关）"，让所有账号/
# 项目共享同一份额度，并把额度耗尽的语义从"降档后抛错"改成"排队等待"。
# 注意：日志用应用级 logger，而不是 write_project_log —— 治理器是跨项目的，
# 没有单一 project 归属。
configure_generation_governor(
    GenerationGovernorDependencies(
        get_bounded_int_setting=get_bounded_int_setting,
        write_log=lambda event, **fields: logger.info("generation_governor event=%s %s", event, fields),
    ),
    lazy=True,
)


configure_narration_audio_dependencies(
    NarrationAudioDependencies(
        dedupe_narration_beats=dedupe_narration_beats,
        probe_media_duration_sec=probe_media_duration_sec,
        read_contract_slide_ids=read_contract_slide_ids,
        read_json_file=read_json_file,
        write_json_atomic=write_json_atomic,
        repo_root=Path(REPO_ROOT),
    )
)


# Project lifecycle routes are source-owned by project_service.py and project_routes.py.
try:
    from account_routes import router as account_router
    app.include_router(account_router)
except Exception as exc:
    logger.exception("Creative account route registration failed: %s", exc)
    raise

try:
    from config_portability_service import (
        ConfigPortabilityDependencies,
        configure_config_portability_dependencies,
    )
    from global_image_style_service import (
        read_image_style_template_index,
    )
    from settings_routes import (
        configure_settings_routes,
        router as settings_router,
    )
    from settings_service import SettingsDependencies, configure_settings_dependencies
    from config_import_database import config_import_database_transaction
    from project_style_integration import (
        current_project_style_import_paths, export_current_project_style_templates,
        import_current_project_style_templates, materialize_project_image_style, validate_current_project_style_templates,
    )

    configure_tts_provider_dependencies(
        TtsProviderDependencies(
            get_setting=get_setting,
            write_project_log=write_project_log,
        )
    )
    configure_settings_dependencies(
        SettingsDependencies(
            get_all_settings=get_all_settings,
            update_settings=update_settings,
            get_setting=get_setting,
            get_openai_client=get_openai_client,
            generate_image_response=generate_image_response,
            response_has_image_data=response_has_image_data,
            normalize_tts_provider=normalize_tts_provider,
            tts_provider_defaults=tts_provider_defaults,
            configured_tts_api_key=configured_tts_api_key,
            configured_tts_secret_key=configured_tts_secret_key,
            first_non_empty=first_non_empty,
            provider_tts_command=provider_tts_command,
            provider_tts_environment=provider_tts_environment,
            tts_provider_defaults_map=TTS_PROVIDER_DEFAULTS,
        )
    )
    configure_config_portability_dependencies(
        ConfigPortabilityDependencies(
            get_all_settings=get_all_settings,
            update_settings=update_settings,
            open_validated_image=open_validated_image,
            read_json_file=read_json_file,
            write_json_atomic=write_json_atomic,
            read_image_style_template_index=(
                read_image_style_template_index
            ),
            ensure_active_image_style_storage=(
                ensure_active_image_style_storage
            ),
            template_timestamp=template_timestamp,
            storyboard_templates_path=STORYBOARD_TEMPLATES_PATH,
            step2_prompt_templates_path=(
                STEP2_PROMPT_TEMPLATES_PATH
            ),
            style_tokens_path=STYLE_TOKENS_PATH,
            style_reference_dir=STYLE_REFERENCE_DIR,
            style_reference_files=STYLE_REFERENCE_FILES,
            image_style_templates_dir=IMAGE_STYLE_TEMPLATES_DIR,
            image_style_templates_index=(
                IMAGE_STYLE_TEMPLATES_INDEX
            ),
            model_connections_path=MODEL_CONNECTIONS_PATH, creation_configs_path=CREATION_CONFIGS_PATH, credentials_path=CREDENTIALS_PATH,
            export_project_style_templates=export_current_project_style_templates,
            validate_project_style_templates=validate_current_project_style_templates,
            import_project_style_templates=import_current_project_style_templates,
            list_accounts=list_accounts_across_sessions,
            upsert_account=upsert_account_with_explicit_id,
            import_database_transaction=config_import_database_transaction,
            project_style_import_paths=current_project_style_import_paths,
            write_credential_store=lambda value: write_json_atomic(CREDENTIALS_PATH, value, owner_only=True),
        )
    )
    configure_settings_routes(
        max_config_import_bytes=MAX_CONFIG_IMPORT_BYTES,
    )
    app.include_router(settings_router)
except Exception as exc:
    logger.exception(
        "Explicit settings route registration failed: %s",
        exc,
    )
    raise

# Reusable model connections, creation configuration packages, and credentials.
try:
    from model_connection_service import resolve_model_connection
    from credential_store import get_credential
    from creation_config_service import resolve_creation_config
    from reusable_config_startup import configure_reusable_config_routes
    configure_reusable_config_routes(
        app,
        model_connections_path=MODEL_CONNECTIONS_PATH,
        creation_configs_path=CREATION_CONFIGS_PATH,
        credentials_path=CREDENTIALS_PATH,
        read_json_file=read_json_file,
        write_json_atomic=write_json_atomic,
    )
except Exception as exc:
    logger.exception(
        "Reusable model/config route registration failed: %s",
        exc,
    )
    raise


# Step 1 article routes are source-owned by article_service.py and article_routes.py.
from article_service import read_project_article_source

try:
    from article_routes import router as article_router
    from article_service import (
        ArticleDependencies,
        configure_article_dependencies,
    )

    configure_article_dependencies(
        ArticleDependencies(
            get_setting=get_setting,
            update_settings=update_settings,
            get_openai_client=get_openai_client,
            parse_int_setting=parse_int_setting,
            is_timeout_exception=is_timeout_exception,
            write_project_log=write_project_log,
            begin_storyboard_after_article_import=(
                begin_storyboard_after_article_import
            ),
            invalidate_after_upstream_edit=(
                invalidate_after_upstream_edit
            ),
            llm_timeout_sec=STEP2_LLM_TIMEOUT_SEC,
            resolve_model_connection=resolve_model_connection,
            get_credential=get_credential,
        )
    )
    app.include_router(article_router)
except Exception as exc:
    logger.exception(
        "Explicit article route registration failed: %s",
        exc,
    )
    raise


# Step 2 storyboard routes are source-owned by storyboard_routes.py.
from storyboard_service import (
    build_step2_script_user_prompt,
    build_step2_visual_user_prompt,
    build_storyboard_request,
    built_in_step2_prompt_templates,
    compose_step2_system_prompt,
    compose_step2_visual_contract,
    compose_visual_contract_from_plans,
    default_step2_prompts,
    execute_step2,
    execute_step2_script_plan,
    execute_step2_visual_plan,
    get_step2_result,
    migrate_legacy_step2_prompt,
    normalize_slide_visual_plan,
    run_step2_json_llm,
    step2_llm_vendor_options,
    step2_prompt_compatibility,
    step2_script_prompt_uses_legacy_contract,
    step2_visual_prompt_uses_legacy_contract,
    storyboard_validation_gate_enabled,
    update_step2_result,
    validate_visual_contract_file,
)

# Public compatibility exports retained for legacy scripts. Runtime code must
# import from the source-owning modules listed in AGENTS.md instead.
__all__ = (
    "DEFAULT_SUBTITLE_STYLE",
    "DEFAULT_VIDEO_BACKGROUND",
    "OPEN_SOURCE_CHINESE_FONTS",
    "build_step2_script_user_prompt",
    "build_step2_visual_user_prompt",
    "build_storyboard_request",
    "built_in_step2_prompt_templates",
    "clear_slide_visual_derivatives",
    "compose_step2_system_prompt",
    "compose_visual_contract_from_plans",
    "default_step2_prompts",
    "execute_step2",
    "get_step2_result",
    "json_decode_context",
    "mark_step_in_progress",
    "migrate_legacy_step2_prompt",
    "nonempty_file",
    "normalize_slide_visual_plan",
    "parse_json_process_stdout",
    "read_timeline_duration_sec",
    "run_step2_json_llm",
    "run_subprocess_bounded",
    "STEP2_PROMPT_TEMPLATE_FILES",
    "step2_prompt_compatibility",
    "step2_script_prompt_uses_legacy_contract",
    "step2_visual_prompt_uses_legacy_contract",
    "storyboard_validation_gate_enabled",
    "update_step2_result",
    "validate_visual_contract_file",
    "write_debug_text",
)

# Visual settings routes are source-owned by visual_settings_service.py.

# Global image-style compatibility APIs are source-owned by global_image_style_service.py.
from global_image_style_service import (
    build_image_style_prompt,
    read_image_style_template_index,
    read_style_tokens_data,
)

# Step 3 image workflow is source-owned by image_workflow_service.py.
from image_workflow_service import (
    compact_slide_element_lines,
    compose_step3_single_slide_prompt,
    confirm_images,
    finalize_generated_images,
    generate_slide_image,
    get_slide_prompts,
    read_step3_image_system_content,
)


# Step 5 Mask editing is source-owned by dedicated services.
from mask_manifest_service import (
    build_current_reveal_assets,
    get_step5_result,
    refresh_reveal_semantic_blocks,
    repair_step5_result,
    update_step5_result,
)

try:
    from mask_editor_routes import router as mask_editor_router
    from mask_manifest_service import (
        MaskManifestDependencies,
        configure_mask_manifest_dependencies,
    )
    from mask_preview_service import (
        MaskPreviewDependencies,
        configure_mask_preview_dependencies,
    )
    from scripts.build_reveal_scene import compose_preview_image
    from storyboard_background_render import apply_storyboard_background

    configure_mask_manifest_dependencies(
        MaskManifestDependencies(
            normalize_visual_type=normalize_visual_type,
            reveal_lock_for=reveal_lock_for,
            read_contract_slide_ids=read_contract_slide_ids,
            sync_reveal_manifest_to_contract=(
                sync_reveal_manifest_to_contract
            ),
            storage_slide_file=storage_slide_file,
            write_json_atomic=write_json_atomic,
            handle_step_navigation=handle_step_navigation,
            sync_project_background_color=sync_project_background_color,
            write_project_log=write_project_log,
            apply_storyboard_background=apply_storyboard_background,
            repo_root=Path(REPO_ROOT),
            python_executable=sys.executable,
            build_timeout_sec=STEP5_REVEAL_BUILD_TIMEOUT_SEC,
        )
    )
    configure_mask_preview_dependencies(
        MaskPreviewDependencies(
            reveal_lock_for=reveal_lock_for,
            sync_project_background_color=sync_project_background_color,
            current_slide_file_or_404=current_slide_file_or_404,
            project_run_dir_or_500=project_run_dir_or_500,
            read_json_file=read_json_file,
            apply_storyboard_background=apply_storyboard_background,
            compose_preview_image=compose_preview_image,
            repo_root=Path(REPO_ROOT),
            python_executable=sys.executable,
            build_timeout_sec=STEP5_REVEAL_BUILD_TIMEOUT_SEC,
        )
    )
    app.include_router(mask_editor_router)
except Exception as exc:
    logger.exception(
        "Explicit Mask editor route registration failed: %s",
        exc,
    )
    raise

# Narration and TTS routes are source-owned by dedicated services.
try:
    from image_batch_service import recover_interrupted as recover_image_batch_jobs
    from image_workflow_routes import router as image_workflow_router
    from image_workflow_service import (
        ImageWorkflowDependencies,
        configure_image_workflow_dependencies,
    )

    configure_image_workflow_dependencies(
        ImageWorkflowDependencies(
            all_current_slide_images_exist=all_current_slide_images_exist,
            current_slide_file_or_404=current_slide_file_or_404,
            extract_image_bytes_from_response=extract_image_bytes_from_response,
            generate_image_response=generate_image_response,
            get_openai_client=get_openai_client,
            handle_step_navigation=handle_step_navigation,
            mark_slide_image_changed=mark_slide_image_changed,
            process_and_save_image=process_and_save_image,
            read_current_slide_ids_or_404=read_current_slide_ids_or_404,
            read_json_file=read_json_file,
            refresh_reveal_semantic_blocks=refresh_reveal_semantic_blocks,
            reveal_lock_for=reveal_lock_for,
            sync_reveal_manifest_to_contract=sync_reveal_manifest_to_contract,
            write_project_log=write_project_log,
            resolve_model_connection=resolve_model_connection,
            get_credential=get_credential,
        )
    )
    startup_steps.append(recover_image_batch_jobs)
    app.include_router(image_workflow_router)
except Exception as exc:
    logger.exception(
        "Explicit image workflow route registration failed: %s",
        exc,
    )
    raise

try:
    from ip_character_routes import router as ip_character_router

    app.include_router(ip_character_router)
except Exception as exc:
    logger.exception(
        "IP character route registration failed: %s",
        exc,
    )
    raise

try:
    from global_image_style_routes import (
        router as global_image_style_router,
    )
    from global_image_style_service import (
        GlobalImageStyleDependencies,
        configure_global_image_style_dependencies,
    )

    configure_global_image_style_dependencies(
        GlobalImageStyleDependencies(
            is_seedream_image_model=is_seedream_image_model,
            normalized_template_name=normalized_template_name,
            open_validated_image=open_validated_image,
            read_json_file=read_json_file,
            template_timestamp=template_timestamp,
        )
    )
    app.include_router(global_image_style_router)
except Exception as exc:
    logger.exception(
        "Explicit global image-style route registration failed: %s",
        exc,
    )
    raise

try:
    from project_routes import router as project_router
    from course_routes import router as course_router
    from project_service import ProjectDependencies, configure_project_service
    from database import SessionLocal as ProjectSessionLocal

    configure_project_service(
        ProjectDependencies(
            runs_root=Path(RUNS_DIR),
            project_audio_confirmed=project_audio_confirmed,
            resolve_creation_config=(
                lambda package_id, version, overrides: resolve_creation_config(
                    package_id,
                    version=version,
                    overrides=overrides,
                )
            ),
            get_default_creation_config=get_default_creation_config,
            write_json_atomic=write_json_atomic,
            materialize_image_style=materialize_project_image_style,
            session_factory=ProjectSessionLocal,
        )
    )
    app.include_router(project_router)
    app.include_router(course_router)
except Exception as exc:
    logger.exception(
        "Explicit project route registration failed: %s",
        exc,
    )
    raise

try:
    from visual_settings_routes import (
        router as visual_settings_router,
    )

    configure_visual_settings_service(
        VisualSettingsDependencies(
            read_contract_slide_ids=read_contract_slide_ids,
            reveal_lock_for=reveal_lock_for,
            write_json_atomic=write_json_atomic,
            style_reference_dir=Path(STYLE_REFERENCE_DIR),
            style_reference_template=(
                STYLE_REFERENCE_FILES["template"]
            ),
        )
    )
    app.include_router(visual_settings_router)
except Exception as exc:
    logger.exception(
        "Explicit visual settings route registration failed: %s",
        exc,
    )
    raise

try:
    from annotation_runtime import configure_annotation_runtime

    annotation_job_store = configure_annotation_runtime(app, write_json_atomic, read_json_file, reveal_lock_for)
    startup_steps.append(annotation_job_store.interrupt_orphaned)
except Exception as exc:
    logger.exception(
        "Explicit annotation route registration failed: %s",
        exc,
    )
    raise

from narration_service import (
    annotate_step6_narration,
    get_step6_result,
    init_step6_narration,
    repair_step6_result,
    update_step6_result,
)
from tts_service import (
    confirm_tts_exclusive,
    synthesize_tts_exclusive,
)

try:
    from narration_routes import router as narration_router
    from narration_service import (
        NarrationDependencies,
        configure_narration_dependencies,
    )
    from tts_routes import router as tts_router
    from tts_service import (
        TtsDependencies,
        configure_tts_dependencies,
    )

    configure_narration_dependencies(
        NarrationDependencies(
            beat_tts_text=beat_tts_text,
            clean_json_markdown=clean_json_markdown,
            clean_tts_text=clean_tts_text,
            ensure_minimax_delivery_markup=(
                ensure_minimax_delivery_markup
            ),
            get_openai_client=get_openai_client,
            handle_step_navigation=handle_step_navigation,
            normalize_minimax_tts_markup=(
                normalize_minimax_tts_markup
            ),
            parse_int_setting=parse_int_setting,
            parse_json_or_repair_with_llm=(
                parse_json_or_repair_with_llm
            ),
            persist_narration_beats=persist_narration_beats,
            prepare_narration_payload=prepare_narration_payload,
            read_contract_slide_ids=read_contract_slide_ids,
            read_json_file=read_json_file,
            sync_narration_beats_to_contract=(
                sync_narration_beats_to_contract
            ),
            tts_markup_re=TTS_MARKUP_RE,
            resolve_model_connection=resolve_model_connection,
            get_credential=get_credential,
        )
    )
    configure_tts_dependencies(
        TtsDependencies(
            audio_confirmation_path=audio_confirmation_path,
            configured_tts_api_key=configured_tts_api_key,
            configured_tts_secret_key=configured_tts_secret_key,
            current_slide_file_or_404=current_slide_file_or_404,
            ensure_slide_tts_text_file=ensure_slide_tts_text_file,
            first_non_empty=first_non_empty,
            get_setting=get_setting,
            handle_step_navigation=handle_step_navigation,
            mark_step_retry_needed=mark_step_retry_needed,
            normalize_tts_provider=normalize_tts_provider,
            project_audio_confirmed=project_audio_confirmed,
            provider_tts_command=provider_tts_command,
            provider_tts_environment=provider_tts_environment,
            read_current_slide_ids_or_404=(
                read_current_slide_ids_or_404
            ),
            remove_tts_artifacts=remove_tts_artifacts,
            rewrite_audio_timeline_by_beats=(
                rewrite_audio_timeline_by_beats
            ),
            # TTS 子进程可能生成孙进程，超时必须杀整棵进程树，避免残留与管道死锁。
            run_subprocess_bounded=run_subprocess_killable,
            run_tts_command_with_retries=(
                run_tts_command_with_retries
            ),
            slide_tts_artifact_paths=slide_tts_artifact_paths,
            slide_tts_artifact_status=slide_tts_artifact_status,
            sync_narration_beats_to_contract=(
                sync_narration_beats_to_contract
            ),
            tts_provider_defaults=tts_provider_defaults,
            write_project_log=write_project_log,
            provider_defaults=TTS_PROVIDER_DEFAULTS,
            reveal_visual_lead_sec=REVEAL_VISUAL_LEAD_SEC,
            bind_timeout_sec=STEP7_BIND_TIMEOUT_SEC,
            resolve_model_connection=resolve_model_connection,
            get_credential=get_credential,
        )
    )
    from database import SessionLocal as TtsAsyncSessionLocal
    import tts_service as tts_service_module
    from tts_service import (
        TtsAsyncDependencies, configure_tts_async_service,
    )

    # 持久化 TTS 合成后台任务：重启恢复 running→interrupted、queued→重新排队；进程级并发 1-4。
    tts_async_dependencies = TtsAsyncDependencies(
        session_factory=TtsAsyncSessionLocal,
        synthesize=tts_service_module.synthesize_tts_resumable,
    )
    configure_tts_async_service(tts_async_dependencies, recover_jobs=False)
    startup_steps.append(partial(
        run_configured_recovery, configure_tts_async_service,
        tts_async_dependencies, ("tts_job_workers", 4), "max_workers",
    ))
    app.include_router(narration_router)
    app.include_router(tts_router)
except Exception as exc:
    logger.exception("Explicit narration/TTS route registration failed: %s", exc)
    raise

try:
    from storyboard_service import (
        StoryboardDependencies,
        configure_storyboard_dependencies,
    )
    from storyboard_routes import router as storyboard_router

    configure_storyboard_dependencies(
        StoryboardDependencies(
            clean_json_markdown=clean_json_markdown,
            contract_slide_ids_from_payload=(
                contract_slide_ids_from_payload
            ),
            get_openai_client=get_openai_client,
            handle_step_navigation=handle_step_navigation,
            invalidate_after_upstream_edit=(
                invalidate_after_upstream_edit
            ),
            is_timeout_exception=is_timeout_exception,
            mark_step_retry_needed=mark_step_retry_needed,
            narration_dedupe_key=narration_dedupe_key,
            normalize_visual_contract=normalize_visual_contract,
            normalized_template_name=normalized_template_name,
            parse_int_setting=parse_int_setting,
            parse_json_or_repair_with_llm=(
                parse_json_or_repair_with_llm
            ),
            parse_range_text=parse_range_text,
            read_json_file=read_json_file,
            read_project_article_source=read_project_article_source,
            sync_narration_beats_to_contract=(
                sync_narration_beats_to_contract
            ),
            sync_narration_sources_from_contract=(
                sync_narration_sources_from_contract
            ),
            sync_reveal_manifest_to_contract=(
                sync_reveal_manifest_to_contract
            ),
            template_timestamp=template_timestamp,
            write_project_log=write_project_log,
            ai_knowledge_script_extension=(
                AI_KNOWLEDGE_STEP2_SCRIPT_EXTENSION
            ),
            legacy_prompt_hashes=LEGACY_STEP2_PROMPT_HASHES,
            legacy_interview_script_prompt_hash=(
                LEGACY_INTERVIEW_SCRIPT_PROMPT_HASH
            ),
            resolve_model_connection=resolve_model_connection,
            get_credential=get_credential,
        )
    )
    app.include_router(storyboard_router)
except Exception as exc:
    logger.exception(
        "Explicit storyboard route registration failed: %s",
        exc,
    )
    raise

# Step 8 video rendering is source-owned by video_render_service.py and video_routes.py.


static_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "static"))

try:
    from database import SessionLocal as VideoSessionLocal
    from remotion_runner import (
        RemotionRunner,
        RemotionRunnerDependencies,
    )
    from video_artifact_service import (
        VideoArtifactDependencies,
        VideoArtifactService,
    )
    from video_contracts import VideoRenderConfig
    from video_render_service import (
        VideoRenderDependencies,
        configure_video_render_service,
        get_video_render_service,
    )
    from video_routes import router as video_router

    video_render_config = VideoRenderConfig(
        repo_root=Path(REPO_ROOT),
        runs_root=Path(RUNS_DIR),
        pipeline_version=REVEAL_PIPELINE_VERSION,
        reveal_visual_lead_sec=REVEAL_VISUAL_LEAD_SEC,
        bind_timeout_sec=STEP7_BIND_TIMEOUT_SEC,
        build_props_timeout_sec=STEP8_BUILD_PROPS_TIMEOUT_SEC,
        npm_install_timeout_sec=STEP8_NPM_INSTALL_TIMEOUT_SEC,
        render_timeout_sec=STEP8_RENDER_TIMEOUT_SEC,
        color_process_timeout_sec=STEP8_COLOR_PROCESS_TIMEOUT_SEC,
        render_acceleration=os.environ.get("PPT_STUDIO_RENDER_ACCELERATION", "auto"),
    )
    video_artifact_service = VideoArtifactService(
        VideoArtifactDependencies(
            runs_root=video_render_config.runs_root,
            pipeline_version=video_render_config.pipeline_version,
            render_timeout_sec=video_render_config.render_timeout_sec,
            read_visual_settings=read_project_visual_settings,
            normalize_color=normalize_hex_color,
            normalize_subtitle_style=normalize_subtitle_style,
            resolve_media_tool=lambda name: shared_resolve_media_tool(
                name,
                repo_root=Path(REPO_ROOT),
            ),
        )
    )
    remotion_runner = RemotionRunner(
        RemotionRunnerDependencies(
            config=video_render_config,
            build_reveal_assets=build_current_reveal_assets,
            write_project_log=write_project_log,
            # Remotion 渲染（npx -> node -> ffmpeg）是典型多层进程树，
            # 超时必须杀掉整棵进程树，避免孙进程残留与管道死锁。
            run_subprocess_bounded=run_subprocess_killable,
            resolve_media_tool=lambda name: shared_resolve_media_tool(
                name,
                repo_root=Path(REPO_ROOT),
            ),
        )
    )
    # 跨项目渲染并发上限（1-3）：多余提交保留为持久 queued 任务排队。
    video_render_dependencies = VideoRenderDependencies(
        session_factory=VideoSessionLocal,
        artifact_service=video_artifact_service,
        remotion_runner=remotion_runner,
        config=video_render_config,
    )
    video_render_service = configure_video_render_service(video_render_dependencies, recover_jobs=False)
    startup_steps.append(partial(
        run_configured_recovery, configure_video_render_service,
        video_render_dependencies, ("max_concurrent_renders", 3), "max_concurrent_renders",
    ))
    app.include_router(video_router)
except Exception as exc:
    logger.exception("Explicit video render route registration failed: %s", exc)
    raise

try:
    from subtitle_export_routes import router as subtitle_export_router

    app.include_router(subtitle_export_router)
except Exception as exc:
    logger.exception("Explicit subtitle export route registration failed: %s", exc)
    raise

try:
    from database import SessionLocal as OneClickSessionLocal
    from comfyui_backend import inspect_tts_preflight
    from one_click_orchestrator import (
        OneClickDependencies,
        configure_one_click_dependencies,
    )
    from one_click_routes import router as one_click_router
    from pipeline_services import (
        ImagePipelineOperations,
        MaskPipelineOperations,
        MediaPipelineOperations,
        NarrationPipelineOperations,
        PipelineOperations,
        ProjectPipelineServices,
        StoryboardPipelineOperations,
        configure_pipeline_service_factory,
    )

    pipeline_operations = PipelineOperations(
        storyboard=StoryboardPipelineOperations(
            script_plan=execute_step2_script_plan,
            visual_plan=execute_step2_visual_plan,
            compose_contract=compose_step2_visual_contract,
        ),
        images=ImagePipelineOperations(
            slide_prompts=get_slide_prompts,
            generate_slide_image=generate_slide_image,
            confirm_images=confirm_images,
            finalize_images=finalize_generated_images,
        ),
        mask=MaskPipelineOperations(
            get_result=get_step5_result,
            repair_result=repair_step5_result,
            update_result=update_step5_result,
        ),
        narration=NarrationPipelineOperations(
            get_result=get_step6_result,
            repair_result=repair_step6_result,
            initialize=init_step6_narration,
            annotate=annotate_step6_narration,
            update_result=update_step6_result,
        ),
        media=MediaPipelineOperations(
            synthesize_audio=synthesize_tts_exclusive,
            confirm_audio=confirm_tts_exclusive,
            render_video=lambda project_id, db: get_video_render_service().start_render(db, project_id),
            render_video_status=lambda project_id, db, task_id=None: (
                get_video_render_service().render_status(
                    db,
                    project_id,
                    task_id=task_id,
                )
            ),
        ),
    )

    pipeline_factory = partial(ProjectPipelineServices, pipeline_operations)
    configure_one_click_dependencies(
        OneClickDependencies(
            session_factory=OneClickSessionLocal,
            project_model=Project,
            get_setting=get_setting,
            resolve_media_tool=lambda name: shared_resolve_media_tool(
                name,
                repo_root=Path(REPO_ROOT),
            ),
            repo_root=Path(REPO_ROOT),
            read_project_article_source=read_project_article_source,
            write_project_log=write_project_log,
            inspect_tts_preflight=inspect_tts_preflight,
            pipeline_service_factory=pipeline_factory,
        )
    )
    configure_pipeline_service_factory(pipeline_factory)
    app.include_router(one_click_router)
except Exception as exc:
    logger.exception("Explicit one-click route registration failed: %s", exc)
    raise

try:
    from diagnostics_routes import router as diagnostics_router

    app.include_router(diagnostics_router)
    from generation_control_routes import router as generation_control_router
    app.include_router(generation_control_router)
except Exception as exc:
    logger.exception("Explicit diagnostics route registration failed: %s", exc)
    raise

try:
    from storyboard_background import router as storyboard_background_router

    app.include_router(storyboard_background_router)
except Exception as exc:
    logger.exception("Explicit storyboard background route registration failed: %s", exc)
    raise

try:
    from agent_api import router as agent_api_router, register_agent_error_handlers
    from agent_api.auth import AgentAuthMiddleware
    from agent_api.request_limits import AgentInputLimitMiddleware
    from agent_api.rate_limit import AgentRateLimitMiddleware
    from agent_api.rate_limit_store import get_rate_limit_store
    from agent_api.request_tracing import AgentRequestTracingMiddleware

    app.add_middleware(AgentInputLimitMiddleware)
    app.add_middleware(
        AgentRateLimitMiddleware,
        persistent_store=get_rate_limit_store(initialize=False),
        trust_proxy_headers=os.environ.get("PPT_AGENT_TRUST_PROXY_HEADERS", "") == "1",
    )
    app.add_middleware(AgentRequestTracingMiddleware)
    app.add_middleware(AgentAuthMiddleware)
    app.include_router(agent_api_router)
    register_agent_error_handlers(app)
    from database import SessionLocal as IdempotencySessionLocal
    from agent_idempotency_service import (
        AgentIdempotencyDependencies,
        configure_idempotency_service,
    )
    configure_idempotency_service(
        AgentIdempotencyDependencies(session_factory=IdempotencySessionLocal)
    )
except Exception as exc:
    logger.exception("Agent API v1 route registration failed: %s", exc)
    raise

try:
    from project_style_context import (
        ProjectStyleDependencies,
        configure_project_style_context,
    )
    from project_style_routes import router as project_style_router

    configure_project_style_context(
        ProjectStyleDependencies(
            get_setting=get_setting,
            update_settings=update_settings,
            get_openai_client=get_openai_client,
            generate_image_response=generate_image_response,
            extract_image_bytes_from_response=extract_image_bytes_from_response,
            process_and_save_image=process_and_save_image,
            write_project_log=write_project_log,
            build_image_style_prompt=build_image_style_prompt,
            read_style_tokens_data=read_style_tokens_data,
            compose_step3_single_slide_prompt=compose_step3_single_slide_prompt,
            read_step3_image_system_content=read_step3_image_system_content,
            compact_slide_element_lines=compact_slide_element_lines,
            is_seedream_image_model=is_seedream_image_model,
            http_exception=HTTPException,
            image_class=Image,
            data_dir=Path(DATA_DIR),
            repo_root=Path(REPO_ROOT),
            handdrawn_style_tokens_path=Path(HANDDRAWN_STYLE_TOKENS_PATH),
        )
    )
    app.include_router(project_style_router)
except Exception as exc:
    logger.exception("Explicit project style route registration failed: %s", exc)
    raise

try:
    from database import SessionLocal as PptxSessionLocal
    from pptx_routes import router as pptx_router
    from pptx_service import PptxServiceDependencies, configure_pptx_export_service

    pptx_export_service = configure_pptx_export_service(
        PptxServiceDependencies(session_factory=PptxSessionLocal, runs_root=Path(RUNS_DIR)),
        recover_jobs=False,
    )
    startup_steps.append(pptx_export_service.recover_jobs)
    app.include_router(pptx_router)
except Exception as exc:
    logger.exception("Explicit PPTX export route registration failed: %s", exc)
    raise

try:
    from ai_mask_routes import router as ai_mask_router
    from ai_mask_semantic_matcher import semantic_vision_matcher
    from ai_mask_service import AiMaskDependencies, configure_ai_mask_task_service

    configure_ai_mask_task_service(
        AiMaskDependencies(
            get_setting=get_setting,
            get_openai_client=get_openai_client,
            reveal_lock_for=reveal_lock_for,
            write_project_log=write_project_log,
            read_style_tokens_data=read_style_tokens_data,
            step2_llm_vendor_options=step2_llm_vendor_options,
            clean_json_markdown=clean_json_markdown,
            is_timeout_exception=is_timeout_exception,
            vision_matcher=semantic_vision_matcher,
            logger=logger,
        )
    )
    app.include_router(ai_mask_router)
except Exception as exc:
    logger.exception("Explicit AI Mask route registration failed: %s", exc)
    raise

try:
    from digital_human_routes import router as digital_human_router

    app.include_router(digital_human_router)
except Exception as exc:
    logger.exception("Digital human route registration failed: %s", exc)
    raise

# 挂载静态资源
app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

install_lifecycle(app, tuple(startup_steps))
