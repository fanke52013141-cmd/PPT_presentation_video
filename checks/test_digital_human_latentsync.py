"""Real FFmpeg integration with the model process replaced by a CLI stand-in."""

import subprocess
import sys

import pytest

import digital_human_latentsync as latentsync
from scripts.media_tools import probe_media_duration_sec, resolve_media_tool


def test_normalize_slice_wrap_and_publish_with_original_audio(tmp_path, monkeypatch):
    ffmpeg = resolve_media_tool("ffmpeg")
    if not ffmpeg or not resolve_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required")
    source = tmp_path / "live.mov"
    voice = tmp_path / "voice.wav"
    subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=96x64:rate=30:duration=1", "-c:v", "libx264", str(source)], check=True)
    subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=duration=1.6", str(voice)], check=True)
    footage = tmp_path / "base.mp4"
    assert latentsync.normalize_footage(source, footage, ffmpeg) == pytest.approx(1, abs=.04)

    real_run = latentsync._run
    calls = []

    def run(command, label, **kwargs):
        if command[0] != sys.executable:
            return real_run(command, label, **kwargs)
        calls.append(command)
        video = command[command.index("--video_path") + 1]
        audio = command[command.index("--audio_path") + 1]
        output = command[command.index("--video_out_path") + 1]
        return real_run([ffmpeg, "-y", "-i", video, "-i", audio, "-shortest",
                         "-c:v", "copy", "-c:a", "aac", output], "model stand-in")

    monkeypatch.setattr(latentsync, "_run", run)
    monkeypatch.setattr(latentsync, "missing_runtime_files", lambda: [])
    monkeypatch.setattr(latentsync, "latentsync_runtime_paths",
                        lambda: (tmp_path, sys.executable, tmp_path / "config", tmp_path / "weights"))
    result = tmp_path / "result.mp4"
    latentsync.synthesize(footage, voice, result, ffmpeg, offset_sec=.88,
                          sync_mode="fast", page_windows=[.76, .84])
    assert len(calls) == 2
    assert all(call[call.index("--inference_steps") + 1] == "12" for call in calls)
    assert probe_media_duration_sec(result) == pytest.approx(1.6, abs=.08)
