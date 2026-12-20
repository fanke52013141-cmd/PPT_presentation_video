# -*- coding: utf-8 -*-
"""Audio alignment contracts and original-narration range resolution.

Sentence adapters remain available for diagnostics. Production anchor triggers
require measured provider/forced-alignment tokens; unavailable words require
explicit audio calibration. The isolated CPU worker owns model execution.
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import Counter
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "WORD_ALIGNMENT_FILE",
    "ALIGNMENT_SCHEMA_VERSION",
    "SENTENCE_ENGINE_VERSION",
    "AlignmentError",
    "build_sentence_alignment",
    "load_word_alignment",
    "narration_cues",
    "word_alignment_cache_key",
]

WORD_ALIGNMENT_FILE = "word_alignment.json"
ALIGNMENT_SCHEMA_VERSION = 1
SENTENCE_ENGINE_VERSION = "sentence_timeline_v1"


class AlignmentError(ValueError):
    # 继承 ValueError:编译链路(如 annotation_build.compile_slide)以
    # ``except ValueError`` 兜底时间轴结构错误,独立 Exception 会穿透成裸 500。
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code  # missing_audio | bad_timeline | invalid_time
        self.message = message


@dataclass(frozen=True)
class BeatSpan:
    beat_id: str
    start_sec: float
    end_sec: float
    timing_source: str


def _finite_nonnegative(value: Any) -> Optional[float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if number < 0 or number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def read_beat_spans(timeline_payload: Dict[str, Any]) -> Tuple[List[BeatSpan], Optional[float]]:
    """从既有 TTS 音频时间轴提取句级 beat 区间(纯函数)。

    区间必须有限、非负、start < end 且不超内容时长;非法段跳过。
    """
    if not isinstance(timeline_payload, dict):
        raise AlignmentError("bad_timeline", "audio_timeline.json 不是对象")
    duration = _finite_nonnegative(
        timeline_payload.get("audio_content_duration_sec")
        if timeline_payload.get("audio_content_duration_sec") is not None
        else timeline_payload.get("duration_sec")
    )
    segments = timeline_payload.get("segments")
    if not isinstance(segments, list):
        raise AlignmentError("bad_timeline", "audio_timeline.json 缺少 segments 数组")
    spans: List[BeatSpan] = []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            continue
        beat_id = str(segment.get("beat_id") or segment.get("id") or "").strip()
        start = _finite_nonnegative(segment.get("start"))
        end = _finite_nonnegative(segment.get("end"))
        if not beat_id or start is None or end is None or end <= start:
            continue
        if duration is not None and start >= duration:
            continue
        end = min(end, duration) if duration is not None else end
        if end <= start:
            continue
        spans.append(
            BeatSpan(
                beat_id=beat_id,
                start_sec=start,
                end_sec=end,
                timing_source=str(segment.get("timing_source") or "unknown"),
            )
        )
    if not spans:
        raise AlignmentError("bad_timeline", "audio_timeline.json 没有可用的句级时间区间")
    return spans, duration


def build_sentence_alignment(
    *,
    slide_id: str,
    audio_bytes_hash: Optional[str],
    timeline_payload: Dict[str, Any],
    beats: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """句级对齐产物(缓存键命中前先算,产物落盘由调用方负责)。

    beats 为页面讲稿语块(beat_id + spoken_text);对齐范围覆盖整句,
    锚点时间 = 语块起点。精度如实标记 sentence_fallback。
    """
    spans, duration = read_beat_spans(timeline_payload)
    span_map: Dict[str, List[BeatSpan]] = {}
    for span in spans:
        span_map.setdefault(span.beat_id, []).append(span)

    beat_entries: List[Dict[str, Any]] = []
    missing: List[str] = []
    for beat in beats:
        beat_id = str(beat.get("beat_id"))
        spoken = str(beat.get("spoken_text") or "")
        spans_for_beat = span_map.get(beat_id) or []
        if spans_for_beat:
            start = min(span.start_sec for span in spans_for_beat)
            end = max(span.end_sec for span in spans_for_beat)
            beat_entries.append(
                {
                    "beat_id": beat_id,
                    "range": [start, end],
                    "precision": "sentence",
                    "timing_source": spans_for_beat[0].timing_source,
                    "codepoint_count": len(spoken),
                }
            )
        else:
            missing.append(beat_id)
            beat_entries.append(
                {
                    "beat_id": beat_id,
                    "range": None,
                    "precision": "unavailable",
                    "timing_source": None,
                    "codepoint_count": len(spoken),
                }
            )
    return {
        "schema_version": ALIGNMENT_SCHEMA_VERSION,
        "engine": {
            "engine_version": SENTENCE_ENGINE_VERSION,
            "adapter": "sentence_timeline",
            "granularity": "sentence",
        },
        "slide_id": slide_id,
        "audio_hash": audio_bytes_hash,
        "audio_duration_sec": duration,
        "beats": beat_entries,
        "unavailable_beats": missing,
        "precision": "sentence_fallback",
    }


def word_alignment_cache_key(
    audio_bytes: Optional[bytes],
    *,
    engine_version: str,
    spoken_text_hash: Optional[str],
) -> str:
    digest = hashlib.sha256()
    digest.update(b"annotation-alignment-v1\n")
    digest.update(engine_version.encode("utf-8") + b"\n")
    digest.update((spoken_text_hash or "none").encode("utf-8") + b"\n")
    digest.update(hashlib.sha256(audio_bytes).digest() if audio_bytes else b"no-audio")
    return digest.hexdigest()


def load_word_alignment(run_dir: str, slide_id: str) -> Optional[Dict[str, Any]]:
    from project_storage import slide_file

    path = Path(slide_file(run_dir, slide_id, WORD_ALIGNMENT_FILE))
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != ALIGNMENT_SCHEMA_VERSION:
        return None
    return payload


def beat_times_from_alignment(
    alignment_payload: Optional[Dict[str, Any]],
    timeline_payload: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Tuple[float, float]], str]:
    """Return sentence-level fallback spans; precise word timing is resolved separately.

    alignment_payload remains in the legacy public signature, not a source
    of timing. Production word anchors are handled by resolve_anchor_times.
    """
    spans, _duration = read_beat_spans(timeline_payload or {})
    beat_times = {}
    for span in spans:
        previous = beat_times.get(span.beat_id, (span.start_sec, span.end_sec))
        beat_times[span.beat_id] = (min(previous[0], span.start_sec), max(previous[1], span.end_sec))
    return beat_times, "sentence_fallback"


def _credible_anchor_tokens(tokens):
    """Reject visibly weak forced alignment; scores are not accuracy guarantees."""
    forced = [token for token in tokens if token['source'] == 'forced_alignment']
    scores = [_finite_nonnegative(token.get('score')) for token in forced]
    if forced and (any(score is None or score < .5 or score > 1 for score in scores)
                   or sum(scores) / len(scores) < .75):
        return False
    ordered = sorted(tokens, key=lambda token: (token['range'][0], token['start']))
    for token in ordered:
        if token['source'] == 'qwen_alignment' and token['precision'] == 'character':
            if not .015 <= token['end'] - token['start'] <= 1.0:
                return False
        if token['source'] == 'forced_alignment' and token['precision'] == 'character':
            if not .015 <= token['end'] - token['start'] <= 1.0:
                return False
    for previous, current in zip(ordered, ordered[1:]):
        # Expanded percentages legitimately share an original-text range.
        if current['range'] == previous['range']:
            continue
        if current['start'] < previous['start'] or current['start'] < previous['end'] - .04:
            return False
    return True


def narration_snapshot(path: Path, slide_id: str):
    """Use the same bytes for the spoken text and its freshness check."""
    try:
        data = path.read_bytes()
        payload = json.loads(data.decode("utf-8-sig"))
    except (OSError, ValueError):
        return [], None
    beats = payload.get("beats") if isinstance(payload, dict) else None
    if not isinstance(beats, list) or payload.get("slide_id", slide_id) != slide_id:
        return [], None
    return [beat for beat in beats if isinstance(beat, dict)], hashlib.sha256(data).hexdigest()


def mismatched_anchor_ids(items, beats, narration_hash):
    """Verify the original selection, never search for a replacement occurrence."""
    from annotation_contracts import anchor_quote_matches

    spoken = {}
    for beat in beats:
        beat_id = beat.get("id")
        if isinstance(beat_id, str):
            # Duplicate beat IDs make an otherwise exact range ambiguous.
            spoken[beat_id] = beat.get("spoken_text") if beat_id not in spoken else None
    mismatched = set()
    for item in items:
        anchor = item.anchor
        if anchor is None:
            continue
        text = spoken.get(anchor.beat_id)
        if (not isinstance(text, str) or anchor.range_end > len(text)
                or not anchor_quote_matches(text, anchor)):
            mismatched.add(item.annotation_id)
            continue
        # Legacy planners defaulted occurrence to 1 even for a later selection.
        # Its exact range still wins on the original script. After a rewrite,
        # a changed ordinal is ambiguous even when the slice still reads alike.
        if (item.inputs.narration_hash != narration_hash
                and anchor.occurrence != 1 + text.count(anchor.quote, 0, anchor.range_start)):
            mismatched.add(item.annotation_id)
    return mismatched


def resolve_anchor_times(items, alignment, *, audio_hash=None, narration_hash=None):
    """Resolve selected codepoint ranges using measured tokens, never interpolation.

    Tokens use beat-local original narration ranges. Overlapping normalized tokens
    (e.g. 20% -> 百分之二十) may share a range. Every spoken codepoint must be
    covered; punctuation alone cannot create a timestamp.
    """
    if not isinstance(alignment, dict):
        return {}
    engine = alignment.get('engine') or {}
    if isinstance(engine, dict) and str(engine.get('engine_version', '')).startswith('whisperx_'):
        # Historical measurements remain on disk, but cannot silently survive
        # the selected engine migration. Manual calibration is independent.
        return {}
    if alignment.get("time_reference", "audio") != "audio":
        return {}
    for key, expected in (("audio_hash", audio_hash), ("narration_hash", narration_hash)):
        if expected and alignment.get(key) != expected:
            return {}
    tokens = alignment.get("tokens") or []
    resolved = {}
    for item in items:
        anchor = item.anchor
        if anchor is None:
            continue
        selected = []
        selected_tokens = []
        covered = set()
        for token in tokens:
            if not isinstance(token, dict) or token.get("beat_id") != anchor.beat_id:
                continue
            if token.get("precision") not in ("word", "character"):
                continue
            if token.get("source") not in ("provider_word", "forced_alignment", "qwen_alignment", "manual_verified"):
                continue
            bounds = token.get("range")
            start, end = _finite_nonnegative(token.get("start")), _finite_nonnegative(token.get("end"))
            if (not isinstance(bounds, list) or len(bounds) != 2
                    or any(not isinstance(v, int) or isinstance(v, bool) for v in bounds)
                    or bounds[0] >= bounds[1] or start is None or end is None or end <= start):
                continue
            if bounds[0] < anchor.range_end and bounds[1] > anchor.range_start:
                # A measured multi-character word cannot locate a substring's
                # first sound without another character-level measurement.
                if token["source"] in ("provider_word", "qwen_alignment") and (bounds[0] < anchor.range_start or bounds[1] > anchor.range_end):
                    continue
                selected.append((start, end, token["source"]))
                selected_tokens.append(token)
                covered.update(range(max(bounds[0], anchor.range_start), min(bounds[1], anchor.range_end)))
        required = {anchor.range_start + i for i, char in enumerate(anchor.quote)
                    if not char.isspace() and not unicodedata.category(char).startswith("P")}
        if selected and required and required <= covered and _credible_anchor_tokens(selected_tokens):
            resolved[item.annotation_id] = {
                "start": min(entry[0] for entry in selected),
                "end": max(entry[1] for entry in selected),
                "source": selected[0][2],
            }
    return resolved


def calibration_audio_delay(timeline):
    if not isinstance(timeline, dict):
        return 0
    return _finite_nonnegative(timeline.get('audio_start_sec')) or 0


def calibration_locator(items, alignment, *, audio_hash, narration_hash):
    """Read-only listening cues from current measured audio, never stale timings."""
    if not audio_hash or not narration_hash:
        return {}
    anchors = resolve_anchor_times(items, alignment, audio_hash=audio_hash, narration_hash=narration_hash)
    for item in items:
        if item.annotation_id not in anchors:
            continue
        cue = anchors[item.annotation_id]
        cue['quote'] = item.anchor.quote
        cue['range'] = [item.anchor.range_start, item.anchor.range_end]
        cue['beat_id'] = item.anchor.beat_id
        cue['characters'] = []
        for token in alignment.get('tokens', []):
            if not isinstance(token, dict) or token.get('beat_id') != item.anchor.beat_id:
                continue
            bounds = token.get('range')
            if (not isinstance(bounds, list) or len(bounds) != 2
                    or any(not isinstance(v, int) or isinstance(v, bool) for v in bounds)
                    or bounds[0] >= bounds[1]):
                continue
            start, end = _finite_nonnegative(token.get('start')), _finite_nonnegative(token.get('end'))
            if (bounds[0] < item.anchor.range_end and bounds[1] > item.anchor.range_start
                    and isinstance(token.get('text'), str) and start is not None and end is not None
                    and end > start and token.get('source') in ('provider_word', 'forced_alignment', 'qwen_alignment', 'manual_verified')):
                cue['characters'].append({'text': token['text'], 'start': start, 'end': end})
    return anchors


_MEASURED_TOKEN_SOURCES = ("provider_word", "forced_alignment", "qwen_alignment", "manual_verified")


def _file_sha256_or_none(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verified_word_alignment_for_slide(slide_dir: Path | str) -> Optional[Dict[str, Any]]:
    """Return word_alignment.json only when its hashes match live voice.mp3 & narration_beats.json."""
    directory = Path(slide_dir)
    path = directory / WORD_ALIGNMENT_FILE
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return _verified_alignment(payload, _file_sha256_or_none(directory / "voice.mp3"),
                               _file_sha256_or_none(directory / "narration_beats.json"))


def _verified_alignment(payload, audio_hash, narration_hash):
    """The editor and caption renderer must agree on the source version and clock."""
    if (not isinstance(payload, dict) or isinstance(payload.get("schema_version"), bool)
            or payload.get("schema_version") != ALIGNMENT_SCHEMA_VERSION):
        return None
    engine = payload.get("engine") or {}
    if not isinstance(engine, dict) or str(engine.get("engine_version", "")).startswith("whisperx_"):
        return None
    if payload.get("time_reference", "audio") != "audio":
        return None
    tokens = payload.get("tokens")
    if not isinstance(tokens, list) or not tokens:
        return None
    if (not audio_hash or not narration_hash or payload.get("audio_hash") != audio_hash
            or payload.get("narration_hash") != narration_hash):
        return None
    return payload


def _valid_measured_tokens_by_beat(alignment: Optional[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    if not isinstance(alignment, dict):
        return {}
    by_beat: Dict[str, List[Dict[str, Any]]] = {}
    for token in alignment.get("tokens") or []:
        if not isinstance(token, dict):
            continue
        beat_id = str(token.get("beat_id") or "").strip()
        if not beat_id or token.get("beat_id") != beat_id:
            continue
        if token.get("precision") not in ("word", "character"):
            continue
        if token.get("source") not in _MEASURED_TOKEN_SOURCES:
            continue
        bounds = token.get("range")
        start = _finite_nonnegative(token.get("start"))
        end = _finite_nonnegative(token.get("end"))
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or any(not isinstance(v, int) or isinstance(v, bool) for v in bounds)
            or bounds[0] < 0
            or bounds[0] >= bounds[1]
            or start is None
            or end is None
            or end <= start
        ):
            continue
        by_beat.setdefault(beat_id, []).append(
            {
                "beat_id": beat_id,
                "range": [bounds[0], bounds[1]],
                "start": start,
                "end": end,
                "text": str(token.get("text") or ""),
                "source": str(token.get("source")),
                "precision": str(token.get("precision")),
            }
        )
    for beat_id in by_beat:
        by_beat[beat_id].sort(key=lambda item: (item["range"][0], item["start"]))
    return by_beat


def _spoken_signature(text: str) -> str:
    return "".join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith("P")).casefold()


def _sentence_signature(text: str) -> str:
    # Ignore subtitle punctuation, but keep decimal points, signs and units (1.5% != 15).
    return "".join(c for c in text if not c.isspace() and c not in "，。！？、；：“”‘’…").casefold()


def _cue_words(text, tokens, duration):
    """Keep original codepoint spans, not display subtitle words or TTS expansions."""
    # Legacy forced_alignment events are explicitly rejected by validate_timeline.
    if not tokens or any(t["source"] == "forced_alignment" for t in tokens) or not _credible_anchor_tokens(tokens):
        return []
    words = []
    for (lo, hi), group in groupby(tokens, key=lambda t: t["range"]):
        measured = list(group)
        if hi > len(text) or any(t["end"] > duration for t in measured):
            return []
        quote = text[lo:hi]
        if not _spoken_signature(quote):
            continue
        if words and lo < words[-1]["range"][1]:
            return []  # two different words claim the same source character
        heard = _spoken_signature("".join(t["text"] for t in measured))
        if heard != _spoken_signature(quote):
            # Only accept an expansion produced by the aligner (e.g. 20% → 百分之二十,
            # ¥1280 → 1280元, 3.14 → 3点14, 08:30 → 8点30, 36.5℃ → 36点5摄氏度).
            if not heard:
                return []
            from annotation_alignment_worker import normalized_transcript
            expected, _ = normalized_transcript([{"id": measured[0]["beat_id"], "spoken_text": quote}])
            if heard != _spoken_signature(expected):
                return []
        words.append({"range": [lo, hi], "text": quote,
                      "start_sec": measured[0]["start"], "end_sec": max(t["end"] for t in measured)})
    return words


def _provider_sentences(run_dir, slide_id, timeline, audio_hash, narration_hash, duration):
    """Group real subtitle parts by beat. Never time a beat from just one of its parts."""
    parts = {}
    for segment in timeline["segments"]:
        if not isinstance(segment, dict):
            continue
        beat_id = str(segment.get("beat_id") or segment.get("id") or "")
        if beat_id:
            parts.setdefault(beat_id, []).append(segment)
    result = {}
    for beat_id, group in parts.items():
        previous = 0
        for segment in group:
            start, end = _finite_nonnegative(segment.get("start")), _finite_nonnegative(segment.get("end"))
            if (segment.get("timing_source", timeline.get("timing_source")) != "provider_sentence_timestamps"
                    or segment.get("estimated_boundary") or start is None or end is None
                    or start < previous or end <= start or end > duration or not isinstance(segment.get("text"), str)):
                break
            previous = end
        else:
            result[beat_id] = (group[0]["start"], group[-1]["end"], "".join(s["text"] for s in group))
    if not result or timeline.get("narration_hash", narration_hash) != narration_hash:
        return {}
    hashes = [timeline[k] for k in ("provider_timestamps_audio_hash", "audio_hash") if k in timeline]
    for key in ("silence_compression", "loudness_normalization"):
        report = timeline.get(key)
        if isinstance(report, dict) and "audio_sha256" in report:
            hashes.append(report["audio_sha256"])
    if hashes:
        return result if all(value == audio_hash for value in hashes) else {}
    # Older providers have no embedded hash. Require this page's reviewed artifacts,
    # not a project-wide flag or an approximate match on the duration of the MP3.
    from tts_artifacts import _legacy_confirmed_artifacts_match
    return result if _legacy_confirmed_artifacts_match(run_dir, slide_id) else {}


def narration_cues(*, run_dir, slide_id, beats, timeline, alignment, audio_hash, narration_hash, duration):
    """Read-only, one cue per verifiable beat; all seconds start at the page's audio zero."""
    if (not audio_hash or audio_hash == hashlib.sha256(b"").hexdigest() or not narration_hash
            or not isinstance(timeline, dict)
            or timeline.get("slide_id", slide_id) != slide_id or timeline.get("time_reference", "audio") != "audio"
            or not isinstance(timeline.get("segments"), list)):
        return []
    duration = _finite_nonnegative(duration) or _finite_nonnegative(timeline.get("audio_content_duration_sec"))
    if not duration:
        return []
    try:
        spans, _ = read_beat_spans(timeline)
    except AlignmentError:
        return []  # anchor_start would not pass the render-time timeline gate
    available = {span.beat_id for span in spans}
    verified = _verified_alignment(alignment, audio_hash, narration_hash)
    if verified and verified.get("slide_id", slide_id) != slide_id:
        verified = None
    by_beat = _valid_measured_tokens_by_beat(verified)
    sentences = _provider_sentences(run_dir, slide_id, timeline, audio_hash, narration_hash, duration)
    counts = Counter(str(beat.get("id") or "") for beat in beats)
    result = []
    for beat in beats:
        beat_id = str(beat.get("id") or "")
        text = str(beat.get("spoken_text") or "")
        if beat_id not in available or counts[beat_id] != 1 or not _spoken_signature(text):
            continue
        words = _cue_words(text, by_beat.get(beat_id), duration)
        if words and _spoken_signature("".join(w["text"] for w in words)) == _spoken_signature(text):
            start, end, source = words[0]["start_sec"], words[-1]["end_sec"], "word_alignment_measured"
        elif beat_id in sentences:
            start, end, caption = sentences[beat_id]
            from narration_audio_service import beat_tts_text, clean_tts_text
            if not (_sentence_signature(caption) == _sentence_signature(text)
                    == _sentence_signature(clean_tts_text(beat_tts_text(beat)))):
                continue
            source = "provider_sentence_timestamps"
            words = [w for w in words if start <= w["start_sec"] and w["end_sec"] <= end]
        else:
            continue
        result.append({"beat_id": beat_id, "text": text, "start_sec": start, "end_sec": end,
                       "timing_source": source, "words": words})
    return result


