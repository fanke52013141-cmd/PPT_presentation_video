"""AI planning must not guess values, repeated OCR locations, or narration times."""
from dataclasses import replace
import json

import pytest

from annotation_spatial import expand_target_lines
from checks.test_annotation_planner import _planner, _store
from checks.test_annotation_w3_routes import _wait_terminal, client, project  # noqa: F401


def _row(text, lid="row", x=100, y=100, group=""):
    return [
        {"token_id": f"{lid}_{i}", "line_id": lid, "granularity": "char",
         "text": char, "group_id": group,
         "polygon": [[p, y], [p + 23, y], [p + 23, y + 32], [p, y + 32]]}
        for i, char in enumerate(text) for p in [x + i * 24]
    ]


def _run(tmp_path, spoken, candidates, quote, *, bounds=None, group="", **selection):
    start = spoken.index(quote)
    suggestion = {"beat_id": "b1", "quote": quote, "style": "ellipse",
                  "range": bounds or [start, start + len(quote)], **selection}
    planner, _ = _planner(_store()[0], {"suggestions": [suggestion]})
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", [{"beat_id": "b1", "spoken_text": spoken, "group_id": group}],
        candidates, None, emphasis="moderate", image_hash="a" * 64,
        narration_hash="b" * 64, now_iso="t0",
    )
    return items, [issue.code for issue in issues]


@pytest.mark.parametrize("spoken,screen", [
    ("7.5", "75"), ("75", "7.5"), ("12", "−12"), ("-12", "12"),
    ("82%", "82"), ("82", "82%"), ("3/4", "34"), ("3:4", "34"),
    ("1,200", "1200"), ("3m²", "3m2"), ("1MW", "1mW"), ("7 5", "75"),
    ("12万元", "12元"), ("80kg", "80g"), ("100‰", "100%"),
])
def test_different_values_or_units_are_review_only(tmp_path, spoken, screen):
    items, errors = _run(tmp_path, spoken, _row(screen), spoken,
                         target_lines=[{"line_id": "row", "text": screen}])
    assert not errors and len(items) == 1
    assert items[0].status.spatial == "needs_review"
    assert items[0].review_issues[0]["code"] == "screen_narration_mismatch"
    assert items[0].anchor.quote == spoken and items[0].target.quote == screen


@pytest.mark.parametrize("spoken,screen", [
    ("7.5", "７．５"), ("-12", "−１２"), ("82%", "８２％"), ("12 kg", "１２ｋｇ"),
    ("12 万元", "１２万元"), ("3/4", "３／４"), ("12 ％", "12%"),
])
def test_formatting_variants_keep_real_text_and_ranges(tmp_path, spoken, screen):
    items, errors = _run(tmp_path, spoken, _row(screen), spoken,
                         target_lines=[{"line_id": "row", "text": screen}])
    assert not errors and items[0].status.spatial == "valid"
    assert items[0].anchor.quote == spoken and items[0].target.quote == screen


@pytest.mark.parametrize("outer,inner", [
    ("−12", "12"), ("12%", "12"), ("12万元", "12"), ("12公斤", "12"),
    ("12.5", "12"), ("12/3", "12"), ("112", "12"), ("¥12", "12"),
])
@pytest.mark.parametrize("side", ["screen", "narration"])
def test_strip_signs_or_units_cannot_bypass_gate(tmp_path, outer, inner, side):
    screen, spoken = (outer, inner) if side == "screen" else (inner, outer)
    start = screen.index(inner)
    items, errors = _run(tmp_path, spoken, _row(screen), inner,
                        target_candidate_ids=[f"row_{i}" for i in range(start, start + len(inner))])
    assert not errors and items[0].status.spatial == "needs_review"
    assert items[0].review_issues[0]["code"] == "partial_numeric_value"


@pytest.mark.parametrize("occurrence", [0, 3, -1, "2", 1.5, True, None])
def test_invalid_ordinal_never_falls_back_to_first_or_last(occurrence):
    ids, err = expand_target_lines(
        [{"line_id": "row", "text": "82%", "occurrence": occurrence}], _row("目标82%实际82%"))
    assert ids is None and err[0] == "invalid_occurrence"


def test_same_line_requires_evidence_and_keeps_original_token_ids(tmp_path):
    row = _row("目标82%实际８２％")
    selection = {"line_id": "row", "text": "82%"}
    items, errors = _run(tmp_path, "82%", row, "82%", target_lines=[selection])
    assert items == [] and errors == ["ambiguous_target"]
    for ordinal, expected in [(1, ("row_2", "row_3", "row_4")), (2, ("row_7", "row_8", "row_9"))]:
        items, errors = _run(tmp_path, "82%", row, "82%", target_lines=[{**selection, "occurrence": ordinal}])
        assert not errors and items[0].target.token_ids == expected
        assert items[0].status.spatial == "valid"
    items, errors = _run(tmp_path, "实际为82%", row, "82%", target_lines=[selection])
    assert not errors and items[0].target.token_ids == ("row_7", "row_8", "row_9")
    assert items[0].status.spatial == "valid"
    items, errors = _run(tmp_path, "实际为82%", row, "82%", target_lines=[{**selection, "occurrence": 1}])
    assert not errors and items[0].status.spatial == "needs_review"


