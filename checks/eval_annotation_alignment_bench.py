#!/usr/bin/env python3
"""Offline L1-Align benchmark for transcript normalization, Qwen tokenization,
map_tokens crash safety, resolve_anchor_times, and _cue_words compatibility.

Usage:
  python checks/eval_annotation_alignment_bench.py
  python checks/eval_annotation_alignment_bench.py --check
  python checks/eval_annotation_alignment_bench.py --out path/to/report.json
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from annotation_alignment import _cue_words, resolve_anchor_times
from annotation_alignment_worker import normalized_transcript
from scripts.align_annotation_audio import map_tokens

FIXTURE = REPO_ROOT / "checks" / "fixtures" / "annotations" / "alignment_transcript_golden.json"


# Mirror Qwen3ForceAlignProcessor.tokenize_space_lang / is_kept_char verbatim so
# CI can run this benchmark without importing torch or loading model weights.
def _qwen_is_kept_char(ch: str) -> bool:
    if ch == "'":
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("L") or cat.startswith("N")


def _qwen_is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x20000 <= code <= 0x2A6DF
        or 0x2A700 <= code <= 0x2B73F
        or 0x2B740 <= code <= 0x2B81F
        or 0x2B820 <= code <= 0x2CEAF
        or 0xF900 <= code <= 0xFAFF
    )


def qwen_tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for seg in text.split():
        cleaned = "".join(ch for ch in seg if _qwen_is_kept_char(ch))
        if not cleaned:
            continue
        buf: list[str] = []
        for ch in cleaned:
            if _qwen_is_cjk_char(ch):
                if buf:
                    tokens.append("".join(buf))
                    buf = []
                tokens.append(ch)
            else:
                buf.append(ch)
        if buf:
            tokens.append("".join(buf))
    return tokens


def evaluate(cases: list[dict]) -> dict:
    total = len(cases)
    qwen_crashes = []
    corrupt_readings = []
    anchor_failures = []
    cue_failures = []
    by_category: dict[str, dict] = {}

    for row in cases:
        cat = row["category"]
        bucket = by_category.setdefault(
            cat,
            {"total": 0, "crashes": 0, "corrupt": 0, "anchor_ok": 0, "cue_ok": 0},
        )
        bucket["total"] += 1

        beat = {"id": "b1", "spoken_text": row["text"]}
        if "tts_text" in row:
            beat["tts_text"] = row["tts_text"]
        transcript, mapping = normalized_transcript([beat])

        # 1. Spoken-form fidelity check
        corrupt = False
        if "expected_norm_contains" in row and row["expected_norm_contains"] not in transcript:
            corrupt = True
        if "expected_norm_not_contains" in row and row["expected_norm_not_contains"] in transcript:
            corrupt = True
        if corrupt:
            bucket["corrupt"] += 1
            corrupt_readings.append({
                "id": row["id"], "category": cat, "text": row["text"],
                "transcript": transcript,
                "expected_contains": row.get("expected_norm_contains"),
                "expected_not_contains": row.get("expected_norm_not_contains"),
            })

        # 2. Qwen3 tokenizer + map_tokens crash check
        words = qwen_tokenize(transcript)
        items = [
            {"text": w, "start": round(0.2 + i * 0.16, 3), "end": round(0.2 + (i + 1) * 0.16, 3)}
            for i, w in enumerate(words)
        ]
        duration = round(0.5 + len(words) * 0.16, 3)
        try:
            tokens = map_tokens(transcript, mapping, items, [], duration)
        except Exception as exc:
            bucket["crashes"] += 1
            qwen_crashes.append({
                "id": row["id"], "category": cat, "text": row["text"],
                "transcript": transcript, "qwen_joined": "".join(words), "error": str(exc),
            })
            anchor_failures.append({"id": row["id"], "category": cat, "reason": "map_tokens_crash"})
            cue_failures.append({"id": row["id"], "category": cat, "reason": "map_tokens_crash"})
            continue

        # 3. resolve_anchor_times check
        item = SimpleNamespace(
            annotation_id="ann_1",
            anchor=SimpleNamespace(
                beat_id="b1",
                quote=row["quote"],
                range_start=row["range"][0],
                range_end=row["range"][1],
            ),
        )
        resolved = resolve_anchor_times([item], {"tokens": tokens})
        if bool(resolved) == bool(row.get("expect_anchor_resolved", True)):
            bucket["anchor_ok"] += 1
        else:
            anchor_failures.append({
                "id": row["id"], "category": cat, "quote": row["quote"],
                "transcript": transcript, "reason": "unresolved",
            })

        # 4. _cue_words check
        cues = _cue_words(row["text"], tokens, duration)
        if bool(cues) == bool(row.get("expect_cue_words", True)):
            bucket["cue_ok"] += 1
        else:
            cue_failures.append({
                "id": row["id"], "category": cat, "quote": row["quote"],
                "transcript": transcript, "reason": "empty_cue_words",
            })

    summary = {
        "total": total,
        "qwen_crashes": len(qwen_crashes),
        "qwen_crash_rate": round(len(qwen_crashes) / total, 4) if total else 0.0,
        "corrupt_readings": len(corrupt_readings),
        "corrupt_reading_rate": round(len(corrupt_readings) / total, 4) if total else 0.0,
        "anchor_resolved": total - len(anchor_failures),
        "anchor_resolve_rate": round((total - len(anchor_failures)) / total, 4) if total else 0.0,
        "cue_words_ok": total - len(cue_failures),
        "cue_words_rate": round((total - len(cue_failures)) / total, 4) if total else 0.0,
    }
    passed = (
        summary["qwen_crashes"] == 0
        and summary["corrupt_readings"] == 0
        and summary["anchor_resolved"] == total
        and summary["cue_words_ok"] == total
    )
    return {
        "overall": summary,
        "by_category": by_category,
        "qwen_crashes": qwen_crashes,
        "corrupt_readings": corrupt_readings,
        "anchor_failures": anchor_failures,
        "cue_failures": cue_failures,
        "passed": passed,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    cases = json.loads(args.fixture.read_text(encoding="utf-8"))
    report = evaluate(cases)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(json.dumps({"overall": report["overall"], "by_category": report["by_category"], "passed": report["passed"]}, ensure_ascii=False, indent=2))
    if args.check and not report["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
