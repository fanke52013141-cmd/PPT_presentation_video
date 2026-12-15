"""Agent digital_human request and response contracts."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from digital_human_contracts import (
    DigitalHumanMode,
    DigitalHumanShortVideoPolicy,
    DigitalHumanSyncMode,
)
from agent_contract.registry import AgentCapability, CapabilityStatus
from agent_contract.domains.freeform import FreeFormRequest, OptionalFreeFormRequest


class DigitalHumanCircle(BaseModel):
    """Presenter window circle: page position and relative size."""

    cx: float = Field(0.85, description="窗口圆心横向位置（0-1 页面比例）")
    cy: float = Field(0.76, description="窗口圆心纵向位置（0-1 页面比例）")
    r: float = Field(0.12, description="窗口半径（相对页面短边）")


class DigitalHumanVideoLayout(BaseModel):
    """Presenter video placement inside the window."""

    ox: float = Field(0.5, description="视频横向偏移")
    oy: float = Field(0.5, description="视频纵向偏移")
    zoom: float = Field(1.0, description="填满窗口后的放大倍数，生效范围 1–4")


class DigitalHumanConfigPatch(BaseModel):
    """Partial digital-human configuration patch (only supplied fields change).

    The service remains the source of truth for normalization and business
    validation; this schema makes the accepted fields, defaults and enum values
    discoverable before an Agent calls the capability.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: Optional[bool] = Field(
        None, description="是否启用数字人讲解；短视频/成品视频模式下同样需要开启才会合成",
    )
    mode: Optional[DigitalHumanMode] = Field(
        None,
        description="latentsync=实拍底片对口型；upload=直传成品视频",
    )
    upload_start_sec: Optional[float] = Field(
        None, ge=0, description="upload 模式从成品视频的第几秒开始取画面（默认 0）",
    )
    upload_short_video_policy: Optional[DigitalHumanShortVideoPolicy] = Field(
        None,
        description="upload 模式视频短于旁白时：reject=拒绝（默认），loop=循环",
    )
    shape: Optional[str] = Field(
        None,
        description="窗口形状 circle | rect；非法值由服务端归一为 circle（与 Web 一致）",
    )
    avatar_id: Optional[str] = Field(
        None, description="项目已上传并通过校验的讲师形象 ID",
    )
    sync_mode: Optional[DigitalHumanSyncMode] = Field(
        None, description="fast=12步，accurate=20步，detailed=30步且关闭加速（更慢）",
    )
    position: Optional[dict[str, Any]] = Field(
        None, description="讲师窗口位置覆盖（可选）",
    )
    border: Optional[dict[str, Any]] = Field(
        None, description="讲师窗口描边（可选，默认 width=2 color=#FFFFFF）",
    )
    circle: Optional[DigitalHumanCircle] = Field(
        None, description="圆形/矩形窗口位置与大小",
    )
    video: Optional[DigitalHumanVideoLayout] = Field(
        None, description="窗口内视频的偏移与缩放",
    )


