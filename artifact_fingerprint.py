"""Stable fingerprints for artifacts consumed by the final video render."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping


FINGERPRINT_SCHEMA_VERSION = 1


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_json(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256_bytes(encoded)


def sha256_file(path: str | Path) -> str | None:
    target = Path(path)
    try:
        digest = hashlib.sha256()
        with target.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except (FileNotFoundError, IsADirectoryError, OSError):
        return None


def _read_contract_slide_ids(run_dir: Path) -> list[str]:
    contract_path = run_dir / "planning" / "visual_contract.json"
    try:
        payload = json.loads(contract_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []
    slides = payload.get("slides") if isinstance(payload, dict) else None
    if not isinstance(slides, list):
        return []
    return [
        str(slide.get("slide_id") or "").strip()
        for slide in slides
        if isinstance(slide, dict) and str(slide.get("slide_id") or "").strip()
    ]


def _component_hashes(run_dir: Path, relative_paths: Iterable[Path]) -> dict[str, str | None]:
    return {
        path.as_posix(): sha256_file(run_dir / path)
        for path in relative_paths
    }


def _digital_human_component_paths(run_dir: Path) -> list[Path]:
    """Return only digital-human inputs that affect the final MP4.

    A disabled presenter must remain invisible to the render fingerprint.  This
    keeps existing ordinary MP4 artifacts current, while changing the enabled
    flag, layout, mode, or active source video creates a different fingerprint.
    """
    from digital_human_contracts import InvalidPresenterConfig, config_path, load_config

    raw_path = config_path(run_dir)
    try:
        config = load_config(run_dir, strict=True)
    except InvalidPresenterConfig:
        return [Path("planning/digital_human.json")] if raw_path.exists() else []
    if not config.get("enabled"):
        return []

    paths = [Path("planning/digital_human.json")]
    mode = config["mode"]
    source_name = "digi_upload.mp4" if mode == "upload" else "digi_full.mp4"
    paths.append(Path("planning") / "digital_human" / source_name)
    return paths


def _override_reveal_component(
    root: Path, components: dict[str, str | None], *, background: str | None = None,
) -> None:
    """Ignore diagnostic-only AI Mask writes when assessing render freshness."""
    from mask_manifest_versions import effective_mask_manifest

    key = "reveal_manifest.json"
    if not components.get(key):
        return
    try:
        manifest = json.loads((root / key).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return  # retain the file digest for invalid input
    if isinstance(manifest, dict) and background:
        canvas = manifest.get("canvas")
        manifest["canvas"] = {**(canvas if isinstance(canvas, dict) else {}), "background": background}
    components[key] = sha256_json(effective_mask_manifest(manifest))


def render_input_fingerprint(
    run_dir: str | Path,
    *,
    visual_settings: Mapping[str, Any],
    pipeline_version: str,
    audio_mix: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fingerprint every source that can materially change an MP4 render."""
    root = Path(run_dir)
    slide_ids = _read_contract_slide_ids(root)
    relative_paths = [
        Path("planning/visual_contract.json"),
        Path("planning/narration_beats.json"),
        Path("reveal_manifest.json"),
        Path("planning/annotation_settings.json"),
    ]
    relative_paths.extend(_digital_human_component_paths(root))
    for slide_id in slide_ids:
        base = Path("slides") / slide_id
        relative_paths.extend(
            base / filename
            for filename in (
                "visual_draft.png",
                "visual_provenance.json",
                "visual_draft.raw.png",
                "visual_draft.raw.sha256",
                "tts_text.txt",
                "voice.mp3",
                "tts_metadata.json",
                "subtitles.srt",
                "audio_timeline.json",
                "word_alignment.json",
                "narration_beats.json",
                "annotation_timeline.json",
            )
        )

    components = _component_hashes(root, relative_paths)
    _override_reveal_component(root, components, background=visual_settings.get("video_background"))
    from scripts.build_remotion_props import read_audio_mix_config
    mix = read_audio_mix_config(root, audio_mix)
    components["effective_audio_mix"] = sha256_json(mix)
    components["render_revision"] = "viewer_20261213_frame_v4"
    if mix.get("bgm_enabled") and mix.get("bgm_path"):
        components["bgm_content"] = sha256_file(mix["bgm_path"])
    digital_config_key = "planning/digital_human.json"
    if digital_config_key in components:
        from digital_human_contracts import InvalidPresenterConfig, digital_human_render_config, load_config
        try:
            digital_config = load_config(root, strict=True)
        except InvalidPresenterConfig:
            digital_config = {}
        if digital_config.get("enabled"):
            components[digital_config_key] = sha256_json(digital_human_render_config(digital_config))

    payload: dict[str, Any] = {
        "schema_version": FINGERPRINT_SCHEMA_VERSION,
        "pipeline_version": str(pipeline_version or ""),
        "slide_ids": slide_ids,
        "visual_settings": dict(visual_settings or {}),
        "components": components,
    }
    payload["digest"] = sha256_json(payload)
    return payload


