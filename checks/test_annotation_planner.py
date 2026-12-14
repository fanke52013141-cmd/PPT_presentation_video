# -*- coding: utf-8 -*-
"""annotation_planner 单测:最小载荷、校验、假 ID/坏 JSON、重复剔除、保护。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from annotation_contracts import AnnotationPage  # noqa: E402
from annotation_planner import (  # noqa: E402
    AnnotationPlanningError,
    AnnotationPlanner,
    AnnotationPlannerDependencies,
)
from annotation_prompt_templates import (  # noqa: E402
    BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT,
    AnnotationPromptStore,
    compose_plan_prompts,
)

SPOKEN = "报名截止时间到9月30日18点"  # "9月30日" = 码点 [7, 12)
BEATS = [{"beat_id": "slide_001_beat_001", "spoken_text": SPOKEN}]
CANDIDATES = [
    {"token_id": "tok_001_0000", "text": "9", "granularity": "char", "polygon": [[100, 300], [130, 300], [130, 340], [100, 340]]},
    {"token_id": "tok_001_0001", "text": "月", "granularity": "char", "polygon": [[130, 300], [160, 300], [160, 340], [130, 340]]},
    {"token_id": "tok_001_0002", "text": "3", "granularity": "char", "polygon": [[160, 300], [190, 300], [190, 340], [160, 340]]},
    {"token_id": "tok_001_0003", "text": "0", "granularity": "char", "polygon": [[190, 300], [220, 300], [220, 340], [190, 340]]},
    {"token_id": "tok_001_0004", "text": "日", "granularity": "char", "polygon": [[220, 300], [250, 300], [250, 340], [220, 340]]},
]


def _store(tmp_path=None):
    class _IO:
        def __init__(self):
            self.files = {}

        def write(self, path, payload):
            self.files[str(path)] = payload

        def read(self, path):
            return self.files.get(str(path))

    io = _IO()
    store = AnnotationPromptStore(
        read_json_file=io.read,
        write_json_atomic=io.write,
        prompts_path_for=lambda run_dir: f"{run_dir}/planning/annotation_prompts.json",
    )
    return store, io


def _planner(store, llm_payload, *, add_schema_version=True):
    calls = []

    def llm_generate(**kwargs):
        calls.append(kwargs)
        if isinstance(llm_payload, Exception):
            raise llm_payload
        if add_schema_version and isinstance(llm_payload, dict):
            response = {"schema_version": "annotation_plan_v2", **llm_payload}
            for suggestion in response.get("suggestions", []):
                if isinstance(suggestion, dict):
                    suggestion.setdefault("category", "concept")
                    suggestion.setdefault("priority", 3)
                    suggestion.setdefault("reason", "")
                    suggestion.setdefault("ambiguous", False)
            return response
        return llm_payload

    return AnnotationPlanner(AnnotationPlannerDependencies(prompt_store=store, llm_generate=llm_generate)), calls


def _run(planner, tmp_path, **kwargs):
    page = kwargs.pop("page", None)
    return planner.plan_slide(
        str(tmp_path), "slide_001", BEATS, CANDIDATES, page,
        emphasis=kwargs.pop("emphasis", "moderate"),
        image_hash="a" * 64, narration_hash="b" * 64,
        now_iso="t0", **kwargs,
    )


def test_planner_records_selected_duplicate_occurrence(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": [{
        "beat_id": BEATS[0]["beat_id"], "range": [5, 10], "quote": "9月30日",
        "target_candidate_ids": [candidate["token_id"] for candidate in CANDIDATES], "style": "ellipse",
    }]})
    beats = [{**BEATS[0], "spoken_text": "9月30日9月30日截止"}]
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", beats, CANDIDATES, None, emphasis="moderate",
        image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    assert not issues and items[0].anchor.occurrence == 2


def test_valid_suggestion_becomes_ai_item(tmp_path):
    store, _io = _store()
    planner, calls = _planner(store, {
        "suggestions": [{
            "beat_id": "slide_001_beat_001",
            "range": [7, 12],
            "quote": "9月30日",
            "target_candidate_ids": ["tok_001_0000", "tok_001_0001", "tok_001_0002", "tok_001_0003", "tok_001_0004"],
            "style": "ellipse",
            "reason": "关键截止日期",
            "ambiguous": False,
        }]
    })
    items, snapshot, issues = _run(planner, tmp_path)
    assert issues == []
    assert len(items) == 1
    item = items[0]
    assert item.inputs.image_hash == "a" * 64
    assert item.inputs.narration_hash == "b" * 64
    assert item.protection.source == "ai"
    assert item.status.content == "draft"
    assert item.status.spatial == "valid"
    assert item.target.quote == "9月30日"
    assert len(item.target.token_ids) == 5
    assert len(item.target.polygons) == 5
    assert item.anchor.range_start == 7 and item.anchor.range_end == 12
    # 系统生成字段不在模型输出中,样式类型按建议保留,种子/颜色由程序填充
    assert item.style.type == "ellipse"
    assert item.style.color == "#D9480F"
    assert item.style.opacity == 0.90
    assert item.recommendation == {"category": "concept", "priority": 3, "reason": "关键截止日期"}
    # 快照保留原始建议
    assert snapshot["suggestions"][0]["quote"] == "9月30日"
    # user payload 不含坐标
    sent = json.loads(calls[0]["user_prompt"])
    assert all("polygon" not in c for c in sent["candidates"])
    assert sent["emphasis"] == "moderate"
    assert sent["protected_items"] == []


@pytest.mark.parametrize("selected", [[0, 3], [0, 2, 3], [1, 4]])
@pytest.mark.parametrize("ambiguous", [False, True])
def test_disconnected_characters_are_rejected_without_expanding_target(tmp_path, selected, ambiguous):
    store, _ = _store()
    suggestion = {
        "beat_id": BEATS[0]["beat_id"], "range": [7, 12], "quote": "9月30日",
        "target_candidate_ids": [CANDIDATES[i]["token_id"] for i in selected],
        "style": "highlighter", "ambiguous": ambiguous, "reason": "表达有差异",
    }
    planner, _ = _planner(store, {"suggestions": [suggestion]})
    items, snapshot, issues = _run(planner, tmp_path)
    assert not items
    assert [issue.code for issue in issues] == ["discontinuous_target"]
    assert snapshot["suggestions"][0]["target_candidate_ids"] == suggestion["target_candidate_ids"]


def test_rejected_fragments_do_not_hide_valid_suggestion_or_consume_density(tmp_path):
    store, _ = _store()
    base = {"beat_id": BEATS[0]["beat_id"], "range": [7, 12], "quote": "9月30日", "style": "highlighter"}
    planner, _ = _planner(store, {"suggestions": [
        {**base, "target_candidate_ids": [CANDIDATES[0]["token_id"], CANDIDATES[4]["token_id"]], "priority": 1},
        {**base, "target_candidate_ids": [c["token_id"] for c in reversed(CANDIDATES)] + [CANDIDATES[0]["token_id"]], "priority": 2},
    ]})
    items, _, issues = _run(planner, tmp_path, emphasis="weak")
    assert len(items) == 1 and items[0].status.spatial == "valid"
    assert items[0].target.token_ids == tuple(c["token_id"] for c in CANDIDATES)
    assert [issue.code for issue in issues] == ["discontinuous_target"]


@pytest.mark.parametrize("selected,accepted", [([1, 2, 3], True), ([1, 3], False)])
def test_wrapped_target_must_include_intervening_ocr_characters(tmp_path, selected, accepted):
    from copy import deepcopy
    candidates = deepcopy(CANDIDATES)
    for i, candidate in enumerate(candidates):
        candidate["line_id"] = "first" if i < 2 else "second"
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": [{
        "beat_id": BEATS[0]["beat_id"], "range": [7, 12], "quote": "9月30日",
        "target_candidate_ids": [candidates[i]["token_id"] for i in selected], "style": "highlighter",
    }]})
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", BEATS, candidates, None,
        emphasis="moderate", image_hash="a", narration_hash="b", now_iso="t0",
    )
    assert bool(items) is accepted
    assert [i.code for i in issues] == ([] if accepted else ["discontinuous_target"])


def test_whitespace_only_candidate_does_not_split_a_target(tmp_path):
    from copy import deepcopy
    candidates = deepcopy(CANDIDATES)
    candidates[1]["text"] = " "
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": [{
        "beat_id": BEATS[0]["beat_id"], "range": [7, 12], "quote": "9月30日",
        "target_candidate_ids": [candidates[0]["token_id"], candidates[2]["token_id"]], "style": "highlighter",
    }]})
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", BEATS, candidates, None,
        emphasis="moderate", image_hash="a", narration_hash="b", now_iso="t0",
    )
    assert len(items) == 1 and not issues
    assert len(items[0].target.token_ids) == 2


@pytest.mark.parametrize("fragment_positions", [[2, 5], [2, 4, 5]])
def test_real_acceptance_secondary_fragments_are_removed_and_core_phrase_retained(tmp_path, fragment_positions):
    # Real OCR/LLM acceptance on 2026-10-21 picked 完/画 and 完/勾/画
    # out of 完整勾画; retain the model's complete first-line target only.
    texts = ["核心概念", "验证完整勾画轨迹"]
    candidates = []
    for line_index, text in enumerate(texts):
        for i, char in enumerate(text):
            candidates.append({"token_id": f"t{len(candidates)}", "line_id": f"l{line_index}",
                               "text": char, "granularity": "char",
                               "polygon": [[i*30, line_index*80], [i*30+25, line_index*80],
                                           [i*30+25, line_index*80+40], [i*30, line_index*80+40]]})
    beats = [{"beat_id": "b1", "spoken_text": "现在介绍核心概念，请观察橙色笔迹逐步完成围画。"}]
    suggestions = [
        {"beat_id": "b1", "range": [4, 8], "quote": "核心概念", "target_candidate_ids": [f"t{i}" for i in range(4)], "style": "highlighter"},
        {"beat_id": "b1", "range": [18, 22], "quote": "完成围画", "target_candidate_ids": [f"t{i+4}" for i in fragment_positions],
         "style": "highlighter", "ambiguous": True, "reason": "讲稿和画面措辞不同"},
    ]
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": suggestions})
    items, snapshot, issues = planner.plan_slide(
        str(tmp_path), "slide_001", beats, candidates, None,
        emphasis="moderate", image_hash="a", narration_hash="b", now_iso="t0",
    )
    assert [item.anchor.quote for item in items] == ["核心概念"]
    assert items[0].status.spatial == "valid"
    assert len(snapshot["suggestions"]) == 2
    assert [issue.code for issue in issues] == ["discontinuous_target"]


def test_unknown_token_and_beat_rejected(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {
        "suggestions": [
            {"beat_id": "nope", "range": [7, 12], "quote": "9月30日", "target_candidate_ids": ["tok_001_0000"], "style": "ellipse"},
            {"beat_id": "slide_001_beat_001", "range": [7, 12], "quote": "9月30日", "target_candidate_ids": ["tok_ghost"], "style": "ellipse"},
        ]
    })
    items, _snapshot, issues = _run(planner, tmp_path)
    assert items == []
    codes = {issue.code for issue in issues}
    assert "unknown_beat" in codes and "unknown_token" in codes


def test_quote_mismatch_rejected(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {
        "suggestions": [{
            "beat_id": "slide_001_beat_001", "range": [7, 12], "quote": "10月1日",
            "target_candidate_ids": ["tok_001_0000"], "style": "underline",
        }]
    })
    items, _snapshot, issues = _run(planner, tmp_path)
    assert items == []
    assert any(issue.code == "quote_mismatch" for issue in issues)


def test_bad_style_and_range_rejected(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {
        "suggestions": [{
            "beat_id": "slide_001_beat_001", "range": [0, 1000], "quote": SPOKEN,
            "target_candidate_ids": ["tok_001_0000"], "style": "arrow",
        }]
    })
    items, _snapshot, issues = _run(planner, tmp_path)
    assert items == []
    codes = {issue.code for issue in issues}
    assert "bad_enum" in codes and "too_long" in codes


def test_duplicate_suggestion_deduped(tmp_path):
    store, _ = _store()
    suggestion = {
        "beat_id": "slide_001_beat_001", "range": [7, 12], "quote": "9月30日",
        "target_candidate_ids": ["tok_001_0000"], "style": "ellipse",
    }
    planner, _ = _planner(store, {"suggestions": [suggestion, dict(suggestion, style="underline")]})
    items, _snapshot, issues = _run(planner, tmp_path)
    assert len(items) == 1  # 同语块同短语只保留一条


def test_plan_sorts_by_priority_and_applies_density_limit(tmp_path):
    store, _ = _store()
    suggestions = [
        {"beat_id": "slide_001_beat_001", "range": [7, 12], "quote": "9月30日",
         "target_candidate_ids": [f"tok_001_000{i}" for i in range(5)], "style": "ellipse", "priority": 2},
        {"beat_id": "slide_001_beat_001", "range": [9, 12], "quote": "30日",
         "target_candidate_ids": ["tok_001_0002", "tok_001_0003", "tok_001_0004"], "style": "underline", "priority": 1},
        {"beat_id": "slide_001_beat_001", "range": [7, 9], "quote": "9月",
         "target_candidate_ids": ["tok_001_0000", "tok_001_0001"], "style": "highlighter", "priority": 3},
    ]
    planner, _ = _planner(store, {"suggestions": suggestions})
    items, _snapshot, issues = _run(planner, tmp_path, emphasis="moderate")
    assert [item.anchor.quote for item in items] == ["30日", "9月30日"]
    assert any(issue.code == "limit_exceeded" for issue in issues)


def test_llm_failure_raises_planning_error(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, RuntimeError("upstream down"))
    with pytest.raises(AnnotationPlanningError):
        _run(planner, tmp_path)


def test_malformed_structure_reports_not_crashes(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {"unexpected": True})
    items, snapshot, issues = _run(planner, tmp_path)
    assert items == []
    assert any(issue.code == "bad_structure" for issue in issues)
    assert snapshot["suggestions"] is None


def test_plan_rejects_missing_or_unknown_schema_version(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": []}, add_schema_version=False)
    items, _snapshot, issues = _run(planner, tmp_path)
    assert items == []
    assert any(issue.path == "schema_version" and issue.code == "bad_version" for issue in issues)


def test_plan_rejects_undefined_output_fields(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": [], "debug": "unexpected"})
    items, _snapshot, issues = _run(planner, tmp_path)
    assert items == []
    assert any(issue.code == "unexpected_fields" for issue in issues)


def test_line_granularity_marks_needs_review(tmp_path):
    store, _ = _store()
    line_candidates = [{"token_id": "line_001_000", "text": "整行文字", "granularity": "line", "polygon": [[0, 0], [10, 0], [10, 10], [0, 10]]}]
    planner, _ = _planner(store, {
        "suggestions": [{
            "beat_id": "slide_001_beat_001", "range": [0, 2], "quote": "报名",
            "target_candidate_ids": ["line_001_000"], "style": "highlighter",
        }]
    })
    items, _snapshot, issues = planner.plan_slide(
        str(tmp_path), "slide_001", BEATS, line_candidates, None,
        emphasis="moderate", image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    # 整行候选 quote "报名" 与讲稿切片一致即可;粒度诚实标记 line → needs_review
    assert len(items) == 1
    assert items[0].target.granularity == "line"
    assert items[0].status.spatial == "needs_review"


def test_ambiguous_marks_review_issue(tmp_path):
    store, _ = _store()
    planner, _ = _planner(store, {
        "suggestions": [{
            "beat_id": "slide_001_beat_001", "range": [7, 12], "quote": "9月30日",
            "target_candidate_ids": ["tok_001_0000"], "style": "ellipse",
            "ambiguous": True, "reason": "画面与讲稿写法不同",
        }]
    })
    items, _snapshot, _issues = _run(planner, tmp_path)
    assert items[0].status.spatial == "needs_review"
    assert items[0].review_issues and items[0].review_issues[0]["code"] == "ambiguous"


def test_protected_items_reflect_locked_page(tmp_path):
    store, _ = _store()
    # 构造一页含 locked 条目的页面
    from annotation_contracts import AnnotationItem

    issues = []
    item = AnnotationItem.from_payload({
        "annotation_id": "ann_001",
        "target": {"kind": "region", "layout_revision": None, "token_ids": [], "polygons": [[[0, 0], [10, 0], [10, 10], [0, 10]]], "quote": None, "granularity": "region", "mask_group_ids": []},
        "style": {"type": "ellipse", "color": "#123456", "opacity": 0.5, "width": 3, "padding": 2, "seed": 1},
        "timing": {"trigger_mode": "anchor_start", "offset_sec": 0, "draw_duration_sec": 0.5, "hold_mode": "beat_end", "exit_duration_sec": 0.1},
        "protection": {"source": "manual", "modified_fields": ["style"], "locked": True},
    }, issues, canvas=(1920, 1080))
    assert item is not None and not issues
    page = AnnotationPage(slide_id="slide_001", revision=2, items=(item,))

    planner, calls = _planner(store, {"suggestions": []})
    _run(planner, tmp_path, page=page) if False else planner.plan_slide(
        str(tmp_path), "slide_001", BEATS, CANDIDATES, page,
        emphasis="weak", image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    sent = json.loads(calls[0]["user_prompt"])
    assert sent["protected_items"] == [{
        "quote": "", "beat_id": None, "style": "ellipse", "locked": True, "source": "manual",
        "target_kind": "region", "target_candidate_ids": [],
    }]
    assert sent["emphasis"] == "weak"


def test_plan_does_not_duplicate_an_existing_ai_target(tmp_path):
    from annotation_contracts import AnnotationItem

    store, _ = _store()
    target_ids = [f"tok_001_000{i}" for i in range(5)]
    existing_payload = {
        "annotation_id": "ann_001",
        "target": {
            "kind": "text", "layout_revision": None, "token_ids": target_ids,
            "polygons": [candidate["polygon"] for candidate in CANDIDATES],
            "quote": "9月30日", "granularity": "char", "mask_group_ids": [],
        },
        "anchor": {
            "beat_id": "slide_001_beat_001", "offset_unit": "unicode_codepoint",
            "range": [7, 12], "quote": "9月30日", "occurrence": 1,
            "context_before": "", "context_after": "",
        },
        "style": {"type": "ellipse", "color": "#F46A38", "opacity": 0.85, "width": 5, "padding": 8, "seed": 1},
        "timing": {"trigger_mode": "anchor_start", "offset_sec": 0, "draw_duration_sec": 0.6,
                   "hold_mode": "beat_end", "exit_duration_sec": 0.15},
        "status": {"content": "draft", "spatial": "valid", "temporal": "awaiting_audio"},
        "protection": {"source": "ai", "modified_fields": [], "locked": False},
        "inputs": {"image_hash": "a" * 64, "narration_hash": "b" * 64, "audio_hash": None},
    }
    parse_issues = []
    existing = AnnotationItem.from_payload(existing_payload, parse_issues, canvas=(1920, 1080))
    assert existing is not None and not parse_issues
    page = AnnotationPage(slide_id="slide_001", revision=1, items=(existing,))
    suggestion = {
        "beat_id": "slide_001_beat_001", "range": [7, 12], "quote": "9月30日",
        "target_candidate_ids": target_ids, "style": "ellipse", "priority": 1,
    }
    planner, calls = _planner(store, {"suggestions": [suggestion]})
    items, _snapshot, issues = _run(planner, tmp_path, page=page)
    assert items == [] and issues == []
    sent = json.loads(calls[0]["user_prompt"])
    assert sent["protected_items"] == []


def test_prompt_store_builtin_and_override_roundtrip(tmp_path):
    store, io = _store()
    prompt, source = store.effective_system_prompt("run1")
    assert source == "builtin" and prompt == BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT

    store.save_override("run1", "自定义规则:只圈日期", expected_revision=None, now_iso="t1")
    prompt, source = store.effective_system_prompt("run1")
    assert source == "project" and prompt == "自定义规则:只圈日期"

    # revision 冲突
    import pytest as _pytest
    from fastapi import HTTPException

    with _pytest.raises(HTTPException) as excinfo:
        store.save_override("run1", "x", expected_revision=0, now_iso="t2")
    assert excinfo.value.status_code == 409

    # 用户自定义内容重置后回到内置
    store.reset_override("run1", now_iso="t3")
    prompt, source = store.effective_system_prompt("run1")
    assert source == "builtin"


def test_compose_payload_minimal_fields():
    prompts = compose_plan_prompts(
        system_prompt="S",
        beats=BEATS,
        candidates=CANDIDATES,
        protected_items=[],
        emphasis="moderate",
    )
    payload = json.loads(prompts["user"])
    # 最小必要:无坐标、无多边形、无哈希、无时间字段
    assert set(payload.keys()) == {"schema_version", "beats", "candidates", "protected_items", "emphasis", "max_suggestions"}
    assert payload["schema_version"] == "annotation_plan_v2"
    assert payload["max_suggestions"] == 2
    assert set(payload["beats"][0].keys()) == {"beat_id", "spoken_text"}
    assert set(payload["candidates"][0].keys()) == {"token_id", "line_id", "text", "granularity"}


def test_only_known_previous_builtin_is_migrated():
    from annotation_prompt_templates import _PREVIOUS_BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT
    store, io = _store()
    store.save_override("run", _PREVIOUS_BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT, expected_revision=None, now_iso="t0")
    before = json.dumps(io.files, sort_keys=True)
    assert store.effective_system_prompt("run") == (BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT, "project")
    assert json.dumps(io.files, sort_keys=True) == before
    store.save_override("run", "用户自定义规则", expected_revision=1, now_iso="t1")
    assert store.effective_system_prompt("run") == ("用户自定义规则", "project")


def test_uncertain_screen_text_is_distinct_from_narration_and_blocks_ink(tmp_path):
    from copy import deepcopy
    from PIL import Image
    from annotation_build import item_strokes, compile_slide, file_hash, AnnotationBuildError
    from annotation_contracts import AnnotationPage

    directory = tmp_path / "slide"
    directory.mkdir()
    image = directory / "visual_draft.png"
    Image.new("RGB", (1920, 1080), "white").save(image)
    image_hash = file_hash(image)
    candidates = deepcopy(CANDIDATES)
    candidates[0]["text"] = "▣"
    store, _ = _store()
    planner, _ = _planner(store, {"suggestions": [{
        "beat_id": BEATS[0]["beat_id"], "range": [7, 12], "quote": "9月30日",
        "target_candidate_ids": [c["token_id"] for c in candidates], "style": "ellipse",
    }]})
    items, _, _ = planner.plan_slide(str(tmp_path), "slide_001", BEATS, candidates, None,
        emphasis="moderate", image_hash=image_hash, narration_hash="b", now_iso="t0")
    item = items[0]
    assert item.target.quote == "▣月30日" and item.anchor.quote == "9月30日"
    assert item.status.spatial == "needs_review"
    assert {issue["code"] for issue in item.review_issues} == {"ocr_text_uncertain", "screen_narration_mismatch"}
    layout = {"schema_version": 1, "layout_revision": 1, "lines": [{"line_id": "line", "text": "▣月30日",
        "tokens": [{"token_id": c["token_id"], "char": c["text"], "polygon": c["polygon"]} for c in candidates]}]}
    (directory / "text_layout.json").write_text(json.dumps(layout), encoding="utf-8")
    assert item_strokes(item, layout)  # Editor remains usable to correct the OCR.
    with pytest.raises(AnnotationBuildError) as caught:
        compile_slide(directory, AnnotationPage(slide_id="slide_001", revision=1, items=(item,)), canvas=(1920, 1080))
    assert caught.value.issues[0]["reason"] == "ocr_text_uncertain"
    layout["corrections"] = {candidates[0]["token_id"]: {"text": "9", "chars_changed": False}}
    assert item_strokes(item, layout)


def test_prompt_store_uses_creation_package_prompt_before_builtin_and_project_override_last():
    store, io = _store()
    package_path = "run1/planning/project_config.json"
    store = AnnotationPromptStore(
        read_json_file=io.read,
        write_json_atomic=io.write,
        prompts_path_for=lambda run_dir: f"{run_dir}/planning/annotation_prompts.json",
        project_config_path_for=lambda run_dir: f"{run_dir}/planning/project_config.json",
    )
    io.files[package_path] = {"payload": {"prompts": {"annotation_planning": {"system_content": "创作包重点识别规则"}}}}
    prompt, source = store.effective_system_prompt("run1")
    assert (prompt, source) == ("创作包重点识别规则", "creation_package")
    store.save_override("run1", "项目单独覆盖", expected_revision=None, now_iso="t1")
    assert store.effective_system_prompt("run1") == ("项目单独覆盖", "project")


def test_timeout_retries_once_then_succeeds(tmp_path):
    store, _ = _store()
    calls = []
    def generate(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TimeoutError("request timed out")
        return {"schema_version": "annotation_plan_v2", "suggestions": []}
    planner = AnnotationPlanner(AnnotationPlannerDependencies(prompt_store=store, llm_generate=generate))
    _run(planner, tmp_path)
    assert len(calls) == 2


def test_timeout_stops_after_second_request(tmp_path):
    store, _ = _store()
    planner, calls = _planner(store, TimeoutError("request timed out"))
    with pytest.raises(AnnotationPlanningError) as caught:
        _run(planner, tmp_path)
    assert caught.value.code == "llm_timeout"
    assert len(calls) == 2


def test_exact_quote_auto_snaps_off_by_one_range(tmp_path):
    store, _ = _store()
    # "9月30日" is at [7, 12) in SPOKEN; LLM off-by-one [6, 11] must auto-snap cleanly.
    planner, _ = _planner(store, {
        "suggestions": [{
            "beat_id": "slide_001_beat_001",
            "range": [6, 11],
            "quote": "9月30日",
            "target_candidate_ids": [c["token_id"] for c in CANDIDATES],
            "style": "ellipse",
        }]
    })
    items, _, issues = _run(planner, tmp_path)
    assert issues == []
    assert len(items) == 1
    assert (items[0].anchor.range_start, items[0].anchor.range_end) == (7, 12)


def test_mask_spatial_guard_rejects_title_and_future_group_targets(tmp_path):
    store, _ = _store()
    beats = [
        {"beat_id": "b_title", "spoken_text": "先看主标题", "group_id": "g_title", "group_role": "title", "reveal_order": 0},
        {"beat_id": "b_left", "spoken_text": "左侧重点是9月30日", "group_id": "g_left", "group_role": "body", "reveal_order": 1},
        {"beat_id": "b_right", "spoken_text": "右侧重点是结果", "group_id": "g_right", "group_role": "body", "reveal_order": 2},
    ]
    candidates = [
        {"token_id": "t_title", "line_id": "l0", "text": "主", "granularity": "char", "group_id": "g_title", "group_role": "title", "reveal_order": 0, "polygon": [[100, 80], [140, 80], [140, 120], [100, 120]]},
        {"token_id": "t_left", "line_id": "l1", "text": "9", "granularity": "char", "group_id": "g_left", "group_role": "body", "reveal_order": 1, "polygon": [[100, 300], [140, 300], [140, 340], [100, 340]]},
        {"token_id": "t_right", "line_id": "l2", "text": "结", "granularity": "char", "group_id": "g_right", "group_role": "body", "reveal_order": 2, "polygon": [[900, 300], [940, 300], [940, 340], [900, 340]]},
    ]
    planner, _ = _planner(store, {
        "suggestions": [
            {"beat_id": "b_left", "range": [0, 2], "quote": "左侧", "target_candidate_ids": ["t_title"], "style": "ellipse", "priority": 1},
            {"beat_id": "b_left", "range": [5, 6], "quote": "9", "target_candidate_ids": ["t_right"], "style": "ellipse", "priority": 2},
            {"beat_id": "b_left", "range": [5, 6], "quote": "9", "target_candidate_ids": ["t_left"], "style": "ellipse", "priority": 3},
        ]
    })
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", beats, candidates, None,
        emphasis="strong", image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    assert [i.code for i in issues] == ["title_target_for_body_beat", "future_mask_group_target"]
    assert len(items) == 1
    assert items[0].target.token_ids == ("t_left",)
    assert items[0].target.mask_group_ids == ("g_left",)


def test_snap_polygons_to_ink_trims_loose_ocr_whitespace(tmp_path):
    from PIL import Image, ImageDraw
    from annotation_spatial import snap_polygons_to_ink

    img_path = tmp_path / "draft.png"
    img = Image.new("RGB", (200, 100), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Glyph ink is strictly in x=40..70, y=35..65 inside a loose OCR box x=20..90, y=15..85
    draw.rectangle([40, 35, 70, 65], fill=(20, 30, 60))
    img.save(img_path)

    loose = (((20, 15), (90, 15), (90, 85), (20, 85)),)
    tight = snap_polygons_to_ink(img_path, loose, pad_px=1)
    xs = [p[0] for p in tight[0]]
    ys = [p[1] for p in tight[0]]
    assert min(xs) >= 38 and max(xs) <= 73
    assert min(ys) >= 33 and max(ys) <= 68


@pytest.mark.parametrize("version", ["2_2", "2_3"])
def test_builtin_prompt_migrates_to_v2_4_and_preserves_custom(version):
    import annotation_prompt_templates as templates

    store, _io = _store()
    prior = getattr(templates, f"_V{version}_BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT")
    store.save_override("run", prior, expected_revision=None, now_iso="t0")
    prompt, source = store.effective_system_prompt("run")
    assert source == "project"
    assert prompt == BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT
    assert "PromptVersion: annotation_plan_v2.4" in prompt
    assert "occurrence" in prompt and "−12" in prompt

    store.save_override("run", "用户自定义规则：只勾画核心数字", expected_revision=1, now_iso="t1")
    assert store.effective_system_prompt("run") == ("用户自定义规则：只勾画核心数字", "project")


def test_compact_line_payload_and_target_lines_expansion_with_multicolumn_wrap(tmp_path):
    """Multi-column OCR order interleaving must not falsely trigger discontinuous_target."""
    # Right card wraps across l_right_1 ("先选生态，") and l_right_2 ("再买设备"),
    # while left column l_left ("(同一平台)") sits between them in flat OCR array order.
    def _mk_line(lid, text, x0, y0, gid="g_body"):
        out = []
        for idx, ch in enumerate(text):
            cx0 = x0 + idx * 36
            out.append({
                "token_id": f"{lid}:c{idx}",
                "line_id": lid,
                "text": ch,
                "granularity": "char",
                "group_id": gid,
                "group_role": "body",
                "reveal_order": 1,
                "polygon": [[cx0, y0], [cx0 + 32, y0], [cx0 + 32, y0 + 44], [cx0, y0 + 44]],
            })
        return out

    candidates = (
        _mk_line("l_right_1", "先选生态，", 1500, 700)
        + _mk_line("l_left", "(同一平台)", 600, 730)
        + _mk_line("l_right_2", "再买设备", 1500, 760)
    )
    beats = [{"beat_id": "b1", "spoken_text": "先选生态，再买设备更省心", "group_id": "g_body", "group_role": "body", "reveal_order": 1}]

    # Built-in v2.3 prompt emits compact line-level candidates clustered by block_id (zero polygon)
    prompts = compose_plan_prompts(
        system_prompt=BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT,
        beats=beats,
        candidates=candidates,
        protected_items=[],
        emphasis="moderate",
    )
    payload = json.loads(prompts["user"])
    assert len(payload["candidates"]) == 3
    assert all("polygon" not in c and "line_id" in c for c in payload["candidates"])
    right_lines = [c for c in payload["candidates"] if c["line_id"].startswith("l_right_")]
    assert len(right_lines) == 2
    assert right_lines[0].get("block_id") == right_lines[1].get("block_id")

    store, _ = _store()
    planner, _ = _planner(store, {
        "suggestions": [{
            "beat_id": "b1",
            "range": [0, 9],
            "quote": "先选生态，再买设备",
            "target_lines": [
                {"line_id": "l_right_1", "text": "先选生态，"},
                {"line_id": "l_right_2", "text": "再买设备"},
            ],
            "style": "underline",
        }]
    })
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", beats, candidates, None,
        emphasis="moderate", image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    assert issues == []
    assert len(items) == 1
    assert items[0].target.quote == "先选生态，再买设备"
    assert len(items[0].target.token_ids) == 9
    assert items[0].status.spatial == "valid"


def test_spatial_continuity_still_rejects_same_column_skipped_line_and_cross_group(tmp_path):
    def _mk_line(lid, text, x0, y0, gid):
        return [{
            "token_id": f"{lid}:c{idx}",
            "line_id": lid,
            "text": ch,
            "granularity": "char",
            "group_id": gid,
            "group_role": "body",
            "reveal_order": 1,
            "polygon": [[x0 + idx * 30, y0], [x0 + idx * 30 + 28, y0], [x0 + idx * 30 + 28, y0 + 40], [x0 + idx * 30, y0 + 40]],
        } for idx, ch in enumerate(text)]

    candidates = (
        _mk_line("l1", "减少显存", 1200, 600, "g1")
        + _mk_line("l2", "缓存复用节省占用", 1200, 660, "g1")
        + _mk_line("l3", "减少重复计算", 1200, 720, "g1")
        + _mk_line("l4", "跨组文字", 1200, 770, "g2")
    )
    beats = [{"beat_id": "b1", "spoken_text": "减少显存和减少重复计算与跨组文字", "group_id": "g1", "group_role": "body", "reveal_order": 1}]
    store, _ = _store()
    planner, _ = _planner(store, {
        "suggestions": [
            {
                "beat_id": "b1", "range": [0, 11], "quote": "减少显存和减少重复计算",
                "target_lines": [{"line_id": "l1", "text": "减少显存"}, {"line_id": "l3", "text": "减少重复计算"}],
                "style": "highlighter", "priority": 1,
            },
            {
                "beat_id": "b1", "range": [5, 16], "quote": "减少重复计算与跨组文字",
                "target_lines": [{"line_id": "l3", "text": "减少重复计算"}, {"line_id": "l4", "text": "跨组文字"}],
                "style": "highlighter", "priority": 2,
            },
            {
                "beat_id": "b1", "range": [0, 4], "quote": "减少显存",
                "target_lines": [{"line_id": "l1", "text": "不存在子串"}],
                "style": "highlighter", "priority": 3,
            },
        ]
    })
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", beats, candidates, None,
        emphasis="strong", image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    assert items == []
    assert [i.code for i in issues] == ["discontinuous_target", "cross_mask_group_target", "target_text_not_found"]


def test_spatial_continuity_rejects_horizontal_cross_card_jump_but_allows_inline_gap() -> None:
    from annotation_spatial import check_spatial_target_continuity

    def _tok(tid: str, lid: str, text: str, x0: int, y0: int, x1: int, y1: int) -> dict:
        return {
            "token_id": tid,
            "line_id": lid,
            "text": text,
            "granularity": "line",
            "polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
        }

    # Real 5841d4aa_220036/slide_003 geometry: 4 sub-badges on same row separated by ~260px (lh=25px)
    cands = [
        _tok("t52", "l52", "1个token", 360, 879, 486, 904),
        _tok("t53", "l53", "1个token", 750, 879, 876, 904),
        _tok("t54", "l54", "1个token", 1134, 879, 1262, 904),
        # Legitimate inline continuation (dx=30px <= 3*25=75px)
        _tok("t_a", "la", "常见单词", 172, 299, 280, 324),
        _tok("t_b", "lb", "对应1个token", 310, 299, 460, 324),
        # Intra-line wide gap across two cards
        _tok("m0", "lm", "左", 100, 500, 125, 525),
        _tok("m1", "lm", "右", 350, 500, 375, 525),
    ]
    assert check_spatial_target_continuity(cands, ["t52", "t53"]) is False
    assert check_spatial_target_continuity(cands, ["t52", "t53", "t54"]) is False
    assert check_spatial_target_continuity(cands, ["m0", "m1"]) is False
    assert check_spatial_target_continuity(cands, ["t_a", "t_b"]) is True




def test_dense_ai_page_limits_persistent_ink(tmp_path):
    store, _ = _store()
    beats = [dict(beat_id=f"b{i}", spoken_text=char) for i, char in enumerate("甲乙丙丁戊己")]
    candidates = [dict(CANDIDATES[i], text=b["spoken_text"]) for i, b in enumerate(beats[:4])]
    suggestions = [
        dict(beat_id=b["beat_id"], range=[0, 1], quote=b["spoken_text"],
             target_candidate_ids=[c["token_id"]], style="ellipse", priority=p)
        for b, c, p in zip(beats, candidates, [3, 2, 1, 3])
    ]
    planner, _ = _planner(store, {"suggestions": suggestions})
    items, _, issues = planner.plan_slide(
        str(tmp_path), "slide_001", beats, candidates, None,
        emphasis="strong", image_hash="a" * 64, narration_hash="b" * 64, now_iso="t0",
    )
    assert not issues
    assert [item.timing.hold_mode for item in items] == ["slide_end"] * 2 + ["beat_end"] * 2
    assert [item.recommendation["priority"] for item in items[:2]] == [1, 2]