def measured_beat_starts_from_alignment(slide_dir: Path | str) -> Dict[str, float]:
    """Return measured speech onset (seconds) per beat_id from verified word_alignment.json."""
    alignment = verified_word_alignment_for_slide(slide_dir)
    if not alignment:
        return {}
    by_beat = _valid_measured_tokens_by_beat(alignment)
    return {
        beat_id: round(min(token["start"] for token in tokens), 3)
        for beat_id, tokens in by_beat.items()
        if tokens
    }


def enrich_audio_timeline_with_word_alignment(
    audio_timeline: Dict[str, Any],
    alignment: Optional[Dict[str, Any]],
    beats: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Return an in-memory copy of audio_timeline enriched with measured segment bounds & word tokens.

    Does not touch disk, preserving audio_confirmation.json and annotation_timeline.json hashes.
    """
    if not isinstance(audio_timeline, dict) or not isinstance(alignment, dict):
        return dict(audio_timeline) if isinstance(audio_timeline, dict) else {}
    by_beat = _valid_measured_tokens_by_beat(alignment)
    if not by_beat:
        return dict(audio_timeline)

    segments = audio_timeline.get("segments")
    if not isinstance(segments, list) or not segments:
        return dict(audio_timeline)

    beat_spoken: Dict[str, str] = {}
    for beat in beats or ():
        if not isinstance(beat, dict):
            continue
        bid = str(beat.get("id") or beat.get("beat_id") or "").strip()
        if bid:
            beat_spoken[bid] = str(beat.get("spoken_text") or "")

    beat_cursors: Dict[str, int] = {}
    enriched_segments: List[Dict[str, Any]] = []
    any_measured = False
    prev_seg_start = 0.0

    for seg in segments:
        if not isinstance(seg, dict):
            enriched_segments.append(seg)
            continue
        copy_seg = dict(seg)
        beat_id = str(seg.get("beat_id") or seg.get("id") or "").strip()
        beat_tokens = by_beat.get(beat_id)
        seg_text = str(seg.get("text") or "")
        if not beat_tokens or not seg_text:
            enriched_segments.append(copy_seg)
            continue

        full_text = beat_spoken.get(beat_id, "")
        cursor = beat_cursors.get(beat_id, 0)
        if full_text:
            pos = full_text.find(seg_text, cursor)
            if pos >= 0:
                seg_cp_start = pos
                seg_cp_end = pos + len(seg_text)
                beat_cursors[beat_id] = seg_cp_end
            else:
                seg_cp_start = cursor
                seg_cp_end = cursor + len(seg_text)
                beat_cursors[beat_id] = seg_cp_end
        else:
            seg_cp_start = cursor
            seg_cp_end = cursor + len(seg_text)
            beat_cursors[beat_id] = seg_cp_end

        seg_tokens = [
            tok
            for tok in beat_tokens
            if tok["range"][0] < seg_cp_end and tok["range"][1] > seg_cp_start
        ]
        if not seg_tokens:
            enriched_segments.append(copy_seg)
            continue

        # Map each codepoint in [seg_cp_start, seg_cp_end) to its measured [start, end]
        cp_times: Dict[int, Tuple[float, float]] = {}
        for tok in seg_tokens:
            lo = max(seg_cp_start, tok["range"][0])
            hi = min(seg_cp_end, tok["range"][1])
            for cp in range(lo, hi):
                if cp in cp_times:
                    prev_s, prev_e = cp_times[cp]
                    cp_times[cp] = (min(prev_s, tok["start"]), max(prev_e, tok["end"]))
                else:
                    cp_times[cp] = (tok["start"], tok["end"])

        # Partial timing must not collapse an entire sentence onto a few words.
        if not cp_times or any(ch.isalnum() and seg_cp_start + i not in cp_times
                               for i, ch in enumerate(seg_text)):
            enriched_segments.append(copy_seg)
            continue

        measured_start = max(prev_seg_start, min(t[0] for t in cp_times.values()))
        measured_end = max(measured_start + 0.05, max(t[1] for t in cp_times.values()))
        prev_seg_start = measured_start

        # Build continuous character/span word list preserving exact original text & punctuation
        words: List[Dict[str, Any]] = []
        last_time = measured_start
        idx = 0
        n_chars = len(seg_text)
        while idx < n_chars:
            cp = seg_cp_start + idx
            span_time = cp_times.get(cp)
            if span_time is not None:
                # Group consecutive chars sharing identical measured span (e.g. English word or 20%)
                j = idx + 1
                while j < n_chars and cp_times.get(seg_cp_start + j) == span_time:
                    j += 1
                s_val = round(max(last_time, span_time[0]), 3)
                e_val = round(max(s_val, span_time[1]), 3)
                words.append({"text": seg_text[idx:j], "start": s_val, "end": e_val})
                last_time = e_val
                idx = j
            else:
                # Punctuation or whitespace inherits adjacent acoustic boundary without advancing time
                j = idx + 1
                while j < n_chars and cp_times.get(seg_cp_start + j) is None:
                    j += 1
                t_val = round(last_time, 3)
                words.append({"text": seg_text[idx:j], "start": t_val, "end": t_val})
                idx = j

        copy_seg["start"] = round(measured_start, 3)
        copy_seg["end"] = round(measured_end, 3)
        copy_seg["words"] = words
        copy_seg["timing_source"] = "word_alignment_measured"
        any_measured = True
        enriched_segments.append(copy_seg)

    out = dict(audio_timeline)
    out["segments"] = enriched_segments
    if any_measured:
        out["word_alignment_enriched"] = True
    return out
