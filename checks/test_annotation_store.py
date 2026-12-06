# -*- coding: utf-8 -*-
"""annotation_store 持久化测试:原子写、损坏诊断、revision 语义、写失败保护。"""
from __future__ import annotations

from dataclasses import replace
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from annotation_contracts import (  # noqa: E402
    AnnotationItem,
    AnnotationPage,
    AnnotationSettings,
    AnnotationTarget,
    default_annotation_settings,
)
from annotation_store import (  # noqa: E402
    AnnotationStore,
    AnnotationStoreDependencies,
    AnnotationStoreError,
)
from pipeline_lifecycle import write_json_atomic  # noqa: E402

CANVAS = (1920, 1080)


def _make_store(writer=write_json_atomic) -> AnnotationStore:
    return AnnotationStore(AnnotationStoreDependencies(write_json_atomic=writer))


def _settings(revision: int = 1, enabled: bool = False) -> AnnotationSettings:
    base = default_annotation_settings()
    return AnnotationSettings(revision=revision, enabled=enabled, defaults=base.defaults, updated_at="2026-09-27T00:00:00Z")


def _page(revision: int = 1) -> AnnotationPage:
    return AnnotationPage(slide_id="slide_001", revision=revision, items=(), ai_suggestion_snapshot=None, updated_at="ts")


def test_missing_files_mean_unused(tmp_path: Path):
    store = _make_store()
    assert store.read_settings(str(tmp_path)) is None
    assert store.read_page(str(tmp_path), "slide_001", canvas=CANVAS) is None


def test_settings_round_trip(tmp_path: Path):
    store = _make_store()
    store.write_settings(str(tmp_path), _settings(revision=3, enabled=True))
    loaded = store.read_settings(str(tmp_path))
    assert loaded is not None
    assert loaded.revision == 3 and loaded.enabled is True
    assert (tmp_path / "planning" / "annotation_settings.json").exists()


def test_page_round_trip_with_items(tmp_path: Path):
    store = _make_store()
    item_payload = {
        "annotation_id": "ann_001",
        "target": {"kind": "region", "layout_revision": None, "token_ids": [], "polygons": [[[10, 10], [100, 10], [100, 60], [10, 60]]], "quote": None, "granularity": "region", "mask_group_ids": []},
        "anchor": None,
        "style": {"type": "underline", "color": "#123456", "opacity": 0.5, "width": 4, "padding": 2, "seed": 7},
        "timing": {"trigger_mode": "anchor_start", "offset_sec": 0.0, "draw_duration_sec": 0.4, "hold_mode": "beat_end", "exit_duration_sec": 0.1},
        "status": {"content": "draft", "spatial": "valid", "temporal": "awaiting_audio"},
        "protection": {"source": "manual", "modified_fields": [], "locked": False},
        "inputs": {"image_hash": None, "narration_hash": None, "audio_hash": None},
    }
    issues = []
    item = AnnotationItem.from_payload(item_payload, issues, canvas=CANVAS)
    assert item is not None and not issues
    page = AnnotationPage(slide_id="slide_001", revision=5, items=(item,))
    store.write_page(str(tmp_path), "slide_001", page, canvas=(1920, 1080))

    loaded = store.read_page(str(tmp_path), "slide_001", canvas=CANVAS)
    assert loaded is not None
    assert loaded.revision == 5
    assert loaded.items[0].style.color == "#123456"
    # 写出的 JSON 不允许 NaN/Infinity(allow_nan 默认 True 的 json.dumps 会放行,
    # 契约层已拒绝;这里验证存储写出的字节可被严格解析器读回)
    raw = (tmp_path / "slides" / "slide_001" / "annotations.json").read_text(encoding="utf-8")
    json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))


