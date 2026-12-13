#!/usr/bin/env python3
"""Build deterministic reveal assets from exact or manually corrected Masks.

- A slide with no painted Mask is rendered as one static full-slide image.
- An exact AI Mask or painted Mask defines the processing boundary for a layer.
- Only white pixels connected to that Mask boundary are removed.
- Enclosed white details and all non-white content inside the Mask are retained.
- No semantic segmentation, coverage scoring, or automatic Mask expansion runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

try:
    from scripts.background_color import (
        MASK_CUTOUT_FEATHER_PX,
        MASK_CUTOUT_HARD_MAX_CHROMA,
        MASK_CUTOUT_HARD_MIN_CHANNEL,
        MASK_CUTOUT_SOFT_MAX_CHROMA,
        MASK_CUTOUT_SOFT_MIN_CHANNEL,
        _boundary_connected_hard_white,
        estimate_raw_outer_white_floor,
        masked_outer_white_cutout,
        normalize_connected_background,
        restore_pale_source_content,
    )
    from scripts.pipeline_profiles import allowed_reveal_actions, normalize_reveal_action, read_pipeline_profile
except ModuleNotFoundError:
    from background_color import (
        MASK_CUTOUT_FEATHER_PX,
        MASK_CUTOUT_HARD_MAX_CHROMA,
        MASK_CUTOUT_HARD_MIN_CHANNEL,
        MASK_CUTOUT_SOFT_MAX_CHROMA,
        MASK_CUTOUT_SOFT_MIN_CHANNEL,
        _boundary_connected_hard_white,
        estimate_raw_outer_white_floor,
        masked_outer_white_cutout,
        normalize_connected_background,
        restore_pale_source_content,
    )
    from pipeline_profiles import allowed_reveal_actions, normalize_reveal_action, read_pipeline_profile

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.bind_reveal_timeline import bindable_timeline
from ai_mask_contracts import (
    RAW_SOURCE_CUTOUT_HARD_MIN_CHANNEL,
    REVEAL_PIPELINE_VERSION,
    resolve_mask_source_master,
)

PIPELINE_VERSION = REVEAL_PIPELINE_VERSION
MASKED_COMPOSITION_METHOD = "solid_background_mask_boundary_white_cutout"
STATIC_COMPOSITION_METHOD = "full_slide_static"
DEFAULT_CANVAS = {
    "width": 1920,
    "height": 1080,
    "background": "#FEFDF9",
    "subtitle_safe_y": 930,
}
DEFAULT_REVEAL_DURATION_SEC = 0.75
MIN_REVEAL_DURATION_SEC = 0.05
RENDERER_ACTIONS = {
    "fade_in",
    "fade_up",
    "soft_zoom_in",
    "slide_in_left",
    "highlight",
    "cover_fade_out",
    "cover_wipe_left_to_right",
    "cover_wipe_right_to_left",
    "cover_wipe_top_to_bottom",
    "cover_wipe_bottom_to_top",
    "fog_diagonal_erase",
    "crop_fade_up",
    "crop_slide_in_left",
    "crop_soft_zoom_in",
    "wipe_left_to_right",
    "wipe_right_to_left",
    "wipe_top_to_bottom",
    "wipe_bottom_to_top",
    "scratch_reveal",
    "brush_wipe_left_to_right",
    "sticker_pop",
    "stamp_in",
    "paper_drop",
}


class RevealBuildError(RuntimeError):
    pass


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise RevealBuildError(f"Missing JSON file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise RevealBuildError(f"Invalid JSON file: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RevealBuildError(f"JSON file must contain an object: {path}")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def resolve_path(value: str, manifest_dir: Path, slide_dir: Path, repo_root: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    for candidate in (slide_dir / path, manifest_dir / path, repo_root / path):
        if candidate.exists():
            return candidate
    return slide_dir / path


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    text = value.strip().lstrip("#")
    if len(text) != 6:
        raise RevealBuildError(f"Invalid hex color: {value}")
    return tuple(int(text[index : index + 2], 16) for index in (0, 2, 4))


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def json_fingerprint(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(payload)


def is_erase_stroke(stroke: dict[str, Any]) -> bool:
    mode = str(stroke.get("mode", "")).lower()
    return bool(stroke.get("eraser")) or mode == "erase"


def manual_mask_alpha(manual_mask: Any, width: int, height: int) -> Image.Image | None:
    """Rasterize an exact automatic base mask plus manual paint/erase deltas."""
    if not isinstance(manual_mask, dict):
        return None
    strokes = manual_mask.get("strokes")
    alpha = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(alpha)
    found_paint = False

    rle = manual_mask.get("rle") if isinstance(manual_mask.get("rle"), dict) else {}
    if rle.get("encoding") == "row_runs_v1":
        if int(rle.get("width", width)) != width or int(rle.get("height", height)) != height:
            raise RevealBuildError("Exact Mask RLE canvas does not match slide canvas")
        for run in rle.get("runs", []) or []:
            if not isinstance(run, list) or len(run) < 3:
                continue
            y, x1, x2 = int(run[0]), int(run[1]), int(run[2])
            if 0 <= y < height and x2 > x1:
                draw.rectangle((max(0, x1), y, min(width, x2) - 1, y), fill=255)
                found_paint = True

    for stroke in strokes if isinstance(strokes, list) else []:
        if not isinstance(stroke, dict):
            continue
        raw_points = stroke.get("points")
        if not isinstance(raw_points, list) or not raw_points:
            continue
        points = [
            (int(round(float(point.get("x", 0)))), int(round(float(point.get("y", 0)))))
            for point in raw_points
            if isinstance(point, dict)
        ]
        if not points:
            continue

        erase = is_erase_stroke(stroke)
        if not erase:
            found_paint = True
        size = max(1, int(round(float(stroke.get("size", 42)))))
        radius = max(1, size // 2)
        fill = 0 if erase else 255
        if len(points) > 1:
            draw.line(points, fill=fill, width=size, joint="curve")
        for x, y in points:
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=fill)
    if not found_paint or not alpha.getbbox():
        return None
    return alpha


def alpha_box(alpha: Image.Image, width: int, height: int, padding: int = 2) -> dict[str, int]:
    bbox = alpha.getbbox()
    if not bbox:
        raise RevealBuildError("Manual mask contains no painted pixels")
    x1 = max(0, bbox[0] - padding)
    y1 = max(0, bbox[1] - padding)
    x2 = min(width, bbox[2] + padding)
    y2 = min(height, bbox[3] + padding)
    return {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}


def build_event(slide_id: str, group: dict[str, Any], layer_id: str, fallback_at: float) -> dict[str, Any]:
    reveal = group.get("reveal") if isinstance(group.get("reveal"), dict) else {}
    profile = read_pipeline_profile()
    action = normalize_reveal_action(str(reveal.get("type", "crop_fade_up")), profile, for_renderer=True)
    if action not in RENDERER_ACTIONS and action not in allowed_reveal_actions(profile):
        action = "crop_fade_up"
    duration = max(
        MIN_REVEAL_DURATION_SEC,
        float(reveal.get("duration", DEFAULT_REVEAL_DURATION_SEC)),
    )
    event: dict[str, Any] = {
        "id": f"{slide_id}_{group['id']}_{action}",
        "target": layer_id,
        "target_group_id": group["id"],
        "action": action,
        "at": round(max(0.0, float(reveal.get("at", fallback_at))), 3),
        "duration": round(duration, 3),
        "easing": "easeOutCubic",
        "params": {
            key: reveal[key]
            for key in ("angle", "feather", "fog_strength", "blur_px", "direction", "stagger", "rotation")
            if key in reveal
        },
    }
    event["link_to_narration"] = bool(group.get("link_to_narration", bool(
        group.get("narration_beat_id") or group.get("narration_beat_ids") or group.get("linked_segment_id")
    )))
    for key in ("narration_beat_id", "linked_segment_id"):
        if event["link_to_narration"] and group.get(key):
            event[key] = group[key]
    beat_ids = group.get("narration_beat_ids")
    if event['link_to_narration'] and isinstance(beat_ids, list) and beat_ids:
        event["narration_beat_ids"] = beat_ids
    return event


def reset_assets_dir(assets_dir: Path) -> None:
    if assets_dir.exists():
        shutil.rmtree(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)


def publish_slide_outputs(staging_dir: Path, slide_dir: Path) -> None:
    """Publish a complete build without exposing deleted or half-written assets."""
    staged_assets = staging_dir / "assets"
    production_assets = slide_dir / "assets"
    production_assets.mkdir(parents=True, exist_ok=True)

    published_assets: set[Path] = set()
    for staged_path in sorted(path for path in staged_assets.rglob("*") if path.is_file()):
        relative = staged_path.relative_to(staged_assets)
        published_assets.add(relative)
        destination = production_assets / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged_path, destination)

    # Publish metadata last. Until these replacements happen, readers continue
    # to see the previous complete scene, whose assets were never deleted.
    for filename in ("animation_timeline.json", "reveal_report.json", "scene.json"):
        os.replace(staging_dir / filename, slide_dir / filename)

    # Metadata now points only to the newly published set, so old unreferenced
    # files can be removed without creating a missing-asset window.
    for old_path in sorted(
        (path for path in production_assets.rglob("*") if path.is_file()),
        reverse=True,
    ):
        if old_path.relative_to(production_assets) not in published_assets:
            old_path.unlink()
    for old_dir in sorted(
        (path for path in production_assets.rglob("*") if path.is_dir()),
        reverse=True,
    ):
        try:
            old_dir.rmdir()
        except OSError:
            pass
    shutil.rmtree(staging_dir, ignore_errors=True)


def static_slide_outputs(
    slide_id: str,
    slide_dir: Path,
    master_path: Path,
    master: Image.Image,
    width: int,
    height: int,
    background: str,
    default_duration_sec: float,
    input_group_count: int,
    source_sha256: str,
    normalized_background_pixel_count: int,
    warnings: list[dict[str, Any]] | None = None,
    *,
    build_fingerprint: str,
) -> None:
    assets_dir = slide_dir / "assets"
    master.save(assets_dir / "full_slide.png", format="PNG")
    full_box = {"x": 0, "y": 0, "w": width, "h": height}
    scene = {
        "slide_id": slide_id,
        "source_visual_draft": str(master_path),
        "visual_source": "master_reveal_layers",
        "canvas": {"width": width, "height": height, "background": background},
        "layers": [{
            "id": "full_slide",
            "type": "png",
            "asset": "assets/full_slide.png",
            "role": "full_slide",
            "box": full_box,
            "z_index": 0,
        }],
        "composition": {
            "method": STATIC_COMPOSITION_METHOD,
            "pipeline_version": PIPELINE_VERSION,
            "manual_mask_only": True,
        },
    }
    write_json(slide_dir / "scene.json", scene)
    write_json(slide_dir / "animation_timeline.json", {
        "slide_id": slide_id,
        "duration_sec": round(max(default_duration_sec, 0.1), 3),
        "events": [],
    })
    write_json(slide_dir / "reveal_report.json", {
        "slide_id": slide_id,
        "method": STATIC_COMPOSITION_METHOD,
        "pipeline_version": PIPELINE_VERSION,
        "manual_mask_only": True,
        "background": background,
        "background_normalization": {
            "method": "outer_connected_near_white_only",
            "normalized_pixel_count": normalized_background_pixel_count,
        },
        "source_sha256": source_sha256,
        "build_fingerprint": build_fingerprint,
        "warnings": warnings or [],
        "input_group_count": input_group_count,
        "group_count": 0,
        "layer_count": 1,
        "fallback_full_slide": True,
    })


def evaluate_dual_state_reveal_qa(
    source_master: Image.Image,
    base_image: Image.Image,
    dynamic_layers: list[tuple[str, Image.Image]],
    background_rgb: tuple[int, int, int],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Dual-state reveal QA gate (in-place recomposition + isolated layer cutout).

    State 1 (in-place recomposition): composites static base foreground + all
    dynamic reveal layers onto white and checks for missing strong foreground ink.
    State 2 (isolated layers): inspects each cutout layer independently for
    unremoved opaque outer near-white background slabs and semi-transparent
    white edge halos that only become visible during animation or on dark/tinted
    canvases.
    """
    orig_rgb = np.asarray(source_master.convert("RGB"), dtype=np.int16)
    h, w, _ = orig_rgb.shape
    recomp_white = Image.new("RGBA", (w, h), (255, 255, 255, 255))

    base_arr = np.asarray(base_image.convert("RGBA"))
    bg_arr = np.array(background_rgb, dtype=np.int16)
    diff_bg = np.max(np.abs(base_arr[:, :, :3].astype(np.int16) - bg_arr), axis=2)
    static_alpha = np.where(diff_bg > 6, 255, 0).astype(np.uint8)
    if np.any(static_alpha):
        static_rgba = np.dstack([base_arr[:, :, :3], static_alpha])
        recomp_white = Image.alpha_composite(recomp_white, Image.fromarray(static_rgba, "RGBA"))

    layer_reports: list[dict[str, Any]] = []
    qa_warnings: list[dict[str, Any]] = []
    for gid, layer_img in dynamic_layers:
        rgba_img = layer_img.convert("RGBA")
        recomp_white = Image.alpha_composite(recomp_white, rgba_img)
        la = np.asarray(rgba_img, dtype=np.uint8)
        alpha = la[:, :, 3]
        rgb = la[:, :, :3]
        vis_mask = alpha > 0
        visible_px = int(np.count_nonzero(alpha > 12))
        semi = (alpha > 12) & (alpha < 235)
        semi_px = int(np.count_nonzero(semi))
        min_ch = rgb.min(axis=2)
        chroma = rgb.max(axis=2) - min_ch
        halo_px = int(np.count_nonzero(semi & (min_ch > 235) & (chroma < 18)))
        halo_ratio = round(halo_px / max(1, semi_px), 4)

        opaque_near_white = (alpha >= 240) & (min_ch >= 246) & (chroma <= 8)
        outer_slab_px = (
            int(np.count_nonzero(_boundary_connected_hard_white(opaque_near_white, vis_mask)))
            if np.any(opaque_near_white)
            else 0
        )
        outer_slab_ratio = round(outer_slab_px / max(1, visible_px), 4)
        layer_reports.append({
            "group_id": gid,
            "visible_px": visible_px,
            "outer_bg_slab_px": outer_slab_px,
            "outer_bg_slab_ratio": outer_slab_ratio,
            "white_halo_px": halo_px,
            "white_halo_ratio": halo_ratio,
        })
        if outer_slab_ratio > 0.08:
            qa_warnings.append({
                "severity": "warning",
                "type": "dual_state_outer_bg_slab",
                "group_id": gid,
                "outer_bg_slab_px": outer_slab_px,
                "outer_bg_slab_ratio": outer_slab_ratio,
            })

    recomp_rgb = np.asarray(recomp_white.convert("RGB"), dtype=np.int16)
    abs_diff = np.max(np.abs(orig_rgb - recomp_rgb), axis=2)
    fg_mask = orig_rgb.min(axis=2) < 238
    strong_fg = orig_rgb.min(axis=2) < 225
    missing_ink_px = int(np.count_nonzero(strong_fg & (abs_diff > 35)))
    strong_fg_px = max(1, int(np.count_nonzero(strong_fg)))
    missing_ink_ratio = round(missing_ink_px / strong_fg_px, 5)
    fg_mae = round(float(abs_diff[fg_mask].mean()), 2) if np.any(fg_mask) else 0.0
    if missing_ink_ratio > 0.015:
        qa_warnings.append({
            "severity": "warning",
            "type": "dual_state_missing_ink",
            "missing_ink_px": missing_ink_px,
            "missing_ink_ratio": missing_ink_ratio,
        })

    max_slab_ratio = round(max((item["outer_bg_slab_ratio"] for item in layer_reports), default=0.0), 4)
    total_slab_px = sum(item["outer_bg_slab_px"] for item in layer_reports)
    max_halo_ratio = round(max((item["white_halo_ratio"] for item in layer_reports), default=0.0), 4)
    total_halo_px = sum(item["white_halo_px"] for item in layer_reports)

    state1_passed = missing_ink_ratio <= 0.015
    state2_passed = max_slab_ratio <= 0.08
    qa = {
        "version": "dual_state_reveal_qa_v1",
        "passed": state1_passed and state2_passed,
        "state1_recomposition": {
            "passed": state1_passed,
            "fg_total_px": int(np.count_nonzero(fg_mask)),
            "missing_ink_px": missing_ink_px,
            "missing_ink_ratio": missing_ink_ratio,
            "fg_max_channel_mae": fg_mae,
        },
        "state2_isolated_layers": {
            "passed": state2_passed,
            "layer_count": len(layer_reports),
            "total_outer_bg_slab_px": total_slab_px,
            "max_outer_bg_slab_ratio": max_slab_ratio,
            "total_white_halo_px": total_halo_px,
            "max_white_halo_ratio": max_halo_ratio,
            "layers": layer_reports,
        },
    }
    return qa, qa_warnings


