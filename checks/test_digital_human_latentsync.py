"""Real FFmpeg integration with the model process replaced by a CLI stand-in."""

import subprocess
import sys

import pytest

import digital_human_latentsync as latentsync
from scripts.media_tools import probe_media_duration_sec, resolve_media_tool


@pytest.mark.parametrize("mode,steps,cache", [
    ("fast", "12", True), ("accurate", "20", True), ("detailed", "30", False),
])
def test_normalize_slice_wrap_and_publish_with_original_audio(tmp_path, monkeypatch, mode, steps, cache):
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
                          sync_mode=mode, page_windows=[.76, .84])
    assert len(calls) == 2
    assert all(call[call.index("--inference_steps") + 1] == steps for call in calls)
    assert all(("--enable_deepcache" in call) == cache for call in calls)
    assert probe_media_duration_sec(result) == pytest.approx(1.6, abs=.08)


def test_worker_preserves_detailed_preset_for_job(tmp_path, monkeypatch):
    import digital_human_service as worker

    avatars = tmp_path / "avatars"
    avatars.mkdir()
    (avatars / "av_test.mp4").write_bytes(b"video")
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(worker, "AVATAR_DIR", avatars)
    monkeypatch.setattr(worker, "JOB_DIR", tmp_path / "jobs")
    monkeypatch.setattr(worker, "_jobs", {})
    monkeypatch.setattr(worker, "latentsync_ready", lambda: True)
    monkeypatch.setattr(worker.threading.Thread, "start", lambda self: None)
    response = worker.create_job({"avatar_id": "av_test", "audio_path": str(audio),
                                  "sync_mode": "detailed"})
    assert worker._jobs[response["job_id"]]["sync_mode"] == "detailed"


def test_worker_does_not_accept_job_if_persistence_fails(tmp_path, monkeypatch):
    from fastapi import HTTPException
    import digital_human_service as worker

    avatars = tmp_path / "avatars"
    avatars.mkdir()
    (avatars / "av_test.mp4").write_bytes(b"video")
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(worker, "AVATAR_DIR", avatars)
    monkeypatch.setattr(worker, "JOB_DIR", tmp_path / "jobs")
    monkeypatch.setattr(worker, "_jobs", {})
    monkeypatch.setattr(worker, "latentsync_ready", lambda: True)
    monkeypatch.setattr(worker.Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(worker.threading.Thread, "start", lambda self: pytest.fail("must not start"))
    with pytest.raises(HTTPException) as error:
        worker.create_job({"avatar_id": "av_test", "audio_path": str(audio)})
    assert error.value.status_code == 503
    assert not worker._jobs
