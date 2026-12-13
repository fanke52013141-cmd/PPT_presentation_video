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
from pathlib import Path
from typing import Any

from digital_human_geometry import normalize_circle, normalize_video_crop

DEFAULT_CIRCLE = {"cx": 0.85, "cy": 0.76, "r": 0.12}


class DigitalHumanMode(str, Enum):
    """Supported presenter modes (single source for Web and Agent schema)."""

    latentsync = "latentsync"
    upload = "upload"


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

#: Driving motion source for portrait mode: the bundled platform template or a
#: project-owned custom upload.
MOTION_SOURCES = tuple(source.value for source in DigitalHumanMotionSource)
DEFAULT_MOTION_SOURCE = DigitalHumanMotionSource.default.value

#: Short uploaded-video handling: reject or loop the uploaded presenter video.
SHORT_VIDEO_POLICIES = tuple(policy.value for policy in DigitalHumanShortVideoPolicy)
DEFAULT_SHORT_VIDEO_POLICY = DigitalHumanShortVideoPolicy.reject.value
SYNC_MODES = tuple(mode.value for mode in DigitalHumanSyncMode)

#: Presenter window shapes.
WINDOW_SHAPES = ("circle", "rect")
DEFAULT_WINDOW_SHAPE = "circle"

CONFIG_FILENAME = "digital_human.json"
DIGI_DIRNAME = "digital_human"


def default_config() -> dict[str, Any]:
    """Return a fresh project digital-human configuration with all defaults."""
    return {
        "enabled": False,
        "mode": DIGITAL_HUMAN_DEFAULT_MODE,
        "motion_source": DEFAULT_MOTION_SOURCE,
        "upload_start_sec": 0.0,
        "upload_short_video_policy": DEFAULT_SHORT_VIDEO_POLICY,
        "shape": DEFAULT_WINDOW_SHAPE,  # 窗口形状 'circle' | 'rect'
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
    # border was saved by older clients but never rendered. Compatibility
    # keeps its record; changes must not invalidate an identical MP4.
    if config.get("mode") == "upload":
        result["upload_start_sec"] = config.get("upload_start_sec", 0)
        result["upload_short_video_policy"] = config.get("upload_short_video_policy", "reject")
    return result
