"""Normalize reusable live footage and run the isolated LatentSync 1.6 CLI."""

import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory

from repository_paths import REPO_ROOT, latentsync_runtime_paths
from runtime_support import run_subprocess_killable
from scripts.media_tools import probe_media_duration_sec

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


def _run(command: list[str], label: str, *, cwd: str | None = None, timeout: int = 300) -> None:
    result = run_subprocess_killable(command, cwd=cwd, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout_sec=timeout)
    if result.returncode:
        raise ValueError(f"{label}失败：{(result.stderr or result.stdout or '')[-1500:]}")


def normalize_footage(source: Path, destination: Path, ffmpeg: str) -> float:
    _run([ffmpeg, "-nostdin", "-y", "-i", str(source), "-map", "0:v:0", "-an",
          "-vf", "fps=25,scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264",
          "-crf", "16", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(destination)], "实拍底片转码")
    duration = probe_media_duration_sec(destination)
    if not duration:
        raise ValueError("实拍底片时长无效")
    return duration


def synthesize(footage: Path, audio: Path, output: Path, ffmpeg: str, *,
               offset_sec: float, sync_mode: str, page_windows=()) -> None:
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
    scratch.mkdir(exist_ok=True)
    launcher = Path(REPO_ROOT) / "scripts/run_latentsync_inference.py"
    with TemporaryDirectory(prefix="latentsync-", dir=scratch) as directory:
        work = Path(directory).resolve()
        wav, segment, inferred, muxed = (work / filename for filename in
                                        ("voice.wav", "segment.mp4", "inferred.mp4", "result.mp4"))
        _run([ffmpeg, "-nostdin", "-y", "-i", str(audio), "-vn", "-ac", "1", "-ar", "44100",
              "-c:a", "pcm_s16le", str(wav)], "旁白转换")
        duration = probe_media_duration_sec(wav)
        source_duration = probe_media_duration_sec(footage)
        if not duration or not source_duration:
            raise ValueError("底片或旁白时长无效")
        frame_offset = round(offset_sec * 25)
        source_frames = max(1, round(source_duration * 25))
        page_starts = [0]
        accumulated = 0.0
        for window in page_windows[:-1]:
            accumulated += window
            boundary = round(accumulated * 25)
            if page_starts[-1] < boundary < round(duration * 25):
                page_starts.append(boundary)
        boundaries = [*page_starts, round(duration * 25)]
        clips = []
        for index, (start, end) in enumerate(zip(boundaries, boundaries[1:])):
            length = (end - start) / 25
            offset = ((frame_offset + start) % source_frames) / 25
            _run([ffmpeg, "-nostdin", "-y", "-stream_loop", "-1", "-ss", f"{offset:.3f}",
                  "-i", str(footage), "-t", f"{length + 0.12:.3f}", "-an",
                  "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", str(segment)], "裁切实拍底片")
            window_audio = work / "window.wav"
            _run([ffmpeg, "-nostdin", "-y", "-ss", str(start / 25), "-i", str(wav),
                  "-t", str(length), str(window_audio)], "裁切页面旁白")
            clip = work / f"clip_{index}.mp4"
            command = [str(python), str(launcher), "--unet_config_path", str(config),
                  "--inference_ckpt_path", str(checkpoint), "--inference_steps", str(steps),
                  "--guidance_scale", "1.5", "--video_path", str(segment),
                  "--audio_path", str(window_audio), "--video_out_path", str(clip),
                  "--temp_dir", str(work / f"inference-{index}")]
            if deepcache:
                command.append("--enable_deepcache")
            _run(command, "LatentSync 1.6 推理", cwd=str(repository),
                 timeout=10800 if sync_mode == "detailed" else 3600)
            clip_duration = probe_media_duration_sec(clip)
            if not clip_duration or abs(clip_duration - length) > 0.25:
                raise ValueError("LatentSync 页面输出与旁白的时长差超过 0.25 秒")
            exact_clip = work / f"page_{index}.mp4"
            _run([ffmpeg, "-nostdin", "-y", "-i", str(clip), "-an", "-vf",
                  f"fps=25,tpad=stop_mode=clone:stop_duration=0.25", "-frames:v", str(end-start),
                  "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", str(exact_clip)], "校准页面视频时长")
            clips.append(exact_clip.name)
        listing = work / "concat.txt"
        listing.write_text("".join(f"file {name}\n" for name in clips), encoding="ascii")
        _run([ffmpeg, "-nostdin", "-y", "-f", "concat", "-safe", "1", "-i", str(listing),
              "-an", "-c:v", "copy", str(inferred)], "拼接页面视频")
        inferred_duration = probe_media_duration_sec(inferred)
        if not inferred_duration or abs(inferred_duration - duration) > 0.25:
            raise ValueError("LatentSync 输出与原旁白的时长差超过 0.25 秒")
        _run([ffmpeg, "-nostdin", "-y", "-i", str(inferred), "-i", str(audio), "-map", "0:v:0",
              "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
              "-movflags", "+faststart", "-shortest", str(muxed)], "回填原旁白")
        result_duration = probe_media_duration_sec(muxed)
        if not result_duration or abs(result_duration - duration) > 0.25:
            raise ValueError("回填后的成品与原旁白的时长差超过 0.25 秒")
        # The model checkout and application data may reside on different drives.
        with NamedTemporaryFile(prefix=".presenter-", suffix=".mp4", dir=output.parent, delete=False) as stream:
            staged = Path(stream.name)
        try:
            shutil.copyfile(muxed, staged)
            staged.replace(output)
        finally:
            staged.unlink(missing_ok=True)
