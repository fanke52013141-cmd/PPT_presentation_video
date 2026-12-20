"""Agent pipeline request and response contracts."""

from __future__ import annotations

from typing import Any, Optional
from pydantic import BaseModel, Field


class PipelineRunRequest(BaseModel):
    start_from: Optional[str] = Field(None, description="省略时自动选择恢复位置；显式 preflight 表示从预检起始")
    stop_at: Optional[str] = Field(None, description="停止阶段，如 image_review")
    mode: str = Field("resume", description="resume / restart")
    idempotency_key: Optional[str] = None


class PipelineRunResult(BaseModel):
    operation_id: str
    project_id: str
    status: str
    current_stage: str
    message: str = ""


class PipelineStatusResult(BaseModel):
    operation_id: str
    project_id: str
    status: str
    current_stage: str
    progress: int = 0
    message: str = ""
    stages: list[dict[str, Any]] = Field(default_factory=list)
    blocking_errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    review_checkpoint: str = ""
    review_revision: int | None = None
    review_decision: str = ""
    candidate_video: dict[str, Any] | None = None
    run_status: str = ""
    delivery_state: str = ""
    current_video: dict[str, Any] | None = None
    queue_position: int | None = None


class PipelineResumeRequest(BaseModel):
    stop_at: Optional[str] = None
    idempotency_key: Optional[str] = None


class StageGetResult(BaseModel):
    project_id: str
    stage: str
    data: dict[str, Any] = Field(default_factory=dict)
    slide_ids: list[str] = Field(default_factory=list)


class CheckpointApproveRequest(BaseModel):
    checkpoint: str = Field(..., description="当前 pipeline.status 返回的 review_checkpoint")
    operation_id: str = Field(..., description="待审批的精确 pipeline 操作 ID", pattern=r"^pipeline:[A-Za-z0-9_-]+$")
    review_revision: int = Field(..., description="当前 pipeline.status 返回的 review_revision", ge=0)
    approved: bool = True
    notes: str = ""
    idempotency_key: Optional[str] = None


class CheckpointResult(BaseModel):
    project_id: str
    operation_id: str
    checkpoint: str
    approved: bool
    next_stage: str = ""


class CheckpointInfo(BaseModel):
    name: str
    label: str = ""
    description: str = ""


class CheckpointListResult(BaseModel):
    project_id: str
    checkpoints: list[CheckpointInfo] = Field(default_factory=list)
