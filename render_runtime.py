"""Local video-runtime checks shared by one-click planning and the renderer.

These probes only inspect configuration and files. They never start a browser,
install packages, download Chrome, or run a model.
"""
from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import sys
from typing import Any

from project_config_runtime import get_config_value


def slide_cache_allowed(project: Any, *, bgm_enabled: bool) -> bool:
    return (
        os.environ.get("PPT_STUDIO_REMOTION_SLIDE_CACHE", "1").strip() != "0"
        and get_config_value(project, "render.slide_clip_cache", True) is not False
        and not bgm_enabled
    )


def static_frames_allowed(*, subtitles: bool) -> bool:
    return not subtitles and os.environ.get("PPT_STUDIO_STATIC_SLIDE_FFMPEG", "1").strip() != "0"


def static_slide_layout(slide: dict[str, Any]) -> bool:
    """Check the layout, independent of ephemeral public asset paths."""
    if (slide.get("animation_timeline") or {}).get("events") or (
        slide.get("annotation_timeline") or {}
    ).get("events") or slide.get("digital_human"):
        return False
    if float((slide.get("audio_timeline") or {}).get("audio_start_sec") or 0) != 0:
        return False
    scene = slide.get("scene") if isinstance(slide.get("scene"), dict) else {}
    layers = scene.get("layers") if isinstance(scene.get("layers"), list) else []
    if not layers:
        return True
    if len(layers) != 1 or not isinstance(layers[0], dict):
        return False
    canvas = scene.get("canvas") if isinstance(scene.get("canvas"), dict) else {}
    layer = layers[0]
    return (
        layer.get("role") == "full_slide" and layer.get("type") == "png"
        and layer.get("box") == {"x": 0, "y": 0, "w": canvas.get("width"), "h": canvas.get("height")}
        and layer.get("opacity", 1) == 1 and not layer.get("cutout_asset")
    )


def _executable(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0 and os.access(path, os.X_OK)
    except (OSError, ValueError):
        return False


def remotion_browser(remotion_dir: Path) -> Path | None:
    """Resolve the same executable passed to both whole-video and single-page CLI calls."""
    custom = os.environ.get("PPT_STUDIO_REMOTION_BROWSER", "").strip()
    if custom:
        path = Path(custom)
        return path if path.is_absolute() and _executable(path) else None
    # Remotion 4.0.481 BrowserFetcher; the Windows path is also in portable_release.py.
    arm = platform.machine().lower() in {"aarch64", "arm64"}
    target = {
        "win32": "win64",
        "darwin": "mac-arm64" if arm else "mac-x64",
        "linux": "linux-arm64" if arm else "linux64",
    }.get(sys.platform)
    if not target:
        return None
    shell = "chrome-headless-shell"
    folder = remotion_dir / "node_modules" / ".remotion" / shell / target / f"{shell}-{target}"
    names = (f"{shell}.exe",) if sys.platform == "win32" else (shell, "headless_shell")
    return next((path.resolve() for name in names if _executable(path := folder / name)), None)


def remotion_browser_args(remotion_dir: Path) -> list[str]:
    path = remotion_browser(remotion_dir)
    return [f"--browser-executable={path}"] if path else []


def remotion_runtime_errors(remotion_dir: Path) -> list[str]:
    """Fail before generation if a required dynamic render cannot run locally."""
    errors = []
    if not (remotion_dir / "package.json").is_file() or not (remotion_dir / "src/index.tsx").is_file():
        errors.append("Remotion 工程不完整（package.json 或 src/index.tsx 缺失），请修复安装。")
    modules = remotion_dir / "node_modules"
    cli = modules / ".bin" / ("remotion.cmd" if sys.platform == "win32" else "remotion")
    packages = ("@remotion/cli", "@remotion/renderer", "@remotion/bundler", "remotion", "react", "react-dom")
    installed = _executable(cli) and all((modules / name / "package.json").is_file() for name in packages)
    # A portable build can ship preinstalled dependencies and npx without npm.
    tools = ["node", "npx"] if installed else ["node", "npx", "npm"]
    missing = [
        name for name in tools
        if not shutil.which(f"{name}.cmd" if sys.platform == "win32" and name != "node" else name)
    ]
    if missing:
        errors.append(f"未找到 Node.js 工具（{'、'.join(missing)}），请安装含 npm 的 Node.js 并重启应用。")
    if not installed:
        errors.append("Remotion 渲染依赖未就绪。请使用完整便携包，或在 scripts/remotion 依次执行 npm ci 和 npx remotion browser ensure。")
    elif not remotion_browser(remotion_dir):
        if os.environ.get("PPT_STUDIO_REMOTION_BROWSER", "").strip():
            errors.append("PPT_STUDIO_REMOTION_BROWSER 无效，请指定本地 Chrome 或 Chromium 可执行文件的绝对路径。")
        else:
            errors.append("缺少 Remotion 浏览器。请在 scripts/remotion 执行 npx remotion browser ensure，或指定 PPT_STUDIO_REMOTION_BROWSER。")
    return errors