def compose_slide(
    slide: dict[str, Any],
    manifest_dir: Path,
    repo_root: Path,
    default_canvas: dict[str, Any],
) -> None:
    slide_id = str(slide.get("slide_id", "")).strip()
    if not slide_id:
        raise RevealBuildError("Slide missing slide_id")

    production_slide_dir = resolve_path(
        str(slide.get("slide_dir") or f"slides/{slide_id}"),
        manifest_dir,
        manifest_dir,
        repo_root,
    )
    production_slide_dir.mkdir(parents=True, exist_ok=True)
    for stale_build_dir in production_slide_dir.glob(".reveal-build-*"):
        if stale_build_dir.is_dir():
            shutil.rmtree(stale_build_dir, ignore_errors=True)
    master_path = resolve_path(
        str(slide.get("master") or "visual_draft.png"),
        manifest_dir,
        production_slide_dir,
        repo_root,
    )
    if not master_path.exists():
        raise RevealBuildError(f"Missing master image: {master_path}")

    master = Image.open(master_path).convert("RGB")

    canvas = {
        **default_canvas,
        **(slide.get("canvas") if isinstance(slide.get("canvas"), dict) else {}),
    }
    width = int(canvas.get("width", master.width))
    height = int(canvas.get("height", master.height))
    if master.size != (width, height):
        master = master.resize((width, height), Image.Resampling.LANCZOS)
    background = str(canvas.get("background", DEFAULT_CANVAS["background"]))
    background_rgb = hex_to_rgb(background)
    subtitle_safe_y = int(canvas.get("subtitle_safe_y", DEFAULT_CANVAS["subtitle_safe_y"]))
    source_sha256 = sha256_file(master_path)

    groups = slide.get("groups")
    if not isinstance(groups, list):
        raise RevealBuildError(f"Slide groups must be a list: {slide_id}")

    painted_groups: list[tuple[dict[str, Any], Image.Image]] = []
    for group in groups:
        if not isinstance(group, dict):
            raise RevealBuildError(f"Invalid group in {slide_id}")
        group_id = str(group.get("id", "")).strip()
        if not group_id:
            raise RevealBuildError(f"Group missing id in {slide_id}")
        alpha = manual_mask_alpha(group.get("manual_mask"), width, height)
        if alpha is not None:
            painted_groups.append((group, alpha))

    source_master = master
    cutout_hard_min_channel = MASK_CUTOUT_HARD_MIN_CHANNEL
    raw_master_path = resolve_mask_source_master(master_path)
    raw_source_sha256 = ""
    if raw_master_path is not None:
        with Image.open(raw_master_path) as raw_candidate:
            raw_master = raw_candidate.convert("RGB")
        # The pair is only meaningful on the exact same canvas; a size drift
        # means one file was replaced out-of-band, so fall back to master.
        if raw_master.size == master.size:
            source_master = raw_master
            raw_source_sha256 = sha256_file(raw_master_path)
            cutout_hard_min_channel = estimate_raw_outer_white_floor(
                source_master,
                default_floor=RAW_SOURCE_CUTOUT_HARD_MIN_CHANNEL,
            )
        else:
            raw_master_path = None

    build_fingerprint = _slide_reveal_cache_fingerprint(
        slide, canvas, source_sha256, raw_source_sha256
    )
    if _slide_reveal_cache_valid(production_slide_dir, build_fingerprint):
        return
    slide_dir = production_slide_dir / f".reveal-build-{uuid.uuid4().hex}"
    assets_dir = slide_dir / "assets"
    reset_assets_dir(assets_dir)

    def cut_layer(painted_alpha: Image.Image) -> tuple[Image.Image, Image.Image, dict[str, Any]]:
        layer, alpha, stats = masked_outer_white_cutout(
            source_master,
            painted_alpha,
            hard_min_channel=cutout_hard_min_channel,
        )
        if raw_master_path is not None:
            layer, alpha, preserved = restore_pale_source_content(
                layer,
                alpha,
                painted_alpha,
                source_master,
                pale_ceiling=cutout_hard_min_channel,
            )
            stats["pale_preserved_pixel_count"] = preserved
        return layer, alpha, stats

    default_duration_sec = float(slide.get("default_duration_sec", 12.0))
    from mask_background_guard import MESSAGE, applied_guard

    background_guard = applied_guard(slide, source_sha256)
    if not painted_groups or background_guard:
        if background_guard:
            # Preserve the artwork pixel for pixel: hiding or lightening a
            # noisy background on every narration phrase would change the art.
            normalized_master, normalized_background_pixel_count = master, 0
        else:
            normalized_master, normalized_background_pixel_count = normalize_connected_background(
                master,
                background_rgb,
            )
        static_slide_outputs(
            slide_id=slide_id,
            slide_dir=slide_dir,
            master_path=master_path,
            master=normalized_master,
            width=width,
            height=height,
            background=background,
            default_duration_sec=default_duration_sec,
            input_group_count=len(groups),
            source_sha256=source_sha256,
            normalized_background_pixel_count=normalized_background_pixel_count,
            warnings=[{"type": "background_leakage", "severity": "warning", "message": MESSAGE}]
            if background_guard else None,
            build_fingerprint=build_fingerprint,
        )
        publish_slide_outputs(slide_dir, production_slide_dir)
        return

    static_painted_groups = [
        (group, alpha) for group, alpha in painted_groups
        if bool(group.get("is_static")) or bool(group.get("is_static_header"))
    ]
    dynamic_painted_groups = [
        (group, alpha) for group, alpha in painted_groups
        if not bool(group.get("is_static")) and not bool(group.get("is_static_header"))
    ]
    base_image = Image.new("RGBA", (width, height), (*background_rgb, 255))
    static_group_reports: list[dict[str, Any]] = []
    for static_group, static_alpha in static_painted_groups:
        static_layer, exact_alpha, cutout_stats = cut_layer(static_alpha)
        if not exact_alpha.getbbox():
            continue
        base_image = Image.alpha_composite(base_image, static_layer.convert("RGBA"))
        static_group_reports.append({
            "group_id": str(static_group.get("id") or "__static__"),
            "mask_bbox": alpha_box(exact_alpha, width, height),
            "output_alpha_sha256": sha256_bytes(exact_alpha.tobytes()),
            "manual_mask_sha256": json_fingerprint(static_group.get("manual_mask")),
            "cutout": {"method": "static_base_exact_mask", **cutout_stats},
        })
    base_image.convert("RGB").save(assets_dir / "base_slide.png", format="PNG")
    layers: list[dict[str, Any]] = [{
        "id": "base_slide",
        "type": "png",
        "asset": "assets/base_slide.png",
        "role": "background",
        "box": {"x": 0, "y": 0, "w": width, "h": height},
        "z_index": 0,
    }]
    events: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    group_reports: list[dict[str, Any]] = []
    dynamic_layer_images: list[tuple[str, Image.Image]] = []

    for index, (group, manual_alpha) in enumerate(dynamic_painted_groups, start=1):
        group_id = str(group["id"])
        layer_image, alpha, cutout_stats = cut_layer(manual_alpha)
        if not alpha.getbbox():
            warnings.append({
                "severity": "warning",
                "type": "manual_mask_contains_only_white_background",
                "group_id": group_id,
            })
            continue
        source_box = alpha_box(alpha, width, height)
        if source_box["y"] + source_box["h"] > subtitle_safe_y and str(group.get("role", "")) != "decoration":
            warnings.append({
                "severity": "warning",
                "type": "manual_mask_enters_subtitle_safe_zone",
                "group_id": group_id,
            })

        crops_dir = assets_dir / "crops"
        crops_dir.mkdir(parents=True, exist_ok=True)

        layer_rel = f"assets/crops/{group_id}.png"
        layer_image.save(slide_dir / layer_rel, format="PNG")
        dynamic_layer_images.append((group_id, layer_image))

        layer_id = f"reveal_crop_{group_id}"
        layers.append({
            "id": layer_id,
            "type": "png",
            "asset": layer_rel,
            "role": "reveal_crop",
            "target_group_id": group_id,
            "visible_text": group.get("visible_text", ""),
            "box": {"x": 0, "y": 0, "w": width, "h": height},
            "source_box": source_box,
            "z_index": int(group.get("z_index", 40 + index)),
        })
        events.append(build_event(slide_id, group, layer_id, 0.2 + (index - 1) * 0.7))
        group_reports.append({
            "group_id": group_id,
            "mask_bbox": source_box,
            "output_alpha_sha256": sha256_bytes(alpha.tobytes()),
            "manual_mask_sha256": json_fingerprint(group.get("manual_mask")),
            "cutout": {
                "method": "mask_boundary_connected_white_soft_alpha",
                **cutout_stats,
            },
        })

    if not group_reports:
        normalized_master, normalized_background_pixel_count = normalize_connected_background(
            master,
            background_rgb,
        )
        warnings.append({
            "severity": "warning",
            "type": "all_manual_masks_resolved_to_empty_content",
            "message": "All painted masks contained only removable background; fallback to full static slide.",
        })
        static_slide_outputs(
            slide_id=slide_id,
            slide_dir=slide_dir,
            master_path=master_path,
            master=normalized_master,
            width=width,
            height=height,
            background=background,
            default_duration_sec=default_duration_sec,
            input_group_count=len(groups),
            source_sha256=source_sha256,
            normalized_background_pixel_count=normalized_background_pixel_count,
            warnings=warnings,
            build_fingerprint=build_fingerprint,
        )
        publish_slide_outputs(slide_dir, production_slide_dir)
        return

    scene = {
        "slide_id": slide_id,
        "source_visual_draft": str(master_path),
        "visual_source": "master_reveal_layers",
        "canvas": {"width": width, "height": height, "background": background},
        "layers": layers,
        "composition": {
            "method": MASKED_COMPOSITION_METHOD,
            "pipeline_version": PIPELINE_VERSION,
            "manual_mask_only": True,
            "background_source": "canvas.background",
            "source_image_used_for_background": False,
            "cutout_method": "mask_boundary_connected_white_soft_alpha",
            "cutout_source": "raw_pair" if raw_master_path is not None else "normalized_master",
            "cutout_hard_min_channel": cutout_hard_min_channel,
            "static_header_in_base": bool(static_group_reports),
        },
    }
    duration = max(
        default_duration_sec,
        max((float(event["at"]) + float(event["duration"]) for event in events), default=0.0) + 0.5,
    )
    dual_state_qa, dual_qa_warnings = evaluate_dual_state_reveal_qa(
        source_master,
        base_image,
        dynamic_layer_images,
        background_rgb,
    )
    warnings.extend(dual_qa_warnings)

    write_json(slide_dir / "scene.json", scene)
    write_json(slide_dir / "animation_timeline.json", {
        "slide_id": slide_id,
        "duration_sec": round(duration, 3),
        "events": events,
    })
    write_json(slide_dir / "reveal_report.json", {
        "slide_id": slide_id,
        "method": MASKED_COMPOSITION_METHOD,
        "pipeline_version": PIPELINE_VERSION,
        "manual_mask_only": True,
        "background": background,
        "background_source": "canvas.background",
        "source_image_used_for_background": False,
        "cutout": {
            "method": "mask_boundary_connected_white_soft_alpha",
            "hard_min_channel": cutout_hard_min_channel,
            "hard_max_chroma": MASK_CUTOUT_HARD_MAX_CHROMA,
            "soft_min_channel": MASK_CUTOUT_SOFT_MIN_CHANNEL,
            "soft_max_chroma": MASK_CUTOUT_SOFT_MAX_CHROMA,
            "feather_px": MASK_CUTOUT_FEATHER_PX,
            "enclosed_white_preserved": True,
            "white_decontamination": True,
            "pale_preservation": raw_master_path is not None,
            "source": "raw_pair" if raw_master_path is not None else "normalized_master",
        },
        "source_sha256": source_sha256,
        "raw_source_sha256": raw_source_sha256,
        "build_fingerprint": build_fingerprint,
        "static_groups": static_group_reports,
        "warnings": warnings,
        "dual_state_qa": dual_state_qa,
        "input_group_count": len(groups),
        "group_count": len(group_reports),
        "layer_count": len(layers),
        "fallback_full_slide": False,
        "groups": group_reports,
    })
    publish_slide_outputs(slide_dir, production_slide_dir)


