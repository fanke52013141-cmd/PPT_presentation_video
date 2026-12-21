"""Normalize reusable live footage and run LatentSync 1.6 (persistent worker + paged cache)."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from digital_human_pipeline import (
    ProgressFn,
    orchestrate_paged_lipsync,
)
from digital_human_worker_pool import (
    WorkerProtocolError,
    get_or_create_worker,
    persistent_worker_enabled,
)
from repository_paths import REPO_ROOT, latentsync_runtime_paths
from runtime_support import run_subprocess_killable
from scripts.media_tools import probe_media_duration_sec

logger = logging.getLogger("PPTStudio.LatentSync")

_SYNC_PRESETS = {
    "fast": (12, True),
    "accurate": (20, True),
    "detailed": (30, False),
}


def missing_runtime_files() -> list[str]:
    repository, python, config, checkpoint = latentsync_runtime_paths()
    files = (repository / "scripts/inference.py", python, config, checkpoint,
             repository / "checkpoints/whisper/tiny.pt")
    missing = [str(path) for path in files if not path.is_file() or not path.stat().st_size]
    expected = {repository / "checkpoints/whisper/tiny.pt": 75_572_083}
    if not os.environ.get("PPT_DIGITAL_HUMAN_LATENTSYNC_CKPT"):
        expected[checkpoint] = 5_072_222_488
    for path, size in expected.items():
        if str(path) not in missing and (
            path.stat().st_size != size or path.with_name(path.name + ".aria2").exists()
        ):
            missing.append(str(path))
    return missing


def _default_run(command: list[str], label: str, *, cwd: str | None = None, timeout: int = 300) -> None:
    result = run_subprocess_killable(command, cwd=cwd, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout_sec=timeout)
    if result.returncode:
        raise ValueError(f"{label}失败：{(result.stderr or result.stdout or '')[-1500:]}")


_run = _default_run


def normalize_footage(source: Path, destination: Path, ffmpeg: str) -> float:
    _run([ffmpeg, "-nostdin", "-y", "-i", str(source), "-map", "0:v:0", "-an",
          "-vf", "fps=25,scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264",
          "-crf", "16", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(destination)], "实拍底片转码")
    duration = probe_media_duration_sec(destination)
    if not duration:
        raise ValueError("实拍底片时长无效")
    return duration


def _build_oneshot_command(
    python: Path,
    launcher: Path,
    config: Path,
    checkpoint: Path,
    *,
    steps: int,
    deepcache: bool,
    segment: Path,
    window_audio: Path,
    clip: Path,
    temp_dir: Path,
) -> list[str]:
    command = [
        str(python), str(launcher),
        "--unet_config_path", str(config),
        "--inference_ckpt_path", str(checkpoint),
        "--inference_steps", str(steps),
        "--guidance_scale", "1.5",
        "--video_path", str(segment),
        "--audio_path", str(window_audio),
        "--video_out_path", str(clip),
        "--temp_dir", str(temp_dir),
    ]
    if deepcache:
        command.append("--enable_deepcache")
    return command


def synthesize(
    footage: Path,
    audio: Path,
    output: Path,
    ffmpeg: str,
    *,
    offset_sec: float,
    sync_mode: str,
    page_windows=(),
    page_audio_hashes=(),
    cache_dir: Optional[Path] = None,
    on_progress: Optional[ProgressFn] = None,
    enable_silence_bypass: Optional[bool] = None,
    enable_persistent_worker: Optional[bool] = None,
    alpha_footage: Optional[Path] = None,
    alpha_output: Optional[Path] = None,
) -> dict[str, int]:
    missing = missing_runtime_files()
    if missing:
        raise ValueError("LatentSync 1.6 缺少运行文件：" + ", ".join(missing))
    if sync_mode not in _SYNC_PRESETS:
        raise ValueError("请选择有效的口型质量档位")
    steps, deepcache = _SYNC_PRESETS[sync_mode]
    repository, python, config, checkpoint = latentsync_runtime_paths()
    # Upstream also invokes FFmpeg internally and expects shell-safe paths.
    if any(char.isspace() or char in '&|<>^()%!"' for char in str(repository)):
        raise ValueError("LatentSync 仓库路径不能包含空格或命令行特殊字符")

    scratch = repository / ".pptstudio-work"
    launcher = Path(REPO_ROOT) / "scripts/run_latentsync_inference.py"
    worker_script = Path(REPO_ROOT) / "scripts/latentsync_worker.py"
    infer_timeout = 10800 if sync_mode == "detailed" else 3600

    # Keep one-shot invocation when _run is monkeypatched in isolated unit tests.
    use_persistent = (
        persistent_worker_enabled(enable_persistent_worker)
        and _run is _default_run
        and worker_script.is_file()
    )
    persistent_failed = False

    def infer_clip(segment: Path, window_audio: Path, clip: Path, temp_dir: Path) -> None:
        nonlocal persistent_failed
        if use_persistent and not persistent_failed:
            worker_cmd = [
                str(python), str(worker_script),
                "--unet_config_path", str(config),
                "--inference_ckpt_path", str(checkpoint),
            ]
            if deepcache:
                worker_cmd.append("--enable_deepcache")
            worker_key = ("latentsync", str(repository), str(python), str(config), str(checkpoint), deepcache)
            try:
                worker = get_or_create_worker(
                    worker_key,
                    name="LatentSync-1.6",
                    command=worker_cmd,
                    cwd=repository,
                )
                worker.call(
                    {
                        "cmd": "infer",
                        "video_path": str(segment),
                        "audio_path": str(window_audio),
                        "video_out_path": str(clip),
                        "inference_steps": steps,
                        "guidance_scale": 1.5,
                        "seed": 1247,
                        "temp_dir": str(temp_dir),
                    },
                    timeout_sec=float(infer_timeout),
                )
                return
            except WorkerProtocolError as exc:
                logger.warning("LatentSync persistent worker unavailable, falling back to one-shot: %s", exc)
                persistent_failed = True

        command = _build_oneshot_command(
            python, launcher, config, checkpoint,
            steps=steps, deepcache=deepcache,
            segment=segment, window_audio=window_audio,
            clip=clip, temp_dir=temp_dir,
        )
        _run(command, "LatentSync 1.6 推理", cwd=str(repository), timeout=infer_timeout)

    engine_revision = f"{config.name}:{checkpoint.name}"
    return orchestrate_paged_lipsync(
        footage=footage,
        audio=audio,
        output=output,
        ffmpeg=ffmpeg,
        runner=_run,
        infer_clip=infer_clip,
        engine_name="latentsync",
        engine_revision=engine_revision,
        sync_mode=sync_mode,
        offset_sec=offset_sec,
        page_windows=page_windows,
        page_audio_hashes=page_audio_hashes,
        scratch_root=scratch,
        cache_dir=cache_dir,
        on_progress=on_progress,
        enable_silence_bypass=enable_silence_bypass,
        alpha_footage=alpha_footage,
        alpha_output=alpha_output,
    )