def test_layout_spacing_cannot_hide_a_repeated_value(tmp_path):
    rows = _row("目标82%实际８２ ％")
    selection = [{"line_id": "row", "text": "82%"}]
    items, errors = _run(tmp_path, "82%", rows, "82%", target_lines=selection)
    assert not items and errors == ["ambiguous_target"]
    items, errors = _run(tmp_path, "实际82%", rows, "82%", target_lines=selection)
    assert not errors and items[0].status.spatial == "valid"
    assert items[0].target.quote == "８２ ％"
    assert items[0].target.token_ids == ("row_7", "row_8", "row_9", "row_10")


@pytest.mark.parametrize("via_ids", [False, True])
def test_cross_line_repeats_verify_row_label_even_with_direct_ids(tmp_path, via_ids):
    rows = _row("目标82%", "goal") + _row("实际82%", "actual", y=180)
    for lid, expected in [("goal", "needs_review"), ("actual", "valid")]:
        selection = ({"target_candidate_ids": [f"{lid}_{i}" for i in [2, 3, 4]]} if via_ids else
                     {"target_lines": [{"line_id": lid, "text": "82%"}]})
        items, errors = _run(tmp_path, "本期实际为82%", rows, "82%", **selection)
        assert not errors and items[0].status.spatial == expected
        items, errors = _run(tmp_path, "82%", rows, "82%", **selection)
        assert not errors and items[0].status.spatial == "needs_review"


def test_separate_card_titles_disambiguate_bare_number(tmp_path):
    rows = (_row("目标", "a") + _row("实际", "b", x=600)
            + _row("82%", "c", y=150) + _row("82%", "d", x=600, y=150))
    for lid, expected in [("c", "needs_review"), ("d", "valid")]:
        items, errors = _run(tmp_path, "实际82%", rows, "82%", target_lines=[{"line_id": lid, "text": "82%"}])
        assert not errors and items[0].status.spatial == expected


def test_repeated_numbers_use_visual_group_only_if_consistent(tmp_path):
    rows = _row("目标82%", "a", group="g1") + _row("实际82%", "b", group="g2", x=600)
    target = [{"line_id": "b", "text": "82%"}]
    for spoken, group, expected in [("82%", "g2", "valid"), ("实际82%", "g1", "needs_review"),
                                     ("目标82%", "g2", "needs_review")]:
        items, errors = _run(tmp_path, spoken, rows, "82%", target_lines=target, group=group)
        assert not errors and items[0].status.spatial == expected


def test_only_unique_spoken_offsets_can_be_repaired(tmp_path):
    args = {"target_lines": [{"line_id": "row", "text": "复习"}]}
    items, errors = _run(tmp_path, "复习之后复习", _row("复习"), "复习", bounds=[2, 4], **args)
    assert not items and errors == ["ambiguous_anchor"]
    items, errors = _run(tmp_path, "复习之后复习", _row("复习"), "复习", bounds=[4, 6], **args)
    assert not errors and items[0].anchor.range_start == 4 and items[0].anchor.occurrence == 2
    items, errors = _run(tmp_path, "现在复习", _row("复习"), "复习", bounds=[0, 2], **args)
    assert not errors and items[0].anchor.range_start == 2


