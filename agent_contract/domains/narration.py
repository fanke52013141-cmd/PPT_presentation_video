"""Agent narration request and response contracts."""

from __future__ import annotations

from typing import Optional
from pydantic import BaseModel, Field


class NarrationUpdateRequest(BaseModel):
    slide_id: str
    narration_text: str = Field(..., description="替换本页可朗读文字；多句段时按当前顺序每行一段")
    expected_revision: Optional[int] = None
    expected_narration_sha256: Optional[str] = Field(None, pattern=r"^[a-f0-9]{64}$")
    idempotency_key: Optional[str] = None


class TtsSynthesizeRequest(BaseModel):
    slide_ids: Optional[list[str]] = Field(None, min_length=1, max_length=1, description="指定一页；省略则生成全项目不新鲜的音频")
    force: bool = Field(False, strict=True, description="不使用现有音频缓存，重新生成指定范围")
    idempotency_key: Optional[str] = None


class TtsSynthesizeResult(BaseModel):
    operation_id: str
    project_id: str
    status: str
    job_id: str = ""
