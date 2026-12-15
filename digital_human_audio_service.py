"""Complete, snapshot-checked audio export for the optional presenter stage."""

import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import uuid

from artifact_fingerprint import sha256_file
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_storage import slide_dir
from render_frame_plan import RENDER_FPS, frame_index, frame_windows
from visual_contract_service import read_contract_slide_ids


FULL_AUDIO_SOURCE_VERSION = "digital_human_full_audio_v1"
PRESENTER_TIMELINE_VERSION = "presenter_render_timeline_v2"
PRESENTER_LEGACY_TIMELINE_VERSION = "presenter_render_timeline_v1"
PRESENTER_RENDER_FPS = RENDER_FPS


class FullAudioConflict(RuntimeError):
    pass


def audio_inputs(run_dir, ids):
    return [{"slide_id": sid, "sha256": sha256_file(slide_dir(run_dir, sid) / "voice.mp3")} for sid in ids]


def presenter_slide_timing(run_dir, slide_id: str) -> tuple[float, float]:
    """Return effective page duration and local audio offset in seconds."""
    from scripts.build_remotion_props import align_audio_timeline_to_voice, compute_slide_presentation_duration

    folder = slide_dir(run_dir, slide_id)
    try:
        audio = json.loads((folder / "audio_timeline.json").read_text(encoding="utf-8-sig"))
        animation_path = folder / "animation_timeline.json"
        animation = json.loads(animation_path.read_text(encoding="utf-8-sig")) if animation_path.is_file() else {}
        aligned = align_audio_timeline_to_voice(audio, folder / "voice.mp3")
        duration = compute_slide_presentation_duration(aligned, animation)
        offset = float(aligned.get("audio_start_sec") or 0)
        if not math.isfinite(duration) or duration <= 0 or not math.isfinite(offset) or offset < 0:
            raise ValueError("invalid slide timing")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"页面 {slide_id} 时间线尚未就绪，请先确认旁白和 Mask") from exc
    return duration, offset


def presenter_timeline(run_dir, ids):
    """Mirror Remotion's per-slide starts, audio offsets and rounded frames."""
    timeline = []
    pages = []
    cursor = 0.0
    fps = PRESENTER_RENDER_FPS
    for sid in ids:
        duration, offset = presenter_slide_timing(run_dir, sid)
        pages.append({"start_sec": round(cursor, 3), "duration_sec": duration})
        timeline.append({"slide_id": sid, "audio_offset_frames": frame_index(offset, fps)})
        cursor += duration
    if not timeline:
        raise ValueError("尚无可用的分镜时间线")
    for item, (start, end) in zip(timeline, frame_windows(pages, fps, round(cursor, 3))):
        item.update(start_frame=start, end_frame=end)
    return timeline


