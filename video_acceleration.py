"""Bounded render budgets and live FFmpeg encoder selection."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Callable, Iterable


ACCELERATION_MODES = frozenset({"auto", "gpu", "cpu"})


@dataclass(frozen=True)
class VideoEncoderSelection:
    """The encoder selected for an optional ffmpeg re-encode stage."""

    encoder: str
    mode: str
    hardware: bool
    fallback_reason: str | None = None


_HARDWARE_ENCODERS = (
    ("h264_nvenc", "nvidia"),
    ("h264_qsv", "intel"),
    ("h264_amf", "amd"),
)


def normalize_render_acceleration(value: object) -> str:
    """Return a stable acceleration mode for persisted or environment config."""

    mode = str(value or "auto").strip().lower()
    return mode if mode in ACCELERATION_MODES else "auto"


def parse_ffmpeg_video_encoders(output: object) -> frozenset[str]:
    """Extract the supported H.264 encoder names from ``ffmpeg -encoders``.

    ffmpeg formats this output in columns whose flag prefix differs slightly
    among releases, so matching the encoder token itself is more robust than
    parsing column offsets.
    """

    text = str(output or "")
    advertised = set(re.findall(r"\bh264_(?:nvenc|qsv|amf)\b", text))
    if re.search(r"\blibx264\b", text):
        advertised.add("libx264")
    return frozenset(advertised)


def select_video_encoder(
    acceleration: object,
    available_encoders: Iterable[str],
    *,
    probe: Callable[[str], bool] | None = None,
) -> VideoEncoderSelection:
    """Try advertised devices in preference order; never downgrade explicit GPU mode."""
    mode = normalize_render_acceleration(acceleration)
    available = {str(item).strip().lower() for item in available_encoders}
    if mode == "cpu":
        return VideoEncoderSelection("libx264", mode, False)
    attempted = False
    for encoder, _vendor in _HARDWARE_ENCODERS:
        if encoder in available:
            attempted = True
            if probe is None or probe(encoder):
                return VideoEncoderSelection(encoder, mode, True)
    if mode == "gpu":
        if attempted:
            raise RuntimeError("GPU 编码不可用：试编码未通过，请检查显卡驱动或切换为自动 / CPU。")
        raise RuntimeError(
            "GPU 编码不可用：当前 FFmpeg 未提供 h264_nvenc、"
            "h264_qsv 或 h264_amf 编码器。"
        )
    return VideoEncoderSelection(
        "libx264",
        mode,
        False,
        fallback_reason=(
            "hardware_h264_probe_failed" if attempted else "hardware_h264_encoder_not_advertised"
        ),
    )


def encoder_reencode_arguments(encoder: str) -> list[str]:
    """Return conservative quality settings for a selected H.264 encoder."""

    if encoder == "h264_nvenc":
        return ["-preset", "p5", "-rc", "vbr", "-cq", "19", "-b:v", "0"]
    if encoder == "h264_qsv":
        return ["-global_quality", "18"]
    if encoder == "h264_amf":
        return ["-quality", "balanced", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20"]
    return ["-preset", "veryfast", "-crf", "18"]


def available_render_cpus() -> int:
    """Respect the actual worker limits, including Linux nproc's OpenMP cap."""
    limits = [os.cpu_count() or 1]
    if hasattr(os, "process_cpu_count"):
        limits.append(os.process_cpu_count() or limits[0])
    if hasattr(os, "sched_getaffinity"):
        try:
            limits.append(len(os.sched_getaffinity(0)))
        except OSError:
            pass
    for key in ("OMP_NUM_THREADS", "OMP_THREAD_LIMIT"):
        try:
            limit = int(os.environ.get(key, "").split(",")[0])
            if limit > 0:
                limits.append(limit)
        except ValueError:
            pass
    if os.name == "posix":
        try:
            quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
            if int(quota) > 0 and int(period) > 0:
                limits.append(max(1, int(quota) // int(period)))
        except (OSError, ValueError):
            pass
    return max(1, min(limits))


def render_budget(configured: int, workers: int, pending: int) -> tuple[int, int]:
    """One budget for all parallel slide workers, not a full budget per worker."""
    total = max(1, min(12, configured, available_render_cpus()))
    active = max(1, min(total, 3, workers, pending))
    return active, total // active