PRESENTATION_FINGERPRINT_SCHEMA_VERSION = 2


def presentation_input_fingerprint(
    run_dir: str | Path, *, mode: str = "image_only", title: str = "",
    background_override: str | None = None,
) -> dict[str, Any]:
    """Hash the actual inputs for this deck mode, without writing to the run."""
    from ai_mask_contracts import resolve_mask_source_master
    from pptx_inputs import (
        presentation_title, read_presentation_notes, read_presentation_orientation,
        reveal_background, reveal_master_path,
    )
    from project_storage import UnsafeProjectPath, slide_file

    if mode not in {"image_only", "reveal"}:
        raise ValueError(f"Unknown PPTX export mode: {mode}")

    root = Path(run_dir)
    slide_ids = _read_contract_slide_ids(root)
    components = _component_hashes(root, [Path("planning/visual_contract.json")])
    for slide_id in slide_ids:
        for name in ("visual_draft.png", "visual_provenance.json"):
            try:
                path = slide_file(root, slide_id, name)
                components[f"slides/{slide_id}/{name}"] = sha256_file(path)
            except UnsafeProjectPath:
                continue
        components[f"slides/{slide_id}/effective_notes"] = sha256_json(read_presentation_notes(root, slide_id))

    if mode == "reveal":
        manifest_path = root / "reveal_manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}
        # Ignore only metadata emitted by background normalization; the
        # effective color, canvas geometry and Mask content remain inputs.
        manifest.pop("background_settings", None)
        manifest.pop("background_detection", None)
        canvas = manifest.get("canvas")
        manifest["canvas"] = {
            **(canvas if isinstance(canvas, dict) else {}),
            "background": reveal_background(manifest, background_override),
        }
        from mask_manifest_versions import effective_mask_manifest
        components["reveal_manifest.json"] = sha256_json(effective_mask_manifest(manifest))
        consumed_slides = set()
        for item in manifest.get("slides") or []:
            slide_id = item.get("slide_id") if isinstance(item, dict) else None
            if not isinstance(slide_id, str) or slide_id not in slide_ids or slide_id in consumed_slides:
                continue
            consumed_slides.add(slide_id)
            try:
                master = reveal_master_path(root, slide_id, item)
            except UnsafeProjectPath:
                continue
            components[f"slides/{slide_id}/reveal_master"] = sha256_file(master)
            raw = resolve_mask_source_master(master)
            components[f"slides/{slide_id}/reveal_raw"] = sha256_file(raw) if raw else None
    else:
        components["effective_canvas_orientation"] = sha256_json(read_presentation_orientation(root))

    payload: dict[str, Any] = {
        "schema_version": PRESENTATION_FINGERPRINT_SCHEMA_VERSION,
        "export_type": f"{mode}_pptx",
        "slide_ids": slide_ids,
        "title": sha256_json(presentation_title(title, mode)),
        "components": components,
    }
    payload["digest"] = sha256_json(payload)
    return payload
