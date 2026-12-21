"""Agent mask-domain declarations: AI Mask settings/annotation and the Step 5 editor."""

from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from agent_contract.registry import AgentCapability, CapabilityStatus
from agent_contract.domains.freeform import FreeFormRequest, OptionalFreeFormRequest


class MaskDraftUpdateRequest(BaseModel):
    payload: Dict[str, Any] = Field(..., description="完整 Step 5 Manifest，必须含当前全部页面")
    expected_manifest_sha256: str | None = Field(..., pattern=r"^[a-f0-9]{64}$",
        description="mask.result.get 返回的 manifest_sha256；过期写入返回 409")


class MaskResultUpdateRequest(MaskDraftUpdateRequest):
    build_assets: bool = Field(True, description="保存后是否重建 Reveal 产物")


class MaskAnnotateRequest(BaseModel):
    settings: Optional[Dict[str, Any]] = Field(None, description="本次 AI Mask 覆盖设置")
    slide_ids: Optional[list[str]] = Field(None, description="限定处理的页面；缺省为全部页面")
    expected_manifest_sha256: str | None = Field(None, description="可传 mask.result.get 返回的 manifest_sha256；清单已变更则返回 409，不启动模型")


class MaskPoint(BaseModel):
    x: int = Field(..., description="点的 x 像素坐标")
    y: int = Field(..., description="点的 y 像素坐标")


class MaskSmartSelectionRequest(BaseModel):
    positive: list[MaskPoint] = Field(default_factory=list, description="正点（前景），与 bbox/text_prompt 至少提供一项")
    negative: list[MaskPoint] = Field(default_factory=list, description="负点（背景），可选")
    bbox: Optional[list[int]] = Field(None, description="可选框选区域 [x1, y1, x2, y2] 像素坐标（SAM 3.1 原生支持）")
    text_prompt: str = Field("", description="可选概念提示词（SAM 3.1 开放词汇分割）")


CAPABILITIES = [
    AgentCapability(
        id="mask.settings.get", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Read the global AI Mask settings and migrated prompts.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/ai-mask/settings",
        mcp_tool_name="ppt_mask_settings_get", cli_command="mask settings",
        service_ref="ai_mask_config.ai_mask_config_payload",
    ),
    AgentCapability(
        id="mask.settings.update", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Update the global AI Mask settings; recognized legacy defaults migrate, genuine custom prompts are preserved.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/ai-mask/settings",
        mcp_tool_name="ppt_mask_settings_update", cli_command="mask settings --set",
        service_ref="ai_mask_config.save_ai_mask_settings",
    ),
    AgentCapability(
        id="mask.annotate", version="1.2", behavior_version="9",
        status=CapabilityStatus.stable,
        description="Run automatic AI Mask annotation for the project (detection, semantic matching, exact RLE masks), preserving human selections and locked groups. Use the project’s selected AI Mask vision connection, or legacy global settings when unbound. Reject broken bindings and stale supplied manifest revisions before model work. The creation-package prompt configures candidate matching only; the grounding protocol stays fixed.",
        request_model=MaskAnnotateRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/mask/annotate",
        mcp_tool_name="ppt_mask_annotate", cli_command="mask annotate",
        service_ref="ai_mask_service.AiMaskTaskService.annotate_project",
        long_running=True,
    ),
    AgentCapability(
        id="mask.semantic_blocks", version="1.1", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Read or normalize the Step 5 semantic blocks derived from the Reveal Manifest.",
        request_model=OptionalFreeFormRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/mask/semantic-blocks",
        mcp_tool_name="ppt_mask_semantic_blocks", cli_command="mask semantic-blocks",
        service_ref="mask_manifest_service.semantic_blocks_project",
    ),
    AgentCapability(
        id="mask.result.get", version="1.1", behavior_version="6",
        status=CapabilityStatus.stable,
        description="Read the stored Step 5 reveal manifest and its manifest_sha256 revision.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/mask",
        mcp_tool_name="ppt_mask_result_get", cli_command="mask show",
        service_ref="mask_manifest_service.get_step5_result",
    ),
    AgentCapability(
        id="mask.result.repair", version="1.1", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Explicitly repair the stored Step 5 manifest (stale groups, missing groups) instead of mutating on read.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/mask/repair",
        mcp_tool_name="ppt_mask_result_repair", cli_command="mask repair",
        service_ref="mask_manifest_service.repair_step5_result",
    ),
    AgentCapability(
        id="mask.draft.update", version="2.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Save a complete draft against its exact manifest revision. Effective changes stale the output, not audio.",
        request_model=MaskDraftUpdateRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/projects/{project_id}/mask/draft",
        mcp_tool_name="ppt_mask_draft_update", cli_command="mask draft --set",
        service_ref="mask_manifest_service.update_step5_draft",
    ),
    AgentCapability(
        id="mask.result.update", version="2.0", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Save the final Step 5 manifest against its exact revision; build_assets=true rebuilds Reveal assets before rendering.",
        request_model=MaskResultUpdateRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/projects/{project_id}/mask",
        mcp_tool_name="ppt_mask_result_update", cli_command="mask save",
        service_ref="mask_manifest_service.update_step5_result",
    ),
    AgentCapability(
        id="mask.preview.build", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Build the exact single-slide mask preview and its report.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/mask/previews/{slide_id}",
        mcp_tool_name="ppt_mask_preview_build", cli_command="mask preview-build",
        service_ref="mask_preview_service.build_step5_mask_preview",
    ),
    AgentCapability(
        id="mask.preview.get", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Download the current slide mask preview as binary PNG content (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/mask/previews/{slide_id}/content",
        mcp_tool_name="ppt_mask_preview_get", cli_command="mask preview",
        service_ref="mask_preview_service.get_step5_mask_preview_path",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="mask.slide_elements.get", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Read CPU-detected atomic foreground elements (bbox and exact row-run RLE) for a slide so clients can perform zero-GPU object-level Mask transfers.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET",
        agent_api_path="/api/agent/v1/projects/{project_id}/mask/slides/{slide_id}/elements",
        mcp_tool_name="ppt_mask_slide_elements_get", cli_command="mask elements",
        service_ref="mask_manifest_service.get_step5_slide_elements",
    ),
    AgentCapability(
        id="mask.smart_selection", version="1.1", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Generate an exact single-object mask from positive/negative points, optional bbox, and/or concept text prompt via SAM 3.1 / SAM 2 backend; returns 503 when no segmentation backend is available.",
        request_model=MaskSmartSelectionRequest, response_model=BaseModel,
        agent_api_method="POST",
        agent_api_path="/api/agent/v1/projects/{project_id}/mask/slides/{slide_id}/smart-selection",
        mcp_tool_name="ppt_mask_smart_selection", cli_command="mask smart-select",
        service_ref="ai_mask_segmentation_backend.run_smart_selection",
    ),
]
