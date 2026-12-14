"""Shared Step 3 prompt inheritance for the app and offline prompt exporter."""

from __future__ import annotations

import hashlib
from typing import Any


STEP3_IMAGE_PROMPTS_FILE = "step3_image_prompts.json"

LEGACY_STEP3_IMAGE_SYSTEM_HASHES = {
    # step3_image_v3_editable_creative_direction (superseded by step3_image_v4_visual_clarity)
    "9df0416f4b02772acc2ad686b101c5dcac392c95056ce39dd72211f87a25826b",
    # step3_image_v4_visual_clarity (superseded by step3_image_v5_atomic_elements)
    "6c533038c175312c7ad0983cfed0f6e1acb245e7a10fe5240953e8cc2c26c339",
    # step3_image_v5_atomic_elements (superseded by step3_image_v6_structured_atomic_elements)
    "d85b912d682361bee4f818d4033dbb247c2cf12b999f3000789c5eaa5b87e269",
    # step3_image_v6_structured_atomic_elements (superseded by step3_image_v7_blueprint_no_overlap)
    "7e125d54c023d22d7de8ae52ffbb164586d23616bd638daf95d02f42b7af2179",
    # step3_image_v7_blueprint_no_overlap (superseded by step3_image_v8_decoupled_layout_and_style)
    "c04126ce5f12a540854b9bb0e045060648e83250c5444d4b94dc525762436f71",
}


def custom_image_prompt(stored: Any, default: str) -> str:
    """Ignore untouched built-ins, but never discard a user-edited variant."""
    if isinstance(stored, dict):
        stored = stored.get("system_content")
    if not isinstance(stored, str):
        return ""
    value = stored.strip()
    normalized = value.replace("\r\n", "\n")
    if not value or normalized == default.strip().replace("\r\n", "\n"):
        return ""
    if hashlib.sha256(normalized.encode("utf-8")).hexdigest() in LEGACY_STEP3_IMAGE_SYSTEM_HASHES:
        return ""
    return value