class DigitalHumanConfigView(BaseModel):
    """Effective normalized digital-human configuration as stored."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    mode: DigitalHumanMode = DigitalHumanMode.latentsync
    upload_start_sec: float = 0.0
    upload_short_video_policy: str = "reject"
    shape: str = "circle"
    avatar_id: str = ""
    sync_mode: DigitalHumanSyncMode = DigitalHumanSyncMode.fast
    circle: DigitalHumanCircle = Field(default_factory=DigitalHumanCircle)
    video: DigitalHumanVideoLayout = Field(default_factory=DigitalHumanVideoLayout)
    position: Optional[dict[str, Any]] = None
    border: Optional[dict[str, Any]] = None




class DigitalHumanConfigUpdateRequest(BaseModel):
    """Validated Agent transport envelope for the project digital-human config."""

    config: DigitalHumanConfigPatch = Field(
        ...,
        description="数字人配置补丁；只提交需要修改的字段，未提交字段保持原值",
    )


class DigitalHumanOutputReadiness(BaseModel):
    enabled: bool = False
    ready: bool = True
    issues: list[str] = Field(default_factory=list)
    message: str | None = None
    duration_sec: float | None = Field(None, description="已上传视频的时长（秒）；未测得时为空")
    expected_duration_sec: float | None = Field(None, description="拒绝短视频时需要覆盖的课程时长（秒）")


class DigitalHumanConfigResult(BaseModel):
    config: DigitalHumanConfigView = Field(default_factory=DigitalHumanConfigView)
    slides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    audio_ready: dict[str, bool] = Field(default_factory=dict)
    audio_ready_count: int = 0
    audio_export_issue: str | None = Field(None, description="整段语音不可导出时的原因和修复建议")
    total_slides: int = 0
    upload_video_exists: bool = False
    output_readiness: DigitalHumanOutputReadiness | None = None


class DigitalHumanHealthResult(BaseModel):
    """Digital-human service health, including the portrait pipeline readiness."""

    available: bool = True
    model_ready: bool = Field(False, description="LatentSync 1.6 运行文件是否齐备")
    inference_backend: str = ""
    health: dict[str, Any] = Field(
        default_factory=dict, description="数字人服务返回的原始健康载荷",
    )
    error: str = Field("", description="服务不可用时的错误文本")


def _cap(**kwargs) -> AgentCapability:
    kwargs.setdefault("version", "1.0")
    kwargs.setdefault("behavior_version", "1")
    kwargs.setdefault("status", CapabilityStatus.stable)
    kwargs.setdefault("request_model", BaseModel)
    kwargs.setdefault("response_model", BaseModel)
    kwargs["mcp_tool_name"] = "ppt_" + kwargs["id"].replace(".", "_")
    kwargs.setdefault("destructive", False)
    kwargs.setdefault("long_running", False)
    return AgentCapability(**kwargs)


CAPABILITIES = [
    _cap(
        id="digital_human.slide.generate",
        version="1.1",
        behavior_version="9",
        description="Generate one slide from confirmed narration and the selected live footage via LatentSync 1.6.",
        request_model=OptionalFreeFormRequest,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/slides/{slide_id}/generate",
        cli_command="digital-human generate-slide",
        service_ref="digital_human_routes.generate_dh",
        long_running=True,
    ),
    _cap(
        id="digital_human.jobs.get",
        version="1.3",
        behavior_version="8",
        description=(
            "Read one digital-human generation job by id. waiting_external, "
            "publishing, publication_failed and submission_unknown are non-terminal. done requires a published media file; awaiting_retry allows explicit same-key retry. stale marks a "
            "result built from changed footage, quality or audio inputs."
        ),
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/jobs/{job_id}",
        cli_command="digital-human job",
        service_ref="digital_human_routes.get_dh_job",
    ),
    _cap(
        id="digital_human.slide_video.get",
        description="Download one slide's digital-human video as binary content.",
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/slides/{slide_id}/video",
        cli_command="digital-human slide-video",
        service_ref="digital_human_routes.get_dh_slide_video",
        transport="binary",
        mcp_enabled=False,
    ),
    _cap(
        id="digital_human.slide.compose", behavior_version="2",
        description="Compose the slide video with the digital-human presenter overlay.",
        request_model=FreeFormRequest,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/slides/{slide_id}/compose",
        cli_command="digital-human compose",
        service_ref="digital_human_routes.compose_dh_slide",
        long_running=True,
    ),
    _cap(
        id="digital_human.composite_video.get",
        description="Download one slide's composed digital-human overlay video as binary content.",
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/slides/{slide_id}/composite-video",
        cli_command="digital-human composite-video",
        service_ref="digital_human_routes.get_dh_composite_video",
        transport="binary",
        mcp_enabled=False,
    ),
    _cap(
        id="digital_human.audio.export", version="1.1", behavior_version="5",
        description="Export only current, complete narration with verified voice settings. Default: video timeline; align_to_video=false uses fixed gaps unsuitable for presenter generation.",
        request_model=OptionalFreeFormRequest,
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/export-audio",
        cli_command="digital-human export-audio",
        service_ref="digital_human_routes.export_full_audio",
        long_running=True,
    ),
    _cap(
        id="digital_human.audio.file", behavior_version="2",
        description="Download current full audio only. Stale source, narration, voice or timeline requires re-export.",
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/export-audio/content",
        cli_command="digital-human audio",
        service_ref="digital_human_routes.get_full_audio",
        transport="binary",
        mcp_enabled=False,
    ),
    _cap(
        id="digital_human.video.upload", version="1.1", behavior_version="3",
        description="Upload one digital-human presenter video (multipart/form-data).",
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/upload",
        cli_command="digital-human upload-video",
        service_ref="digital_human_routes.upload_dh_video",
        transport="file_upload",
        mcp_enabled=False,
    ),
    _cap(
        id="digital_human.video.uploaded.get",
        description="Download the uploaded digital-human presenter video as binary content.",
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/upload/content",
        cli_command="digital-human uploaded-video",
        service_ref="digital_human_routes.get_dh_upload_video",
        transport="binary",
        mcp_enabled=False,
    ),
    _cap(
        id="digital_human.avatars.upload", behavior_version="4",
        description="Upload one digital-human live-action MP4/MOV footage (multipart/form-data).",
        agent_api_method="POST", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/avatars/upload",
        cli_command="digital-human upload-avatar",
        service_ref="digital_human_routes.upload_dh_avatar",
        transport="file_upload",
        mcp_enabled=False,
    ),
    _cap(
        id="digital_human.avatars.list", behavior_version="3",
        description="List uploaded digital-human avatars.",
        agent_api_method="GET", agent_api_path="/api/agent/v1/projects/{project_id}/digital-human/avatars",
        cli_command="digital-human avatars",
        service_ref="digital_human_routes.list_dh_avatars",
    ),
]