def _slide_reveal_cache_fingerprint(
    slide: dict[str, Any],
    canvas: dict[str, Any],
    source_sha256: str,
    raw_source_sha256: str,
) -> str:
    from mask_manifest_versions import effective_mask_slide

    payload = {
        "pipeline_version": PIPELINE_VERSION,
        "canvas": canvas,
        "source_sha256": source_sha256,
        "raw_source_sha256": raw_source_sha256,
        "slide": effective_mask_slide(slide),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def scene_inputs_match(slide_dir: Path, slide: dict[str, Any], manifest_canvas: dict[str, Any]) -> bool:
    """Check the same per-page identity as compose_slide, independent of cache preference.

    A manifest may be re-saved or another page rebuilt without changing this
    scene. Never follow imported paths here: only check the project's own draft.
    """
    draft = slide_dir / "visual_draft.png"
    if not isinstance(slide, dict) or slide.get("master", draft.name) != draft.name:
        return False
    try:
        canvas = {**DEFAULT_CANVAS, **(manifest_canvas or {}), **(slide.get("canvas") or {})}
        raw_sha = ""
        raw = resolve_mask_source_master(draft)
        if raw is not None:
            with Image.open(raw) as source:
                if source.size == (int(canvas["width"]), int(canvas["height"])):
                    raw_sha = sha256_file(raw)
        fingerprint = _slide_reveal_cache_fingerprint(slide, canvas, sha256_file(draft), raw_sha)
        return _slide_reveal_cache_valid(slide_dir, fingerprint, check_cache_switch=False)
    except (OSError, TypeError, ValueError, KeyError):
        return False


def _slide_reveal_cache_valid(
    production_slide_dir: Path, expected_fingerprint: str, *, check_cache_switch: bool = True,
) -> bool:
    if check_cache_switch and os.environ.get("PPT_STUDIO_REVEAL_CACHE", "1").strip() == "0":
        return False
    report_path = production_slide_dir / "reveal_report.json"
    scene_path = production_slide_dir / "scene.json"
    timeline_path = production_slide_dir / "animation_timeline.json"
    if not (report_path.is_file() and scene_path.is_file() and timeline_path.is_file()):
        return False
    try:
        report = read_json(report_path)
        if report.get("pipeline_version") != PIPELINE_VERSION:
            return False
        if report.get("build_fingerprint") != expected_fingerprint:
            return False
        timeline = read_json(timeline_path)
        if not bindable_timeline(timeline, report.get("slide_id")):
            return False
        scene = read_json(scene_path)
        for layer in scene.get("layers") or []:
            asset = str(layer.get("asset") or "")
            if asset and not (production_slide_dir / asset).is_file():
                return False
        bg_asset = str(((scene.get("canvas") or {}).get("background_asset")) or "")
        if bg_asset and not (production_slide_dir / bg_asset).is_file():
            return False
        return True
    except Exception:
        return False


def build_manifest(
    manifest: dict[str, Any],
    manifest_path: Path,
    repo_root: Path,
    slide_id: str = "",
) -> int:
    if manifest.get("version") != "reveal_v1":
        raise RevealBuildError("Manifest version must be reveal_v1")
    canvas = {
        **DEFAULT_CANVAS,
        **(manifest.get("canvas") if isinstance(manifest.get("canvas"), dict) else {}),
    }
    slides = manifest.get("slides")
    if not isinstance(slides, list) or not slides:
        raise RevealBuildError("Manifest must contain non-empty slides[]")
    selected_slides = [
        slide for slide in slides
        if not slide_id or (isinstance(slide, dict) and str(slide.get("slide_id") or "") == slide_id)
    ]
    if slide_id and not selected_slides:
        raise RevealBuildError(f"Slide not found in manifest: {slide_id}")
    for slide in selected_slides:
        if not isinstance(slide, dict):
            raise RevealBuildError("Each slide must be an object")
    if len(selected_slides) <= 1:
        for slide in selected_slides:
            compose_slide(slide, manifest_path.parent, repo_root, canvas)
    else:
        from concurrent.futures import ThreadPoolExecutor

        workers = min(4, max(2, (os.cpu_count() or 2) // 2), len(selected_slides))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reveal-build") as pool:
            futures = [
                pool.submit(compose_slide, slide, manifest_path.parent, repo_root, canvas)
                for slide in selected_slides
            ]
            for fut in futures:
                fut.result()
    return len(selected_slides)


def compose_preview_image(slide_dir: Path, output_path: Path) -> None:
    """Composite the production scene layers into a static review PNG."""
    scene = read_json(slide_dir / "scene.json")
    canvas = scene.get("canvas") if isinstance(scene.get("canvas"), dict) else {}
    width = max(1, int(canvas.get("width", 1920)))
    height = max(1, int(canvas.get("height", 1080)))
    layers = scene.get("layers")
    if not isinstance(layers, list) or not layers:
        raise RevealBuildError(f"Scene has no previewable layers: {slide_dir}")
    preview = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    for layer in sorted(
        (item for item in layers if isinstance(item, dict)),
        key=lambda item: int(item.get("z_index", 0)),
    ):
        asset = slide_dir / str(layer.get("asset") or "")
        if not asset.exists():
            raise RevealBuildError(f"Missing preview layer: {asset}")
        image = Image.open(asset).convert("RGBA")
        if image.size != (width, height):
            image = image.resize((width, height), Image.Resampling.LANCZOS)
        preview = Image.alpha_composite(preview, image)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    preview.convert("RGB").save(output_path, format="PNG")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build exact manual-mask reveal assets.")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--repo-root", default=Path("."), type=Path)
    parser.add_argument("--slide-id", default="")
    parser.add_argument("--preview-output", type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        manifest_path = args.manifest.resolve()
        manifest_payload = read_json(manifest_path)
        count = build_manifest(
            manifest_payload,
            manifest_path,
            args.repo_root.resolve(),
            slide_id=str(args.slide_id or "").strip(),
        )
        if args.preview_output:
            if not args.slide_id:
                raise RevealBuildError("--preview-output requires --slide-id")
            preview_slide = next(
                (
                    slide for slide in manifest_payload.get("slides", []) or []
                    if isinstance(slide, dict) and str(slide.get("slide_id") or "") == str(args.slide_id)
                ),
                None,
            )
            if preview_slide is None:
                raise RevealBuildError(f"Slide not found in manifest: {args.slide_id}")
            preview_slide_dir = resolve_path(
                str(preview_slide["slide_dir"]),
                manifest_path.parent,
                manifest_path.parent,
                args.repo_root.resolve(),
            )
            compose_preview_image(
                preview_slide_dir,
                args.preview_output.resolve(),
            )
    except RevealBuildError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Built {PIPELINE_VERSION} reveal assets for {count} slide(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
