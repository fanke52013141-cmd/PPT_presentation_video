from __future__ import annotations

import json
from pathlib import Path

from PIL import Image
from pptx import Presentation

from artifact_fingerprint import presentation_input_fingerprint
from pptx_export import (
    ASPECT_RATIO,
    build_image_only_pptx,
    inspect_pptx_readiness,
)
from pptx_reveal_export import inspect_reveal_pptx_readiness
from visual_provenance import write_visual_provenance


def _prepared_run(tmp_path: Path, slide_ids: tuple[str, ...] = ("slide_001", "slide_002")) -> Path:
    planning = tmp_path / "planning"
    planning.mkdir(parents=True)
    contract = {
        "version": "visual_contract_v1",
        "slides": [
            {"slide_id": slide_id, "title": f"页面 {index}"}
            for index, slide_id in enumerate(slide_ids, start=1)
        ],
    }
    (planning / "visual_contract.json").write_text(
        json.dumps(contract, ensure_ascii=False),
        encoding="utf-8",
    )
    for index, slide_id in enumerate(slide_ids, start=1):
        slide_dir = tmp_path / "slides" / slide_id
        slide_dir.mkdir(parents=True)
        image_path = slide_dir / "visual_draft.png"
        Image.new("RGB", (640, 360), (230 - index * 10, 235, 250)).save(image_path)
        write_visual_provenance(
            tmp_path,
            slide_id,
            image_path=image_path,
            provider="manual_upload",
            source_type="test",
            source_filename=f"{slide_id}.png",
        )
    return tmp_path


def test_pptx_readiness_accepts_ordered_confirmed_images(tmp_path: Path) -> None:
    run_dir = _prepared_run(tmp_path)

    readiness = inspect_pptx_readiness(run_dir)

    assert readiness["ready"] is True
    assert readiness["slide_ids"] == ["slide_001", "slide_002"]
    assert readiness["slide_count"] == 2
    assert readiness["ready_slide_count"] == 2
    assert not readiness["issues"]
    assert abs((readiness["slides"][0]["width"] / readiness["slides"][0]["height"]) - ASPECT_RATIO) < 0.01


def test_pptx_export_creates_verified_16_by_9_deck(tmp_path: Path) -> None:
    run_dir = _prepared_run(tmp_path)
    progress_events: list[tuple[int, str]] = []

    result = build_image_only_pptx(
        run_dir,
        "presentation_test.pptx",
        title="测试项目",
        progress=lambda value, stage: progress_events.append((value, stage)),
    )

    output = Path(result["path"])
    assert output.is_file()
    assert Path(f"{output}.export.json").is_file()
    deck = Presentation(output)
    assert len(deck.slides) == 2
    assert all(len(slide.shapes) == 1 for slide in deck.slides)
    assert abs((deck.slide_width / deck.slide_height) - ASPECT_RATIO) < 0.000001
    assert progress_events[-1] == (100, "completed")
    assert result["metadata"]["content_mode"] == "full_slide_bitmap"
    assert result["metadata"]["slide_ids"] == ["slide_001", "slide_002"]


def test_pptx_readiness_reports_missing_and_wrong_aspect_images(tmp_path: Path) -> None:
    run_dir = _prepared_run(tmp_path)
    (run_dir / "slides" / "slide_001" / "visual_draft.png").unlink()
    wrong = run_dir / "slides" / "slide_002" / "visual_draft.png"
    Image.new("RGB", (500, 500), "white").save(wrong)

    readiness = inspect_pptx_readiness(run_dir)

    assert readiness["ready"] is False
    codes = {issue["code"] for issue in readiness["issues"]}
    assert "missing_image" in codes
    assert "invalid_aspect_ratio" in codes


def test_presentation_fingerprint_changes_when_a_slide_changes(tmp_path: Path) -> None:
    run_dir = _prepared_run(tmp_path, ("slide_001",))
    before = presentation_input_fingerprint(run_dir)
    image_path = run_dir / "slides" / "slide_001" / "visual_draft.png"
    Image.new("RGB", (640, 360), "white").save(image_path)
    after = presentation_input_fingerprint(run_dir)

    assert before["digest"] != after["digest"]


def test_presentation_fingerprint_changes_when_reveal_manifest_changes(tmp_path: Path) -> None:
    run_dir = _prepared_run(tmp_path, ("slide_001",))
    before = presentation_input_fingerprint(run_dir, mode="reveal")
    manifest_path = run_dir / "reveal_manifest.json"
    manifest_path.write_text(
        json.dumps({"slides": [{"slide_id": "slide_001", "groups": [{"id": "edited"}]}]}),
        encoding="utf-8",
    )
    after = presentation_input_fingerprint(run_dir, mode="reveal")

    assert before["digest"] != after["digest"]


def _reveal_manifest_run(tmp_path: Path) -> Path:
    run_dir = _prepared_run(tmp_path)
    (run_dir / "reveal_manifest.json").write_text(
        json.dumps({
            "version": "reveal_v1",
            "canvas": {"width": 640, "height": 360},
            "slides": [
                {"slide_id": slide_id, "master": "visual_draft.png", "groups": []}
                for slide_id in ("slide_001", "slide_002")
            ],
        }),
        encoding="utf-8",
    )
    return run_dir


def test_reveal_readiness_accepts_confirmed_images(tmp_path: Path) -> None:
    readiness = inspect_reveal_pptx_readiness(_reveal_manifest_run(tmp_path))

    assert readiness["ready"] is True
    assert not readiness["issues"]


def test_reveal_readiness_blocks_stale_provenance(tmp_path: Path) -> None:
    run_dir = _reveal_manifest_run(tmp_path)
    contract_path = run_dir / "planning" / "visual_contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["slides"][0]["title"] = "分镜被改写后的标题"
    contract_path.write_text(json.dumps(contract, ensure_ascii=False), encoding="utf-8")

    readiness = inspect_reveal_pptx_readiness(run_dir)

    stale = [issue for issue in readiness["issues"] if issue["code"] == "stale_or_unconfirmed_image"]
    assert [issue["slide_id"] for issue in stale] == ["slide_001"]
    assert readiness["ready"] is False


def test_pptx_fingerprint_is_mode_specific_and_tracks_raw_notes_geometry(tmp_path: Path) -> None:
    from ai_mask_contracts import mask_source_raw_path, seal_mask_source_pair

    run = _reveal_manifest_run(tmp_path)
    def images():
        return presentation_input_fingerprint(run, mode="image_only")["digest"]
    def reveal():
        return presentation_input_fingerprint(run, mode="reveal", background_override="#112233")["digest"]

    image_original, reveal_original = images(), reveal()
    manifest = run / "reveal_manifest.json"
    payload = json.loads(manifest.read_text())
    payload["background_settings"] = {"derived": True}
    payload["canvas"]["background"] = "#FFFFFF"
    manifest.write_text(json.dumps(payload))
    assert images() == image_original
    assert reveal() == reveal_original

    profile = run / "planning" / "canvas_profile.json"
    profile.write_text('{"orientation":"portrait"}')
    assert images() != image_original
    assert reveal() == reveal_original

    master = run / "slides" / "slide_001" / "visual_draft.png"
    raw = mask_source_raw_path(master)
    Image.new("RGB", (640, 360), "gray").save(raw)
    seal_mask_source_pair(master)
    reveal_sealed = reveal()
    assert reveal_sealed != reveal_original

    image_current = images()
    (master.parent / "narration.txt").write_text("讲者备注", encoding="utf-8")
    assert images() != image_current
    assert reveal() != reveal_sealed
    assert presentation_input_fingerprint(run, title="Renamed")["digest"] != images()
