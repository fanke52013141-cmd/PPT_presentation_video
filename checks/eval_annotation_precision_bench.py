#!/usr/bin/env python3
"""L1 offline benchmark for annotation_precision.values_equivalent.

Reads the 120-pair golden fixture and reports TP/FP/TN/FN, precision, recall,
and per-category breakdown.  Zero false positives is a hard safety gate.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from annotation_precision import values_equivalent

GOLDEN_PATH = ROOT / "checks" / "fixtures" / "annotations" / "value_equivalence_golden.json"


def _metrics(counts: dict[str, int]) -> dict[str, object]:
    tp, fp, tn, fn = counts["tp"], counts["fp"], counts["tn"], counts["fn"]
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    fpr = fp / (fp + tn) if (fp + tn) else 0.0
    accuracy = (tp + tn) / (tp + fp + tn + fn) if (tp + fp + tn + fn) else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "false_positive_rate": round(fpr, 4),
        "accuracy": round(accuracy, 4),
    }


def evaluate(fixture_path: Path = GOLDEN_PATH) -> dict[str, object]:
    rows = json.loads(fixture_path.read_text(encoding="utf-8"))
    overall = {"tp": 0, "fp": 0, "tn": 0, "fn": 0}
    by_category: dict[str, dict[str, int]] = defaultdict(lambda: {"tp": 0, "fp": 0, "tn": 0, "fn": 0})
    false_positives: list[dict[str, object]] = []
    false_negatives: list[dict[str, object]] = []

    for row in rows:
        actual = bool(values_equivalent(row["spoken"], row["screen"]))
        expected = bool(row["expected"])
        cat = str(row["category"])
        bucket = "tp" if expected and actual else "fp" if (not expected and actual) else "tn" if (not expected and not actual) else "fn"
        overall[bucket] += 1
        by_category[cat][bucket] += 1
        if bucket == "fp":
            false_positives.append(row)
        elif bucket == "fn":
            false_negatives.append(row)

    summary = _metrics(overall)
    return {
        "total": len(rows),
        "overall": summary,
        "by_category": {cat: _metrics(counts) for cat, counts in sorted(by_category.items())},
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "passed": overall["fp"] == 0 and summary["recall"] >= 0.98,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Exit nonzero if FP > 0 or recall < 0.98")
    parser.add_argument("--output", type=Path, help="Optional JSON report path")
    args = parser.parse_args()
    result = evaluate()
    encoded = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    if args.check and not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
