"""Agent system adapters: global settings, config packages, credentials,
model connections and diagnostics."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import Response

from agent_contract.domains.freeform import FreeFormRequest
from agent_contract.domains.system import (
    CredentialsListRequest, CredentialUpdateRequest, ConnectionsListRequest, ConnectionsListResult,
)
from model_connection_models import (
    ModelConnectionCopy,
    ModelConnectionCreate,
    ModelConnectionStateUpdate,
    ModelConnectionUpdate,
)

import credential_store as credential_service
import diagnostics_routes
import model_connection_service as connection_service
import settings_service as settings_service
from config_portability_service import (
    export_full_config_with_secrets as _export_with_secrets,
    export_full_config_with_secrets_zip as _export_with_secrets_zip,
    import_config_bundle_bytes as _import_bundle_bytes,
    import_full_config as _import_full_config,
)
from settings_routes import (
    _config_import_limit,
    _config_zip_response,
    export_full_config,
    export_full_config_zip,
)
from app_security import verify_access_token
from diagnostics_routes import ErrorLogLimitQuery
from error_log_contract import ERROR_LOG_DEFAULT_LIMIT

router = APIRouter()


def _raise_agent_error(exc: Exception) -> None:
    """复用 Web 错误翻译器的服务异常映射，但产出类型化 AgentAPIError。

    历史实现直接抛 HTTPException，经边界处理器退化为 code=HTTP_ERROR，
    外部 Agent 无法按错误码编程化恢复（审查 2026-10-24 P1-4）。
    """
    from agent_api.domain_routes.common import raise_typed_http_error
    from fastapi import HTTPException
    from model_connection_routes import _raise_http_error

    try:
        _raise_http_error(exc)
    except HTTPException as http_exc:
        raise_typed_http_error(http_exc)


def _require_secret_confirmation(payload: dict[str, Any], request) -> None:
    from agent_api.domain_routes.common import agent_http_error

    if not verify_access_token(request):
        raise agent_http_error(401, "导出密钥需要有效的 PPT Studio access token。")
    if str((payload or {}).get("confirmation") or "") != "EXPORT_SECRETS":
        raise agent_http_error(400, "Explicit secret-export confirmation is required.")


@router.get("/settings")
def agent_get_settings() -> dict[str, Any]:
    return settings_service.mask_sensitive_settings(settings_service.get_settings(), force=True)


@router.put("/settings")
def agent_update_settings(payload: FreeFormRequest) -> dict[str, Any]:
    from settings_service import SettingsUpdate

    return settings_service.update_system_settings(SettingsUpdate(settings=payload.payload))


@router.get("/config/export")
def agent_export_config() -> dict[str, Any]:
    return export_full_config()


@router.get("/config/export-zip")
def agent_export_config_zip() -> Response:
    return export_full_config_zip()


@router.post("/config/export-with-secrets")
def agent_export_config_secrets(payload: FreeFormRequest, request: Request) -> dict[str, Any]:
    _require_secret_confirmation(payload.payload, request)
    return _export_with_secrets()


@router.post("/config/export-with-secrets-zip")
def agent_export_config_secrets_zip(payload: FreeFormRequest, request: Request) -> Response:
    _require_secret_confirmation(payload.payload, request)
    return _config_zip_response(_export_with_secrets_zip())


@router.post("/config/import")
def agent_import_config(payload: FreeFormRequest) -> dict[str, Any]:
    from agent_api.domain_routes.common import agent_http_error

    try:
        return _import_full_config(payload.payload)
    except ValueError as exc:
        raise agent_http_error(400, str(exc)) from exc


@router.post("/config/import-zip")
async def agent_import_config_zip(file: UploadFile = File(...)) -> dict[str, Any]:
    from agent_api.domain_routes.common import agent_http_error

    maximum = _config_import_limit()
    data = await file.read(maximum + 1)
    if len(data) > maximum:
        raise agent_http_error(413, "配置文件超过允许的大小")
    if not data:
        raise agent_http_error(400, "上传的配置包为空")
    try:
        return _import_bundle_bytes(data)
    except ValueError as exc:
        raise agent_http_error(400, str(exc)) from exc


@router.post("/settings/test-llm")
def agent_test_llm_connection(payload: FreeFormRequest) -> dict[str, Any]:
    from pydantic import ValidationError

    from agent_api.errors import ValidationFailedError
    from settings_service import TestLlmPayload

    # 历史缺陷（真实供应商演练 2026-10-24 发现）：直接把自由载荷 dict 传给
    # 期望 pydantic 模型的服务——llm/image 被 service 的 try 吞成静默
    # success=False，tts 在 try 外访问属性直接 500。与 Web 路由同构：先校验。
    try:
        model = TestLlmPayload.model_validate(payload.payload)
    except ValidationError as exc:
        raise ValidationFailedError("llm 连接测试参数不完整", details={
            "errors": exc.errors(include_input=False, include_context=False)}) from exc
    return settings_service.test_llm_connection(model)


@router.post("/settings/test-image")
def agent_test_image_connection(payload: FreeFormRequest) -> dict[str, Any]:
    from pydantic import ValidationError

    from agent_api.errors import ValidationFailedError
    from settings_service import TestImagePayload

    try:
        model = TestImagePayload.model_validate(payload.payload)
    except ValidationError as exc:
        raise ValidationFailedError("image 连接测试参数不完整", details={
            "errors": exc.errors(include_input=False, include_context=False)}) from exc
    return settings_service.test_image_connection(model)


@router.post("/settings/test-tts")
def agent_test_tts_connection(payload: FreeFormRequest) -> dict[str, Any]:
    from settings_service import TestTtsPayload

    return settings_service.test_tts_connection(TestTtsPayload.model_validate(payload.payload))


@router.get("/settings/comfyui-tts-workflow")
def agent_get_comfyui_tts_workflow() -> dict[str, Any]:
    import settings_routes as settings_module

    return settings_module.get_comfyui_tts_workflow()


@router.post("/settings/comfyui-tts-workflow")
async def agent_upload_comfyui_tts_workflow(file: UploadFile = File(...)) -> dict[str, Any]:
    import settings_routes as settings_module

    return await settings_module.upload_comfyui_tts_workflow(file=file)


@router.get("/credentials")
def agent_list_credentials(payload: Annotated[CredentialsListRequest, Query()]) -> dict[str, Any]:
    from credential_routes import _run

    return _run(
        lambda: {"credentials": credential_service.list_credentials(include_disabled=payload.include_disabled)}
    )


@router.post("/credentials")
def agent_create_credential(payload: FreeFormRequest) -> dict[str, Any]:
    from credential_routes import CredentialCreate, _run

    body = CredentialCreate.model_validate(payload.payload)
    return _run(lambda: {"credential": credential_service.create_credential(**body.model_dump())})


@router.put("/credentials")
def agent_update_credential(payload: CredentialUpdateRequest) -> dict[str, Any]:
    from credential_routes import CredentialUpdate, _run

    body = CredentialUpdate.model_validate(payload.payload)
    return _run(
        lambda: {
            "credential": credential_service.update_credential(
                payload.credential_ref, **body.model_dump(exclude_unset=True)
            )
        }
    )


@router.get("/model-connections")
def agent_list_model_connections(
    payload: Annotated[ConnectionsListRequest, Query()],
) -> ConnectionsListResult:
    try:
        rows = connection_service.list_model_connections(
            kind=payload.kind, include_archived=payload.include_archived,
        )
        return ConnectionsListResult(connections=rows)
    except Exception as exc:
        _raise_agent_error(exc)


@router.post("/model-connections")
def agent_create_model_connection(payload: FreeFormRequest) -> dict[str, Any]:

    body = ModelConnectionCreate.model_validate(payload.payload)
    try:
        return connection_service.create_model_connection(body)
    except Exception as exc:
        _raise_agent_error(exc)


@router.get("/model-connections/{connection_id}")
def agent_get_model_connection(connection_id: str) -> dict[str, Any]:

    try:
        return connection_service.get_model_connection(connection_id)
    except Exception as exc:
        _raise_agent_error(exc)


@router.put("/model-connections/{connection_id}")
def agent_update_model_connection(
    connection_id: str,
    payload: FreeFormRequest,
) -> dict[str, Any]:

    body = ModelConnectionUpdate.model_validate(payload.payload)
    try:
        return connection_service.update_model_connection(connection_id, body)
    except Exception as exc:
        _raise_agent_error(exc)


@router.post("/model-connections/{connection_id}/reference-audio")
async def agent_upload_model_reference_audio(
    connection_id: str,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    from model_connection_routes import upload_model_reference_audio

    return await upload_model_reference_audio(connection_id=connection_id, file=file)


@router.post("/model-connections/{connection_id}/copy")
def agent_copy_model_connection(connection_id: str, payload: FreeFormRequest) -> dict[str, Any]:

    body = ModelConnectionCopy.model_validate(payload.payload)
    try:
        return connection_service.copy_model_connection(connection_id, body)
    except Exception as exc:
        _raise_agent_error(exc)


@router.post("/model-connections/{connection_id}/test")
def agent_test_model_connection(connection_id: str) -> dict[str, Any]:
    """历史缺陷（真实供应商演练 2026-10-24 发现）：调用了不存在的
    ``connection_service.test_saved_model_connection``，恒 500。与 Web 路由
    model_connection_routes.test_saved_model_connection 同源：经
    model_connection_test_service.test_saved_connection（用存储密钥真实调用
    供应商）。"""
    from model_connection_test_service import test_saved_connection

    try:
        return test_saved_connection(connection_id)
    except Exception as exc:
        _raise_agent_error(exc)


@router.put("/model-connections/{connection_id}/state")
def agent_update_model_connection_state(
    connection_id: str,
    payload: FreeFormRequest,
) -> dict[str, Any]:

    body = ModelConnectionStateUpdate.model_validate(payload.payload)
    try:
        return connection_service.set_model_connection_state(connection_id, body)
    except Exception as exc:
        _raise_agent_error(exc)


@router.delete("/model-connections/{connection_id}")
def agent_delete_model_connection(connection_id: str) -> dict[str, Any]:

    try:
        return connection_service.delete_model_connection(connection_id)
    except Exception as exc:
        _raise_agent_error(exc)


@router.get("/runtime/diagnostics")
def agent_runtime_diagnostics(request: Request) -> dict[str, Any]:
    return diagnostics_routes.runtime_diagnostics(request)


@router.get("/diagnostics/generation-governor")
def agent_governor_snapshot() -> dict[str, Any]:
    return diagnostics_routes.generation_governor_snapshot()


@router.get("/error-log")
def agent_get_error_log(limit: ErrorLogLimitQuery = ERROR_LOG_DEFAULT_LIMIT) -> dict[str, Any]:
    return diagnostics_routes.get_error_log(limit=limit)


@router.get("/error-log/latest")
def agent_get_latest_error_log() -> Response:
    from diagnostics_routes import get_latest_error_log

    return get_latest_error_log()