@pytest.mark.parametrize("screen,spoken,quote,bounds,expected", [
    ("7.5", "75", "75", [0, 2], "screen_narration_mismatch"),
    ("−12", "12", "12", [0, 2], "screen_narration_mismatch"),
    ("目标82%实际82%", "82%", "82%", [0, 3], "ambiguous_target"),
    ("复习", "复习之后复习", "复习", [2, 4], "ambiguous_anchor"),
    ("目标82%实际82%", "实际82%", "82%", [2, 5], "valid"),
])
def test_http_plan_and_confirmation_gate(client, project, monkeypatch, screen, spoken, quote, bounds, expected):
    """Control only OCR and model responses; run real jobs, persistence and confirmation."""
    from PIL import Image
    from annotation_ocr_baidu import BaiduOcrChar, BaiduOcrLine, BaiduOcrResult
    from annotation_service import get_annotation_service

    pid, root = project
    folder = root / "slides/slide_001"
    Image.new("RGB", (1920, 1080), "white").save(folder / "visual_draft.png")
    (folder / "narration_beats.json").write_text(json.dumps({
        "slide_id": "slide_001", "beats": [{"id": "b1", "spoken_text": spoken}],
    }), encoding="utf-8")
    chars = tuple(BaiduOcrChar(char, 100 + i * 30, 200, 30, 40) for i, char in enumerate(screen))
    ocr = BaiduOcrResult(lines=(BaiduOcrLine(screen, 100, 200, len(chars) * 30, 40, chars),),
                         direction=0, log_id=1, granularity="char")
    service = get_annotation_service()
    manager = service._job_manager
    planner, _ = _planner(_store()[0], {})

    def respond(**kwargs):
        row = json.loads(kwargs["user_prompt"])["candidates"][0]
        text = "82%" if "82%" in screen else screen
        return {"schema_version": "annotation_plan_v2", "suggestions": [{
            "beat_id": "b1", "range": bounds, "quote": quote, "category": "evidence", "priority": 1,
            "target_lines": [{"line_id": row["line_id"], "text": text}],
            "style": "ellipse", "reason": "指标", "ambiguous": False,
        }]}

    monkeypatch.setattr(planner, "_deps", replace(planner._deps, llm_generate=respond))
    monkeypatch.setattr(manager, "_deps", replace(manager._deps, recognize=lambda *_: ocr, planner=planner,
                                                annotation_store=service._store, lock_for=service._lock_for))
    # Measured-word fixture; no external speech service is called.
    (folder / "audio_timeline.json").write_text(json.dumps({
        "audio_content_duration_sec": 8, "segments": [{"id": "b1", "beat_id": "b1", "start": 0, "end": 4}],
        "words": [{"beat_id": "b1", "precision": "word", "source": "provider_word",
                   "text": quote, "range": bounds, "start": 1.5, "end": 2.1}],
    }), encoding="utf-8")
    base = f"/api/projects/{pid}/annotations"
    for operation in ("detect_text", "plan"):
        response = client.post(f"{base}/jobs", json={"operation": operation, "slide_ids": ["slide_001"]})
        assert response.status_code == 200, response.text
        body = _wait_terminal(client, pid, response.json()["job_id"])
        assert body["status"] == "succeeded", body
    page = client.get(f"{base}/slides/slide_001").json()
    if expected == "valid":
        assert not body["review_slide_ids"] and body["outcome"] == "completed"
        assert min(point[0] for poly in page["items"][0]["target"]["polygons"] for point in poly) >= 310
        confirm = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": page["revision"]})
        assert confirm.status_code == 200 and confirm.json()["confirmed"] == 1, confirm.text
        event, = json.loads((folder / "annotation_timeline.json").read_bytes())["events"]
        assert event["start_sec"] == pytest.approx(1.5, abs=1 / 30)
        return
    assert body["review_slide_ids"] == ["slide_001"] and body["outcome"] == "blocked"
    if expected.startswith("ambiguous_"):
        assert not page["items"] and body["result"]["slides"][0]["review_issues"] == [expected]
    else:
        assert page["items"][0]["review_issues"][0]["code"] == expected
        confirm = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": page["revision"]})
        assert confirm.status_code == 422 and confirm.json()["detail"]["code"] == "review_required"
    assert not (folder / "annotation_timeline.json").exists()


def test_spoken_values_require_exact_units_and_unambiguous_notation():
    from annotation_precision import values_equivalent
    for a, b in [
        ("下午五点", "17:00"), ("百分之二十五", "25%"), ("一千五百元", "1500元"),
        ("0.14万元", "1400元"), ("0.07万元", "700元"), ("0.57万元", "5700元"),
        ("一万五千元", "15000元"), ("两万人民币", "20000元"), ("一万美元", "10000美元"),
        ("上午八点零五分", "08:05"), ("下午三点零五分", "15:05"),
    ]:
        assert values_equivalent(a, b)
    for a, b in [
        ("百分之二十五", "25个百分点"), ("五点", "05:00"), ("一百二元", "102元"),
        ("二五元", "5元"), ("五百元", "500美元"), ("下午五点", "05:00"), ("1 2元", "12元"),
        ("晚上一点", "13:00"), ("晚上两点", "14:00"), ("下午十一点", "23:00"), ("一万五元", "15000元"),
    ]:
        assert not values_equivalent(a, b)


def test_value_equivalence_golden_benchmark_gate():
    from checks.eval_annotation_precision_bench import evaluate
    result = evaluate()
    assert result["total"] >= 120
    assert result["overall"]["fp"] == 0, result["false_positives"]
    assert result["overall"]["recall"] >= 0.98, result["false_negatives"]
    assert result["passed"] is True
