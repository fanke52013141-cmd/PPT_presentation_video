#!/usr/bin/env python3
"""Audit locally available evidence for Step 6 annotation accuracy.

This deliberately does not contact OCR, LLM, TTS, or the local project store.
It checks the immutable fixture and recomputes the aggregate values printed in
the historical independent-human timing report.  It never treats a fixture
without audio and human labels as an accuracy pass.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "checks" / "fixtures" / "annotations" / "alignment_acceptance_100.json"
HUMAN_REPORT = ROOT / "docs" / "annotation-validation" / "human-24-result-2026-10-06.md"
RUNTIME_EVIDENCE = ROOT / "outputs" / "annotation-bcd" / "human-24"


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return values[max(0, math.ceil(len(values) * fraction) - 1)]


def _human_rows() -> list[dict[str, object]]:
    rows = []
    for line in HUMAN_REPORT.read_text(encoding="utf-8").splitlines():
        # The historical table is intentionally the only source read here.
        # It consists of |sample|category|quote|truth|prediction|delta|pass|.
        match = re.fullmatch(r"\|(?P<id>a\d+)\|(?P<category>[^|]+)\|(?P<quote>[^|]+)\|"
                             r"(?P<truth>\d+\.\d+)\|(?P<predicted>\d+\.\d+)\|"
                             r"(?P<delta>[+-]\d+)\|(?P<passed>是|否)\|", line)
        if match:
            row = match.groupdict()
            row["truth"] = float(row["truth"])
            row["predicted"] = float(row["predicted"])
            row["delta"] = int(row["delta"])
            rows.append(row)
    return rows


def evaluate() -> dict[str, object]:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    categories = Counter(str(row["category"]) for row in fixture)
    labelled = [row for row in fixture if row.get("truth_start_sec") is not None]
    reliable = [row for row in fixture if row.get("reliable") and row.get("predicted_start_sec") is not None]
    rows = _human_rows()
    errors = [round(abs(float(row["truth"]) - float(row["predicted"])) * 1000, 3) for row in rows]
    return {
        "fixture": {
            "total": len(fixture),
            "categories": dict(sorted(categories.items())),
            "human_labels_present": len(labelled),
            "reliable_predictions_present": len(reliable),
            "full_acceptance_passed": False,
            "reason": "The fixed 100-sample fixture has no audio hashes, human starts, or predictions.",
        },
        "historical_human_24": {
            "source": str(HUMAN_REPORT.relative_to(ROOT)),
            "rows": len(rows),
            "automatic_coverage": len(rows) / 24 if rows else 0,
            "within_150ms": sum(error <= 150 for error in errors),
            "within_150ms_rate": sum(error <= 150 for error in errors) / len(errors) if errors else 0,
            "mean_absolute_error_ms": round(sum(errors) / len(errors), 3) if errors else None,
            "p50_ms": _percentile(errors, .5),
            "p95_ms": _percentile(errors, .95),
            "max_ms": max(errors) if errors else None,
            "over_300ms": [str(row["id"]) for row, error in zip(rows, errors) if error > 300],
            "reproducible_from_local_raw_artifacts": RUNTIME_EVIDENCE.is_dir(),
            "full_acceptance_passed": False,
            "reason": "24 independent labels are below the 100-sample gate and miss several target categories.",
        },
    }


def replay_snapshots():
    """Compare stored provider responses with the reviewed target IDs, without writes."""
    import sys
    sys.path.insert(0, str(ROOT))
    from annotation_planner import AnnotationPlanner
    from annotation_text_layout import candidate_tokens
    stats = Counter()
    for path in (ROOT / "outputs" / "annotation-loop-20261021").rglob("annotations.json"):
        page = json.loads(path.read_text(encoding="utf-8"))
        snapshot = page.get("ai_suggestion_snapshot")
        if not snapshot:
            continue
        folder = path.parent
        beats = json.loads((folder / "narration_beats.json").read_text(encoding="utf-8"))["beats"]
        layout = json.loads((folder / "text_layout.json").read_text(encoding="utf-8"))
        desired = {tuple(item["target"]["token_ids"]) for item in page["items"] if item["status"]["content"] == "confirmed"}
        issues = []
        items = AnnotationPlanner(None)._normalize_suggestions(
            {key: snapshot[key] for key in ("schema_version", "suggestions")},
            beats, candidate_tokens(layout), issues, max_suggestions=2, protected_items=[], existing_targets=[])
        stats.update(pages=1, suggested=len(snapshot["suggestions"]), retained=len(items),
                     reference=len(desired), matched=sum(tuple(i.target.token_ids) in desired for i in items),
                     review=sum(bool(i.review_issues) for i in items))
        stats.update(issue.code for issue in issues)
    return dict(stats)


def main() -> None:
    result = evaluate()
    result["snapshot_replay"] = replay_snapshots()
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    fixture = result["fixture"]
    timing = result["historical_human_24"]
    if fixture["total"] != 100 or fixture["human_labels_present"] or fixture["reliable_predictions_present"]:
        raise SystemExit("fixed acceptance fixture is no longer an empty-label fixture")
    if (timing["rows"], timing["within_150ms"], timing["p50_ms"], timing["p95_ms"],
            timing["max_ms"], timing["over_300ms"]) != (24, 16, 103.0, 241.0, 770.0, ["a003"]):
        raise SystemExit("historical human timing report does not match its table")


if __name__ == "__main__":
    main()
