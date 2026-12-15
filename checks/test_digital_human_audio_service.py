import json
from pathlib import Path
import subprocess
import wave

import pytest

import digital_human_audio_service as service
from scripts.media_tools import probe_media_duration_sec, resolve_media_tool


def setup_audio(root):
    ids = ["slide_001", "slide_002"]
    planning = root / "planning"
    planning.mkdir()
    (planning / "visual_contract.json").write_text(json.dumps({"slides": [{"slide_id": sid} for sid in ids]}))
    files = []
    for sid in ids:
        path = root / "slides" / sid / "voice.mp3"
        path.parent.mkdir(parents=True)
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x00\x00" * 16000)
        files.append(path)
    return ids, files, root / "planning/digital_human/audio_full.mp3"


def export(root, ids, files, output, gap=0, runner=subprocess.run):
    return service.export_full_audio(root, ids, files, output, gap=gap,
        ffmpeg=resolve_media_tool("ffmpeg"), run_command=runner, probe=probe_media_duration_sec)


def test_zero_gap_complete_export_reuses_current_audio_and_rejects_missing_pages(tmp_path):
    ids, files, output = setup_audio(tmp_path)
    result = export(tmp_path, ids, files, output)
    assert result["slides"] == 2 and result["gap_sec"] == 0
    assert abs(result["duration_sec"] - 2) < .15
    assert service.full_audio_current(tmp_path)
    before = output.read_bytes(), output.stat().st_mtime_ns
    assert export(tmp_path, ids, files, output, runner=lambda *_a, **_k: pytest.fail("no-op export reran FFmpeg"))["reused"]
    assert (output.read_bytes(), output.stat().st_mtime_ns) == before
    files[1].unlink()
    assert not service.full_audio_current(tmp_path)
    with pytest.raises(ValueError, match="slide_002"):
        export(tmp_path, ids, files, output)
    assert output.read_bytes() == before[0]


def test_changed_input_during_export_cannot_replace_previous_audio(tmp_path):
    ids, files, output = setup_audio(tmp_path)
    export(tmp_path, ids, files, output)
    before = output.read_bytes()
    def runner(command, **kwargs):
        result = subprocess.run(command, **kwargs)
        if Path(command[-1]).name == "full.mp3":
            files[0].write_bytes(b"changed input")
        return result
    with pytest.raises(service.FullAudioConflict):
        export(tmp_path, ids, files, output, gap=.6, runner=runner)
    assert output.read_bytes() == before
    assert not list(output.parent.glob("audio-export-*"))


def test_metadata_failure_restores_previous_audio(tmp_path, monkeypatch):
    ids, files, output = setup_audio(tmp_path)
    export(tmp_path, ids, files, output)
    record = output.with_suffix(".source.json")
    before = output.read_bytes(), record.read_bytes()
    original = service.write_json_atomic
    calls = []
    def writer(path, payload):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("controlled metadata failure")
        original(path, payload)
    monkeypatch.setattr(service, "write_json_atomic", writer)
    with pytest.raises(OSError):
        export(tmp_path, ids, files, output, gap=.6)
    assert (output.read_bytes(), record.read_bytes()) == before
    assert not list(output.parent.glob("*.rollback"))


def test_presenter_audio_follows_render_timing_and_becomes_stale_on_edit(tmp_path):
    ids, files, output = setup_audio(tmp_path)
    for path in files:
        subprocess.run([resolve_media_tool("ffmpeg"), "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=800:duration=1", "-f", "wav", str(path)], check=True)
    for index, sid in enumerate(ids):
        folder = tmp_path / "slides" / sid
        (folder / "audio_timeline.json").write_text(json.dumps({"audio_start_sec": .45, "duration_sec": 1.45, "segments": []}))
        animation = {"events": [{"at": 0, "duration": 2.4}], "duration_sec": 2.4} if index == 0 else {"events": []}
        (folder / "animation_timeline.json").write_text(json.dumps(animation))
    result = service.export_full_audio(tmp_path, ids, files, output, gap=.4,
        ffmpeg=resolve_media_tool("ffmpeg"), run_command=subprocess.run,
        probe=probe_media_duration_sec, align_to_video=True)
    record = json.loads(output.with_suffix(".source.json").read_text())
    assert record["timeline"][0]["audio_offset_frames"] == 14
    assert record["timeline"][1]["start_frame"] == 72
    assert result["duration_sec"] == pytest.approx(4.25, abs=.12)
    detection = subprocess.run([resolve_media_tool("ffmpeg"), "-hide_banner", "-i", str(output), "-af",
                                "silencedetect=noise=-35dB:d=0.1", "-f", "null", "-"],
                               capture_output=True, text=True, check=True)
    import re
    ends = [float(value) for value in re.findall(r"silence_end: ([0-9.]+)", detection.stderr)]
    assert ends[:2] == pytest.approx([14 / 30, (72 + 14) / 30], abs=.06)
    assert service.full_audio_current(tmp_path, require_timeline=True)
    (tmp_path / "slides" / ids[1] / "audio_timeline.json").write_text(json.dumps({"audio_start_sec": .8, "duration_sec": 1.8, "segments": []}))
    assert not service.full_audio_current(tmp_path, require_timeline=True)


