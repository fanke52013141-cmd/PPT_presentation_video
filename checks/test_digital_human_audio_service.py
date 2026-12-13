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
