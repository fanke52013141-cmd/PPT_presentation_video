import json
import os
from pathlib import Path
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tts_artifacts import (artifact_paths, artifact_status, build_confirmation_payload,
                           confirmation_path, remove_outputs, timeline_duration_sec)
from artifact_fingerprint import sha256_file


def _write(path: Path, value: str = "data") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def test_paths_and_incomplete_status() -> None:
    with tempfile.TemporaryDirectory() as value:
        run_dir = Path(value)
        paths = artifact_paths(run_dir, "slide_001")
        assert paths["audio"] == (run_dir / "slides" / "slide_001" / "voice.mp3").resolve()
        _write(paths["audio"], "audio")
        status = artifact_status(run_dir, "slide_001")
        assert status["audio_exists"] is True
        assert status["complete"] is False
        assert status["audio_bytes"] == 5
        assert status["audio_revision"] == artifact_status(run_dir, "slide_001")["audio_revision"]
        _write(paths["audio"], "other")
        os.utime(paths["audio"], (100, 100))
        assert status["audio_revision"] != artifact_status(run_dir, "slide_001")["audio_revision"]
        assert status["missing_artifacts"] == ["metadata", "srt", "timeline"]


def test_complete_and_stale_status() -> None:
    with tempfile.TemporaryDirectory() as value:
        run_dir = Path(value)
        paths = artifact_paths(run_dir, "slide_001")
        _write(paths["text"], "original narration")
        _write(paths["audio"], "audio")
        _write(paths["metadata"], json.dumps({"synthesis_input_sha256": sha256_file(paths["text"])}))
        _write(paths["srt"], "subtitle")
        _write(paths["timeline"], json.dumps({"audio_content_duration_sec": 2.5}))
        assert artifact_status(run_dir, "slide_001")["complete"] is True

        time = 1000
        for key in ("audio", "metadata", "srt", "timeline"):
            os.utime(paths[key], (time, time))
        _write(paths["text"], "new narration")
        for input_time in (time - 10, time, time + 0.3):
            os.utime(paths["text"], (input_time, input_time))
            status = artifact_status(run_dir, "slide_001")
            assert status["stale_reason"] == "narration_changed"
            assert status["stale"] is True and status["complete"] is False


def test_only_previously_confirmed_legacy_hashes_can_be_reused() -> None:
    with tempfile.TemporaryDirectory() as value:
        run_dir = Path(value)
        slide_id = "slide_001"
        paths = artifact_paths(run_dir, slide_id)
        for key in ("text", "audio", "srt", "metadata", "timeline"):
            _write(paths[key], "{}")
        before = artifact_status(run_dir, slide_id)
        assert before["stale_reason"] == "unverified_legacy_audio" and not before["complete"]
        _write(confirmation_path(run_dir), json.dumps(
            build_confirmation_payload(run_dir, [slide_id], confirmation_mode="user_reviewed"),
        ))
        assert artifact_status(run_dir, slide_id)["complete"]
        _write(paths["text"], "changed")
        assert artifact_status(run_dir, slide_id)["stale_reason"] == "unverified_legacy_audio"
        paths["text"].unlink()
        assert artifact_status(run_dir, slide_id)["stale_reason"] == "narration_input_missing"


def test_duration_prefers_content_and_preserves_zero() -> None:
    with tempfile.TemporaryDirectory() as value:
        timeline = Path(value) / "timeline.json"
        _write(timeline, json.dumps({"audio_content_duration_sec": 0, "duration_sec": 9}))
        assert timeline_duration_sec(timeline) == 0.0
        _write(timeline, json.dumps({"duration_sec": 3.25}))
        assert timeline_duration_sec(timeline) == 3.25
        _write(timeline, "not-json")
        assert timeline_duration_sec(timeline) is None


def test_remove_outputs_keeps_text_source() -> None:
    with tempfile.TemporaryDirectory() as value:
        paths = artifact_paths(value, "slide_001")
        for key, path in paths.items():
            if key != "slide_dir":
                _write(path)
        removed = remove_outputs(paths)
        assert len(removed) == 4
        assert paths["text"].exists()
        assert all(not paths[key].exists() for key in ("audio", "metadata", "srt", "timeline"))


if __name__ == "__main__":
    test_paths_and_incomplete_status()
    test_complete_and_stale_status()
    test_only_previously_confirmed_legacy_hashes_can_be_reused()
    test_duration_prefers_content_and_preserves_zero()
    test_remove_outputs_keeps_text_source()
    print("TTS artifact checks passed")
