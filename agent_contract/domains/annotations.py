"""Agent annotation-domain declarations: visible Step 6 勾画标注."""

from __future__ import annotations

from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from agent_contract.registry import AgentCapability, CapabilityStatus
from agent_contract.operations import AnnotationBatchOutcome
from agent_contract.domains.freeform import FreeFormRequest


class AnnotationPromptsRequest(BaseModel):
    payload: Dict[str, Any] = Field(..., description="标注 Prompt 设置；由 annotation_service 校验")


class AnnotationPromptsGetRequest(BaseModel):
    slide_id: Optional[str] = Field(None, description="可选页面过滤")


class AnnotationEditorInkRequest(BaseModel):
    revision: int = Field(..., ge=0, description="当前页面 revision；过期 revision 拒绝读取")


class NarrationWordCue(BaseModel):
    text: str
    range: tuple[int, int] = Field(description="原讲稿语块内的 Unicode 码点区间 [start, end)，不拆分多字词")
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)


class NarrationCue(BaseModel):
    beat_id: str
    text: str
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)
    timing_source: Literal["word_alignment_measured", "provider_sentence_timestamps"]
    words: list[NarrationWordCue] = Field(description="仅含可作为讲稿锚点的实测词，未测字词不可插值")


class AnnotationSlideResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    slide_id: str
    revision: int
    audio_hash: str | None = Field(None, description="本页 voice.mp3 的 SHA-256；无音频时为 null")
    narration_cues: list[NarrationCue] = Field(
        default_factory=list, description="可核验的旁白语块；所有时间以本页音频零点为准，不包含 audio_start_sec")


class AnnotationJobResult(AnnotationBatchOutcome):
    model_config = ConfigDict(extra="allow")

    job_id: str
    job_type: str
    status: str = Field(description="执行状态；不要用 succeeded 推断每页成功")
    result: dict[str, Any] | None = Field(None, description="逐页结果或预览产物")


class AnnotationSummaryResult(BaseModel):
    settings: dict[str, Any]
    slides: list[dict[str, Any]]
    module_state: str
    readiness: dict[str, Any] = Field(description="can_render/阻塞页面；一键处理额外提供 auto_scope")


