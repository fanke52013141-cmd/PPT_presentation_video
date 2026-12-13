"""Step 3: keep source bytes recoverable while the working image fits subtitles."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from PIL import Image, ImageDraw
import pytest

from artifact_fingerprint import sha256_bytes, sha256_file
from ai_provider_service import process_and_save_image
from image_layout_service import fit_canvas_above_subtitles
from image_originals import preserve_original, verified_original
import image_workflow_service as images
from pipeline_lifecycle import project_artifact_lock
from visual_provenance import visual_provenance_status

SLIDE = "slide_001"


def png(color: str, *, footer: bool = True) -> bytes:
    image = Image.new("RGB", (320, 180), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((50, 12, 180, 48), fill="black")
    if footer:
        draw.rectangle((0, 164, 319, 179), fill=color)
    out = BytesIO()
    image.save(out, "PNG", compress_level=1)
    return out.getvalue()


def set_title(root: Path, title: str) -> None:
    (root / "planning").mkdir(exist_ok=True)
    (root / "planning/visual_contract.json").write_text(json.dumps({"slides": [{
        "slide_id": SLIDE, "main_title": title, "visual_groups": [{"display_text": "15%"}],
    }]}), encoding="utf-8")


@pytest.fixture()
def slide(tmp_path, monkeypatch):
    project = SimpleNamespace(run_dir=str(tmp_path), id="p")
    changed = []
    directory = tmp_path / "slides" / SLIDE
    set_title(tmp_path, "一滴雨")
    monkeypatch.setattr(images, "process_and_save_image", process_and_save_image)
    monkeypatch.setattr(images, "read_json_file", images.read_json_artifact)
    monkeypatch.setattr(images, "project_or_404", lambda _db, _id: project)
    monkeypatch.setattr(images, "current_slide_file_or_404", lambda _p, _id, name: str(directory / name))
    monkeypatch.setattr(images, "reveal_lock_for", lambda _p: project_artifact_lock(tmp_path))
    monkeypatch.setattr(images, "mark_slide_image_changed", lambda _p, sid, _db: changed.append(sid))
    monkeypatch.setattr(images, "get_project_canvas", lambda _p: {
        "width": 320, "height": 180, "subtitle_safe_zone": {"top": 155, "bottom": 180},
    })
    monkeypatch.setattr(images, "_project_requires_subtitle_safe_zone", lambda _p: True)
    monkeypatch.setattr(images, "project_slide_title_enabled", lambda _p: True)
    return SimpleNamespace(directory=directory, root=tmp_path, changed=changed)


def upload(content: bytes, **kwargs):
    file = SimpleNamespace(file=BytesIO(content), content_type="image/png", filename="第01页.png")
    return images.upload_slide_image("p", SLIDE, file, None, **kwargs)


def original(archive_id: str = "") -> Path:
    response = images.get_slide_image_file("p", SLIDE, None, variant="original", archive_id=archive_id)
    assert response.headers["content-disposition"] == "attachment"
    return Path(response.path)


def test_upload_moves_footer_instead_of_erasing_and_keeps_archived_source(slide):
    content = png("red")
    assert upload(content)["fitted_for_subtitles"]
    for name in ("visual_draft.png", "visual_draft.raw.png"):
        with Image.open(slide.directory / name) as working:
            assert working.size == (320, 180)
            assert working.getpixel((160, 149)) == (255, 0, 0)
            assert working.getpixel((0, 149)) == (255, 255, 255)
            assert working.crop((0, 155, 320, 180)).getextrema() == ((255, 255),) * 3
    source = original()
    assert source.read_bytes() == content
    before = source.stat().st_mtime_ns
    assert upload(content)["unchanged"]
    assert source.stat().st_mtime_ns == before
    assert slide.changed == [SLIDE]
    upload(png("blue"))
    history = images.list_slide_image_recovery("p", SLIDE, None)
    assert len(history["items"]) == 1
    archived = history["items"][0]
    assert archived["original"] == {"width": 320, "height": 180, "extension": "png"}
    assert original(archived["archive_id"]).read_bytes() == content
    assert original().read_bytes() == png("blue")
    upload(source.read_bytes(), expected_version=history["version"])
    assert original().read_bytes() == content
    assert source.stat().st_mtime_ns == before
    with pytest.raises(HTTPException) as invalid:
        original("../other")
    assert invalid.value.status_code == 400


def test_no_subtitles_and_empty_caption_zone_are_not_resized(slide, monkeypatch):
    assert not upload(png("red", footer=False))["fitted_for_subtitles"]
    current = slide.directory / "visual_draft.png"
    first = current.read_bytes()
    assert not fit_canvas_above_subtitles(str(current), top=155, bottom=180)
    assert current.read_bytes() == first
    monkeypatch.setattr(images, "_project_requires_subtitle_safe_zone", lambda _p: False)
    assert not upload(png("blue"))["fitted_for_subtitles"]
    with Image.open(current) as image:
        assert image.getpixel((160, 174)) == (0, 0, 255)


def test_legacy_working_or_raw_never_impersonates_missing_original(slide):
    source = png("red")
    upload(source)
    original().unlink()  # legacy project: only a processed pair remains
    assert images.list_slide_image_recovery("p", SLIDE, None)["original"] is None
    with pytest.raises(HTTPException) as missing:
        original()
    assert missing.value.status_code == 404
    # Legacy unprocessed raw is a valid recovery source only when byte-identical.
    (slide.directory / "visual_draft.raw.png").write_bytes(source)
    assert original().read_bytes() == source
    record = slide.directory / "visual_provenance.json"
    data = json.loads(record.read_text())
    data["regional_repair"] = {"mask": "example"}
    record.write_text(json.dumps(data))
    assert verified_original(slide.root, slide.directory) is None


def test_corrupt_original_never_replaced_or_downloaded(slide):
    source = png("red")
    upload(source)
    path = original()
    path.write_bytes(b"broken")
    assert verified_original(slide.root, slide.directory) is None
    with pytest.raises(ValueError, match="校验失败"):
        preserve_original(slide.root, source)
    assert path.read_bytes() == b"broken"


def test_review_binds_to_current_pixels_and_current_storyboard(slide):
    source = png("red")
    upload(source)
    drawing = slide.directory / "annotations.json"
    drawing.write_text('{"items":[{"id":"manual-1"}]}')
    current = slide.directory / "visual_draft.png"
    approved = current.read_bytes()
    set_title(slide.root, "改标题")
    preview = images.get_slide_image_change_preview("p", SLIDE, None)
    assert preview["review_title"] == "改标题" and preview["review_text"] == ["15%"]
    assert visual_provenance_status(slide.root, SLIDE)["reason"] == "contract_hash_changed"
    with pytest.raises(HTTPException) as unreviewed:
        upload(approved, disposition="reconfirm")
    assert unreviewed.value.status_code == 428
    with pytest.raises(HTTPException) as changed:
        upload(source, disposition="reconfirm", expected_version=preview["version"])
    assert changed.value.status_code == 409
    set_title(slide.root, "再次改标题")
    with pytest.raises(HTTPException) as stale:
        upload(approved, disposition="reconfirm", expected_version=preview["version"])
    assert stale.value.status_code == 409
    version = images.get_slide_image_change_preview("p", SLIDE, None)["version"]
    result = upload(approved, disposition="reconfirm", expected_version=version)
    assert result["unchanged"] and visual_provenance_status(slide.root, SLIDE)["valid"]
    assert sha256_file(current) == sha256_bytes(approved)
    assert original().read_bytes() == source
    assert json.loads(drawing.read_text())["items"][0]["id"] == "manual-1"
    assert slide.changed == [SLIDE]
    # Even a new preview cannot authorize a tampered working bitmap.
    current.write_bytes(png("blue"))
    set_title(slide.root, "第三版")
    version = images.get_slide_image_change_preview("p", SLIDE, None)["version"]
    with pytest.raises(HTTPException) as tampered:
        upload(current.read_bytes(), disposition="reconfirm", expected_version=version)
    assert tampered.value.status_code == 409


def test_generated_overspill_keeps_pale_and_mask_only_artwork(slide):
    from image_layout_service import fit_generated_body_to_safe_area

    slide.directory.mkdir(parents=True)
    current = slide.directory / "visual_draft.png"
    raw = slide.directory / "visual_draft.raw.png"
    master = Image.new("RGB", (320, 180), "white")
    draw = ImageDraw.Draw(master)
    draw.rectangle((70, 140, 240, 160), fill="black")
    draw.rectangle((5, 162, 32, 177), fill=(250, 255, 255))
    master.save(current)
    ImageDraw.Draw(master).rectangle((292, 166, 319, 179), fill="red")
    master.save(raw)
    assert fit_generated_body_to_safe_area(current, dict(left=8, top=10, right=312, bottom=155))
    with Image.open(current) as normalized, Image.open(raw) as companion:
        assert (250, 255, 255) in {v for _, v in normalized.getcolors(320 * 180)}
        assert (255, 0, 0) in {v for _, v in companion.getcolors(320 * 180)}
        for image in (normalized, companion):
            assert image.crop((0, 155, 320, 180)).getextrema() == ((255, 255),) * 3
