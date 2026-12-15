"""Agent image-domain declarations: Step 3 image workflow and generation requests."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field
from image_batch_contracts import ImageBatchLatest, ImageBatchRequest, ImageBatchStatus
from image_region_repair import ImageCandidateApplyPayload

from agent_contract.registry import AgentCapability, CapabilityStatus
from agent_contract.domains.freeform import FreeFormRequest, OptionalFreeFormRequest


class ImageGetRequest(BaseModel):
    variant: Literal["working", "original"] = Field(
        "working", description="Working slide PNG, or exact source bytes if they can be verified."
    )
    archive_id: str = Field("", description="Optional archive_id from image.recovery.list for this slide.")


class ImageUploadRequest(BaseModel):
    """Multipart fields only; this transport cannot be called with JSON."""

    slide_id: str
    file: bytes = Field(description="Image file. For reconfirm send the reviewed working PNG, unchanged.")
    disposition: Literal["keep", "cleanup", "reconfirm"] = "keep"
    expected_version: str = Field("", description="Version from image.change_preview.get; required for reconfirm.")


class ImageRegenerateRequest(BaseModel):
    slide_id: str
    instruction: str = Field("", description="修改指令，如'更有冲击力'")
    idempotency_key: Optional[str] = None


class ImageRegenerateResult(BaseModel):
    slide_id: str
    artifact_id: str = ""
    resource_uri: str = ""
    revision: int = 0
    message: str = ""


class ImageGenerateRequest(BaseModel):
    slide_id: str
    prompt: str
    preview: bool = False
    disposition: str = Field("keep", description="keep 或 cleanup")
    expected_version: str = Field("", description="CAS 页面版本；不匹配则拒绝")
    idempotency_key: Optional[str] = Field(
        None, description="网络未知结果时复用同一键重放原结果，不会重复付费生成"
    )


class ImageDeleteRequest(BaseModel):
    disposition: str = "keep"
    expected_version: str = ""


class ImageCandidateApplyRequest(BaseModel):
    payload: ImageCandidateApplyPayload


CAPABILITIES = [
    AgentCapability(
        id="image.batch.stop", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Stop dispatching pages for the specified batch while allowing in-flight pages to complete.",
        request_model=BaseModel, response_model=ImageBatchStatus,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/batch/{job_id}/stop",
        mcp_tool_name="ppt_image_batch_stop", cli_command="image batch-stop",
        service_ref="image_batch_service.stop",
    ),
    AgentCapability(
        id="image.batch.get", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Observe the latest image batch and its per-slide results after reconnecting.",
        request_model=BaseModel, response_model=ImageBatchLatest,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images/batch",
        mcp_tool_name="ppt_image_batch_get", cli_command="image batch-get",
        service_ref="image_batch_service.get_latest",
    ),
    AgentCapability(
        id="image.batch.submit", version="1.0", behavior_version="6",
        status=CapabilityStatus.stable,
        description="Queue missing images only by default. To redraw, review image.list and pass explicit slide_ids, replace_existing=true and expected_order_version from order_version. Previous images and associated work are archived; review Masks again. Replay the identical payload after an unknown result. Changed page or prompt inputs are rejected.",
        request_model=ImageBatchRequest, response_model=ImageBatchStatus,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/batch",
        mcp_tool_name="ppt_image_batch_submit", cli_command="image batch-submit",
        service_ref="image_batch_service.submit",
    ),
    AgentCapability(
        id="image.prompt_settings.get", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Read project Step 3 image-generation prompt settings. The default follows the bound creation package; an existing project override takes precedence.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/image-prompt-settings",
        mcp_tool_name="ppt_image_prompt_settings_get", cli_command="image prompt-settings",
        service_ref="image_workflow_service.get_step3_prompt_settings",
    ),
    AgentCapability(
        id="image.prompt_settings.update", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Update project Step 3 image-generation prompt settings. Restoring the effective package default clears the local override.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/projects/{project_id}/image-prompt-settings",
        mcp_tool_name="ppt_image_prompt_settings_update", cli_command="image prompt-settings --set",
        service_ref="image_workflow_service.update_step3_prompt_settings",
    ),
    AgentCapability(
        id="image.prompts.get", version="1.0", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Read the composed per-slide image-generation prompts. Composes the effective creation-package prompt or existing project override.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/image-prompts",
        mcp_tool_name="ppt_image_prompts_get", cli_command="image prompts",
        service_ref="image_workflow_service.get_slide_prompts",
    ),
    AgentCapability(
        id="image.generate", version="1.3", behavior_version="10",
        status=CapabilityStatus.stable,
        description="Generate one slide image synchronously through the generation governor; keeps source provenance, registers downstream invalidation, and does not automatically resubmit an unknown provider outcome. When no explicit prompt is supplied, use the effective creation-package prompt or existing project override.",
        request_model=ImageGenerateRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/generate",
        mcp_tool_name="ppt_image_generate", cli_command="image generate",
        service_ref="image_workflow_service.generate_slide_image",
        long_running=True,
    ),
    AgentCapability(
        id="image.upload", version="1.0", behavior_version="3",
        status=CapabilityStatus.stable,
        description=(
            "Upload an image via multipart/form-data. Stores source bytes and returns fitted_for_subtitles "
            "for a fitted working copy. An identical upload can adopt a legacy bitmap. For a storyboard-only "
            "mismatch, review the working PNG and current slide, then send that exact PNG with disposition="
            "reconfirm and expected_version from image.change_preview.get. This does not approve annotations "
            "or replace pixels. Missing version: 428; stale or different pixels: 409."
        ),
        request_model=ImageUploadRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/upload",
        mcp_tool_name="ppt_image_upload", cli_command="image upload",
        service_ref="image_workflow_service.upload_slide_image",
        transport="file_upload",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="image.change_preview.get", version="1.0", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Preview downstream impact, review_title and review_text. The version binds slide assets and the current storyboard.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images/{slide_id}/change-preview",
        mcp_tool_name="ppt_image_change_preview_get", cli_command="image change-preview",
        service_ref="image_workflow_service.get_slide_image_change_preview",
    ),
    AgentCapability(
        id="image.recovery.list", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="List history with archive_id. Current and archived original metadata (width, height, extension) is null when no verified source exists; never assume a processed PNG is the original.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images/{slide_id}/recovery",
        mcp_tool_name="ppt_image_recovery_list", cli_command="image recovery",
        service_ref="image_workflow_service.list_slide_image_recovery",
    ),
    AgentCapability(
        id="image.recovery.overlay", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Download one archived image overlay as binary content (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images/{slide_id}/recovery/{archive_id}/overlay",
        mcp_tool_name="ppt_image_recovery_overlay", cli_command="image recovery-overlay",
        service_ref="image_workflow_service.image_recovery_overlay",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="image.geometry.reuse", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Reuse saved element geometry from an archived image for one slide.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/{slide_id}/reuse-geometry",
        mcp_tool_name="ppt_image_geometry_reuse", cli_command="image reuse-geometry",
        service_ref="image_workflow_service.reuse_slide_image_geometry",
    ),
    AgentCapability(
        id="image.candidate.apply", version="1.1", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Apply a reviewed candidate with its candidate SHA-256 or preview version. Regional writes additionally require matching original SHA-256 and preserve pixels outside those regions.",
        request_model=ImageCandidateApplyRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/apply-candidate",
        mcp_tool_name="ppt_image_candidate_apply", cli_command="image apply-candidate",
        service_ref="image_workflow_service.apply_slide_candidate",
    ),
    AgentCapability(
        id="image.candidate.get", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Download the current slide candidate image as binary content (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images/{slide_id}/candidate",
        mcp_tool_name="ppt_image_candidate_get", cli_command="image candidate",
        service_ref="image_workflow_service.get_slide_candidate_file",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="image.download_all", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Download all slide images as a ZIP byte stream (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images/download",
        mcp_tool_name="ppt_image_download_all", cli_command="image download-all",
        service_ref="image_workflow_service.download_all_slide_images",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="image.delete_all", version="1.1", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Delete the exact set of current slide images from a versioned change preview; new/mismatched pages reject the whole operation. Recoverable originals are archived.",
        request_binding="body", request_model=OptionalFreeFormRequest, response_model=BaseModel,
        agent_api_method="DELETE", agent_api_path="/api/agent/v1/projects/{project_id}/images",
        mcp_tool_name="ppt_image_delete_all", cli_command="image delete-all",
        service_ref="image_workflow_service.delete_all_slide_images",
        destructive=True,
    ),
    AgentCapability(
        id="image.delete", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Delete one slide image (query: disposition, expected_version CAS) with downstream invalidation. Destructive and irreversible.",
        request_model=ImageDeleteRequest, response_model=BaseModel,
        agent_api_method="DELETE", agent_api_path="/api/agent/v1/projects/{project_id}/images/{slide_id}",
        mcp_tool_name="ppt_image_delete", cli_command="image delete",
        service_ref="image_workflow_service.delete_slide_image",
        destructive=True,
    ),
    AgentCapability(
        id="image.list", version="1.0", behavior_version="2",
        status=CapabilityStatus.stable,
        description="List slide image states, provenance and has_history. The order_version binds the storyboard and image assignments.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/images",
        mcp_tool_name="ppt_image_list", cli_command="image list",
        service_ref="image_workflow_service.get_all_images",
    ),
    AgentCapability(
        id="image.order.update", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Update the slide image ordering payload.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/projects/{project_id}/image-order",
        mcp_tool_name="ppt_image_order_update", cli_command="image order --set",
        service_ref="image_workflow_service.update_step3_image_order",
    ),
    AgentCapability(
        id="image.confirm", version="1.1", behavior_version="4",
        status=CapabilityStatus.stable,
        description="Validate and confirm Step 3 images. In full_frame mode also build or repair static scenes and timelines, preserving the current audio. In reveal mode finish mask.result.update with build_assets=true before TTS.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/images/confirm",
        mcp_tool_name="ppt_image_confirm", cli_command="image confirm",
        service_ref="image_workflow_service.confirm_images",
    ),
]
