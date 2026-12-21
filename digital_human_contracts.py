"""Shared digital-human presenter constants, defaults and config loading.

This module is source-owned and dependency-light: it must stay importable by
HTTP routes, the Agent contract, project-state observation and the render
service without importing FastAPI, a database session or the application
module.  The single source of truth for accepted enum values lives here so the
Web UI validation and the Agent capability schema cannot drift apart.
"""

from __future__ import annotations

from enum import Enum
import json
import math
from pathlib import Path
import re
from typing import Any

from digital_human_geometry import normalize_circle, normalize_video_crop

DEFAULT_CIRCLE = {"cx": 0.85, "cy": 0.76, "r": 0.12}
SMALL_WINDOW_ENGINE_RADIUS_THRESHOLD = 0.22


class DigitalHumanMode(str, Enum):
    """Supported presenter modes (single source for Web and Agent schema)."""

    latentsync = "latentsync"
    upload = "upload"


class DigitalHumanEngine(str, Enum):
    """Lip-sync inference engine selection for live-footage mode."""

    auto = "auto"
    musetalk = "musetalk"
    latentsync = "latentsync"


class DigitalHumanMattingMode(str, Enum):
    """Background removal strategy when presenter window shape is 'cutout'."""

    auto = "auto"
    chromakey = "chromakey"
    ai = "ai"


class DigitalHumanMotionSource(str, Enum):
    default = "default"
    custom = "custom"


class DigitalHumanShortVideoPolicy(str, Enum):
    reject = "reject"
    loop = "loop"


class DigitalHumanSyncMode(str, Enum):
    fast = "fast"
    accurate = "accurate"
    detailed = "detailed"


#: Live footage lip-sync or direct finished-video upload.
DIGITAL_HUMAN_MODES = tuple(mode.value for mode in DigitalHumanMode)
DIGITAL_HUMAN_DEFAULT_MODE = DigitalHumanMode.latentsync.value

#: Dual-engine selection: auto routes small fast windows to MuseTalk 1.5 and
#: large/high-precision windows to LatentSync 1.6 (with automatic single-engine fallback).
DIGITAL_HUMAN_ENGINES = tuple(engine.value for engine in DigitalHumanEngine)
DIGITAL_HUMAN_DEFAULT_ENGINE = DigitalHumanEngine.auto.value

#: Background matting strategy for transparent half-body cutout mode.
MATTING_MODES = tuple(mode.value for mode in DigitalHumanMattingMode)
DEFAULT_MATTING_MODE = DigitalHumanMattingMode.auto.value
DEFAULT_MATTING_COLOR = "auto"
DEFAULT_MATTING_SIMILARITY = 0.15
DEFAULT_MATTING_BLEND = 0.08
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

#: Driving motion source for portrait mode: the bundled platform template or a
#: project-owned custom upload.
MOTION_SOURCES = tuple(source.value for source in DigitalHumanMotionSource)
DEFAULT_MOTION_SOURCE = DigitalHumanMotionSource.default.value

#: Short uploaded-video handling: reject or loop the uploaded presenter video.
SHORT_VIDEO_POLICIES = tuple(policy.value for policy in DigitalHumanShortVideoPolicy)
DEFAULT_SHORT_VIDEO_POLICY = DigitalHumanShortVideoPolicy.reject.value
SYNC_MODES = tuple(mode.value for mode in DigitalHumanSyncMode)

#: Presenter window shapes ('cutout' = borderless transparent half-body presenter).
WINDOW_SHAPES = ("circle", "rect", "cutout")
DEFAULT_WINDOW_SHAPE = "circle"

CONFIG_FILENAME = "digital_human.json"
DIGI_DIRNAME = "digital_human"


