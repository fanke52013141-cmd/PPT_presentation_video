"""Request and response models shared by the image batch clients."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ImageBatchRequest(BaseModel):
    request_id: UUID
    slide_ids: list[str] | None = Field(default=None, min_length=1)


class ImageBatchOutcome(BaseModel):
    slide_id: str
    success: bool
    error: str = ""


class ImageBatchStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
    slide_ids: list[str]
    running_slide_ids: list[str]
    outcomes: list[ImageBatchOutcome]
    stop_requested: bool
    error: str = ""


class ImageBatchLatest(BaseModel):
    job: ImageBatchStatus | None
