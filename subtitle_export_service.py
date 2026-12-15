"""Build one standards-compliant SRT file from a project's per-slide subtitles.

This module intentionally has no HTTP or database dependency.  Callers supply the
already-validated project run directory and the current Visual Contract slide
order; that keeps the export tied to the same timeline used by the final video.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from project_storage import UnsafeProjectPath, safe_identifier, slide_file
from scripts.build_remotion_props import compute_slide_presentation_duration


_TIMESTAMP_RE = re.compile(
    r"^(?P<hours>\d{1,}):(?P<minutes>[0-5]\d):(?P<seconds>[0-5]\d)[,.](?P<milliseconds>\d{1,3})$"
)
_TIMING_LINE_RE = re.compile(r"^(?P<start>.+?)\s+-->\s+(?P<end>.+?)(?:\s+.*)?$")


class SubtitleExportError(ValueError):
    """A user-facing reason why the project does not currently have an SRT export."""


@dataclass(frozen=True)
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class SubtitleExport:
    content: str
    slide_count: int
    cue_count: int


def _fail(slide_id: str, message: str) -> SubtitleExportError:
    return SubtitleExportError(f"页面 {slide_id} 的字幕无法导出：{message}")


def _parse_timestamp(value: str, *, slide_id: str) -> int:
    match = _TIMESTAMP_RE.fullmatch(value.strip())
    if not match:
        raise _fail(slide_id, "SRT 时间格式无效，请重新生成该页音频。")
    milliseconds = match.group("milliseconds").ljust(3, "0")
    return (
        int(match.group("hours")) * 3_600_000
        + int(match.group("minutes")) * 60_000
        + int(match.group("seconds")) * 1_000
        + int(milliseconds)
    )


def parse_srt(content: str, *, slide_id: str) -> list[SubtitleCue]:
    """Parse the limited, standard SRT subset emitted by the TTS pipeline."""
    normalized = str(content or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = [block for block in re.split(r"\n[\t ]*\n", normalized.strip()) if block.strip()]
    if not blocks:
        raise _fail(slide_id, "没有可用字幕内容，请先完成音频合成。")

    cues: list[SubtitleCue] = []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 3 or not lines[0].strip().isdigit():
            raise _fail(slide_id, "SRT 字幕块格式无效，请重新生成该页音频。")
        timing = _TIMING_LINE_RE.fullmatch(lines[1].strip())
        if not timing:
            raise _fail(slide_id, "SRT 时间范围无效，请重新生成该页音频。")
        start_ms = _parse_timestamp(timing.group("start"), slide_id=slide_id)
        end_ms = _parse_timestamp(timing.group("end"), slide_id=slide_id)
        text = "\n".join(line.rstrip() for line in lines[2:]).strip()
        if end_ms <= start_ms or not text:
            raise _fail(slide_id, "SRT 字幕时间或文字为空，请重新生成该页音频。")
        cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=text))
    return cues


def _format_timestamp(milliseconds: int) -> str:
    safe_value = max(0, int(milliseconds))
    hours, remainder = divmod(safe_value, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _positive_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _read_timeline(path: Path, *, slide_id: str) -> dict[str, Any]:
    if not path.is_file():
        raise _fail(slide_id, "缺少音频时间线，请先完成音频合成。")
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _fail(slide_id, "音频时间线无法读取，请重新生成该页音频。") from exc
    if not isinstance(payload, dict):
        raise _fail(slide_id, "音频时间线格式无效，请重新生成该页音频。")
    return payload


def _slide_presentation_duration(
    timeline: dict[str, Any],
    animation_timeline: dict[str, Any],
    *,
    slide_id: str,
) -> float:
    """每页游标推进量 = Remotion 页构建的同一份最终页长。

    历史缺陷：这里单独用"音频结尾（不含尾帧 padding）"推进游标，而视频
    每页实际时长是 audio_end + 0.4s 尾帧（或更长的 reveal 动画），多页
    合并字幕因此按页累计提前漂移。现在与 build_remotion_props 共用同一
    纯函数，页内起始偏移仍来自该页音频时间线的 audio_start_sec。
    """
    duration = compute_slide_presentation_duration(timeline, animation_timeline)
    if not math.isfinite(duration) or duration <= 0:
        raise _fail(slide_id, "音频时间线没有有效时长，请重新生成该页音频。")
    return duration


def build_subtitle_export(run_dir: str | Path, slide_ids: list[str]) -> SubtitleExport:
    """Merge page SRT files in Visual Contract order into final-video time."""
    root = Path(run_dir).expanduser().resolve()
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for value in slide_ids:
        try:
            slide_id = safe_identifier(str(value or "").strip(), label="slide_id")
        except UnsafeProjectPath as exc:
            raise SubtitleExportError("分镜顺序包含无效页面，无法导出字幕。") from exc
        if slide_id in seen:
            raise SubtitleExportError("分镜顺序包含重复页面，无法导出字幕。")
        seen.add(slide_id)
        ordered_ids.append(slide_id)
    if not ordered_ids:
        raise SubtitleExportError("尚未生成分镜，无法导出字幕。")

    from render_frame_plan import RENDER_FPS, frame_index

    rendered_cues: list[SubtitleCue] = []
    project_cursor_sec = 0.0
    for slide_id in ordered_ids:
        try:
            srt_path = slide_file(root, slide_id, "subtitles.srt")
            timeline_path = slide_file(root, slide_id, "audio_timeline.json")
        except UnsafeProjectPath as exc:
            raise SubtitleExportError("字幕文件路径安全校验失败。") from exc
        if not srt_path.is_file():
            raise _fail(slide_id, "缺少字幕文件，请先完成音频合成。")
        try:
            cues = parse_srt(srt_path.read_text(encoding="utf-8-sig"), slide_id=slide_id)
        except OSError as exc:
            raise _fail(slide_id, "字幕文件无法读取，请重新生成该页音频。") from exc
        timeline = _read_timeline(timeline_path, slide_id=slide_id)
        from artifact_fingerprint import sha256_file
        from scripts.build_remotion_props import align_audio_timeline_to_voice, caption_timeline

        segments = timeline.get("segments") or []
        stamp = timeline.get("generated_srt_sha256")
        # Legacy automatic captions are identifiable only when text AND times match.
        automatic = stamp == sha256_file(srt_path) if stamp else (
            len(segments) == len(cues) and all(
                isinstance(seg, dict) and seg.get("text") == cue.text
                and all(isinstance(seg.get(k), (float, int)) and abs(seg[k] * 1000 - ms) <= 1
                        for k, ms in (("start", cue.start_ms), ("end", cue.end_ms)))
                for cue, seg in zip(cues, segments)
            )
        )
        voice = timeline_path.parent / "voice.mp3"
        if voice.is_file():
            timeline = align_audio_timeline_to_voice(timeline, voice)
        if automatic and segments:
            aligned = caption_timeline(timeline_path.parent, timeline)["segments"]
            generated = [SubtitleCue(start_ms=round(seg["start"] * 1000),
                                     end_ms=round(seg["end"] * 1000), text=seg["text"])
                         for seg in aligned if seg.get("text", "").strip()
                         and seg.get("end", 0) > seg.get("start", 0)]
            if generated:
                cues = generated
        # 静态页/历史页可能没有 animation_timeline.json：缺失等价于无动画扩展。
        animation_path = slide_file(root, slide_id, "animation_timeline.json")
        animation_timeline = (
            _read_timeline(animation_path, slide_id=slide_id)
            if animation_path.is_file()
            else {}
        )
        # Older/generic TTS timelines omit this optional field.  Remotion also
        # treats an omitted value as zero, so the download must use the same
        # compatibility behavior rather than rejecting otherwise valid audio.
        raw_audio_start = timeline.get("audio_start_sec", 0)
        audio_start_sec = _positive_number(raw_audio_start)
        if audio_start_sec is None:
            raise _fail(slide_id, "音频起始时间无效，请重新生成该页音频。")
        audio_frame = frame_index(round(project_cursor_sec, 3)) + frame_index(audio_start_sec)
        offset_ms = int(round(audio_frame * 1_000 / RENDER_FPS))
        rendered_cues.extend(
            SubtitleCue(
                start_ms=cue.start_ms + offset_ms,
                end_ms=cue.end_ms + offset_ms,
                text=cue.text,
            )
            for cue in cues
        )
        project_cursor_sec += _slide_presentation_duration(
            timeline,
            animation_timeline,
            slide_id=slide_id,
        )

    return SubtitleExport(
        content=_serialize_srt(rendered_cues),
        slide_count=len(ordered_ids),
        cue_count=len(rendered_cues),
    )


def _serialize_srt(cues: list[SubtitleCue]) -> str:
    blocks = [
        "\n".join(
            (
                str(index),
                f"{_format_timestamp(cue.start_ms)} --> {_format_timestamp(cue.end_ms)}",
                cue.text,
            )
        )
        for index, cue in enumerate(cues, start=1)
    ]
    return "\n\n".join(blocks) + "\n"


def retime_video_subtitles(content: str, *, playback_rate: float, duration_sec: float) -> str:
    """Map absolute cue times once to encoded MP4 time; never stretch into tail padding."""
    if (not math.isfinite(playback_rate) or not 0.5 <= playback_rate <= 2
            or not math.isfinite(duration_sec) or duration_sec <= 0):
        raise SubtitleExportError("无法核实成片的时长或倍速。")
    limit = math.floor(duration_sec * 1000)
    result: list[SubtitleCue] = []
    for cue in parse_srt(content, slide_id="MP4"):
        start = round(cue.start_ms / playback_rate)
        end = min(limit, max(start + 1, round(cue.end_ms / playback_rate)))
        if start < end:
            result.append(SubtitleCue(start, end, cue.text))
    if not result:
        raise SubtitleExportError("成片时长内没有可用字幕。")
    return _serialize_srt(result)


def subtitle_export_readiness(run_dir: str | Path, slide_ids: list[str]) -> dict[str, Any]:
    """Return a UI-safe readiness payload without creating a persisted artifact."""
    try:
        result = build_subtitle_export(run_dir, slide_ids)
    except SubtitleExportError as exc:
        return {"ready": False, "message": str(exc)}
    return {
        "ready": True,
        "message": f"{result.slide_count} 页字幕已按当前项目的 1× 原速时间轴合并。",
        "slide_count": result.slide_count,
        "cue_count": result.cue_count,
    }
