"""AI-only mark fitting, from synthetic OCR through the production raster loader."""
from dataclasses import replace
from io import BytesIO
import json

from PIL import Image, ImageDraw
import pytest

from annotation_build import file_hash, ink_request, input_snapshot, item_strokes
from annotation_contracts import AI_FIT_GEOMETRY, AnnotationItem, AnnotationPage, AnnotationStyle
from annotation_ink import render_stroke_rgba
from annotation_store import get_annotation_store
from annotation_text_layout import candidate_tokens
from annotation_visual_quality import contrast_ratio, fit_ai_annotation, fitted_ai_polygons
from checks.test_annotation_planner import _planner, _store
from checks.test_annotation_routes import _make_audio
from checks.test_annotation_timeline import _item
from checks.test_annotation_w3_routes import client, project  # noqa: F401
from scripts.build_remotion_props import _load_annotation_timeline_for_render


def _poly(x0, y0, x1, y1):
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))


def _layout(target, *others):
    return {"schema_version": 1, "layout_revision": 1, "lines": [
        {"line_id": f"line{i}", "tokens": [
            {"token_id": f"t{i}", "polygon": poly, "char": "82%" if not i else "x"}]}
        for i, poly in enumerate([target, *others])]}


def _ai(poly):
    base = _item(beat_id=None, trigger="manual", manual_start=.5, content="draft", hold="slide_end")
    return replace(base, protection=replace(base.protection, source="ai"),
                   target=replace(base.target, kind="text", token_ids=("t0",), polygons=(poly,),
                                  quote="82%", granularity="char"),
                   style=AnnotationStyle("ellipse", "#D9480F", .90, 4, 6, 0))


def _alpha(item, layout, size=(600, 300)):
    stroke, = item_strokes(item, layout)
    return render_stroke_rgba(ink_request(item, stroke, size, 0)).getchannel("A")


@pytest.mark.parametrize("gap,kind,padding", [(40, "ellipse", 6), (14, "ellipse", 2), (3, "underline", 2)])
def test_neighbor_on_another_ocr_line_reduces_margin_then_switches_to_underline(tmp_path, gap, kind, padding):
    poly = _poly(100, 90, 350, 180)
    layout = _layout(poly, _poly(350+gap, 90, 500, 180))
    mark = fit_ai_annotation(tmp_path / "absent.png", _ai(poly), candidate_tokens(layout))
    assert (mark.style.type, mark.style.padding, mark.status.spatial) == (kind, padding, "valid")
    alpha = _alpha(mark, layout)
    assert alpha.getbbox() and alpha.getbbox()[2] <= 350 + gap
    assert not alpha.crop((100, 90, 350, 180)).getbbox()
    assert (alpha.getbbox()[1] > 180) == (kind == "underline")


def test_no_room_or_page_bottom_requires_human_review(tmp_path):
    poly = _poly(100, 90, 350, 180)
    for layout in [_layout(poly, _poly(100, 183, 350, 220)), _layout(poly)]:
        path = tmp_path / "slide.png"
        Image.new("RGB", (600, 300 if len(layout["lines"]) == 2 else 182), "white").save(path)
        mark = fit_ai_annotation(path, _ai(poly), candidate_tokens(layout))
        assert mark.status.spatial == "needs_review"
        assert mark.review_issues[-1]["code"] == "insufficient_ink_space"


def test_card_edge_without_ocr_selects_underline_and_checks_the_actual_ink_colour(tmp_path):
    poly = _poly(100, 90, 350, 180)
    layout = _layout(poly)
    image = Image.new("RGB", (600, 300), "#FFC15A")
    ImageDraw.Draw(image).rectangle((0, 0, 94, 299), fill="#457883")
    path = tmp_path / "card.png"
    image.save(path)
    item = fit_ai_annotation(path, _ai(poly), candidate_tokens(layout))
    assert item.style.type == "underline"
    assert _alpha(item, layout).getbbox()[0] >= 95
    rgb = tuple(int(item.style.color[i:i+2], 16) for i in (1, 3, 5))
    assert contrast_ratio(rgb, image.getpixel((125, 185))) >= 3


def test_stale_rotated_boxes_and_manual_paths_do_not_pick_up_automatic_transform(tmp_path):
    mark = _ai(_poly(120, 110, 300, 170))
    for original in [_poly(1, 1, 20, 20), ((100, 90), (350, 105), (350, 210), (100, 195))]:
        groups = [{"token_ids": ["t0"], "polygons": [original]}]
        assert fitted_ai_polygons(mark.target, groups) == [[original]]
    manual = _item()
    path = ((20, 60), (42, 65), (88, 108))
    drawn = replace(manual, target=replace(manual.target, path_points=path))
    assert item_strokes(drawn, None)[0]["points"] == list(path)
    assert input_snapshot(tmp_path, [drawn], (600, 300))["geometry_revision"] == "annotation_precision_v2.2"
    assert input_snapshot(tmp_path, [mark], (600, 300))["geometry_revision"] == "annotation_precision_v2.2"


