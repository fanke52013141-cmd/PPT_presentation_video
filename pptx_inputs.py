"""Read-only inputs shared by the PPTX builders and their freshness checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from project_storage import UnsafeProjectPath, slide_file


def read_presentation_notes(run_dir: str | Path, slide_id: str) -> str:
    """Prefer human-readable speaker notes, with the same fallback in both modes."""
    for name in ("narration.txt", "tts_text.txt"):
        try:
            text = slide_file(run_dir, slide_id, name).read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError, UnsafeProjectPath):
            continue
        if text:
            return text
    return ""


def read_presentation_orientation(run_dir: str | Path) -> str:
    snapshot = Path(run_dir) / "planning" / "canvas_profile.json"
    try:
        profile = json.loads(snapshot.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "landscape"
    if isinstance(profile, dict) and str(profile.get("orientation", "")).lower() == "portrait":
        return "portrait"
    return "landscape"


def presentation_title(title: str, mode: str) -> str:
    default = "PPT Studio 流程演示文稿" if mode == "reveal" else "PPT Studio 图片演示文稿"
    return str(title or default)


def reveal_master_path(run_dir: str | Path, slide_id: str, slide_manifest: dict[str, Any]) -> Path:
    return slide_file(run_dir, slide_id, str(slide_manifest.get("master") or "visual_draft.png"))


def reveal_background(manifest: dict[str, Any], override: str | None = None) -> str:
    canvas = manifest.get("canvas")
    return str(override or (canvas.get("background") if isinstance(canvas, dict) else None) or "#FEFDF9")
