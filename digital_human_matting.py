"""One-time portrait video matting & real-time chroma/color keying for borderless presenters (P2).

Supports two complementary transparent-background paths:
1. Precomputed AI alpha matte (``<video>.alpha.mp4`` + ``.alpha.json`` seal):
   computed ONCE when an avatar is uploaded (via optional RobustVideoMatting,
   MatAnyone, or rembg) and sliced in exact frame lockstep with lip-sync output.
2. Zero-GPU real-time chroma/color keying (FFmpeg ``chromakey`` + ``despill``
   for green/blue screens, or ``colorkey`` for clean solid walls), with automatic
   border-pixel background color detection on frame 0.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import math
from pathlib import Path
import statistics
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Optional

from artifact_fingerprint import sha256_file
from digital_human_contracts import (
    DEFAULT_MATTING_BLEND,
    DEFAULT_MATTING_COLOR,
    DEFAULT_MATTING_MODE,
    DEFAULT_MATTING_SIMILARITY,
    normalize_matting_blend,
    normalize_matting_color,
    normalize_matting_mode,
    normalize_matting_similarity,
)
from repository_paths import matting_runtime_paths
from runtime_support import run_subprocess_killable
from scripts.media_tools import probe_video_metadata

logger = logging.getLogger("PPTStudio.DigitalHumanMatting")

ALPHA_MATTE_SCHEMA = "alpha-matte-v1"


def available_matting_backends() -> dict[str, bool]:
    """Report which matting backends are currently runnable on this host."""
    rvm_repo, rvm_python, matanyone_repo, matanyone_python = matting_runtime_paths()
    rvm_ready = (
        rvm_python.is_file()
        and (rvm_repo / "inference.py").is_file()
        and any((rvm_repo / name).is_file() for name in (
            "rvm_mobilenetv3.pth", "rvm_resnet50.pth",
            "checkpoints/rvm_mobilenetv3.pth", "checkpoints/rvm_resnet50.pth",
        ))
    )
    matanyone_ready = (
        matanyone_python.is_file()
        and (matanyone_repo / "inference_matanyone.py").is_file()
    )
    rembg_ready = importlib.util.find_spec("rembg") is not None
    return {
        "chromakey": True,
        "rvm": rvm_ready,
        "matanyone": matanyone_ready,
        "rembg": rembg_ready,
    }


def alpha_matte_path_for(video_path: Path) -> Path:
    return video_path.with_suffix(".alpha.mp4")


def alpha_matte_seal_path(video_path: Path) -> Path:
    return video_path.with_suffix(".alpha.json")


def seal_alpha_matte(source_video: Path, alpha_path: Path, *, backend: str) -> None:
    source_hash = sha256_file(source_video)
    alpha_hash = sha256_file(alpha_path)
    if not source_hash or not alpha_hash:
        return
    seal = alpha_matte_seal_path(source_video)
    payload = {
        "schema": ALPHA_MATTE_SCHEMA,
        "source_sha256": source_hash,
        "alpha_sha256": alpha_hash,
        "backend": backend,
    }
    tmp = seal.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(seal)


def valid_alpha_matte(source_video: Path) -> Optional[Path]:
    """Return the paired grayscale alpha video if it exists and matches source_video."""
    alpha_path = alpha_matte_path_for(source_video)
    if not alpha_path.is_file() or alpha_path.stat().st_size <= 0:
        return None
    seal_path = alpha_matte_seal_path(source_video)
    if seal_path.is_file():
        try:
            seal = json.loads(seal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if seal.get("schema") != ALPHA_MATTE_SCHEMA:
            return None
        if seal.get("source_sha256") != sha256_file(source_video):
            return None
        if seal.get("alpha_sha256") and seal.get("alpha_sha256") != sha256_file(alpha_path):
            return None
    if probe_video_metadata(alpha_path) is None:
        return None
    return alpha_path


def classify_key_color(rgb: tuple[int, int, int]) -> str:
    """Classify a sampled or user-chosen background color as green, blue, or solid."""
    r, g, b = rgb
    if g >= 85 and (g - max(r, b)) >= 30:
        return "green"
    if b >= 85 and (b - max(r, g)) >= 30:
        return "blue"
    return "solid"


def parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


def detect_background_color(video_path: Path, ffmpeg: str) -> dict[str, Any]:
    """Sample upper-left/upper-right corner strips of frame 0 to identify backdrop color."""
    from PIL import Image

    with TemporaryDirectory(prefix="dh-bgdetect-") as tmp:
        frame_path = Path(tmp) / "frame0.png"
        proc = run_subprocess_killable(
            [
                ffmpeg, "-nostdin", "-y",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale=160:-2",
                str(frame_path),
            ],
            timeout_sec=30.0,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0 or not frame_path.is_file():
            return {"hex": "#00FF00", "rgb": (0, 255, 0), "screen_type": "green", "uniform": False}

        with Image.open(frame_path) as raw_img:
            img = raw_img.convert("RGB")
            w, h = img.size
            px = img.load()
            margin_x = max(4, w // 8)
            margin_y = max(4, h // 6)
            samples: list[tuple[int, int, int]] = []
            # Sample top-left, top-right, and upper side edges (avoiding center head/shoulders).
            for y in range(0, margin_y):
                for x in range(0, margin_x):
                    samples.append(px[x, y])
                for x in range(max(0, w - margin_x), w):
                    samples.append(px[x, y])
            for y in range(margin_y, min(h, h // 2)):
                for x in range(0, max(2, margin_x // 2)):
                    samples.append(px[x, y])
                for x in range(max(0, w - max(2, margin_x // 2)), w):
                    samples.append(px[x, y])

    if not samples:
        return {"hex": "#00FF00", "rgb": (0, 255, 0), "screen_type": "green", "uniform": False}

    med_r = int(round(statistics.median(p[0] for p in samples)))
    med_g = int(round(statistics.median(p[1] for p in samples)))
    med_b = int(round(statistics.median(p[2] for p in samples)))
    dists = [
        math.sqrt((p[0] - med_r) ** 2 + (p[1] - med_g) ** 2 + (p[2] - med_b) ** 2)
        for p in samples
    ]
    spread = statistics.mean(dists) if dists else 0.0
    rgb = (med_r, med_g, med_b)
    return {
        "hex": f"#{med_r:02X}{med_g:02X}{med_b:02X}",
        "rgb": rgb,
        "screen_type": classify_key_color(rgb),
        "uniform": spread < 35.0,
    }


def _find_rvm_checkpoint(rvm_repo: Path) -> Optional[tuple[Path, str]]:
    candidates = (
        (rvm_repo / "rvm_mobilenetv3.pth", "mobilenetv3"),
        (rvm_repo / "checkpoints/rvm_mobilenetv3.pth", "mobilenetv3"),
        (rvm_repo / "rvm_resnet50.pth", "resnet50"),
        (rvm_repo / "checkpoints/rvm_resnet50.pth", "resnet50"),
    )
    for path, variant in candidates:
        if path.is_file() and path.stat().st_size > 0:
            return path, variant
    return None


def prepare_alpha_matte(
    source_video: Path,
    ffmpeg: str,
    *,
    preferred_backend: str = "auto",
    timeout_sec: float = 1800.0,
) -> Optional[Path]:
    """Compute and cache a synchronized grayscale alpha matte ``<source>.alpha.mp4`` once.

    Returns the validated alpha matte path when an AI video matting backend
    (RobustVideoMatting / rembg) is installed locally, or ``None`` when none is
    installed (callers seamlessly fall back to real-time chromakey/colorkey).
    """
    existing = valid_alpha_matte(source_video)
    if existing is not None:
        return existing

    backends = available_matting_backends()
    rvm_repo, rvm_python, _, _ = matting_runtime_paths()
    target = alpha_matte_path_for(source_video)

    if preferred_backend in ("auto", "rvm") and backends["rvm"]:
        found = _find_rvm_checkpoint(rvm_repo)
        if found is not None:
            ckpt, variant = found
            with TemporaryDirectory(prefix="dh-rvm-", dir=source_video.parent) as tmp:
                raw_alpha = Path(tmp) / "alpha_raw.mp4"
                norm_alpha = Path(tmp) / "alpha_norm.mp4"
                proc = run_subprocess_killable(
                    [
                        str(rvm_python), "inference.py",
                        "--variant", variant,
                        "--checkpoint", str(ckpt),
                        "--device", "cuda",
                        "--input-source", str(source_video.resolve()),
                        "--output-type", "video",
                        "--output-alpha", str(raw_alpha),
                        "--output-video-mbps", "8",
                    ],
                    cwd=str(rvm_repo),
                    timeout_sec=timeout_sec,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode == 0 and raw_alpha.is_file() and raw_alpha.stat().st_size > 0:
                    norm_proc = run_subprocess_killable(
                        [
                            ffmpeg, "-nostdin", "-y",
                            "-i", str(raw_alpha),
                            "-an", "-vf", "fps=25,format=gray,format=yuv420p",
                            "-c:v", "libx264", "-crf", "16", "-movflags", "+faststart",
                            str(norm_alpha),
                        ],
                        timeout_sec=300.0,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    if norm_proc.returncode == 0 and norm_alpha.is_file():
                        with NamedTemporaryFile(prefix=".alpha-", suffix=".mp4", dir=target.parent, delete=False) as tf:
                            staged = Path(tf.name)
                        try:
                            staged.write_bytes(norm_alpha.read_bytes())
                            staged.replace(target)
                        finally:
                            staged.unlink(missing_ok=True)
                        seal_alpha_matte(source_video, target, backend=f"rvm:{variant}")
                        return target
                logger.warning("RVM matting failed (code=%s): %s", proc.returncode, (proc.stderr or "")[-400:])

    if preferred_backend in ("auto", "rembg") and backends["rembg"]:
        try:
            import rembg  # type: ignore
            from PIL import Image

            session = rembg.new_session("u2net_human_seg")
            with TemporaryDirectory(prefix="dh-rembg-", dir=source_video.parent) as tmp:
                frames_dir = Path(tmp) / "frames"
                masks_dir = Path(tmp) / "masks"
                frames_dir.mkdir()
                masks_dir.mkdir()
                ext_proc = run_subprocess_killable(
                    [
                        ffmpeg, "-nostdin", "-y",
                        "-i", str(source_video),
                        "-vf", "fps=25",
                        str(frames_dir / "%06d.png"),
                    ],
                    timeout_sec=300.0,
                    capture_output=True,
                    text=True,
                )
                if ext_proc.returncode == 0:
                    frame_files = sorted(frames_dir.glob("*.png"))
                    for frame_file in frame_files:
                        with Image.open(frame_file) as img:
                            mask = rembg.remove(img, session=session, only_mask=True)
                            mask.convert("L").save(masks_dir / frame_file.name, format="PNG")
                    if frame_files:
                        enc_proc = run_subprocess_killable(
                            [
                                ffmpeg, "-nostdin", "-y",
                                "-framerate", "25",
                                "-i", str(masks_dir / "%06d.png"),
                                "-c:v", "libx264", "-crf", "16",
                                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                                str(target.with_suffix(".tmp.mp4")),
                            ],
                            timeout_sec=300.0,
                            capture_output=True,
                            text=True,
                        )
                        staged = target.with_suffix(".tmp.mp4")
                        if enc_proc.returncode == 0 and staged.is_file():
                            staged.replace(target)
                            seal_alpha_matte(source_video, target, backend="rembg:u2net_human_seg")
                            return target
                        staged.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("rembg matting failed: %s", exc)

    return None


def build_cutout_filter(
    *,
    base_digi_chain: str,
    scaled_w: int,
    scaled_h: int,
    crop_x: int,
    crop_y: int,
    diameter: int,
    digi_video: Path,
    ffmpeg: str,
    matting_mode: str = DEFAULT_MATTING_MODE,
    matting_color: str = DEFAULT_MATTING_COLOR,
    matting_similarity: float = DEFAULT_MATTING_SIMILARITY,
    matting_blend: float = DEFAULT_MATTING_BLEND,
    alpha_input_index: Optional[int] = None,
) -> tuple[str, dict[str, Any]]:
    """Build FFmpeg filtergraph producing RGBA ``[digi]`` for borderless half-body overlay."""
    mode = normalize_matting_mode(matting_mode)
    color = normalize_matting_color(matting_color)
    similarity = normalize_matting_similarity(matting_similarity)
    blend = normalize_matting_blend(matting_blend)

    if alpha_input_index is not None and mode in ("auto", "ai"):
        alpha_chain = (
            f"[{alpha_input_index}:v]scale={scaled_w}:{scaled_h},"
            f"crop={diameter}:{diameter}:{crop_x}:{crop_y}:exact=1,setsar=1,format=gray[digi_mask]"
        )
        digi_filter = (
            f"{base_digi_chain},format=rgba[digi_rgb];"
            f"{alpha_chain};"
            f"[digi_rgb][digi_mask]alphamerge=shortest=1[digi]"
        )
        return digi_filter, {"matting_backend": "alpha_matte", "key_color": None}

    if color == "auto":
        detected = detect_background_color(digi_video, ffmpeg)
        key_hex = detected["hex"]
        screen_type = detected["screen_type"]
    else:
        key_hex = color
        screen_type = classify_key_color(parse_hex_rgb(key_hex))

    ff_color = "0x" + key_hex.lstrip("#")
    if screen_type in ("green", "blue"):
        digi_filter = (
            f"{base_digi_chain},format=rgba,"
            f"chromakey=color={ff_color}:similarity={similarity:.3f}:blend={blend:.3f},"
            f"despill=type={screen_type}[digi]"
        )
        backend = f"chromakey:{screen_type}"
    else:
        digi_filter = (
            f"{base_digi_chain},format=rgba,"
            f"colorkey=color={ff_color}:similarity={similarity:.3f}:blend={blend:.3f}[digi]"
        )
        backend = "colorkey:solid"

    return digi_filter, {"matting_backend": backend, "key_color": key_hex}