def test_only_newly_planned_ai_ink_opts_in_even_on_mixed_pages(tmp_path):
    poly = _poly(100, 90, 350, 180)
    layout = _layout(poly)
    old = _ai(poly)
    old = replace(old, status=replace(old.status, content="confirmed"))
    assert "geometry_mode" not in old.to_dict()
    saved = input_snapshot(tmp_path, [old], (600, 300))
    assert saved["geometry_revision"] == "annotation_precision_v2.2"
    fresh = fit_ai_annotation(tmp_path / "absent.png", _ai(poly), candidate_tokens(layout))
    assert fresh.geometry_mode == AI_FIT_GEOMETRY
    issues = []
    restored = AnnotationItem.from_payload(fresh.to_dict(), issues, canvas=(600, 300))
    assert not issues and restored.geometry_mode == fresh.geometry_mode
    assert _alpha(old, layout).getbbox()[0] < _alpha(restored, layout).getbbox()[0]
    assert input_snapshot(tmp_path, [old], (600, 300)) == saved
    assert input_snapshot(tmp_path, [old, restored], (600, 300))["geometry_revision"] == "annotation_fitted_ai_v1"
    assert input_snapshot(tmp_path, [restored], (600, 300))["content_hash"] != saved["content_hash"]
    AnnotationItem.from_payload({**fresh.to_dict(), "geometry_mode": "other"}, issues, canvas=(600, 300))
    assert issues[-1].code == "bad_enum"


def test_planner_editor_confirmation_and_final_loader_use_identical_tight_ink(client, project):
    pid, run = project
    directory = run / "slides" / "slide_001"
    _make_audio(run)
    image = Image.new("RGB", (1920, 1080), "white")
    ImageDraw.Draw(image).rectangle((135, 112, 255, 147), fill="#19202D")
    image.save(directory / "visual_draft.png")
    layout = _layout(_poly(100, 90, 350, 180))
    (directory / "text_layout.json").write_text(json.dumps(layout), encoding="utf-8")
    planner, _ = _planner(_store()[0], {"suggestions": [{
        "beat_id": "b1", "quote": "82%", "range": [0, 3], "target_candidate_ids": ["t0"],
        "style": "ellipse", "category": "evidence", "priority": 1,
    }]})
    planned, _, issues = planner.plan_slide(str(run), "slide_001", [{"beat_id": "b1", "spoken_text": "82%"}],
        candidate_tokens(layout), None, emphasis="moderate", image_hash=file_hash(directory / "visual_draft.png"),
        narration_hash=file_hash(directory / "narration_beats.json"), now_iso="now")
    assert not issues and len(planned) == 1
    item = replace(planned[0], annotation_id="ann_001", timing=_ai(layout["lines"][0]["tokens"][0]["polygon"]).timing,
                   anchor=None)
    assert item.target.polygons == (_poly(134, 111, 257, 149),)
    from annotation_auto_state import draft_version

    page = AnnotationPage(slide_id="slide_001", revision=1, items=(item,), updated_at="now",
                          ai_suggestion_snapshot={"draft_versions": {item.annotation_id: draft_version(str(run), "slide_001")}})
    get_annotation_store().write_page(str(run), "slide_001", page, canvas=(1920, 1080))
    base = f"/api/projects/{pid}/annotations"
    url = base + "/slides/slide_001"
    assert client.put(base + "/settings", json={"expected_revision": 0, "enabled": True}).status_code == 200
    editor = client.get(url + "/editor-ink/ann_001/0", params={"revision": 1})
    assert editor.status_code == 200, editor.text
    alpha = Image.open(BytesIO(editor.content)).getchannel("A")
    assert 100 < alpha.getbbox()[0] < 134 and 257 < alpha.getbbox()[2] < 300
    assert not alpha.crop((135, 112, 256, 148)).getbbox()
    confirmed = client.post(url + "/confirm", json={"expected_revision": 1})
    assert confirmed.status_code == 200, confirmed.text
    prepared = client.post(url + "/prepare", json={"expected_revision": confirmed.json()["revision"]})
    assert prepared.status_code == 200, prepared.text
    timeline = _load_annotation_timeline_for_render(directory, "slide_001")
    assert prepared.json()["timeline"]["events"] == timeline["events"]
    ink = timeline["events"][0]["strokes"][0]["ink"]
    frame = client.get(url + f"/ink/{timeline['build_id']}/ann_001/0/{ink['frame_count']-1}")
    assert frame.status_code == 200
    assert Image.open(BytesIO(frame.content)).getchannel("A").tobytes() == alpha.tobytes()


def test_tiny_labels_allow_for_ink_bleed_not_just_the_centerline(tmp_path):
    poly = _poly(50, 60, 58, 72)
    layout = _layout(poly, _poly(73, 60, 90, 72))
    mark = fit_ai_annotation(tmp_path / "absent.png", _ai(poly), candidate_tokens(layout))
    assert mark.status.spatial == "valid"
    assert not _alpha(mark, layout).crop((73, 60, 90, 72)).getbbox()
    # Changing only the ink colour must not restore the old inflated circle.
    recolored = replace(mark, style=replace(mark.style, color="#000000"),
                        protection=replace(mark.protection, modified_fields=("style",)))
    assert item_strokes(recolored, layout) == item_strokes(mark, layout)
