"""Prepare full-frame scenes on image confirmation, without rewriting user Mask data."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from mask_manifest_service import MaskManifestError, build_current_reveal_assets
from one_click_resume_policy import static_scene_issues
from tts_artifacts import confirmation_status
from tts_scene_preflight import require_tts_timelines

logger = logging.getLogger("PPTStudio.StaticScenes")


def prepare_confirmed_scene(project: Any, slide_ids: list[str]) -> bool:
    """Caller holds the project lock. Only the image-confirm action can repair stale scenes."""
    if getattr(project, "presentation_mode", None) != "full_frame":
        return False
    if not static_scene_issues(project):
        return True
    try:
        build_current_reveal_assets(project)
        require_tts_timelines(project, slide_ids)
        # A rebuilt scene starts with a silent, default-duration clock. Preserve
        # confirmed audio and timing hashes rather than asking for another TTS.
        if confirmation_status(project.run_dir, slide_ids).get("confirmed"):
            from scripts.bind_reveal_timeline import bind_slide
            from tts_service import REVEAL_VISUAL_LEAD_SEC

            for sid in slide_ids:
                bind_slide(Path(project.run_dir) / "slides" / sid, REVEAL_VISUAL_LEAD_SEC,
                           False, preserve_audio_timeline=True)
    except (MaskManifestError, OSError, RuntimeError, ValueError) as exc:
        logger.warning("Static scene preparation failed for %s (%s)", project.id, type(exc).__name__)
        raise HTTPException(409, detail={
            "code": "static_scene_preparation_failed",
            "message": "整页场景未准备好。请检查分镜、图片与画布尺寸，再重新确认图片；已有配音已保留。",
            "repair_actions": [{"action": "image.confirm", "capability_id": "image.confirm",
                                "arguments": {"project_id": project.id}}],
        }) from exc
    return True