def full_audio_current(run_dir, *, require_timeline=False):
    root = Path(run_dir)
    output = root / "planning/digital_human/audio_full.mp3"
    try:
        record = json.loads(output.with_suffix(".source.json").read_text(encoding="utf-8"))
        ids = read_contract_slide_ids(run_dir)
        current = bool(ids and record.get("schema_version") == FULL_AUDIO_SOURCE_VERSION and record["inputs"] == audio_inputs(run_dir, ids)
                       and record["output_sha256"] == sha256_file(output))
        if not current:
            return False
        if record.get("timeline_version") in {PRESENTER_TIMELINE_VERSION, PRESENTER_LEGACY_TIMELINE_VERSION}:
            return record.get("timeline") == presenter_timeline(run_dir, ids)
        return not require_timeline
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def export_full_audio(run_dir, ids, audio_files, output, *, gap, ffmpeg, run_command, probe,
                      align_to_video=False, validate_inputs=None):
    if isinstance(gap, bool) or not math.isfinite(float(gap)):
        raise ValueError("页间隔必须是有限秒数")
    gap = max(0.0, min(3.0, float(gap)))
    if not ids or len(ids) != len(audio_files):
        raise ValueError("未找到完整的页面音频")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    record_path = output.with_suffix(".source.json")
    with tempfile.TemporaryDirectory(prefix="audio-export-", dir=output.parent) as temporary:
        directory = Path(temporary)
        with project_artifact_lock(run_dir):
            # Text/voice settings can change while voice.mp3 and its checksum
            # remain untouched. Check inside both critical sections, including
            # the cache-hit path, without holding the project lock over FFmpeg.
            if validate_inputs is not None:
                validate_inputs()
            missing = [sid for sid, path in zip(ids, audio_files)
                       if not Path(path).is_file() or Path(path).stat().st_size <= 0]
            if missing:
                raise ValueError("以下页面缺少音频，请先完成合成：" + "、".join(missing))
            snapshot = audio_inputs(run_dir, ids)
            timeline = presenter_timeline(run_dir, ids) if align_to_video else None
            if full_audio_current(run_dir):
                record = json.loads(record_path.read_text(encoding="utf-8"))
                if ((align_to_video and record.get("timeline") == timeline and record.get("timeline_version") in {PRESENTER_TIMELINE_VERSION, PRESENTER_LEGACY_TIMELINE_VERSION})
                        or (not align_to_video and not record.get("timeline_version") and record.get("gap_sec") == gap)):
                    return {"success": True, "slides": len(ids), "gap_sec": gap,
                        "duration_sec": record["duration_sec"], "bytes": output.stat().st_size, "reused": True}
            sources = []
            for index, path in enumerate(audio_files):
                local = directory / f"source_{index}.mp3"
                shutil.copyfile(path, local)
                sources.append(local)
        def execute(command, timeout):
            result = run_command(command, capture_output=True, text=True, timeout=timeout)
            if result.returncode:
                raise RuntimeError("音频导出失败：" + (result.stderr or "")[-400:])
        normalized = []
        for index, source in enumerate(sources):
            path = directory / f"norm_{index}.wav"
            execute([ffmpeg, "-y", "-i", str(source), "-ar", "44100", "-ac", "2", "-sample_fmt", "s16", str(path)], 120)
            normalized.append(path)
        sequence = []
        def add_silence(seconds):
            if seconds <= 0.00001:
                return
            silence = directory / f"silence_{len(sequence)}.wav"
            execute([ffmpeg, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", str(seconds), "-sample_fmt", "s16", str(silence)], 30)
            sequence.append(silence)
        for index, path in enumerate(normalized):
            if timeline:
                add_silence(timeline[index]["audio_offset_frames"] / PRESENTER_RENDER_FPS)
            sequence.append(path)
            if timeline:
                span = (timeline[index]["end_frame"] - timeline[index]["start_frame"] - timeline[index]["audio_offset_frames"]) / PRESENTER_RENDER_FPS
                voice_duration = probe(path)
                if voice_duration is None or voice_duration > span + 0.04:
                    raise ValueError(f"页面 {ids[index]} 音频超出视频时间线")
                add_silence(max(0, span - voice_duration))
            elif index < len(normalized) - 1:
                add_silence(gap)
        listing = directory / "concat.txt"
        listing.write_text("\n".join("file '" + str(p).replace("\\", "/").replace("'", "'\\''") + "'" for p in sequence), encoding="utf-8")
        candidate = directory / "full.mp3"
        execute([ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-c:a", "libmp3lame", "-b:a", "192k", str(candidate)], 900)
        duration = probe(candidate)
        if duration is None or not math.isfinite(duration) or duration <= 0:
            raise RuntimeError("导出的整段音频无法解码")
        with project_artifact_lock(run_dir):
            if validate_inputs is not None:
                validate_inputs()
            if (read_contract_slide_ids(run_dir) != ids or audio_inputs(run_dir, ids) != snapshot
                    or (timeline is not None and presenter_timeline(run_dir, ids) != timeline)):
                raise FullAudioConflict("导出期间页面或音频已变化，请重新导出整段语音")
            previous_record = record_path.read_bytes() if record_path.exists() else None
            backup = output.with_name(output.name + "." + uuid.uuid4().hex + ".rollback")
            existed = output.exists()
            if existed:
                output.replace(backup)
            try:
                os.replace(candidate, output)
                record = {"schema_version": FULL_AUDIO_SOURCE_VERSION, "inputs": snapshot, "gap_sec": gap,
                    "output_sha256": sha256_file(output), "duration_sec": duration}
                if timeline is not None:
                    record.update(timeline_version=PRESENTER_TIMELINE_VERSION, timeline=timeline)
                write_json_atomic(record_path, record)
            except Exception:
                output.unlink(missing_ok=True)
                if existed:
                    backup.replace(output)
                if previous_record is None:
                    record_path.unlink(missing_ok=True)
                else:
                    write_json_atomic(record_path, json.loads(previous_record))
                raise
            else:
                backup.unlink(missing_ok=True)
    return {"success": True, "slides": len(ids), "gap_sec": gap, "duration_sec": duration, "bytes": output.stat().st_size}
