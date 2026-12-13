"""Narration text persistence and audio timeline alignment."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException
from scripts.subtitle_boundaries import safe_cut_index
from pipeline_lifecycle import project_artifact_lock
from project_storage import UnsafeProjectPath, slide_dir as storage_slide_dir


logger = logging.getLogger("PPTStudio.NarrationAudio")

MINIMAX_PAUSE_RE = re.compile(r"<#(\d+(?:\.\d{1,2})?)#>")
MINIMAX_EXPRESSION_RE = re.compile(r"\([A-Za-z-]+\)")
MINIMAX_ALLOWED_EXPRESSION_TAGS = {
    "(applause)",
    "(breath)",
    "(burps)",
    "(chuckle)",
    "(clear-throat)",
    "(coughs)",
    "(crying)",
    "(emm)",
    "(exhale)",
    "(gasps)",
    "(groans)",
    "(hissing)",
    "(humming)",
    "(inhale)",
    "(laughs)",
    "(lip-smacking)",
    "(pant)",
    "(sneezes)",
    "(sniffs)",
    "(snorts)",
    "(sighs)",
    "(whistles)",
}
MINIMAX_ALLOWED_EXPRESSION_RE = re.compile(
    "|".join(
        re.escape(tag)
        for tag in sorted(
            MINIMAX_ALLOWED_EXPRESSION_TAGS,
            key=len,
            reverse=True,
        )
    )
)
TTS_MARKUP_RE = re.compile(
    rf"(?:{MINIMAX_PAUSE_RE.pattern}|"
    rf"{MINIMAX_ALLOWED_EXPRESSION_RE.pattern})"
)
SUBTITLE_MAX_CHARS = 26
SUBTITLE_HARD_SPLIT_MARKS = "。！？；.!?;"
SUBTITLE_SOFT_SPLIT_MARKS = "，：、,:"
SUBTITLE_EDGE_PUNCTUATION = "，。！？；：、,.!?;: \t\r\n"
SUBTITLE_SPEECH_RE = re.compile(r"[\w\u4e00-\u9fff]")


@dataclass(frozen=True)
class NarrationAudioDependencies:
    dedupe_narration_beats: Callable[[Any], List[Dict[str, Any]]]
    probe_media_duration_sec: Callable[..., Optional[float]]
    read_contract_slide_ids: Callable[[str], List[str]]
    read_json_file: Callable[[str, Any], Any]
    write_json_atomic: Callable[[str, Any], Any]
    repo_root: Path


_dependencies: NarrationAudioDependencies | None = None


def configure_narration_audio_dependencies(
    dependencies: NarrationAudioDependencies,
) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> NarrationAudioDependencies:
    if _dependencies is None:
        raise RuntimeError(
            "Narration audio dependencies have not been configured"
        )
    return _dependencies


def clean_tts_text(text: str) -> str:
    value = TTS_MARKUP_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", value).strip()


def beat_tts_text(beat: Dict[str, Any]) -> str:
    return str(
        beat.get("tts_text")
        or beat.get("spoken_text")
        or beat.get("source_text")
        or ""
    ).strip()


def normalize_minimax_tts_markup(
    text: str,
    fallback: str = "",
) -> str:
    value = re.sub(
        r"\s+",
        " ",
        str(text or fallback or ""),
    ).strip()

    def normalize_pause(match: re.Match[str]) -> str:
        seconds = max(
            0.01,
            min(99.99, float(match.group(1))),
        )
        formatted = f"{seconds:.2f}".rstrip("0").rstrip(".")
        return f"<#{formatted}#>"

    value = MINIMAX_PAUSE_RE.sub(normalize_pause, value)
    value = re.sub(
        r"<#[^>]*#>",
        lambda match: (
            match.group(0)
            if MINIMAX_PAUSE_RE.fullmatch(match.group(0))
            else " "
        ),
        value,
    )

    def keep_expression(match: re.Match[str]) -> str:
        return match.group(0)

    value = MINIMAX_EXPRESSION_RE.sub(keep_expression, value)
    value = re.sub(
        r"(<#\d+(?:\.\d{1,2})?#>\s*){2,}",
        lambda match: (
            MINIMAX_PAUSE_RE.search(match.group(0)).group(0)
            + " "
            if MINIMAX_PAUSE_RE.search(match.group(0))
            else " "
        ),
        value,
    )
    value = re.sub(
        rf"^(?:\s*(?:{TTS_MARKUP_RE.pattern})\s*)+",
        "",
        value,
    ).strip()
    value = re.sub(
        rf"(?:\s*(?:{TTS_MARKUP_RE.pattern})\s*)+$",
        "",
        value,
    ).strip()
    return re.sub(r"\s+", " ", value).strip()


def ensure_minimax_delivery_markup(text: str) -> str:
    value = normalize_minimax_tts_markup(text)
    if (
        not value
        or MINIMAX_PAUSE_RE.search(value)
        or len(clean_tts_text(value)) < 12
    ):
        return value

    punctuation_matches = [
        match
        for match in re.finditer(r"[，。！？；：、,.!?;:]", value)
        if match.end() < len(value)
    ]
    if punctuation_matches:
        midpoint = len(value) / 2
        match = min(
            punctuation_matches,
            key=lambda item: abs(item.end() - midpoint),
        )
        insert_at = match.end()
    else:
        insert_at = max(
            1,
            min(len(value) - 1, len(value) // 2),
        )

    pause = "<#0.35#>"
    annotated = (
        f"{value[:insert_at].rstrip()}"
        f"{pause}"
        f"{value[insert_at:].lstrip()}"
    )
    return normalize_minimax_tts_markup(annotated, value)


def split_subtitle_text(
    text: str,
    max_chars: int = SUBTITLE_MAX_CHARS,
) -> List[str]:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value:
        return []

    chunks: List[str] = []
    remaining = value
    while remaining:
        if len(remaining) <= max_chars:
            chunk = remaining
            remaining = ""
        else:
            window = re.sub(r"(?<=\d)[.,](?=\d)", "x", remaining[:max_chars + 2])[:max_chars + 1]
            hard_cut = max(
                (
                    window.rfind(mark)
                    for mark in SUBTITLE_HARD_SPLIT_MARKS
                ),
                default=-1,
            )
            soft_cut = max(
                (
                    window.rfind(mark)
                    for mark in SUBTITLE_SOFT_SPLIT_MARKS
                ),
                default=-1,
            )
            cut_at = (
                hard_cut
                if hard_cut >= max(8, max_chars // 2)
                else soft_cut
            )
            if (
                cut_at < max(8, max_chars // 2)
                or cut_at >= max_chars
            ):
                cut_at = max_chars - 1
            cut_at = safe_cut_index(remaining, cut_at, max_chars)
            chunk = remaining[: cut_at + 1]
            remaining = remaining[cut_at + 1 :].strip()
        chunk = chunk.strip(SUBTITLE_EDGE_PUNCTUATION)
        if chunk:
            chunks.append(chunk)
    return chunks


def subtitle_text_weight(text: str) -> int:
    compact = re.sub(r"\s+", "", str(text or ""))
    return max(1, len(compact))


def subtitle_chunks_for_timing(text: str) -> List[str]:
    chunks: List[str] = []
    for chunk in split_subtitle_text(clean_tts_text(text)):
        chunk = chunk.strip()
        if not chunk:
            continue
        if not SUBTITLE_SPEECH_RE.search(chunk):
            if chunks:
                chunks[-1] = f"{chunks[-1]}{chunk}".strip()
            continue
        chunks.append(chunk)
    return chunks


def tts_text_parts_with_pauses(
    text: str,
) -> List[Dict[str, Any]]:
    value = str(text or "")
    parts: List[Dict[str, Any]] = []
    cursor = 0
    for match in MINIMAX_PAUSE_RE.finditer(value):
        before = clean_tts_text(value[cursor : match.start()])
        if before:
            parts.append({"type": "text", "text": before})
        seconds = max(0.0, float(match.group(1)))
        if seconds > 0:
            parts.append(
                {"type": "pause", "duration": seconds}
            )
        cursor = match.end()
    after = clean_tts_text(value[cursor:])
    if after:
        parts.append({"type": "text", "text": after})
    return parts


def _identified_beats(slide: dict[str, Any], beats: Any) -> list[dict[str, Any]]:
    """Keep one record per explicit ID, never dedupe authored text."""
    rows = [dict(beat) for beat in beats if isinstance(beat, dict)] if isinstance(beats, list) else []
    reserved = {str(row.get("id") or "").strip() for row in rows}
    identified = []
    seen: set[str] = set()
    for index, beat in enumerate(rows, start=1):
        beat_id = str(beat.get("id") or "").strip()
        if not beat_id:
            beat_id = f"{slide.get('slide_id', 'slide')}_beat_{index:03d}"
            while beat_id in reserved or beat_id in seen:
                beat_id += "_new"
        if beat_id in seen:
            raise HTTPException(status_code=422, detail=f"同一页的旁白 ID 重复：{beat_id}")
        beat["id"] = beat_id
        seen.add(beat_id)
        identified.append(beat)
    return identified


def prepare_narration_payload(
    project: Any,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    dependencies = _deps()
    payload = copy.deepcopy(payload or {})
    payload.pop("expected_narration_sha256", None)
    slides = (
        payload.get("slides")
        if isinstance(payload.get("slides"), list)
        else []
    )
    current_slide_ids = dependencies.read_contract_slide_ids(
        project.run_dir
    )
    if current_slide_ids:
        by_id = {
            str(slide.get("slide_id") or "").strip(): slide
            for slide in slides
            if isinstance(slide, dict)
            and str(slide.get("slide_id") or "").strip()
        }
        slides = [
            by_id[slide_id]
            for slide_id in current_slide_ids
            if slide_id in by_id
        ]

    for slide_data in slides:
        if not isinstance(slide_data, dict):
            continue
        slide_beats = slide_data.get("beats", [])
        if not isinstance(slide_beats, list):
            slide_beats = []
            slide_data["beats"] = slide_beats
        # Once a beat has an ID it is authored data, not a discovery
        # candidate. Equal text may belong to distinct narration anchors.
        slide_beats = _identified_beats(slide_data, slide_beats)
        for beat in slide_beats:
            source = str(
                beat.get("source_text")
                or beat.get("spoken_text")
                or ""
            ).strip()
            spoken = str(
                beat.get("spoken_text") or source
            ).strip()
            beat["source_text"] = source or spoken
            beat["spoken_text"] = spoken or source
            beat["tts_text"] = normalize_minimax_tts_markup(
                beat.get("tts_text"),
                beat["spoken_text"],
            )
        slide_data["beats"] = slide_beats
    payload["slides"] = slides
    return payload


def _write_bytes_atomic(path: Path, content: bytes) -> None:
    # Match timeline/JSON writers: never expose truncated text to TTS.
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class _NarrationWrites:
    """Rollback ordinary per-page write failures; caller holds the project lock."""

    def __init__(self, write_json_atomic):
        self.write_json_atomic = write_json_atomic
        self.originals = {}

    def _remember(self, path: Path) -> None:
        if not path.exists():
            self.originals[path] = None
        else:
            stat = path.stat()
            self.originals[path] = (path.read_bytes(), stat.st_atime_ns, stat.st_mtime_ns)

    def text(self, path: Path, content: str) -> None:
        if path.exists() and path.read_text(encoding="utf-8") == content:
            return
        self._remember(path)
        _write_bytes_atomic(path, content.encode("utf-8"))

    def json(self, path: Path, payload, *, force: bool = False) -> None:
        if not force:
            try:
                if json.loads(path.read_text(encoding="utf-8")) == payload:
                    return
            except (FileNotFoundError, json.JSONDecodeError):
                pass
        self._remember(path)
        self.write_json_atomic(path, payload)

    def rollback(self) -> None:
        for path, record in reversed(tuple(self.originals.items())):
            try:
                if record is None:
                    path.unlink(missing_ok=True)
                else:
                    content, atime, mtime = record
                    if not path.exists() or path.read_bytes() != content:
                        _write_bytes_atomic(path, content)
                    os.utime(path, ns=(atime, mtime))
            except OSError:
                logger.exception("Narration rollback failed for %s", path.name)


def persist_narration_beats(
    project: Any,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    dependencies = _deps()
    planning_dir = Path(project.run_dir) / "planning"
    beats_path = planning_dir / "narration_beats.json"
    with project_artifact_lock(project.run_dir):
        payload = prepare_narration_payload(project, payload)
        previous = dependencies.read_json_file(str(beats_path), {})
        previous_slides = {
            str(slide.get("slide_id")): slide.get("beats")
            for slide in previous.get("slides", [])
            if isinstance(slide, dict) and slide.get("slide_id")
        } if isinstance(previous, dict) else {}
        writes = _NarrationWrites(dependencies.write_json_atomic)
        narration_lines, tts_text_lines, changed_slides = [], [], []
        try:
            for slide_data in payload["slides"]:
                slide_id = str(slide_data.get("slide_id") or "").strip()
                if not slide_id:
                    continue
                try:
                    directory = storage_slide_dir(project.run_dir, slide_id)
                except UnsafeProjectPath as exc:
                    raise HTTPException(status_code=400, detail="无效的旁白页面 ID") from exc
                beats = slide_data["beats"]
                plain = [clean_tts_text(beat_tts_text(beat)) for beat in beats]
                marked = [beat_tts_text(beat) for beat in beats]
                writes.text(directory / "narration.txt", "\n".join(plain) + "\n")
                writes.text(directory / "tts_text.txt", "\n".join(marked) + "\n")
                writes.json(directory / "narration_beats.json", {"slide_id": slide_id, "beats": beats})
                if previous_slides.get(slide_id) != beats:
                    changed_slides.append(slide_id)
                narration_lines.append(f"=== {slide_id} ===")
                tts_text_lines.append(f"=== {slide_id} ===")
                for beat, text, tts_text in zip(beats, plain, marked):
                    group_id = beat.get("group_id") or beat.get("id") or "sentence"
                    narration_lines.append(f"[{group_id}] {text}")
                    tts_text_lines.append(tts_text)

            writes.text(planning_dir / "narration.txt", "\n".join(narration_lines) + "\n")
            writes.text(planning_dir / "tts_text.txt", "\n".join(tts_text_lines) + "\n")
            # The global file is the commit marker and freshness reference.
            writes.json(beats_path, payload, force=True)
        except BaseException:
            writes.rollback()
            raise

        for slide_id in changed_slides:
            try:
                from annotation_invalidation import invalidate_for_narration_change
                invalidate_for_narration_change(project, slide_id)
            except Exception:  # noqa: BLE001 - narration remains usable
                logger.warning("Could not invalidate annotation on %s", slide_id, exc_info=True)
        return payload


def sync_narration_beats_to_contract(
    project: Any,
    slide_ids: Optional[List[str]] = None,
) -> bool:
    with project_artifact_lock(project.run_dir):
        return _sync_narration_beats_to_contract(project, slide_ids)


def _sync_narration_beats_to_contract(project: Any, slide_ids: Optional[List[str]]) -> bool:
    dependencies = _deps()
    explicit_slide_ids = slide_ids is not None
    current_slide_ids = (
        slide_ids
        if explicit_slide_ids
        else dependencies.read_contract_slide_ids(
            project.run_dir
        )
    )
    if not current_slide_ids and not explicit_slide_ids:
        return False

    beats_path = os.path.join(
        project.run_dir,
        "planning",
        "narration_beats.json",
    )
    if not os.path.exists(beats_path):
        return False

    try:
        with open(beats_path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    except Exception as exc:
        logger.warning(
            "Failed to read narration beats for slide sync: %s",
            exc,
        )
        return False

    slides = payload.get("slides", [])
    if not isinstance(slides, list):
        return False

    by_id = {
        str(slide.get("slide_id") or "").strip(): slide
        for slide in slides
        if isinstance(slide, dict)
        and str(slide.get("slide_id") or "").strip()
    }
    contract = dependencies.read_json_file(
        os.path.join(
            project.run_dir,
            "planning",
            "visual_contract.json",
        ),
        {},
    )
    contract_by_id = {
        str(slide.get("slide_id") or "").strip(): slide
        for slide in contract.get("slides", [])
        if isinstance(slide, dict)
        and str(slide.get("slide_id") or "").strip()
    }
    def _rebuilt_from_contract(slide_id: str) -> Dict[str, Any]:
        contract_slide = contract_by_id.get(slide_id, {})
        return {
            "slide_id": slide_id,
            "beats": copy.deepcopy(dependencies.dedupe_narration_beats(contract_slide.get("narration_beats", []))),
        }

    def _normalized(slide: Dict[str, Any]) -> Dict[str, Any]:
        normalized = dict(slide)
        normalized["beats"] = _identified_beats(slide, slide.get("beats"))
        return normalized

    if explicit_slide_ids and current_slide_ids:
        # 子集同步是单页修复入口（TTS 完成校验、单页重试）：请求之外的
        # 页面条目必须原样保留——它们是其他页正在使用的合成输入；整体
        # 替换会把共享 beats 文件截断成单页，让后续页被误判为
        # "合成期间旁白已变化"而丢弃已合成的音频。
        requested_ids = [
            str(value or "").strip() for value in current_slide_ids
        ]
        requested_set = set(requested_ids)
        normalized_requested: Dict[str, Dict[str, Any]] = {}
        for slide_id in requested_ids:
            existing = by_id.get(slide_id)
            if existing is not None:
                normalized_requested[slide_id] = _normalized(existing)
            else:
                normalized_requested[slide_id] = _normalized(
                    _rebuilt_from_contract(slide_id)
                )
        synced_slides = []
        covered: set[str] = set()
        for slide in slides:
            slide_id = str(slide.get("slide_id") or "").strip()
            if slide_id in requested_set:
                synced_slides.append(normalized_requested[slide_id])
                covered.add(slide_id)
            else:
                synced_slides.append(slide)
        for slide_id in requested_ids:
            if slide_id not in covered:
                synced_slides.append(normalized_requested[slide_id])
    else:
        # 全量同步（slide_ids=None）对照契约裁剪；显式空列表保留清空
        # 语义，供分镜清空时与 reveal manifest 一起重置。
        synced_slides = []
        for slide_id in current_slide_ids:
            existing = by_id.get(slide_id)
            if existing is not None:
                synced_slides.append(existing)
                continue
            synced_slides.append(_rebuilt_from_contract(slide_id))
        synced_slides = [_normalized(slide) for slide in synced_slides]
    if synced_slides == slides:
        return False

    payload["slides"] = synced_slides
    dependencies.write_json_atomic(beats_path, payload)
    logger.info(
        "Synced narration beats to visual contract: "
        "kept %s of %s slides",
        len(synced_slides),
        len(slides),
    )
    return True


def sync_narration_sources_from_contract(
    project: Any,
    previous_contract: Dict[str, Any],
    current_contract: Dict[str, Any],
) -> bool:
    """Propagate source edits without replacing unchanged TTS markup."""
    with project_artifact_lock(project.run_dir):
        return _sync_narration_sources_from_contract(project, previous_contract, current_contract)


def _sync_narration_sources_from_contract(
    project: Any, previous_contract: Dict[str, Any], current_contract: Dict[str, Any],
) -> bool:
    dependencies = _deps()
    beats_path = os.path.join(
        project.run_dir,
        "planning",
        "narration_beats.json",
    )
    if not os.path.exists(beats_path):
        return False

    existing_payload = dependencies.read_json_file(beats_path, {})
    existing_slides = (
        existing_payload.get("slides")
        if isinstance(existing_payload, dict)
        else None
    )
    if not isinstance(existing_slides, list):
        return False

    def slide_map(
        contract: Dict[str, Any],
    ) -> Dict[str, Dict[str, Any]]:
        return {
            str(slide.get("slide_id") or "").strip(): slide
            for slide in contract.get("slides", [])
            if isinstance(slide, dict)
            and str(slide.get("slide_id") or "").strip()
        }

    def beat_map(
        slide: Dict[str, Any],
        field: str,
    ) -> Dict[str, Dict[str, Any]]:
        beats = slide.get(field)
        if not isinstance(beats, list):
            return {}
        return {
            str(beat.get("id") or "").strip(): beat
            for beat in beats
            if isinstance(beat, dict)
            and str(beat.get("id") or "").strip()
        }

    previous_slides = slide_map(
        previous_contract
        if isinstance(previous_contract, dict)
        else {}
    )
    current_slides = slide_map(
        current_contract
        if isinstance(current_contract, dict)
        else {}
    )
    existing_by_slide = {
        str(slide.get("slide_id") or "").strip(): slide
        for slide in existing_slides
        if isinstance(slide, dict)
        and str(slide.get("slide_id") or "").strip()
    }
    structural_fields = (
        "id",
        "group_id",
        "content_unit_id",
        "visible_anchor",
        "spoken_intent",
    )
    synced_slides: List[Dict[str, Any]] = []

    for slide_id, current_slide in current_slides.items():
        previous_beats = beat_map(
            previous_slides.get(slide_id, {}),
            "narration_beats",
        )
        existing_slide = existing_by_slide.get(slide_id, {})
        existing_beats = beat_map(existing_slide, "beats")
        merged_beats: List[Dict[str, Any]] = []
        current_beats = dependencies.dedupe_narration_beats(
            current_slide.get("narration_beats")
        )
        for current_beat in current_beats:
            beat_id = str(
                current_beat.get("id") or ""
            ).strip()
            if not beat_id:
                continue
            current_text = str(
                current_beat.get("spoken_text") or ""
            ).strip()
            previous_text = str(
                previous_beats.get(beat_id, {}).get(
                    "spoken_text"
                )
                or ""
            ).strip()
            existing_beat = existing_beats.get(beat_id)
            source_changed = (
                beat_id not in previous_beats
                or current_text != previous_text
            )

            if (
                existing_beat is not None
                and not source_changed
            ):
                merged = copy.deepcopy(existing_beat)
                for field in structural_fields:
                    if field in current_beat:
                        merged[field] = copy.deepcopy(
                            current_beat[field]
                        )
            else:
                merged = copy.deepcopy(current_beat)
                merged["source_text"] = current_text
                merged["spoken_text"] = current_text
                merged["tts_text"] = current_text
            merged_beats.append(merged)
        synced_slides.append(
            {
                "slide_id": slide_id,
                "beats": merged_beats,
            }
        )

    candidate = dict(existing_payload)
    candidate["slides"] = synced_slides
    if candidate == existing_payload:
        return False
    prepared = prepare_narration_payload(project, candidate)
    if prepared == existing_payload:
        return False
    persist_narration_beats(project, candidate)
    logger.info(
        "Synced Step 2 narration sources into Step 5 "
        "for %s slides",
        len(synced_slides),
    )
    return True


def _provider_beat_segments(signatures, segments):
    """Map ordered beat boundaries to provider text, including merged cues."""
    from bisect import bisect_right
    from difflib import SequenceMatcher
    from itertools import accumulate

    cues = [item for item in segments if isinstance(item, dict)]
    positions = [[i for i, ch in enumerate(str(cue.get("text") or ""))
                  if re.match(r"[0-9A-Za-z\u4e00-\u9fff]", ch)] for cue in cues]
    source = "".join(signatures).casefold()
    target = "".join(cue["text"][i] for cue, indices in zip(cues, positions)
                     for i in indices).casefold()
    cuts = list(accumulate(map(len, signatures)))[:-1]
    if not source or not target:
        cuts = []
    elif source != target:
        blocks = SequenceMatcher(None, source, target, autojunk=False).get_opcodes()
        def project(offset):
            for _, a, b, x, y in blocks:
                if a <= offset < b:
                    return round(x + (offset - a) * (y - x) / (b - a))
            return len(target)
        cuts = [project(cut) for cut in cuts]

    offset = 0
    for cue, indices in zip(cues, positions):
        size = len(indices)
        splits = sorted({cut - offset for cut in cuts if offset < cut < offset + size})
        start, end = float(cue.get("start") or 0), float(cue.get("end") or 0)
        if not splits or end <= start:
            yield cue, bisect_right(cuts, offset)
        else:
            text = cue["text"]
            boundaries = [0, *splits, size]
            times = {n: round(start + (end - start) * n / size, 3) for n in boundaries}
            measured = {}
            words = cue.get("words") or []
            if words and all(isinstance(w, dict) for w in words):
                joined = "".join(str(w.get("text") or "") for w in words)
                if joined == text:
                    pos = 0
                    for word in words:
                        t = word.get("start")
                        if isinstance(t, (int, float)) and start < t < end:
                            measured[pos] = t
                        pos += len(str(word.get("text") or ""))
            for n in splits:
                t = measured.get(indices[n])
                if t is not None:
                    times[n] = t
            if any(times[a] >= times[b] for a, b in zip(boundaries, boundaries[1:])):
                measured.clear()
                times = {n: start + (end - start) * n / size for n in boundaries}
            for lo, hi in zip(boundaries, boundaries[1:]):
                part = dict(cue)
                part.pop("words", None)
                part.update(text=text[indices[lo] if lo else 0:indices[hi] if hi < size else None],
                            start=times[lo], end=times[hi],
                            estimated_boundary=any(n in splits and indices[n] not in measured
                                                   for n in (lo, hi)))
                yield part, bisect_right(cuts, offset + lo)
        offset += size


def rewrite_audio_timeline_by_beats(
    timeline_path: str,
    slide_id: str,
    beats: List[Dict[str, Any]],
) -> None:
    dependencies = _deps()
    if not os.path.exists(timeline_path):
        return
    with open(timeline_path, "r", encoding="utf-8") as file:
        timeline = json.load(file)
    previous_duration = float(
        timeline.get("audio_content_duration_sec")
        or timeline.get("duration_sec")
        or 0
    )
    voice_path = os.path.join(
        os.path.dirname(timeline_path),
        "voice.mp3",
    )
    probed_duration = dependencies.probe_media_duration_sec(
        voice_path,
        repo_root=dependencies.repo_root,
    )
    duration = float(probed_duration or previous_duration)
    if duration <= 0:
        return
    clean_beats: List[Dict[str, Any]] = []
    for index, beat in enumerate(beats):
        raw_text = beat_tts_text(beat)
        if not clean_tts_text(raw_text):
            continue
        parts = tts_text_parts_with_pauses(raw_text)
        if not any(
            part.get("type") == "text"
            for part in parts
        ):
            continue
        clean_beats.append(
            {
                "id": str(
                    beat.get("id")
                    or f"{slide_id}_beat_{index + 1:03d}"
                ),
                "parts": parts,
            }
        )
    if not clean_beats:
        return

    # Confirmation and resume must retain the piecewise translated timing;
    # recomputing an estimated split would redistribute the removed pauses.
    from tts_silence_service import compressed_timeline_matches_audio

    compressed = compressed_timeline_matches_audio(timeline, Path(voice_path))
    provider_segments = (
        timeline.get("segments")
        if compressed or timeline.get("timing_source") == "provider_sentence_timestamps"
        else None
    )
    if isinstance(provider_segments, list) and provider_segments:
        beat_signatures = [
            re.sub(
                r"[^0-9A-Za-z\u4e00-\u9fff]+",
                "",
                clean_tts_text(
                    "".join(
                        str(part.get("text") or "")
                        for part in beat.get("parts", [])
                        if part.get("type") == "text"
                    )
                ),
            )
            for beat in clean_beats
        ]
        beat_part_counts: Dict[str, int] = {}
        known = {beat["id"]: i for i, beat in enumerate(clean_beats)}
        if all(isinstance(seg, dict) and seg.get("beat_id") in known for seg in provider_segments):
            aligned = [(seg, known[seg["beat_id"]]) for seg in provider_segments]
        else:
            aligned = list(_provider_beat_segments(beat_signatures, provider_segments))
        provider_segments = [segment for segment, _ in aligned]
        for segment, active_beat_index in aligned:
            beat_id = clean_beats[active_beat_index]["id"]
            part_number = beat_part_counts.get(beat_id, 0) + 1
            beat_part_counts[beat_id] = part_number
            segment["beat_id"] = beat_id
            segment["id"] = (
                beat_id
                if part_number == 1
                else f"{beat_id}__part_{part_number:02d}"
            )
            segment["timing_source"] = (
                timeline.get("timing_source", "beat_pause_aware_estimated_split")
                if compressed else "provider_sentence_timestamps"
            )
        timeline["segments"] = provider_segments
        timeline["audio_content_duration_sec"] = round(
            duration,
            3,
        )
        timeline["duration_sec"] = round(
            duration
            + float(timeline.get("audio_start_sec", 0.0) or 0.0),
            3,
        )
        timeline["duration_source"] = (
            "local_audio_ffprobe"
            if probed_duration
            else timeline.get("duration_source")
        )
        if probed_duration:
            timeline["probed_audio_duration_sec"] = round(
                probed_duration,
                3,
            )
        _deps().write_json_atomic(timeline_path, timeline)
        return

    total_pause = sum(
        float(part.get("duration", 0.0) or 0.0)
        for item in clean_beats
        for part in item["parts"]
        if part.get("type") == "pause"
    )
    pause_budget = min(total_pause, duration * 0.45)
    pause_scale = (
        pause_budget / total_pause
        if total_pause > 0
        else 0.0
    )
    speech_duration = max(0.001, duration - pause_budget)
    total_weight = 0
    chunked_parts: List[Dict[str, Any]] = []
    for item in clean_beats:
        beat_parts: List[Dict[str, Any]] = []
        for part in item["parts"]:
            if part.get("type") == "pause":
                beat_parts.append(part)
                continue
            chunks = subtitle_chunks_for_timing(
                str(part.get("text") or "")
            )
            chunk_weights = [
                subtitle_text_weight(chunk)
                for chunk in chunks
            ]
            total_weight += sum(chunk_weights)
            beat_parts.append(
                {
                    "type": "text",
                    "chunks": chunks,
                    "weights": chunk_weights,
                }
            )
        chunked_parts.append(
            {
                "id": item["id"],
                "parts": beat_parts,
            }
        )
    if total_weight <= 0:
        return

    cursor = 0.0
    segments: List[Dict[str, Any]] = []
    for item in chunked_parts:
        chunk_index = 0
        for part in item["parts"]:
            if part.get("type") == "pause":
                pause_duration = (
                    float(part.get("duration", 0.0) or 0.0)
                    * pause_scale
                )
                if pause_duration > 0:
                    if segments:
                        segments[-1]["_end"] = (
                            segments[-1]["_end"]
                            + pause_duration
                        )
                    cursor += pause_duration
                continue
            chunks = part.get("chunks", [])
            weights = part.get("weights", [])
            for chunk, weight in zip(chunks, weights):
                chunk_index += 1
                chunk_start = cursor
                chunk_end = (
                    cursor
                    + speech_duration
                    * float(weight)
                    / float(total_weight)
                )
                segment_id = (
                    item["id"]
                    if chunk_index == 1
                    else (
                        f"{item['id']}"
                        f"__part_{chunk_index:02d}"
                    )
                )
                segments.append(
                    {
                        "id": segment_id,
                        "beat_id": item["id"],
                        "_start": chunk_start,
                        "_end": chunk_end,
                        "text": chunk,
                        "timing_source": (
                            "beat_pause_aware_estimated_split"
                        ),
                        "max_cjk_chars": SUBTITLE_MAX_CHARS,
                        "max_lines": 1,
                    }
                )
                cursor = chunk_end
    if not segments:
        return
    if cursor < duration:
        segments[-1]["_end"] = (
            segments[-1]["_end"] + (duration - cursor)
        )
    normalized_segments: List[Dict[str, Any]] = []
    previous_end = 0.0
    for segment in segments:
        start = max(
            previous_end,
            min(duration, float(segment.pop("_start"))),
        )
        end = max(
            start,
            min(duration, float(segment.pop("_end"))),
        )
        if end <= start and start < duration:
            end = min(duration, start + 0.05)
        if end <= start:
            continue
        segment["start"] = round(start, 3)
        segment["end"] = round(end, 3)
        normalized_segments.append(segment)
        previous_end = end
    if not normalized_segments:
        return
    timeline["segments"] = normalized_segments
    timeline["timing_source"] = (
        "beat_pause_aware_estimated_split"
    )
    timeline["explicit_pause_sec"] = round(pause_budget, 3)
    timeline["subtitle_display"] = {
        "max_lines": 1,
        "max_cjk_chars": SUBTITLE_MAX_CHARS,
    }
    timeline["audio_content_duration_sec"] = round(duration, 3)
    timeline["duration_sec"] = round(
        duration
        + float(timeline.get("audio_start_sec", 0.0) or 0.0),
        3,
    )
    if probed_duration:
        timeline["duration_source"] = "local_audio_ffprobe"
        timeline["probed_audio_duration_sec"] = round(
            probed_duration,
            3,
        )
        if (
            previous_duration > 0
            and abs(previous_duration - probed_duration) > 0.05
        ):
            timeline[
                "previous_timeline_content_duration_sec"
            ] = round(previous_duration, 3)
    _deps().write_json_atomic(timeline_path, timeline)
