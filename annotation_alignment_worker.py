"""Bounded isolated alignment execution, with deterministic original-text mapping."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from annotation_build import AnnotationBuildError, file_hash, read_json
from repository_paths import ANNOTATION_WORKER_PYTHON, ANNOTATION_WORKER_SCRIPT, ANNOTATION_ALIGNMENT_MODELS_DIR
from runtime_support import run_subprocess_bounded

_WORKER_GATE = threading.BoundedSemaphore(1)
ENGINE_VERSION = "qwen_forced_aligner_0_6b_v1"
MODEL = "Qwen/Qwen3-ForcedAligner-0.6B"
MODEL_REVISION = "c7cbfc2048c462b0d63a45797104fc9db3ad62b7"

_CN_DIGITS = "零一二三四五六七八九"
_CURRENCY_UNITS = {"¥": "元", "￥": "元", "$": "美元", "€": "欧元", "£": "英镑"}
_UNIT_SYMBOLS = {
    "℃": "摄氏度",
    "°C": "摄氏度",
    "°c": "摄氏度",
    "°": "度",
    "㎡": "平方米",
    "m²": "平方米",
    "M²": "平方米",
    "m³": "立方米",
    "M³": "立方米",
}

_PERCENT_RE = re.compile(r"(?<![A-Za-z0-9.])(?:(?<![A-Za-z0-9])([+\-−]))?(\d{1,4}(?:\.\d{1,4})?)\s*([%％‰])")
_CURRENCY_RE = re.compile(r"([¥￥$€£])\s*(\d{1,6}(?:\.\d{1,4})?)\s*([万亿])?(美元|欧元|英镑|元)?")
_UNIT_RE = re.compile(r"(?<![A-Za-z0-9.])(?:(?<![A-Za-z0-9])([+\-−]))?(\d{1,5}(?:\.\d{1,4})?)\s*(℃|°[Cc]|°|㎡|[mM][²³])")
_CLOCK_RE = re.compile(r"(?<![A-Za-z0-9:])(\d{1,2}):(\d{2})(?![:\d])")
_YEAR_RE = re.compile(r"(?<![A-Za-z0-9.])([12]\d{3})年")
_DECIMAL_RE = re.compile(r"(?<![A-Za-z0-9.])(?:(?<![A-Za-z0-9])([+\-−]))?(\d{1,5})\.(\d{1,4})(?![.\d])")


def _is_qwen_kept(ch: str) -> bool:
    """Mirror Qwen3ForceAlignProcessor.is_kept_char so map_tokens never mismatches."""
    if ch == "'":
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("L") or cat.startswith("N")


def _is_ascii_word_char(ch: str) -> bool:
    return ch == "'" or (ch.isascii() and ch.isalnum())


def _two_digit_cn(number: int) -> str:
    if number < 10:
        return _CN_DIGITS[number]
    return (_CN_DIGITS[number // 10] if number >= 20 else "") + "十" + (_CN_DIGITS[number % 10] if number % 10 else "")


def _spoken_decimal(num_text: str) -> str:
    if "." not in num_text:
        return num_text
    whole, frac = num_text.split(".", 1)
    return f"{whole}点{frac}"


def _sign_prefix(sign: str | None) -> str:
    if sign in ("-", "−"):
        return "负"
    if sign == "+":
        return "正"
    return ""


def _collect_spoken_expansions(spoken: str, ranges: list) -> dict[int, tuple[int, str, list | None]]:
    """Collect deterministic, non-overlapping spoken-form expansions for symbols and numbers."""
    candidates: list[tuple[int, int, int, str]] = []

    def add(priority: int, start: int, end: int, reading: str) -> None:
        candidates.append((start, priority, -(end - start), end, reading))

    for match in _PERCENT_RE.finditer(spoken):
        sign, num, sym = match.group(1), match.group(2), match.group(3)
        unit = "千分之" if sym == "‰" else "百分之"
        if unit == "百分之" and "." not in num and int(num) < 100:
            body = _two_digit_cn(int(num))
        else:
            body = _spoken_decimal(num)
        add(0, match.start(), match.end(), _sign_prefix(sign) + unit + body)

    for match in _CURRENCY_RE.finditer(spoken):
        sym, num, scale, explicit_unit = match.group(1), match.group(2), match.group(3) or "", match.group(4)
        suffix = explicit_unit or _CURRENCY_UNITS[sym]
        add(1, match.start(), match.end(), _spoken_decimal(num) + scale + suffix)

    for match in _UNIT_RE.finditer(spoken):
        sign, num, unit_sym = match.group(1), match.group(2), match.group(3)
        unit_cn = _UNIT_SYMBOLS.get(unit_sym)
        if unit_cn:
            add(2, match.start(), match.end(), _sign_prefix(sign) + _spoken_decimal(num) + unit_cn)

    for match in _CLOCK_RE.finditer(spoken):
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            reading = f"{hour}点" if minute == 0 else f"{hour}点{match.group(2)}"
            add(3, match.start(), match.end(), reading)

    for match in _YEAR_RE.finditer(spoken):
        year = match.group(1)
        reading = "".join(_CN_DIGITS[int(d)] for d in year) + "年"
        add(4, match.start(), match.end(), reading)

    for match in _DECIMAL_RE.finditer(spoken):
        sign, whole, frac = match.group(1), match.group(2), match.group(3)
        add(5, match.start(), match.end(), f"{_sign_prefix(sign)}{whole}点{frac}")

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    expansions: dict[int, tuple[int, str, list | None]] = {}
    occupied_end = 0
    for start, _priority, _neg_len, end, reading in candidates:
        if start < occupied_end:
            continue
        bounds = [ranges[start][0], ranges[end - 1][1]] if ranges[start] and ranges[end - 1] else None
        expansions[start] = (end, reading, bounds)
        occupied_end = end
    return expansions


def normalized_transcript(beats):
    """Map real TTS text back to visible narration; changed spans are one-to-many.

    Punctuation and unexpanded symbols unsupported by Qwen3ForceAlignProcessor
    are omitted only from alignment, preserving original codepoint ranges and
    word boundaries between adjacent ASCII tokens.
    """
    from narration_audio_service import beat_tts_text
    from scripts.minimax_tts import strip_tts_markup

    text, mapping = [], []
    for beat in beats:
        original = str(beat.get("spoken_text") or "")
        spoken = strip_tts_markup(beat_tts_text(beat))
        ranges = [None] * len(spoken)
        for tag, a, b, c, d in difflib.SequenceMatcher(None, original, spoken, autojunk=False).get_opcodes():
            if tag == "equal":
                for index in range(c, d):
                    ranges[index] = [a + index - c, a + index - c + 1]
            elif tag == "replace" and b > a:
                # Preserve 1-2 char same-length CJK polyphone/homophone fixes
                # (e.g. 重庆 -> 虫庆) so spoken anchors stay resolvable, while
                # still quarantining arbitrary multi-word or cross-script rewrites.
                span_orig = original[a:b]
                span_spoken = spoken[c:d]
                if (
                    (b - a) == (d - c)
                    and 1 <= (b - a) <= 2
                    and all("\u4e00" <= ch <= "\u9fff" for ch in span_orig)
                    and all("\u4e00" <= ch <= "\u9fff" for ch in span_spoken)
                ):
                    for offset in range(d - c):
                        ranges[c + offset] = [a + offset, a + offset + 1]
                    continue
                continue

        expansions = _collect_spoken_expansions(spoken, ranges)
        beat_id = str(beat.get("id") or beat.get("beat_id"))
        pending_ascii_sep = False
        index = 0
        while index < len(spoken):
            if index in expansions:
                end, reading, bounds = expansions[index]
                lowered = reading.lower()
                if pending_ascii_sep and lowered and _is_ascii_word_char(lowered[0]) and text and _is_ascii_word_char(text[-1]):
                    text.append(" ")
                    mapping.append(None)
                pending_ascii_sep = False
                for ch in lowered:
                    if _is_qwen_kept(ch):
                        text.append(ch)
                        mapping.append({"beat_id": beat_id, "range": bounds})
                index = end
                continue
            ch = spoken[index]
            if not _is_qwen_kept(ch):
                if text and _is_ascii_word_char(text[-1]):
                    pending_ascii_sep = True
                index += 1
                continue
            low = ch.lower()
            if pending_ascii_sep and _is_ascii_word_char(low) and text and _is_ascii_word_char(text[-1]):
                text.append(" ")
                mapping.append(None)
            pending_ascii_sep = False
            text.append(low)
            mapping.append({"beat_id": beat_id, "range": ranges[index]})
            index += 1
        text.append(" ")
        mapping.append(None)
    return "".join(text), mapping


def _prepare_slide_alignment(slide_dir, beats):
    directory = Path(slide_dir)
    audio = directory / "voice.mp3"
    if not audio.is_file():
        raise AnnotationBuildError([{"reason": "missing_audio"}])
    transcript, mapping = normalized_transcript(beats)
    key = {
        "audio_hash": file_hash(audio),
        "narration_hash": file_hash(directory / "narration_beats.json"),
        "engine_version": ENGINE_VERSION,
        "model": MODEL,
        "model_revision": MODEL_REVISION,
        "transcript_hash": hashlib.sha256(transcript.encode()).hexdigest(),
    }
    existing = read_json(directory / "word_alignment.json", optional=True)
    if existing and existing.get("cache_key") == key:
        return existing, None
    return None, {
        "audio": str(audio.resolve()),
        "text": transcript,
        "mapping": mapping,
        "model": MODEL,
        "model_revision": MODEL_REVISION,
        "models_dir": ANNOTATION_ALIGNMENT_MODELS_DIR,
        "cache_key": key,
    }


def _worker_env():
    return {**os.environ, "PYTHONIOENCODING": "utf-8", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}


def run_alignment(slide_dir, beats, cancel_event):
    existing, request_payload = _prepare_slide_alignment(slide_dir, beats)
    if not Path(ANNOTATION_WORKER_PYTHON).is_file():
        raise AnnotationBuildError([{"reason": "alignment_worker_unavailable"}])
    if existing is not None:
        return existing
    while not _WORKER_GATE.acquire(timeout=0.25):
        if cancel_event.is_set():
            return None
    try:
        if cancel_event.is_set():
            return None
        with tempfile.TemporaryDirectory(prefix="annotation-align-") as temporary:
            request, response = Path(temporary) / "input.json", Path(temporary) / "output.json"
            request.write_text(json.dumps(request_payload, ensure_ascii=False), encoding="utf-8")
            result = run_subprocess_bounded(
                [ANNOTATION_WORKER_PYTHON, ANNOTATION_WORKER_SCRIPT, "--input", str(request), "--output", str(response)],
                timeout_sec=600, capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=_worker_env(),
            )
            if result.returncode == 124:
                raise RuntimeError("Qwen 音频定位超时，请缩短单页音频或人工试听校准")
            if result.returncode != 0:
                # Keep diagnostic tail without credentials or binary response data.
                raise RuntimeError("音频定位失败: " + str(result.stderr or result.stdout)[-1200:])
            return read_json(response)
    finally:
        _WORKER_GATE.release()


def _spawn_batch_worker(cmd, env):
    return subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def run_alignment_batch(entries, cancel_event, *, on_result=None):
    """Align multiple slides in one isolated worker process so the 0.6B model loads once.

    entries: sequence of (slide_id, slide_dir, beats).
    on_result: optional callback(slide_id, payload_or_none, error_or_none) invoked as each slide completes.
    Returns dict mapping slide_id -> (payload_or_none, error_or_none).
    """
    outcomes: dict[str, tuple[dict | None, str | None]] = {}
    pending: list[tuple[int, str, Path, list, dict]] = []

    def emit(slide_id: str, payload, error: str | None) -> None:
        outcomes[slide_id] = (payload, error)
        if on_result is not None:
            on_result(slide_id, payload, error)

    for slide_id, slide_dir, beats in entries:
        if cancel_event.is_set():
            return outcomes
        try:
            existing, request_payload = _prepare_slide_alignment(slide_dir, beats)
        except Exception as exc:
            emit(slide_id, None, str(exc))
            continue
        if existing is not None:
            if not Path(ANNOTATION_WORKER_PYTHON).is_file():
                emit(slide_id, None, str(AnnotationBuildError([{"reason": "alignment_worker_unavailable"}])))
                continue
            emit(slide_id, existing, None)
            continue
        pending.append((len(pending), slide_id, Path(slide_dir), beats, request_payload))

    if not pending or cancel_event.is_set():
        return outcomes
    if not Path(ANNOTATION_WORKER_PYTHON).is_file():
        err = str(AnnotationBuildError([{"reason": "alignment_worker_unavailable"}]))
        for _, slide_id, _, _, _ in pending:
            emit(slide_id, None, err)
        return outcomes
    if len(pending) == 1:
        _, slide_id, slide_dir, beats, _ = pending[0]
        try:
            payload = run_alignment(slide_dir, beats, cancel_event)
            if payload is not None and not cancel_event.is_set():
                emit(slide_id, payload, None)
        except Exception as exc:
            emit(slide_id, None, str(exc))
        return outcomes

    while not _WORKER_GATE.acquire(timeout=0.25):
        if cancel_event.is_set():
            return outcomes
    try:
        if cancel_event.is_set():
            return outcomes
        with tempfile.TemporaryDirectory(prefix="annotation-align-batch-") as temporary:
            temp_dir = Path(temporary)
            batch_input = temp_dir / "batch_input.json"
            output_dir = temp_dir / "outputs"
            output_dir.mkdir(parents=True, exist_ok=True)
            cancel_file = temp_dir / "cancel.flag"

            by_index = {idx: slide_id for idx, slide_id, _, _, _ in pending}
            batch_payload = {
                "model": MODEL,
                "model_revision": MODEL_REVISION,
                "models_dir": ANNOTATION_ALIGNMENT_MODELS_DIR,
                "items": [
                    {
                        "index": idx,
                        "slide_id": slide_id,
                        "audio": req["audio"],
                        "text": req["text"],
                        "mapping": req["mapping"],
                        "cache_key": req["cache_key"],
                    }
                    for idx, slide_id, _, _, req in pending
                ],
            }
            batch_input.write_text(json.dumps(batch_payload, ensure_ascii=False), encoding="utf-8")
            cmd = [
                ANNOTATION_WORKER_PYTHON,
                ANNOTATION_WORKER_SCRIPT,
                "--batch-input", str(batch_input),
                "--batch-output-dir", str(output_dir),
                "--cancel-file", str(cancel_file),
            ]
            proc = _spawn_batch_worker(cmd, _worker_env())
            line_queue: queue.Queue[str | None] = queue.Queue()
            stderr_chunks: list[str] = []

            def _read_stdout():
                try:
                    if proc.stdout:
                        for raw_line in proc.stdout:
                            line_queue.put(raw_line)
                finally:
                    line_queue.put(None)

            def _read_stderr():
                if proc.stderr:
                    stderr_chunks.append(proc.stderr.read())

            t_out = threading.Thread(target=_read_stdout, daemon=True)
            t_err = threading.Thread(target=_read_stderr, daemon=True)
            t_out.start()
            t_err.start()

            deadline = time.monotonic() + min(600 * len(pending), 3600)
            timed_out = False
            done_indices: set[int] = set()
            stdout_eof = False

            try:
                while not stdout_eof:
                    if cancel_event.is_set():
                        try:
                            cancel_file.write_text("cancel", encoding="utf-8")
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.terminate()
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        proc.terminate()
                        break
                    try:
                        line = line_queue.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    if line is None:
                        stdout_eof = True
                        break
                    text_line = line.strip()
                    if not text_line:
                        continue
                    try:
                        event = json.loads(text_line)
                    except json.JSONDecodeError:
                        continue
                    idx = event.get("index")
                    if not isinstance(idx, int) or idx not in by_index or idx in done_indices:
                        continue
                    done_indices.add(idx)
                    slide_id = by_index[idx]
                    out_file = output_dir / f"{idx}.json"
                    slide_data = read_json(out_file, optional=True)
                    if not isinstance(slide_data, dict):
                        emit(slide_id, None, "音频定位失败: 批量任务未产出有效结果")
                    elif "error" in slide_data:
                        emit(slide_id, None, str(slide_data["error"]))
                    else:
                        emit(slide_id, slide_data, None)
            finally:
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)

            if cancel_event.is_set():
                return outcomes

            stderr_tail = "".join(stderr_chunks)[-1200:]
            for idx, slide_id, _, _, _ in pending:
                if idx in done_indices:
                    continue
                out_file = output_dir / f"{idx}.json"
                slide_data = read_json(out_file, optional=True)
                if isinstance(slide_data, dict):
                    if "error" in slide_data:
                        emit(slide_id, None, str(slide_data["error"]))
                    else:
                        emit(slide_id, slide_data, None)
                elif timed_out:
                    emit(slide_id, None, "Qwen 音频定位超时，请缩短单页音频或人工试听校准")
                else:
                    emit(slide_id, None, "音频定位失败: " + (stderr_tail or f"worker exited with code {proc.returncode}"))
            return outcomes
    finally:
        _WORKER_GATE.release()