def test_fractional_page_budget_matches_presenter_source_seek_and_srt(tmp_path):
    from digital_human_source_service import footage_offset
    from render_frame_plan import frame_windows
    from subtitle_export_service import build_subtitle_export

    ids = [f"s{i:02}" for i in range(20)]
    (tmp_path / "planning").mkdir()
    (tmp_path / "planning/visual_contract.json").write_text(json.dumps({"slides": [{"slide_id": sid} for sid in ids]}))
    for sid in ids:
        folder = tmp_path / "slides" / sid
        folder.mkdir(parents=True)
        (folder / "audio_timeline.json").write_text('{"audio_start_sec":0.05,"duration_sec":4.61,"segments":[]}')
        (folder / "animation_timeline.json").write_text('{"events":[]}')
        (folder / "subtitles.srt").write_text('1\n00:00:00,000 --> 00:00:01,000\nCaption\n')
    pages = [{"start_sec": round(i * 5.01, 3), "duration_sec": 5.01} for i in range(20)]
    plan = frame_windows(pages, 30, 100.2)
    timeline = service.presenter_timeline(tmp_path, ids)
    assert [(item["start_frame"], item["end_frame"]) for item in timeline] == plan
    assert timeline[-1]["end_frame"] == 3006
    assert footage_offset(tmp_path, ids[-1]) == plan[-1][0] / 30
    seconds = (plan[-1][0] + 2) / 30
    millis = round((seconds % 60) * 1000)
    timestamp = f"00:{int(seconds // 60):02}:{millis // 1000:02},{millis % 1000:03}"
    assert f"{timestamp} --> " in build_subtitle_export(tmp_path, ids).content


@pytest.fixture
def course_voice(tmp_path, monkeypatch):
    """Two real local audio files; only the voice-profile lookup is synthetic."""
    import digital_human_routes as routes
    import tts_service
    from checks.test_digital_human_impact import FakeProject, FakeSession

    ids, files, output = setup_audio(tmp_path)
    project = FakeProject(tmp_path)
    runtime = {"voice_id": "demo", "speed": "1.0"}
    monkeypatch.setattr(routes, "_project_or_404", lambda *_: project)
    monkeypatch.setattr(tts_service, "current_tts_cache_key", lambda _: runtime)
    for sid, audio in zip(ids, files):
        folder = audio.parent
        text = folder / "tts_text.txt"
        text.write_text(sid + " 原始旁白", encoding="utf-8")
        (folder / "tts_metadata.json").write_text(json.dumps({
            "synthesis_input_sha256": service.sha256_file(text), "request": runtime,
        }))
        (folder / "subtitles.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nDemo\n")
        (folder / "audio_timeline.json").write_text('{"audio_start_sec":0,"duration_sec":1.0,"segments":[]}')
    return project, FakeSession(), runtime, files, output


def test_export_rechecks_stale_text_voice_and_download_without_losing_previous_file(course_voice, monkeypatch):
    from fastapi import HTTPException
    import digital_human_routes as routes
    import tts_service

    project, db, runtime, files, output = course_voice
    pid = project.id
    # The independent MP3 export must not require an extra audio confirmation.
    assert routes.export_full_audio(pid, {}, db)["success"]
    assert routes.export_full_audio(pid, {}, db)["reused"]
    assert routes.get_full_audio(pid, db).headers["cache-control"] == "no-store"
    before = output.read_bytes(), output.stat().st_mtime_ns

    def blocked(reason):
        for action in (lambda: routes.export_full_audio(pid, {}, db),
                       lambda: routes.export_full_audio(pid, {"align_to_video": False}, db),
                       lambda: routes.get_full_audio(pid, db)):
            with pytest.raises(HTTPException) as error:
                action()
            assert error.value.status_code == 409
            assert reason in error.value.detail, error.value.detail
        assert (output.read_bytes(), output.stat().st_mtime_ns) == before

    first = files[0].with_name("tts_text.txt")
    original = first.read_bytes()
    first.write_text("报名取消，改于明年举行。", encoding="utf-8")
    blocked("第 1 页")
    config = routes.get_dh_config(pid, db)
    assert config["audio_ready"] == {"slide_001": False, "slide_002": True}
    assert config["audio_ready_count"] == 1 and "补齐音频" in config["audio_export_issue"]
    first.write_bytes(original)
    runtime["voice_id"] = "changed"
    blocked("语音配置")
    runtime["voice_id"] = "demo"
    monkeypatch.setattr(tts_service, "_ACTIVE_TTS_SLIDES", {(pid, "slide_002")})
    blocked("第 2 页正在生成")
    tts_service._ACTIVE_TTS_SLIDES.clear()
    assert routes.export_full_audio(pid, {}, db)["reused"], "unchanged after undo"
    monkeypatch.setattr(tts_service, "current_tts_cache_key", lambda _: None)
    blocked("无法核对")


def test_inflight_voice_edit_blocks_publication_and_changed_timeline_blocks_download(course_voice, monkeypatch):
    from fastapi import HTTPException
    import digital_human_routes as routes

    project, db, runtime, files, output = course_voice
    assert routes.export_full_audio(project.id, {}, db)["success"]
    old = output.read_bytes(), output.with_suffix(".source.json").read_bytes()
    timeline = files[0].with_name("audio_timeline.json")
    timeline.write_text('{"audio_start_sec":0.5,"duration_sec":1.5,"segments":[]}')
    with pytest.raises(HTTPException) as error:
        routes.get_full_audio(project.id, db)
    assert error.value.status_code == 409 and "时间线" in error.value.detail
    original_run = subprocess.run

    def editing_runner(command, **kwargs):
        result = original_run(command, **kwargs)
        if Path(command[-1]).name == "full.mp3":
            runtime["speed"] = "1.4"
        return result

    monkeypatch.setattr(routes.subprocess, "run", editing_runner)
    with pytest.raises(HTTPException) as error:
        routes.export_full_audio(project.id, {}, db)
    assert error.value.status_code == 409 and "语音配置" in error.value.detail
    assert (output.read_bytes(), output.with_suffix(".source.json").read_bytes()) == old
    assert not list(output.parent.glob("audio-export-*"))