CAPABILITIES = [
    AgentCapability(
        id="annotation.summary.get", version="1.1", behavior_version="7",
        status=CapabilityStatus.stable,
        description="Read project annotation settings and per-slide counters, including slides[].counts.batch_eligible_draft, slides[].counts.manual_draft, slides[].plan_review_issues for unresolved suggestions without ink and counts of AI drafts omitted from an eligible confirmed-only export.",
        request_model=BaseModel, response_model=AnnotationSummaryResult,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations",
        mcp_tool_name="ppt_annotation_summary_get", cli_command="annotation summary",
        service_ref="annotation_service.AnnotationService.get_summary",
    ),
    AgentCapability(
        id="annotation.settings.update", version="1.1", behavior_version="3",
        status=CapabilityStatus.stable,
        description="Update annotation settings with expected_revision. Explicit opt-out (decision=no_annotations) wins over package automation while preserving drafts; defaults-only updates (such as emphasis) keep decision=none and are not treated as an opt-out.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/settings",
        mcp_tool_name="ppt_annotation_settings_update", cli_command="annotation settings --set",
        service_ref="annotation_service.AnnotationService.update_settings",
    ),
    AgentCapability(
        id="annotation.slide.get", version="1.2", behavior_version="6",
        status=CapabilityStatus.stable,
        description="Read revision, verified narration cues and unresolved planning issues in ai_suggestion_snapshot.review_issues. Drafts may require review because of numeric, targeting, or stale input checks. Newly fitted AI marks may include geometry_mode.",
        request_model=BaseModel, response_model=AnnotationSlideResult,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}",
        mcp_tool_name="ppt_annotation_slide_get", cli_command="annotation slide",
        service_ref="annotation_service.AnnotationService.get_slide",
    ),
    AgentCapability(
        id="annotation.slide.patch", version="1.2", behavior_version="6",
        status=CapabilityStatus.stable,
        description=(
            "Apply an annotation patch with revision-conflict handling. An explicit manual audio interval sets "
            "timing.manual_start_sec and optional timing.manual_end_sec together, with draw_duration_sec equal to "
            "their difference and hold_mode=slide_end (no offset or exit). Repositioning after an image change requires current expected_image_hash on the update operation."
        ),
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="PATCH", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}",
        mcp_tool_name="ppt_annotation_slide_patch", cli_command="annotation slide --patch",
        service_ref="annotation_service.AnnotationService.patch_slide",
    ),
    AgentCapability(
        id="annotation.text_layout.get", version="1.1", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Read one slide's OCR text layout used for annotation anchoring.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/text-layout",
        mcp_tool_name="ppt_annotation_text_layout_get", cli_command="annotation text-layout",
        service_ref="annotation_service.AnnotationService.get_text_layout",
    ),
    AgentCapability(
        id="annotation.text_layout.patch", version="1.2", behavior_version="4",
        status=CapabilityStatus.stable,
        description="Patch one slide's text layout; index units follow annotations_core conventions.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="PATCH", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/text-layout",
        mcp_tool_name="ppt_annotation_text_layout_patch", cli_command="annotation text-layout --patch",
        service_ref="annotation_service.AnnotationService.patch_text_layout",
    ),
    AgentCapability(
        id="annotation.prompts.get", version="1.1", behavior_version="4",
        status=CapabilityStatus.stable,
        description="Read annotation prompts with an optional slide filter.",
        request_model=AnnotationPromptsGetRequest, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/prompts",
        mcp_tool_name="ppt_annotation_prompts_get", cli_command="annotation prompts",
        service_ref="annotation_service.AnnotationService.get_prompts",
    ),
    AgentCapability(
        id="annotation.prompts.update", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Update annotation prompts.",
        request_model=AnnotationPromptsRequest, response_model=BaseModel,
        agent_api_method="PUT", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/prompts",
        mcp_tool_name="ppt_annotation_prompts_update", cli_command="annotation prompts --set",
        service_ref="annotation_service.AnnotationService.put_prompts",
    ),
    AgentCapability(
        id="annotation.slide.prepare", version="1.3", behavior_version="10",
        status=CapabilityStatus.stable,
        description="Prepare one slide without modifying confirmed audio. Eligible mixed pages preview the confirmed subset by default; include_ai_drafts requests editor proofing. Stale targets return structured reasons.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/prepare",
        mcp_tool_name="ppt_annotation_slide_prepare", cli_command="annotation prepare",
        service_ref="annotation_service.AnnotationService.prepare_slide",
    ),
    AgentCapability(
        id="annotation.slide.confirm", version="1.4", behavior_version="11",
        status=CapabilityStatus.stable,
        description="Confirm annotations against current revision, image and preview inputs. Missing, ambiguous or stale AI drafts cannot be automatically accepted; manual review remains explicit.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/confirm",
        mcp_tool_name="ppt_annotation_slide_confirm", cli_command="annotation confirm",
        service_ref="annotation_service.AnnotationService.confirm_slide",
    ),
    AgentCapability(
        id="annotation.jobs.submit", version="1.4", behavior_version="15",
        status=CapabilityStatus.stable,
        description=(
            "Submit an OCR, planning, alignment, or annotation prepare job. Omitting slide_ids selects the project; "
            "planning prioritizes teaching points, uses exact decimal and strict clock-period equivalence checks, and does not flag normal density trimming for review; "
            "alignment normalizes percentages, decimals, currencies, clock times, years, and unit symbols safely for Qwen tokenization and batches multi-slide alignment in one isolated worker load. "
            "Explicit scopes must be nonempty and unique. Replaying request_key requires the same body; "
            "a changed body returns 409. Submit only failed pages with a new key after inspection; resolve ambiguous targets separately. Preview accepts include_ai_drafts for editor proofing."
        ),
        request_model=FreeFormRequest, response_model=AnnotationJobResult,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/jobs",
        mcp_tool_name="ppt_annotation_jobs_submit", cli_command="annotation submit",
        service_ref="annotation_service.AnnotationService.submit_job",
        long_running=True,
    ),
    AgentCapability(
        id="annotation.jobs.get", version="1.1", behavior_version="7",
        status=CapabilityStatus.stable,
        description="Read one scoped job. Check outcome and page_outcomes; retry_slide_ids and review_slide_ids distinguish failed work from unresolved suggestions that need review.",
        request_model=BaseModel, response_model=AnnotationJobResult,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/jobs/{job_id}",
        mcp_tool_name="ppt_annotation_jobs_get", cli_command="annotation job",
        service_ref="annotation_service.AnnotationService.get_job",
    ),
    AgentCapability(
        id="annotation.jobs.cancel", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Request cancellation of one annotation job at a safe boundary.",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/jobs/{job_id}/cancel",
        mcp_tool_name="ppt_annotation_jobs_cancel", cli_command="annotation cancel",
        service_ref="annotation_service.AnnotationService.cancel_job",
    ),
    AgentCapability(
        id="annotation.preview.export", version="1.3", behavior_version="11",
        status=CapabilityStatus.stable,
        description="Export a slide annotation preview using confirmed, validated ink only. Reuse the configured local render browser; an unavailable render environment returns 503 without fetching another browser. Returns a download token plus omitted draft count when nonzero.",
        request_model=FreeFormRequest, response_model=BaseModel,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/export-preview",
        mcp_tool_name="ppt_annotation_preview_export", cli_command="annotation export-preview",
        service_ref="annotation_service.AnnotationService.export_preview",
        long_running=True,
    ),
    AgentCapability(
        id="annotation.scene_asset.get", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Download one prepared scene asset as binary PNG content (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/scene-assets/{asset}",
        mcp_tool_name="ppt_annotation_scene_asset_get", cli_command="annotation scene-asset",
        service_ref="annotation_service.AnnotationService.preview_scene_asset",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="annotation.editor_ink.get", version="1.2", behavior_version="4",
        status=CapabilityStatus.stable,
        description="Download one editor ink stroke as binary PNG content (not a JSON tool result).",
        request_model=AnnotationEditorInkRequest, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/editor-inks/{annotation_id}/{stroke_index}",
        mcp_tool_name="ppt_annotation_editor_ink_get", cli_command="annotation editor-ink",
        service_ref="annotation_service.AnnotationService.annotation_editor_ink",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="annotation.ink.get", version="1.1", behavior_version="2",
        status=CapabilityStatus.stable,
        description="Download one rendered annotation ink frame as binary PNG content (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/inks/{build_id}/{annotation_id}/{stroke_index}/{frame_index}",
        mcp_tool_name="ppt_annotation_ink_get", cli_command="annotation ink",
        service_ref="annotation_service.AnnotationService.annotation_asset",
        transport="binary",
        mcp_enabled=False,
    ),
    AgentCapability(
        id="annotation.preview.download", version="1.0", behavior_version="1",
        status=CapabilityStatus.stable,
        description="Download one exported annotation preview MP4 by token as binary content (not a JSON tool result).",
        request_model=BaseModel, response_model=BaseModel,
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/annotations/slides/{slide_id}/export-previews/{token}",
        mcp_tool_name="ppt_annotation_preview_download", cli_command="annotation preview",
        service_ref="annotation_service preview_exports",
        transport="binary",
        mcp_enabled=False,
    ),
]