def test_corrupt_json_is_diagnostic_not_empty_success(tmp_path: Path):
    store = _make_store()
    settings_path = tmp_path / "planning" / "annotation_settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text("{ not-json", encoding="utf-8")
    with pytest.raises(AnnotationStoreError) as excinfo:
        store.read_settings(str(tmp_path))
    assert excinfo.value.code == "corrupt"
    assert "annotation_settings.json" in str(excinfo.value.path)

    page_path = tmp_path / "slides" / "slide_001" / "annotations.json"
    page_path.parent.mkdir(parents=True)
    page_path.write_text("[]", encoding="utf-8")
    with pytest.raises(AnnotationStoreError) as page_exc:
        store.read_page(str(tmp_path), "slide_001", canvas=CANVAS)
    assert page_exc.value.code == "schema"


@pytest.mark.parametrize("size", [13, 20, 200])
def test_text_boxes_round_trip_and_existing_file_is_read_only(tmp_path, size):
    store = _make_store()
    payload = {
        "annotation_id": "ann_001",
        "target": {
            "kind": "text",
            "token_ids": [f"tok_{i}" for i in range(size)],
            "polygons": [[[i, 1200], [i + 1, 1200], [i + 1, 1210], [i, 1210]] for i in range(size)],
            "quote": "字" * size, "granularity": "word",
        },
        "style": {"type": "underline", "color": "#123456", "opacity": .5, "width": 4, "padding": 2, "seed": 7},
        "timing": {"trigger_mode": "anchor_start", "offset_sec": 0, "draw_duration_sec": .4,
                   "hold_mode": "beat_end", "exit_duration_sec": .1},
    }
    canvas = (1080, 1920)
    issues = []
    item = AnnotationItem.from_payload(payload, issues, canvas=canvas)
    assert not issues and item is not None
    store.write_page(str(tmp_path), "slide_001", replace(_page(), items=(item,)), canvas=canvas)
    path = store.page_path(str(tmp_path), "slide_001")
    written = path.read_bytes()
    page = store.read_page(str(tmp_path), "slide_001", canvas=canvas)
    assert page.items[0].target == item.target and path.read_bytes() == written


def test_write_rejects_invalid_geometry_without_replacing_page(tmp_path):
    store = _make_store()
    store.write_page(str(tmp_path), "slide_001", _page(1), canvas=CANVAS)
    path = store.page_path(str(tmp_path), "slide_001")
    before = path.read_bytes()
    polygon = ((10, 10), (20, 10), (20, 20), (10, 20))
    from checks.test_annotation_routes import MANUAL_REGION_ITEM
    issues = []
    valid = AnnotationItem.from_payload({**MANUAL_REGION_ITEM, "annotation_id": "ann_001"}, issues, canvas=CANVAS)
    assert not issues and valid is not None
    for target in (
        AnnotationTarget(kind="region", layout_revision=None, token_ids=(), polygons=(polygon,) * 13,
                         quote=None, granularity="region", mask_group_ids=()),
        AnnotationTarget(kind="text", layout_revision=None, token_ids=("tok",), polygons=(polygon,) * 201,
                         quote="字", granularity="word", mask_group_ids=()),
    ):
        with pytest.raises(AnnotationStoreError, match="多边形数量超过"):
            store.write_page(str(tmp_path), "slide_001",
                             replace(_page(2), items=(replace(valid, target=target),)), canvas=CANVAS)
        assert path.read_bytes() == before


def test_schema_version_mismatch_rejected(tmp_path: Path):
    store = _make_store()
    settings_path = tmp_path / "planning" / "annotation_settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"schema_version": 99, "revision": 1, "enabled": False}), encoding="utf-8")
    with pytest.raises(AnnotationStoreError) as excinfo:
        store.read_settings(str(tmp_path))
    assert excinfo.value.code == "schema"


def test_write_failure_keeps_original_intact(tmp_path: Path):
    store = _make_store()
    store.write_settings(str(tmp_path), _settings(revision=1, enabled=False))
    original = (tmp_path / "planning" / "annotation_settings.json").read_text(encoding="utf-8")

    def failing_writer(path, payload):
        raise RuntimeError("disk on fire")

    broken_store = _make_store(writer=failing_writer)
    with pytest.raises(AnnotationStoreError) as excinfo:
        broken_store.write_settings(str(tmp_path), _settings(revision=2, enabled=True))
    assert excinfo.value.code == "io"
    # 原文件原封不动——失败绝不半写
    assert (tmp_path / "planning" / "annotation_settings.json").read_text(encoding="utf-8") == original


def test_unsafe_slide_id_rejected(tmp_path: Path):
    store = _make_store()
    with pytest.raises(Exception):
        store.page_path(str(tmp_path), "../escape")
