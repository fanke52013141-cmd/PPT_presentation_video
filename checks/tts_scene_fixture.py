"""Prepare the silent clock required before isolated audio tests may contact a stub."""

from pathlib import Path

from pipeline_lifecycle import write_json_atomic


def seed_scene_timelines(root, *ids):
    root = Path(root)
    contract = root / "planning" / "visual_contract.json"
    if not contract.exists():
        write_json_atomic(contract, {"slides": [{"slide_id": sid} for sid in ids]})
    for sid in ids:
        write_json_atomic(root / "slides" / sid / "animation_timeline.json", {"slide_id": sid, "events": []})
