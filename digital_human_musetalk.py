"""Fast small-window MuseTalk 1.5 adapter wired into the shared paged lip-sync pipeline.

Uses 4-8 GB VRAM (3-5x faster than LatentSync 1.6 on RTX 5080) and inherits
per-page incremental caching, silence-span bypass, seamless ping-pong slicing,
synchronized alpha-matte slicing, and real per-page progress reporting.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Optional
import uuid

from artifact_fingerprint import sha256_file
from digital_human_pipeline import (
    ProgressFn,
    orchestrate_paged_lipsync,
)
from digital_human_worker_pool import (
    WorkerProtocolError,
    get_or_create_worker,
    persistent_worker_enabled,
)
from repository_paths import REPO_ROOT, musetalk_runtime_paths
from runtime_support import run_subprocess_killable

logger = logging.getLogger("PPTStudio.MuseTalk")

_MUSETALK_BATCH_PRESETS = {
    "fast": 8,
    "accurate": 4,
    "detailed": 2,
}


def missing_musetalk_files() -> list[str]:
    repository, python, config, checkpoint = musetalk_runtime_paths()
    files = (
        repository / "scripts/realtime_inference.py",
        python,
        config,
        checkpoint,
    )
    return [str(path) for path in files if not path.is_file() or not path.stat().st_size]


def _default_run(
    command: list[str],
    label: str,
    *,
    cwd: str | None = None,
    timeout: int = 300,
    env: Optional[dict[str, str]] = None,
) -> None:
    result = run_subprocess_killable(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout_sec=timeout,
    )
    if result.returncode:
        raise ValueError(f"{label}失败：{(result.stderr or result.stdout or '')[-1500:]}")


_run = _default_run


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
    missing = missing_musetalk_files()
    if missing:
        raise ValueError("MuseTalk 1.5 缺少运行文件：" + ", ".join(missing))
    if sync_mode not in _MUSETALK_BATCH_PRESETS:
        raise ValueError("请选择有效的口型质量档位")

    batch_size = _MUSETALK_BATCH_PRESETS[sync_mode]
    repository, python, config, checkpoint = musetalk_runtime_paths()
    if any(char.isspace() or char in '&|;`$<>^()%!"' for char in str(repository)):
        raise ValueError("MuseTalk 仓库路径不能包含空格或命令行特殊字符")

    ffmpeg_dir = str(Path(ffmpeg).resolve().parent)
    scratch = repository / ".pptstudio-work"
    worker_script = Path(REPO_ROOT) / "scripts/musetalk_worker.py"
    infer_env = dict(os.environ)
    infer_env["PATH"] = ffmpeg_dir + os.pathsep + infer_env.get("PATH", "")
    infer_env["PYTHONUTF8"] = "1"
    infer_env["TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD"] = "1"

    use_persistent = (
        persistent_worker_enabled(enable_persistent_worker)
        and _run is _default_run
        and worker_script.is_file()
    )
    persistent_failed = False

    def infer_clip(segment: Path, window_audio: Path, clip: Path, temp_dir: Path) -> None:
        nonlocal persistent_failed
        temp_dir.mkdir(parents=True, exist_ok=True)
        # Convert segment audio to 16kHz mono WAV as expected by MuseTalk Whisper encoder.
        audio_16k = temp_dir / "voice_16k.wav"
        _run(
            [
                ffmpeg, "-nostdin", "-y",
                "-i", str(window_audio),
                "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le",
                str(audio_16k),
            ],
            "转换 MuseTalk 音频",
        )
        seg_hash = sha256_file(segment) or uuid.uuid4().hex
        avatar_cache_id = "ppt_mt_" + hashlib.sha256(
            f"musetalk-v15:{seg_hash}".encode("utf-8")
        ).hexdigest()[:20]

        if use_persistent and not persistent_failed:
            worker_cmd = [
                str(python), str(worker_script),
                "--unet_config", str(config),
                "--unet_model_path", str(checkpoint),
                "--ffmpeg_dir", ffmpeg_dir,
            ]
            worker_key = ("musetalk", str(repository), str(python), str(config), str(checkpoint))
            try:
                worker = get_or_create_worker(
                    worker_key,
                    name="MuseTalk-1.5",
                    command=worker_cmd,
                    cwd=repository,
                    env=infer_env,
                )
                worker.call(
                    {
                        "cmd": "infer",
                        "video_path": str(segment),
                        "audio_path": str(audio_16k),
                        "video_out_path": str(clip),
                        "avatar_cache_id": avatar_cache_id,
                        "batch_size": batch_size,
                    },
                    timeout_sec=3600.0,
                )
                return
            except WorkerProtocolError as exc:
                logger.warning("MuseTalk persistent worker unavailable, falling back to one-shot: %s", exc)
                persistent_failed = True

        avatar_root = repository / "results/v15/avatars" / avatar_cache_id
        complete_marker = avatar_root / "ppt_preparation.json"
        preparation = not complete_marker.is_file()
        if preparation and avatar_root.exists():
            shutil.rmtree(avatar_root, ignore_errors=True)
        req_id = uuid.uuid4().hex[:12]
        req_config = temp_dir / "request.json"
        req_config.write_text(
            json.dumps({
                avatar_cache_id: {
                    "preparation": preparation,
                    "video_path": str(segment),
                    "bbox_shift": 0,
                    "audio_clips": {req_id: str(audio_16k)},
                }
            }),
            encoding="utf-8",
        )
        _run(
            [
                str(python), "-m", "scripts.realtime_inference",
                "--version", "v15",
                "--inference_config", str(req_config),
                "--unet_config", str(config),
                "--unet_model_path", str(checkpoint),
                "--ffmpeg_path", ffmpeg_dir,
                "--fps", "25",
                "--batch_size", str(batch_size),
            ],
            "MuseTalk 1.5 推理",
            cwd=str(repository),
            timeout=3600,
            env=infer_env,
        )
        generated = avatar_root / "vid_output" / f"{req_id}.mp4"
        if not generated.is_file() or not generated.stat().st_size:
            raise ValueError("MuseTalk 1.5 未生成有效视频")
        shutil.copyfile(generated, clip)
        generated.unlink(missing_ok=True)
        if preparation:
            complete_marker.write_text(json.dumps({"avatar_id": avatar_cache_id}), encoding="utf-8")

    engine_revision = f"musetalk-v15:{config.name}:{checkpoint.name}"
    return orchestrate_paged_lipsync(
        footage=footage,
        audio=audio,
        output=output,
        ffmpeg=ffmpeg,
        runner=_run,
        infer_clip=infer_clip,
        engine_name="musetalk",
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
