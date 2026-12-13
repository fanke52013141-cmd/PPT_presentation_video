"""Small, local prerequisites for slide audio. Never call a provider from here."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from scripts.bind_reveal_timeline import bindable_timeline
from project_storage import UnsafeProjectPath, planning_path, safe_identifier, slide_file


def has_bindable_timeline(project: Any, slide_id: str) -> bool:
    """An empty events list is a valid static slide; missing or corrupt files are not."""
    try:
        path = slide_file(project.run_dir, slide_id, "animation_timeline.json")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return bindable_timeline(data, slide_id)
    except (OSError, UnicodeError, ValueError):
        return False


def scene_error(project: Any, slide_ids: list[str], *, after_audio: bool = False) -> HTTPException:
    static = getattr(project, "presentation_mode", "full_frame") != "reveal"
    actions = []
    if static or not (Path(project.run_dir) / "reveal_manifest.json").is_file():
        actions.append({"action": "image.confirm", "capability_id": "image.confirm",
                        "arguments": {"project_id": project.id}})
    if not static:
        actions.extend([
            {"action": "mask.result.get", "capability_id": "mask.result.get",
             "arguments": {"project_id": project.id}},
            {"action": "mask.result.update", "capability_id": "mask.result.update",
             "arguments": {"project_id": project.id, "build_assets": True}, "requires_input": True},
        ])
    verb = "请返回图片页重新确认图片" if static else "请确认图片，在 Mask 页保存并构建场景"
    msg = "配音已保留，但画面时间轴绑定失败" if after_audio else "缺少可用的画面时间轴"
    return HTTPException(409, detail={
        "code": "scene_timeline_unavailable",
        "message": f"{msg}（{', '.join(slide_ids)}）。{verb}；已有配音可直接确认，无需重新合成。",
        "slide_ids": slide_ids,
        "repair_actions": actions,
    })


def require_tts_timelines(project: Any, slide_ids: list[str]) -> None:
    unavailable = [sid for sid in slide_ids if not has_bindable_timeline(project, sid)]
    if unavailable:
        raise scene_error(project, unavailable)


def tts_targets(project: Any, only_slide_id: str | None, *, bind_timeline: bool = True):
    """Resolve exactly the requested scope before enqueue and recheck it inside the worker."""
    try:
        contract = json.loads(planning_path(project.run_dir, "visual_contract.json").read_text(encoding="utf-8-sig"))
        slides = contract.get("slides") if isinstance(contract, dict) else None
        ids = [safe_identifier(slide["slide_id"], label="slide_id")
               for slide in (slides if isinstance(slides, list) else [])
               if isinstance(slide, dict) and slide.get("slide_id")]
    except (OSError, UnicodeError, json.JSONDecodeError, UnsafeProjectPath) as exc:
        raise HTTPException(400, detail="分镜规划尚未生成或无法读取，请返回第二步确认。") from exc
    if not ids:
        raise HTTPException(400, detail="分镜规划中没有可生成音频的页面。")
    if only_slide_id:
        target = str(only_slide_id).strip()
        if target not in ids:
            raise HTTPException(404, detail="指定的 Slide 不存在于当前分镜中。")
        ids = [target]
    # The one-click A/V fork deliberately synthesizes *without* binding and
    # joins both branches before audio confirmation. Public TTS always binds.
    if bind_timeline:
        require_tts_timelines(project, ids)
    return contract, ids


def initialize_fresh_narration(project: Any, contract: dict, db: Any) -> None:
    """First-generation direct clients need the same per-page beats as the Web editor.

    Keep pre-existing local edits and legacy audio untouched. They may exist
    without the aggregate planning file; never infer permission to replace them.
    """
    from pipeline_lifecycle import project_artifact_lock
    from narration_service import init_step6_narration
    from invalidation_service import complete_stage

    with project_artifact_lock(project.run_dir):
        if planning_path(project.run_dir, "narration_beats.json").exists():
            return
        if any(planning_path(project.run_dir, name).exists() for name in ("narration.txt", "tts_text.txt")):
            return
        for slide in contract.get("slides") or []:
            if not isinstance(slide, dict) or not slide.get("narration_beats"):
                return
            if any(slide_file(project.run_dir, slide["slide_id"], name).exists()
                   for name in ("voice.mp3", "tts_text.txt", "narration.txt", "narration_beats.json")):
                return
        init_step6_narration(project.id, db)
        complete_stage(project, 6)


def complete_initialized_narration(project: Any) -> None:
    """Reconcile a pending init only, not stale scripts or explicit review requests."""
    from invalidation_service import complete_stage
    from one_click_resume_policy import has_fresh_narration

    if project.get_step_status().get("6") == "pending" and has_fresh_narration(project):
        complete_stage(project, 6)