def normalize_engine(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in DIGITAL_HUMAN_ENGINES else DIGITAL_HUMAN_DEFAULT_ENGINE


def normalize_matting_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in MATTING_MODES else DEFAULT_MATTING_MODE


def normalize_matting_color(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.lower() == "auto":
        return DEFAULT_MATTING_COLOR
    if not text.startswith("#") and len(text) == 6:
        text = "#" + text
    return text.upper() if _HEX_COLOR_RE.match(text) else DEFAULT_MATTING_COLOR


def normalize_matting_similarity(value: Any) -> float:
    try:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError()
    except (TypeError, ValueError):
        return DEFAULT_MATTING_SIMILARITY
    return round(min(0.50, max(0.05, parsed)), 3)


def normalize_matting_blend(value: Any) -> float:
    try:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError()
    except (TypeError, ValueError):
        return DEFAULT_MATTING_BLEND
    return round(min(0.30, max(0.0, parsed)), 3)


def default_config() -> dict[str, Any]:
    """Return a fresh project digital-human configuration with all defaults."""
    return {
        "enabled": False,
        "mode": DIGITAL_HUMAN_DEFAULT_MODE,
        "engine": DIGITAL_HUMAN_DEFAULT_ENGINE,
        "motion_source": DEFAULT_MOTION_SOURCE,
        "upload_start_sec": 0.0,
        "upload_short_video_policy": DEFAULT_SHORT_VIDEO_POLICY,
        "shape": DEFAULT_WINDOW_SHAPE,  # 窗口形状 'circle' | 'rect' | 'cutout'
        "matting_mode": DEFAULT_MATTING_MODE,
        "matting_color": DEFAULT_MATTING_COLOR,
        "matting_similarity": DEFAULT_MATTING_SIMILARITY,
        "matting_blend": DEFAULT_MATTING_BLEND,
        "avatar_id": "",
        "sync_mode": "fast",
        "circle": dict(DEFAULT_CIRCLE),  # 框在页面位置(cx,cy) + 大小(r)
        "video": {"ox": 0.5, "oy": 0.5, "zoom": 1.0},  # 视频与框相对位置
        "position": None,
        "border": {"width": 2, "color": "#FFFFFF"},
        "slides": {},
    }


def config_path(run_dir: str | Path) -> Path:
    """Return the canonical project config path for a run directory."""
    return Path(run_dir).resolve() / "planning" / CONFIG_FILENAME


class InvalidPresenterConfig(ValueError):
    pass


def load_config(run_dir: str | Path, *, strict: bool = False) -> dict[str, Any]:
    """Normalize the saved config, distinguishing missing from damaged files."""
    path = config_path(run_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("expected config object")
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        if strict:
            raise InvalidPresenterConfig("讲师配置损坏，请返回第 7 步重新保存，再生成 MP4。") from exc
        raw = {}
    cfg = default_config()
    cfg.update({key: value for key, value in raw.items() if key in cfg})
    cfg["circle"] = normalize_circle(cfg["circle"], DEFAULT_CIRCLE)
    cfg["video"] = normalize_video_crop(cfg["video"])
    if not isinstance(cfg.get("slides"), dict):
        cfg["slides"] = {}
    if cfg.get("shape") not in WINDOW_SHAPES:
        cfg["shape"] = DEFAULT_WINDOW_SHAPE
    cfg["engine"] = normalize_engine(cfg.get("engine"))
    cfg["matting_mode"] = normalize_matting_mode(cfg.get("matting_mode"))
    cfg["matting_color"] = normalize_matting_color(cfg.get("matting_color"))
    cfg["matting_similarity"] = normalize_matting_similarity(cfg.get("matting_similarity"))
    cfg["matting_blend"] = normalize_matting_blend(cfg.get("matting_blend"))
    if cfg.get("mode") not in DIGITAL_HUMAN_MODES:
        # Former portrait configs are readable, but a new job needs footage
        # from the current engine. Historical jobs use their own recovery data.
        cfg.update(mode=DIGITAL_HUMAN_DEFAULT_MODE, avatar_id="")
    return cfg


def digital_human_render_config(config: dict) -> dict:
    """Project only active composition settings; generation inputs stay separate."""
    if not config.get("enabled"):
        return {"enabled": False}
    result = {key: config.get(key) for key in (
        "enabled", "mode", "shape", "position",
    )}
    result["circle"] = normalize_circle(config.get("circle"), DEFAULT_CIRCLE)
    result["video"] = normalize_video_crop(config.get("video"))
    # Matting settings affect rendered pixels only when transparent cutout is active.
    if result.get("shape") == "cutout":
        result["matting_mode"] = normalize_matting_mode(config.get("matting_mode"))
        result["matting_color"] = normalize_matting_color(config.get("matting_color"))
        result["matting_similarity"] = normalize_matting_similarity(config.get("matting_similarity"))
        result["matting_blend"] = normalize_matting_blend(config.get("matting_blend"))
    # border was saved by older clients but never rendered. Compatibility
    # keeps its record; changes must not invalidate an identical MP4.
    if config.get("mode") == "upload":
        result["upload_start_sec"] = config.get("upload_start_sec", 0)
        result["upload_short_video_policy"] = config.get("upload_short_video_policy", "reject")
    return result
