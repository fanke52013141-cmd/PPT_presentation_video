# -*- coding: utf-8 -*-
"""annotation_routes/service 集成测试:CRUD、revision 冲突、账号隔离、门禁。

使用 conftest 隔离的临时数据库与 runs 目录;服务/存储以生产依赖装配
(真实 write_json_atomic + 项目锁),路由用独立 FastAPI 应用挂载。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import uuid
import wave
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from account_context import account_scope  # noqa: E402
from annotation_routes import router  # noqa: E402
from annotation_service import (  # noqa: E402
    AnnotationServiceDependencies,
    configure_annotation_service,
    get_annotation_service,
)
from annotation_store import (  # noqa: E402
    AnnotationStoreDependencies,
    configure_annotation_store,
    get_annotation_store,
)
from database import Project, SessionLocal  # noqa: E402
from pipeline_lifecycle import write_json_atomic  # noqa: E402
from project_runtime_service import reveal_lock_for  # noqa: E402
from repository_paths import RUNS_DIR  # noqa: E402

SPOKEN = "报名时间到9月30日截止"  # "9月30日" = 码点 [5, 9)


def _make_project(account_id: str = "default") -> tuple[str, Path]:
    from database import Account

    project_id = "ann" + uuid.uuid4().hex[:12]
    run_root = Path(RUNS_DIR) / project_id
    (run_root / "planning").mkdir(parents=True)
    slide_root = run_root / "slides" / "slide_001"
    slide_root.mkdir(parents=True)
    (run_root / "planning" / "visual_contract.json").write_text(
        json.dumps({"slides": [{"slide_id": "slide_001"}]}), encoding="utf-8"
    )
    (slide_root / "visual_draft.png").write_bytes(b"\x89PNG-fake-bytes")
    (slide_root / "narration_beats.json").write_text(
        json.dumps(
            {"slide_id": "slide_001", "beats": [{"id": "slide_001_beat_001", "spoken_text": SPOKEN}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db = SessionLocal()
    if account_id != "default":
        db.add(Account(id=account_id, name=account_id, status="active"))
        db.commit()
    # 生产约定:Project.run_dir 存绝对路径(RUNS_DIR / project_id)
    db.add(Project(id=project_id, name="annotation-test", run_dir=str(run_root), account_id=account_id))
    db.commit()
    db.close()
    return project_id, run_root


def _drop_project(project_id: str) -> None:
    db = SessionLocal()
    db.query(Project).filter(Project.id == project_id).delete()
    db.commit()
    db.close()


@pytest.fixture(scope="module")
def client(request):
    import annotation_service
    import annotation_store

    # Do not replace the application's production planner for later API tests.
    old_service, old_store = annotation_service._SERVICE, annotation_store._STORE
    request.addfinalizer(lambda: setattr(annotation_service, "_SERVICE", old_service))
    request.addfinalizer(lambda: setattr(annotation_store, "_STORE", old_store))
    configure_annotation_store(AnnotationStoreDependencies(write_json_atomic=write_json_atomic))
    configure_annotation_service(
        AnnotationServiceDependencies(store=get_annotation_store(), lock_for=reveal_lock_for)
    )
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def project():
    project_id, run_root = _make_project()
    yield project_id, run_root
    _drop_project(project_id)


REGION_ITEM = {
    "target": {
        "kind": "region",
        "layout_revision": None,
        "token_ids": [],
        "polygons": [[[100, 200], [400, 200], [400, 260], [100, 260]]],
        "quote": None,
        "granularity": "region",
        "mask_group_ids": [],
    },
    "style": {"type": "ellipse", "color": "#F46A38", "opacity": 0.85, "width": 5, "padding": 8, "seed": 11},
    "timing": {"trigger_mode": "anchor_start", "offset_sec": 0.0, "draw_duration_sec": 0.6, "hold_mode": "beat_end", "exit_duration_sec": 0.15},
}

# 可直接确认的条目:manual 定时不依赖词级对齐(confirm 构建要求精确锚点,
# anchor_start 条目必须先有音频字词对齐数据)。
MANUAL_REGION_ITEM = {
    "target": REGION_ITEM["target"],
    "style": REGION_ITEM["style"],
    "timing": {
        "trigger_mode": "manual", "offset_sec": 0.0, "manual_start_sec": 0.5,
        "draw_duration_sec": 0.6, "hold_mode": "slide_end", "exit_duration_sec": 0.15,
    },
}


def _make_audio(run_root: Path) -> None:
    """写入确认构建所需的最小音频时间轴(页长 8s,单语块)。"""
    (run_root / "slides" / "slide_001" / "audio_timeline.json").write_text(
        json.dumps(
            {
                "slide_id": "slide_001",
                "audio_content_duration_sec": 8.0,
                "audio_start_sec": 0.0,
                "segments": [
                    {"id": "slide_001_beat_001", "beat_id": "slide_001_beat_001",
                     "start": 0.0, "end": 4.0}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

TEXT_ITEM = {
    "target": {
        "kind": "text",
        "layout_revision": 1,
        "token_ids": ["token_07"],
        "polygons": [[[800, 400], [960, 400], [960, 445], [800, 445]]],
        "quote": "9月30日",
        "granularity": "word",
        "mask_group_ids": [],
    },
    "anchor": {
        "beat_id": "slide_001_beat_001",
        "offset_unit": "unicode_codepoint",
        "range": [5, 10],
        "quote": "9月30日",
        "occurrence": 1,
        "context_before": "报名时间到",
        "context_after": "截止",
    },
    "style": {"type": "underline", "color": "#1D4ED8", "opacity": 0.7, "width": 4, "padding": 3, "seed": 5},
    "timing": {"trigger_mode": "anchor_start", "offset_sec": -0.1, "draw_duration_sec": 0.5, "hold_mode": "beat_end", "exit_duration_sec": 0.1},
}


# ---------------------------------------------------------------- 基础读取


def test_unknown_project_404(client):
    assert client.get("/api/projects/no-such/annotations").status_code == 404


def test_summary_defaults_and_readiness_unused(client, project):
    project_id, _ = project
    resp = client.get(f"/api/projects/{project_id}/annotations")
    assert resp.status_code == 200
    body = resp.json()
    assert body["settings"]["enabled"] is False
    # 缺设置文件 = 未使用,revision 0;首次 PUT expected_revision=0 创建
    assert body["settings"]["revision"] == 0
    assert body["readiness"]["can_render"] is True
    assert body["slides"] == [{"slide_id": "slide_001", "revision": 0, "counts": {
        "total": 0, "draft": 0, "confirmed": 0, "disabled": 0, "needs_review": 0,
        "batch_eligible_draft": 0, "manual_draft": 0,
    }}]


def test_summary_counts_ocr_review_issue_on_unselected_page(client, project):
    project_id, root = project
    slide_api = f"/api/projects/{project_id}/annotations/slides/slide_001"
    added = client.patch(slide_api, json={"expected_revision": 0, "operations": [{"op": "add", "item": REGION_ITEM}]})
    assert added.status_code == 200, added.text
    path = root / "slides" / "slide_001" / "annotations.json"
    page = json.loads(path.read_text(encoding="utf-8"))
    page["items"][0]["review_issues"] = [{"code": "ambiguous", "message": "有多个相近位置"}]
    path.write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
    res = client.get(f"/api/projects/{project_id}/annotations")
    assert res.status_code == 200, res.text
    assert res.json()["slides"][0]["counts"]["needs_review"] == 1


def test_get_slide_returns_narration_and_input_hashes(client, project):
    project_id, run_root = project
    resp = client.get(f"/api/projects/{project_id}/annotations/slides/slide_001")
    assert resp.status_code == 200
    body = resp.json()
    assert body["revision"] == 0 and body["items"] == []
    assert body["audio_hash"] is None and body["narration_cues"] == []
    assert body["narration"]["beats"][0]["beat_id"] == "slide_001_beat_001"
    assert body["narration"]["beats"][0]["spoken_text"] == SPOKEN
    assert body["image"]["hash"] == hashlib.sha256(b"\x89PNG-fake-bytes").hexdigest()
    assert body["layout"] is None


def test_listening_cue_never_uses_replaced_audio_or_narration(client, project):
    project_id, run_root = project
    import copy
    item = copy.deepcopy(REGION_ITEM)
    item['anchor'] = copy.deepcopy(TEXT_ITEM['anchor'])
    base = f'/api/projects/{project_id}/annotations/slides/slide_001'
    response = client.patch(base, json={'expected_revision': 0, 'operations': [{'op': 'add', 'item': item}]})
    assert response.status_code == 200, response.text
    aid = response.json()['items'][0]['annotation_id']
    directory = run_root / 'slides/slide_001'
    (directory / 'voice.mp3').write_bytes(b'current audio')
    tokens = [{'beat_id': item['anchor']['beat_id'], 'range': [i, i+1], 'text': SPOKEN[i],
               'start': 1 + (i-5)*.1, 'end': 1.09 + (i-5)*.1,
               'source': 'provider_word', 'precision': 'character'} for i in range(5, 10)]
    write_json_atomic(directory / 'word_alignment.json', {
        'tokens': tokens, 'audio_hash': hashlib.sha256(b'current audio').hexdigest(),
        'narration_hash': hashlib.sha256((directory / 'narration_beats.json').read_bytes()).hexdigest()})
    cue = client.get(base).json()['audio_locator'][aid]
    assert cue['start'] == 1 and cue['range'] == [5, 10]
    assert ''.join(t['text'] for t in cue['characters']) == item['anchor']['quote']
    (directory / 'voice.mp3').write_bytes(b'replaced audio')
    assert client.get(base).json()['audio_locator'] == {}
    (directory / 'voice.mp3').write_bytes(b'current audio')
    (directory / 'narration_beats.json').write_text('{"beats": []}', encoding='utf-8')
    assert client.get(base).json()['audio_locator'] == {}


def test_unknown_slide_404(client, project):
    project_id, _ = project
    assert client.get(f"/api/projects/{project_id}/annotations/slides/slide_999").status_code == 404


# ---------------------------------------------------------------- 设置


def test_settings_revision_conflict(client, project):
    project_id, _ = project
    resp = client.put(
        f"/api/projects/{project_id}/annotations/settings",
        json={"expected_revision": 5, "enabled": True},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["current_revision"] == 0


def test_settings_update_creates_and_bumps(client, project):
    project_id, _ = project
    resp = client.put(
        f"/api/projects/{project_id}/annotations/settings",
        json={"expected_revision": 0, "enabled": True},
    )
    assert resp.status_code == 200 and resp.json()["revision"] == 1
    resp = client.put(
        f"/api/projects/{project_id}/annotations/settings",
        json={"expected_revision": 1, "enabled": False, "defaults": {"color": "#123456"}},
    )
    assert resp.status_code == 200 and resp.json()["revision"] == 2
    assert resp.json()["defaults"]["color"] == "#123456"
    summary = client.get(f"/api/projects/{project_id}/annotations").json()
    assert summary["settings"]["revision"] == 2 and summary["settings"]["enabled"] is False


# ---------------------------------------------------------------- 条目编辑


def test_add_region_and_text_items_assign_ids_and_server_inputs(client, project):
    project_id, run_root = project
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": REGION_ITEM}]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["revision"] == 1
    item = body["items"][0]
    assert item["annotation_id"] == "ann_001"
    assert item["protection"]["source"] == "manual"
    assert item["inputs"]["image_hash"] == hashlib.sha256(b"\x89PNG-fake-bytes").hexdigest()
    assert item["status"]["content"] == "draft"

    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 1, "operations": [{"op": "add", "item": TEXT_ITEM}]},
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 2 and items[1]["annotation_id"] == "ann_002"
    assert items[1]["anchor"]["quote"] == "9月30日"


def test_manual_freehand_is_persisted_and_returned_as_renderable_stroke(client, project):
    project_id, _run_root = project
    manual = json.loads(json.dumps(REGION_ITEM))
    manual["target"]["path_points"] = [[120, 210], [170, 230], [240, 220], [330, 250]]
    manual["timing"] = {
        "trigger_mode": "manual", "manual_start_sec": 0, "offset_sec": 0,
        "draw_duration_sec": 0.6, "hold_mode": "slide_end", "exit_duration_sec": 0.15,
    }
    response = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": manual}]},
    )
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["target"]["path_points"] == manual["target"]["path_points"]
    assert item["strokes"][0]["points"] == manual["target"]["path_points"]
    assert item["strokes"][0]["closed"] is False


def test_manual_freehand_uses_portrait_project_canvas(client, project):
    project_id, run_root = project
    db = SessionLocal()
    db.query(Project).filter(Project.id == project_id).update({"canvas_profile": "portrait_9_16"})
    db.commit()
    db.close()

    manual = json.loads(json.dumps(REGION_ITEM))
    manual["target"]["polygons"] = [[[460, 1660], [620, 1660], [620, 1810], [460, 1810]]]
    manual["target"]["path_points"] = [[480, 1680], [530, 1740], [600, 1790]]
    manual["timing"] = {
        "trigger_mode": "manual", "manual_start_sec": 0, "offset_sec": 0,
        "draw_duration_sec": 0.6, "hold_mode": "slide_end", "exit_duration_sec": 0.15,
    }
    response = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": manual}]},
    )
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["target"]["path_points"] == manual["target"]["path_points"]

    slide_root = run_root / "slides" / "slide_001"
    (slide_root / "audio_timeline.json").write_text(json.dumps({
        "duration_sec": 1.0,
        "audio_content_duration_sec": 1.0,
        "segments": [{"beat_id": "slide_001_beat_001", "start": 0.0, "end": 0.9}],
    }), encoding="utf-8")
    settings = client.put(
        f"/api/projects/{project_id}/annotations/settings",
        json={"expected_revision": 0, "enabled": True},
    )
    assert settings.status_code == 200, settings.text
    confirmation = client.post(
        f"/api/projects/{project_id}/annotations/slides/slide_001/confirm",
        json={"expected_revision": 1},
    )
    assert confirmation.status_code == 200, confirmation.text
    assert confirmation.json()["timeline_built"] is True

    timeline = json.loads((slide_root / "annotation_timeline.json").read_text(encoding="utf-8"))
    event = timeline["events"][0]
    assert timeline["canvas"] == [1080, 1920]
    assert event["strokes"][0]["points"] == manual["target"]["path_points"]
    assert event["strokes"][0]["ink"]["canvas"] == [1080, 1920]


def test_add_text_with_bad_quote_rejected(client, project):
    project_id, _ = project
    bad = json.loads(json.dumps(TEXT_ITEM, ensure_ascii=False))
    bad["anchor"]["quote"] = "十月一日"
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": bad}]},
    )
    assert resp.status_code == 422
    issues = resp.json()["detail"]["issues"]
    assert any(issue["code"] == "quote_mismatch" for issue in issues)


def test_add_text_with_unknown_beat_rejected(client, project):
    project_id, _ = project
    bad = json.loads(json.dumps(TEXT_ITEM, ensure_ascii=False))
    bad["anchor"]["beat_id"] = "slide_001_beat_099"
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": bad}]},
    )
    assert resp.status_code == 422
    assert any(issue["code"] == "unknown_beat" for issue in resp.json()["detail"]["issues"])


def test_page_revision_conflict_returns_409(client, project):
    project_id, _ = project
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 3, "operations": [{"op": "add", "item": REGION_ITEM}]},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["current_revision"] == 0


def test_update_maintains_modified_fields(client, project):
    project_id, _ = project
    client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": REGION_ITEM}]},
    )
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={
            "expected_revision": 1,
            "operations": [
                {
                    "op": "update",
                    "annotation_id": "ann_001",
                    "patch": {"style": {**REGION_ITEM["style"], "color": "#00AA00"}},
                }
            ],
        },
    )
    assert resp.status_code == 200
    item = resp.json()["items"][0]
    assert item["style"]["color"] == "#00AA00"
    assert "style" in item["protection"]["modified_fields"]


def test_cannot_forge_confirmation_or_protection(client, project):
    project_id, _ = project
    client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": REGION_ITEM}]},
    )
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={
            "expected_revision": 1,
            "operations": [{"op": "update", "annotation_id": "ann_001", "patch": {"status": {"content": "confirmed"}}}],
        },
    )
    assert resp.status_code == 422
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={
            "expected_revision": 1,
            "operations": [{"op": "update", "annotation_id": "ann_001", "patch": {"protection": {"source": "ai"}}}],
        },
    )
    assert resp.status_code == 422


def test_delete_item(client, project):
    project_id, _ = project
    client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": REGION_ITEM}]},
    )
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 1, "operations": [{"op": "delete", "annotation_id": "ann_001"}]},
    )
    assert resp.status_code == 200 and resp.json()["items"] == []
    # 删除后文件仍在(revision 3),重开可读
    page = json.loads((project[1] / "slides" / "slide_001" / "annotations.json").read_text(encoding="utf-8"))
    assert page["revision"] == 2 and page["items"] == []


def test_missing_image_blocks_edit(client, project):
    project_id, run_root = project
    (run_root / "slides" / "slide_001" / "visual_draft.png").unlink()
    resp = client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": REGION_ITEM}]},
    )
    assert resp.status_code == 422
    assert "图片" in resp.json()["detail"]


def test_corrupt_page_file_is_500_with_diagnostics(client, project):
    project_id, run_root = project
    page_path = run_root / "slides" / "slide_001" / "annotations.json"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text("{ broken", encoding="utf-8")
    resp = client.get(f"/api/projects/{project_id}/annotations/slides/slide_001")
    assert resp.status_code == 500
    assert "annotations.json" in resp.json()["detail"]


# ---------------------------------------------------------------- 门禁与隔离


def test_readiness_gates_per_handover(client, project):
    project_id, run_root = project
    # enabled + 无任何条目 → 空页是有效的"无标注页",可导出(R2 方案:不伪造标注)
    client.put(f"/api/projects/{project_id}/annotations/settings", json={"expected_revision": 0, "enabled": True})
    body = client.get(f"/api/projects/{project_id}/annotations").json()
    assert body["readiness"] == {"can_render": True, "reason": "", "blocking": []}

    # enabled + 未确认条目 → unconfirmed_items 且逐条列出
    client.patch(
        f"/api/projects/{project_id}/annotations/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]},
    )
    body = client.get(f"/api/projects/{project_id}/annotations").json()
    assert body["readiness"]["can_render"] is False
    assert body["readiness"]["reason"] == "unconfirmed_items"
    assert body["readiness"]["blocking"] == [{"slide_id": "slide_001", "annotation_id": "ann_001", "reason": "unconfirmed"}]

    # 确认后产物齐备 → 可导出
    _make_audio(run_root)
    resp = client.post(f"/api/projects/{project_id}/annotations/slides/slide_001/confirm", json={"expected_revision": 1})
    assert resp.status_code == 200
    body = client.get(f"/api/projects/{project_id}/annotations").json()
    assert body["readiness"]["can_render"] is True, body["readiness"]

    # 音频时间轴变化后,旧时间轴输入过期 → 导出再次被阻塞(annotation_not_ready)
    (run_root / "slides" / "slide_001" / "audio_timeline.json").write_text(
        json.dumps({"slide_id": "slide_001", "audio_content_duration_sec": 9.0,
                    "segments": [{"id": "slide_001_beat_001", "beat_id": "slide_001_beat_001",
                                  "start": 0.0, "end": 5.0}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    body = client.get(f"/api/projects/{project_id}/annotations").json()
    assert body["readiness"]["can_render"] is False
    assert body["readiness"]["reason"] == "annotation_not_ready"

    # 关闭功能 → 恢复可导出,草稿(已确认)保留
    client.put(f"/api/projects/{project_id}/annotations/settings", json={"expected_revision": 1, "enabled": False})
    body = client.get(f"/api/projects/{project_id}/annotations").json()
    assert body["readiness"]["can_render"] is True
    assert body["slides"][0]["counts"]["confirmed"] == 1


def test_account_isolation_other_account_gets_404(client, project):
    other_id, _ = _make_project(account_id="acct_other_" + uuid.uuid4().hex[:8])
    try:
        # 默认账号看不到 other 账号的项目
        assert client.get(f"/api/projects/{other_id}/annotations").status_code == 404
    finally:
        _drop_project(other_id)


def test_account_scope_allows_owner(client, project):
    project_id, _ = project
    account = "acct_owner_" + uuid.uuid4().hex[:8]
    owned_id, _ = _make_project(account_id=account)
    try:
        db = SessionLocal()
        try:
            with account_scope(account):
                summary = get_annotation_service().get_summary(db, owned_id)
            assert summary["settings"]["enabled"] is False
        finally:
            db.close()
    finally:
        _drop_project(owned_id)


# ---------------------------------------------------------------- W4: 确认门禁


def test_confirm_gate_flow(client, project):
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations"
    _make_audio(run_root)
    # 添加可确认的手动定时条目
    client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]},
    )
    # 启用勾画
    client.put(f"{base}/settings", json={"expected_revision": 1, "enabled": True})

    # revision 冲突
    resp = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": 99})
    assert resp.status_code == 409

    # 正常确认:确认内联完成构建并发布 v2 时间轴
    resp = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": 1})
    assert resp.status_code == 200, resp.json()
    body = resp.json()
    assert body["confirmed"] == 1
    assert body["timeline_built"] is True
    assert body["readiness"]["can_render"] is True  # 全部确认且产物就绪后可导出
    timeline = json.loads(
        (run_root / "slides" / "slide_001" / "annotation_timeline.json").read_text(encoding="utf-8")
    )
    assert timeline["resolver_version"] == "annotation_timeline_v2"
    assert timeline["events"][0]["strokes"][0]["ink"]["kind"] == "raster"
    # 确认后的条目带构建输入快照
    detail = client.get(f"{base}/slides/slide_001").json()
    item = detail["items"][0]
    assert item["status"]["content"] == "confirmed"
    assert item["status"]["temporal"] == "manual"
    assert item["confirmed_inputs"]["image_hash"] == item["inputs"]["image_hash"]
    assert item["confirmed_inputs"]["build_id"] == timeline["build_id"]

    # 已确认页幂等重确认成功,且不产生新的改动
    resp = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": 2})
    assert resp.status_code == 200
    assert resp.json()["revision"] == 2


@pytest.fixture
def manual_audio_page(project, monkeypatch):
    project_id, run_root = project
    slide_dir = run_root / "slides" / "slide_001"
    _seed_manual_audio(slide_dir, monkeypatch)
    return f"/api/projects/{project_id}/annotations/slides/slide_001", slide_dir


def _seed_manual_audio(slide_dir, monkeypatch):
    # A local 8-second audio fixture, independent of online TTS. Deliberately
    # inaccurate declared duration and no beat/word alignment.
    with wave.open(str(slide_dir / "voice.mp3"), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(8 * 8000 * 2))
    if shutil.which("ffprobe") is None:
        def probe_test_wav(path):
            if not path.is_file():
                return None
            with wave.open(str(path), "rb") as audio:
                return audio.getnframes() / audio.getframerate()
        monkeypatch.setattr("scripts.build_remotion_props.probe_audio_duration_sec", probe_test_wav)
    write_json_atomic(slide_dir / "audio_timeline.json", {
        "audio_content_duration_sec": 7.9, "audio_start_sec": 0.5, "segments": [],
    })
    write_json_atomic(slide_dir / "animation_timeline.json", {
        "events": [{"at": 8.5, "duration": 0.5, "target": "unused_fixture_layer", "action": "show"}],
    })


def _write_measured_words(directory, tokens):
    write_json_atomic(directory / "word_alignment.json", {
        "schema_version": 1, "slide_id": directory.name, "time_reference": "audio",
        "audio_hash": hashlib.sha256((directory / "voice.mp3").read_bytes()).hexdigest(),
        "narration_hash": hashlib.sha256((directory / "narration_beats.json").read_bytes()).hexdigest(),
        "tokens": tokens,
    })


def _set_anchor_recording(directory, spoken, *, word_start):
    beat_id = TEXT_ITEM["anchor"]["beat_id"]
    with wave.open(str(directory / "voice.mp3"), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(8 * 8000 * 2 - 2) + int(word_start * 100).to_bytes(2, "little"))
    write_json_atomic(directory / "audio_timeline.json", {
        "audio_content_duration_sec": 8, "audio_start_sec": .5,
        "segments": [{"beat_id": beat_id, "start": 0, "end": 6, "text": spoken}],
    })
    _write_measured_words(directory, [
        {"beat_id": beat_id, "source": "qwen_alignment", "precision": "word", "text": spoken[lo:hi],
         "range": [lo, hi], "start": start, "end": end}
        for lo, hi, start, end in [(0, 5, 0, .5), (5, 10, word_start, word_start + .5), (10, 12, 2., 2.5)]
    ])


def test_rewritten_narration_needs_explicit_rebind_after_new_audio_and_alignment(
    client, project, manual_audio_page, monkeypatch,
):
    """A freshly measured word at the same offsets is not the previously selected word."""
    import narration_audio_service as audio
    from annotation_invalidation import invalidate_for_audio_change
    from runtime_support import read_json_file
    from scripts.build_remotion_props import _load_annotation_timeline_for_render, BuildError
    from visual_contract_service import dedupe_narration_beats, read_contract_slide_ids

    project_id, run_root = project
    base, directory = manual_audio_page
    summary = f"/api/projects/{project_id}/annotations"
    monkeypatch.setattr(audio, "_dependencies", audio.NarrationAudioDependencies(
        dedupe_narration_beats=dedupe_narration_beats, probe_media_duration_sec=lambda *_: None,
        read_contract_slide_ids=read_contract_slide_ids, read_json_file=read_json_file,
        write_json_atomic=write_json_atomic, repo_root=run_root,
    ))
    assert client.put(summary + "/settings", json={"expected_revision": 0, "enabled": True}).status_code == 200
    _set_anchor_recording(directory, SPOKEN, word_start=.65)
    item = {**REGION_ITEM, "anchor": TEXT_ITEM["anchor"]}
    added = client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": item}]})
    assert added.status_code == 200, added.text
    confirmed = client.post(base + "/confirm", json={"expected_revision": 1})
    assert confirmed.status_code == 200 and confirmed.json()["readiness"]["can_render"]
    old_build = confirmed.json()["build_id"]
    assert client.get(base).json()["audio_locator"]["ann_001"]["start"] == .65

    rewritten = SPOKEN.replace("9月30日", "8月20日")
    with SessionLocal() as db:
        saved_project = db.get(Project, project_id)
        audio.persist_narration_beats(saved_project, {"slides": [{
            "slide_id": directory.name,
            "beats": [{"id": item["anchor"]["beat_id"], "spoken_text": rewritten}],
        }]})
        invalidate_for_audio_change(saved_project, directory.name)
    _set_anchor_recording(directory, rewritten, word_start=1.1)
    state = client.get(base).json()
    assert state["items"][0]["anchor"]["quote"] == "9月30日"
    assert state["items"][0]["status"]["temporal"] == "stale"
    assert state["narration_cues"][0]["words"][1]["text"] == "8月20日"
    request = {"expected_revision": state["revision"]}
    for endpoint, extra in [("prepare", {}), ("confirm", {}), ("confirm", {"prepared_build_id": old_build})]:
        rejection = client.post(base + "/" + endpoint, json={**request, **extra})
        assert rejection.status_code == 422, rejection.text[:500]
        assert rejection.json()["detail"]["items"] == [{"annotation_id": "ann_001", "reason": "anchor_quote_mismatch"}]
    assert not state["audio_locator"]  # Never label the new word with the old quote.
    assert client.get(base).json()["revision"] == state["revision"]
    readiness = client.get(summary).json()["readiness"]
    assert not readiness["can_render"] and readiness["blocking"][0]["reason"] == "anchor_quote_mismatch"
    with pytest.raises(BuildError, match="anchor_quote_mismatch"):
        _load_annotation_timeline_for_render(directory, directory.name)
    assert not (directory / "annotation_timeline.json").exists()

    updated = client.patch(base, json={**request, "operations": [
        {"op": "update", "annotation_id": "ann_001", "patch": {"anchor": {**item["anchor"], "quote": "8月20日"}}}
    ]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["items"][0]["inputs"]["narration_hash"] == state["narration"]["hash"]
    new_request = {"expected_revision": updated.json()["revision"]}
    prepared = client.post(base + "/prepare", json=new_request)
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["timeline"]["events"][0]["start_sec"] == pytest.approx(1.6, abs=1 / 30)
    final = client.post(base + "/confirm", json={**new_request, "prepared_build_id": prepared.json()["build_id"]})
    assert final.status_code == 200 and final.json()["readiness"]["can_render"]
    assert client.get(base).json()["audio_locator"]["ann_001"]["quote"] == "8月20日"
    assert _load_annotation_timeline_for_render(directory, directory.name)["build_id"] == final.json()["build_id"]


def test_confirmed_legacy_quote_requires_review_without_mutating_persisted_state(client, manual_audio_page):
    base, directory = manual_audio_page
    item = {**REGION_ITEM, "anchor": TEXT_ITEM["anchor"]}
    assert client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": item}]}).is_success
    _set_anchor_recording(directory, SPOKEN, word_start=.65)
    assert client.post(base + "/confirm", json={"expected_revision": 1}).is_success
    path = directory / "annotations.json"
    saved = path.read_bytes()
    # Old projects may have a confirmed item even after changing the word.
    rewritten = SPOKEN.replace("9月30日", "8月20日")
    write_json_atomic(directory / "narration_beats.json", {
        "beats": [{"id": item["anchor"]["beat_id"], "spoken_text": rewritten}],
    })
    _set_anchor_recording(directory, rewritten, word_start=1.1)
    page = client.get(base).json()
    assert page["items"][0]["status"] == {"content": "confirmed", "spatial": "valid", "temporal": "stale"}
    assert not page["audio_locator"] and page["revision"] == 2
    assert path.read_bytes() == saved
    changed = client.patch(base, json={"expected_revision": 2, "operations": [
        {"op": "update", "annotation_id": "ann_001", "patch": {"protection": {"locked": True}}},
    ]})
    assert changed.json()["items"][0]["status"]["temporal"] == "stale"
    stored = json.loads(path.read_bytes())
    assert stored["items"][0]["status"]["temporal"] == "word_aligned"


def test_unchanged_second_occurrence_is_kept_but_ordinal_drift_is_not(client, manual_audio_page):
    base, directory = manual_audio_page
    anchor = {**TEXT_ITEM["anchor"], "occurrence": 2, "context_before": "9月30日"}

    def rewrite(spoken):
        write_json_atomic(directory / "narration_beats.json", {
            "slide_id": directory.name, "beats": [{"id": anchor["beat_id"], "spoken_text": spoken}],
        })
        _set_anchor_recording(directory, spoken, word_start=1.1)

    rewrite("9月30日9月30日截止")
    added = client.patch(base, json={"expected_revision": 0, "operations": [
        {"op": "add", "item": {**REGION_ITEM, "anchor": anchor}},
    ]})
    assert added.status_code == 200, added.text
    rewrite("9月30日9月30日结束")
    assert client.get(base).json()["audio_locator"]["ann_001"]["start"] == 1.1
    prepared = client.post(base + "/prepare", json={"expected_revision": 1})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["timeline"]["events"][0]["start_sec"] == pytest.approx(1.6, abs=1 / 30)
    rewrite("8月20日9月30日结束")  # same quote and range, but now it is the first occurrence
    assert not client.get(base).json()["audio_locator"]
    rejected = client.post(base + "/confirm", json={"expected_revision": 1})
    assert rejected.status_code == 422 and "anchor_quote_mismatch" in rejected.text


def test_stale_quote_only_gates_enabled_word_triggers_not_manual_audio(client, manual_audio_page):
    base, directory = manual_audio_page
    anchor = TEXT_ITEM["anchor"]
    added = client.patch(base, json={"expected_revision": 0, "operations": [
        {"op": "add", "item": {**_selected_audio_item(), "anchor": anchor}},
        {"op": "add", "item": {**REGION_ITEM, "anchor": anchor}},
        {"op": "update", "annotation_id": "ann_002", "patch": {"status": {"content": "disabled"}}},
    ]})
    assert added.status_code == 200, added.text
    write_json_atomic(directory / "narration_beats.json", {
        "beats": [{"id": anchor["beat_id"], "spoken_text": "报名时间到8月20日截止"}],
    })
    confirmed = client.post(base + "/confirm", json={"expected_revision": 1})
    assert confirmed.status_code == 200, confirmed.text
    event, = json.loads((directory / "annotation_timeline.json").read_text(encoding="utf-8"))["events"]
    assert event["annotation_id"] == "ann_001" and event["timing_source"] == "manual"
    assert event["start_sec"] == 3.5


def test_page_cues_before_ink_duplicate_word_reanchors_and_previews_on_same_clock(client, manual_audio_page):
    base, directory = manual_audio_page
    text = "报名，报名20%。"
    write_json_atomic(directory / "narration_beats.json", {
        "slide_id": directory.name, "beats": [{"id": "b", "spoken_text": text}],
    })
    write_json_atomic(directory / "audio_timeline.json", {
        "audio_content_duration_sec": 8, "audio_start_sec": .5, "timing_source": "beat_pause_aware_estimated_split",
        "segments": [{"id": "b", "start": 0, "end": 6, "text": text}],
    })
    _write_measured_words(directory, [
        {"beat_id": "b", "source": "qwen_alignment", "precision": "word", "text": "报名",
         "range": [0, 2], "start": .3, "end": .8},
        {"beat_id": "b", "source": "qwen_alignment", "precision": "word", "text": "报名",
         "range": [3, 5], "start": 2.1, "end": 2.6},
        *[{"beat_id": "b", "source": "qwen_alignment", "precision": "character", "text": c,
           "range": [5, 8], "start": 3 + i * .2, "end": 3.2 + i * .2} for i, c in enumerate("百分之二十")],
    ])
    before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    response = client.get(base)
    assert response.status_code == 200, response.text
    assert {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before
    cue, = response.json()["narration_cues"]
    assert response.json()["audio_hash"] == hashlib.sha256(before["voice.mp3"]).hexdigest()
    assert not response.json()["items"]
    assert cue == {"beat_id": "b", "text": text, "start_sec": .3, "end_sec": 4,
                   "timing_source": "word_alignment_measured", "words": [
                       {"range": [0, 2], "text": "报名", "start_sec": .3, "end_sec": .8},
                       {"range": [3, 5], "text": "报名", "start_sec": 2.1, "end_sec": 2.6},
                       {"range": [5, 8], "text": "20%", "start_sec": 3, "end_sec": 4},
                   ]}
    word = cue["words"][1]
    item = {**REGION_ITEM, "anchor": {"beat_id": cue["beat_id"], "quote": word["text"],
                                      "occurrence": 2, "range": word["range"]}}
    added = client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": item}]})
    assert added.status_code == 200, added.text
    prepared = client.post(base + "/prepare", json={"expected_revision": 1})
    assert prepared.status_code == 200, prepared.text
    event, = prepared.json()["timeline"]["events"]
    assert event["start_sec"] == pytest.approx(word["start_sec"] + .5, abs=1 / 30)
    assert event["timing_source"] == "qwen_alignment"
    # Even a same-duration audio edit or a changed beat invalidates the old measurements.
    (directory / "voice.mp3").write_bytes(before["voice.mp3"][:-2] + b"\x01\x00")
    changed = client.get(base).json()
    assert changed["narration_cues"] == [] and changed["audio_hash"] != response.json()["audio_hash"]
    (directory / "voice.mp3").write_bytes(before["voice.mp3"])
    write_json_atomic(directory / "narration_beats.json", {"beats": [{"id": "b", "spoken_text": "已经变了"}]})
    assert client.get(base).json()["narration_cues"] == []


def test_verified_sentence_parts_never_create_word_times(client, manual_audio_page):
    base, directory = manual_audio_page
    beat = "slide_001_beat_001"
    timeline = {
        "slide_id": directory.name, "audio_content_duration_sec": 8, "audio_start_sec": .5,
        "provider_timestamps_audio_hash": hashlib.sha256((directory / "voice.mp3").read_bytes()).hexdigest(),
        "timing_source": "provider_sentence_timestamps",
        "segments": [{"beat_id": beat, "start": .2, "end": 1.2, "text": SPOKEN[:4],
                      "words": [{"text": "报", "start": .2, "end": .9}]},
                     {"beat_id": beat, "start": 1.2, "end": 4.4, "text": SPOKEN[4:]}],
    }
    write_json_atomic(directory / "audio_timeline.json", timeline)
    assert client.get(base).json()["narration_cues"] == [
        {"beat_id": beat, "text": SPOKEN, "start_sec": .2, "end_sec": 4.4,
         "timing_source": "provider_sentence_timestamps", "words": []},
    ]
    _write_measured_words(directory, [
        {"beat_id": beat, "source": "qwen_alignment", "precision": "word", "text": "报名",
         "range": [0, 2], "start": .3, "end": .8},
    ])
    cue, = client.get(base).json()["narration_cues"]
    assert (cue["start_sec"], cue["end_sec"]) == (.2, 4.4)
    assert cue["words"] == [{"range": [0, 2], "text": "报名", "start_sec": .3, "end_sec": .8}]
    for changed in ({"provider_timestamps_audio_hash": "old"}, {"slide_id": "slide_002"},
                    {"timing_source": "beat_pause_aware_estimated_split"}, {"narration_hash": "old"},
                    {"segments": [timeline["segments"][0], {**timeline["segments"][1], "estimated_boundary": True}]},
                    {"segments": [timeline["segments"][0], {**timeline["segments"][1], "text": "其它讲稿"}]}):
        write_json_atomic(directory / "audio_timeline.json", {**timeline, **changed})
        assert client.get(base).json()["narration_cues"] == [], changed


def _selected_audio_item(start=3.0, end=5.0, **timing_overrides):
    return {
        **MANUAL_REGION_ITEM,
        "target": {
            **MANUAL_REGION_ITEM["target"],
            "path_strokes": [[[100, 200], [350, 200]], [[100, 214], [350, 214]]],
        },
        "timing": {
            "trigger_mode": "manual", "time_reference": "audio", "manual_start_sec": start,
            "manual_end_sec": end, "draw_duration_sec": round(end - start, 6),
            "offset_sec": 0, "hold_mode": "slide_end", "exit_duration_sec": 0, **timing_overrides,
        },
    }


def test_selected_audio_range_draft_apply_and_edit_roundtrip(client, manual_audio_page):
    base, directory = manual_audio_page
    detail = client.get(base).json()
    assert detail["audio_content_duration_sec"] == 8.0
    assert detail["slide_duration_sec"] == 9.0
    assert detail["audio_start_sec"] == 0.5
    item = _selected_audio_item()
    added = client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": item}]})
    assert added.status_code == 200, added.text
    draft, = client.get(base).json()["items"]
    assert draft["anchor"] is None and draft["status"]["content"] == "draft"
    assert draft["timing"] == item["timing"]
    assert draft["target"]["path_strokes"] == item["target"]["path_strokes"]

    # Application must build the same timeline even without opening preview
    # or relying on a stale word-alignment artifact.
    (directory / "word_alignment.json").write_text("{obsolete", encoding="utf-8")
    confirmed = client.post(base + "/confirm", json={"expected_revision": 1})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["revision"] == 2
    timeline_path = directory / "annotation_timeline.json"
    timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
    event, = timeline["events"]
    assert (event["start_sec"], event["draw_end_sec"], event["hold_end_sec"]) == (3.5, 5.5, 9.0)
    assert event["persist_to_slide_end"] and len(event["strokes"]) == 2
    state = client.get(base).json()
    assert state["items"][0]["status"]["content"] == "confirmed"
    assert state["settings"]["enabled"] is False

    no_op = client.patch(base, json={"expected_revision": 2, "operations": [{
        "op": "update", "annotation_id": "ann_001", "patch": {"timing": item["timing"]},
    }]})
    assert no_op.status_code == 200, no_op.text
    assert no_op.json()["revision"] == 2 and timeline_path.is_file()

    changed = client.patch(base, json={"expected_revision": 2, "operations": [{
        "op": "update", "annotation_id": "ann_001", "patch": {"timing": _selected_audio_item(end=6)["timing"]},
    }]})
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 3
    assert changed.json()["items"][0]["status"]["content"] == "draft"
    assert changed.json()["items"][0]["target"]["path_strokes"] == item["target"]["path_strokes"]
    assert not timeline_path.exists()
    prepared = client.post(base + "/prepare", json={"expected_revision": 3})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["timeline"]["events"][0]["draw_end_sec"] == 6.5


@pytest.mark.parametrize(
    "item,code",
    [
        (_selected_audio_item(3, 5, draw_duration_sec=1), "audio_range_duration_mismatch"),
        (_selected_audio_item(3, 5, hold_mode="duration", hold_duration_sec=2), "invalid_audio_range_mode"),
        (_selected_audio_item(3, 13.01), "out_of_range"),
        (_selected_audio_item(7.7, 8.1), "manual_audio_range_out_of_bounds"),
        (_selected_audio_item(3, 3.11), "manual_audio_range_too_short"),
    ],
)
def test_selected_audio_range_invalid_edit_keeps_saved_draft(client, manual_audio_page, item, code):
    base, directory = manual_audio_page
    original = _selected_audio_item()
    saved = client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": original}]})
    assert saved.status_code == 200, saved.text
    saved_state = (directory / "annotations.json").read_bytes()
    invalid = client.patch(base, json={"expected_revision": 1, "operations": [{
        "op": "update", "annotation_id": "ann_001", "patch": {"timing": item["timing"]},
    }]})
    assert invalid.status_code == 422, invalid.text
    assert code in [issue["code"] for issue in invalid.json()["detail"]["issues"]]
    assert (directory / "annotations.json").read_bytes() == saved_state
    assert client.get(base).json()["revision"] == 1


def test_selected_audio_range_requires_playable_file(client, manual_audio_page):
    base, directory = manual_audio_page
    (directory / "voice.mp3").unlink()
    assert client.get(base).json()["audio_content_duration_sec"] is None
    response = client.patch(base, json={"expected_revision": 0, "operations": [{
        "op": "add", "item": _selected_audio_item(),
    }]})
    assert response.status_code == 422
    assert response.json()["detail"]["issues"][0]["code"] == "manual_audio_unavailable"
    assert not (directory / "annotations.json").exists()


def test_corrupt_audio_metadata_does_not_hide_existing_ink(client, manual_audio_page):
    base, directory = manual_audio_page
    saved = client.patch(base, json={"expected_revision": 0, "operations": [{
        "op": "add", "item": _selected_audio_item(),
    }]})
    assert saved.status_code == 200, saved.text
    (directory / "audio_timeline.json").write_text("{broken", encoding="utf-8")
    loaded = client.get(base)
    assert loaded.status_code == 200, loaded.text
    state = loaded.json()
    assert state["revision"] == 1 and state["audio_content_duration_sec"] is None
    assert state["items"][0]["target"]["path_strokes"] == _selected_audio_item()["target"]["path_strokes"]


def test_batch_timing_edits_reset_each_confirmed_item(client, manual_audio_page):
    base, directory = manual_audio_page
    saved = client.patch(base, json={"expected_revision": 0, "operations": [
        {"op": "add", "item": _selected_audio_item(3.0, 3.2)},
        {"op": "add", "item": _selected_audio_item(4.0, 4.2)},
    ]})
    assert saved.status_code == 200, saved.text
    confirmed = client.post(base + "/confirm", json={"expected_revision": 1})
    assert confirmed.status_code == 200, confirmed.text
    updated = client.patch(base, json={"expected_revision": 2, "operations": [
        {"op": "update", "annotation_id": "ann_001", "patch": {"timing": _selected_audio_item(3.0, 3.3)["timing"]}},
        {"op": "update", "annotation_id": "ann_002", "patch": {"timing": _selected_audio_item(4.0, 4.3)["timing"]}},
    ]})
    assert updated.status_code == 200, updated.text
    assert [item["status"]["content"] for item in updated.json()["items"]] == ["draft", "draft"]
    assert not (directory / "annotation_timeline.json").exists()


def test_confirm_requires_explicit_review_acceptance(client, project):
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations"
    _make_audio(run_root)
    client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]},
    )
    # 人为把 spatial 置为 needs_review(模拟规划器/换图结果)
    page_path = run_root / "slides" / "slide_001" / "annotations.json"
    page = json.loads(page_path.read_text(encoding="utf-8"))
    page["items"][0]["status"]["spatial"] = "needs_review"
    page_path.write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")

    # 不带 accepted_review → 422 review_required(复核检查先于构建)
    resp = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": 1})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "review_required"
    assert detail["items"][0]["reason"] == "review_required"

    # 显式接受后确认成功
    annotation_id = detail["items"][0]["annotation_id"]
    resp = client.post(
        f"{base}/slides/slide_001/confirm",
        json={"expected_revision": 1, "accepted_review": [annotation_id]},
    )
    assert resp.status_code == 200
    assert resp.json()["confirmed"] == 1


# ---------------------------------------------------------------- R4-004: 确认后编辑


def _manual_item() -> dict:
    item = json.loads(json.dumps(REGION_ITEM))
    item["target"]["path_points"] = [[120, 210], [170, 230], [240, 220], [330, 250]]
    item["timing"] = {
        "trigger_mode": "manual", "manual_start_sec": 0, "offset_sec": 0,
        "draw_duration_sec": 0.6, "hold_mode": "slide_end", "exit_duration_sec": 0.15,
    }
    return item


def _prepare_confirmed_project(client, project):
    """添加手动定时条目并确认,返回 (base, timeline_path, timeline_bytes)。"""
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations"
    client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": 0, "operations": [{"op": "add", "item": _manual_item()}]},
    )
    (run_root / "slides" / "slide_001" / "audio_timeline.json").write_text(json.dumps({
        "duration_sec": 1.0,
        "audio_content_duration_sec": 1.0,
        "segments": [{"beat_id": "slide_001_beat_001", "start": 0.0, "end": 0.9}],
    }), encoding="utf-8")
    client.put(f"{base}/settings", json={"expected_revision": 0, "enabled": True})
    confirm = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": 1})
    assert confirm.status_code == 200 and confirm.json()["timeline_built"] is True, confirm.text
    timeline_path = run_root / "slides" / "slide_001" / "annotation_timeline.json"
    assert timeline_path.is_file()
    return base, timeline_path


def test_editing_confirmed_item_resets_draft_and_invalidates_timeline(client, project):
    base, timeline_path = _prepare_confirmed_project(client, project)
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={
            "expected_revision": 2,
            "operations": [{"op": "update", "annotation_id": "ann_001", "patch": {"style": {"type": "ellipse", "color": "#00AA00", "opacity": 0.85, "width": 5, "padding": 8, "seed": 11}}}],
        },
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["status"]["content"] == "draft"
    assert item["style"]["color"] == "#00AA00"
    assert not timeline_path.is_file()


def test_same_value_save_keeps_confirmed_state(client, project):
    base, timeline_path = _prepare_confirmed_project(client, project)
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={
            "expected_revision": 2,
            "operations": [{"op": "update", "annotation_id": "ann_001", "patch": {"style": {"type": "ellipse", "color": "#F46A38", "opacity": 0.85, "width": 5, "padding": 8, "seed": 11}}}],
        },
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["status"]["content"] == "confirmed"
    assert timeline_path.is_file()


def test_same_value_anchor_save_keeps_confirmed_state(client, project):
    """编辑器 autosave 常携带未变化的 anchor;同值 anchor 不得把已确认
    条目重置为 draft 或删除时间轴(此前 anchor 分支无条件 modified)。"""
    base, timeline_path = _prepare_confirmed_project(client, project)
    # 先给区域条目挂上讲稿锚点(真实变化 → 重置 draft),再确认。
    anchor = json.loads(json.dumps(TEXT_ITEM["anchor"]))
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": 2, "operations": [
            {"op": "update", "annotation_id": "ann_001", "patch": {"anchor": anchor}}]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["status"]["content"] == "draft"
    confirm = client.post(f"{base}/slides/slide_001/confirm", json={"expected_revision": 3})
    assert confirm.status_code == 200, confirm.text
    revision = confirm.json()["revision"]

    # 同值 anchor 再保存:无修改、无重置、revision 不变。
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": revision, "operations": [
            {"op": "update", "annotation_id": "ann_001", "patch": {"anchor": json.loads(json.dumps(anchor))}}]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["items"][0]["status"]["content"] == "confirmed"
    assert body["revision"] == revision
    assert timeline_path.is_file()


def test_same_value_status_and_lock_save_is_noop(client, project):
    """同值 status.content / protection.locked 不得造成 revision 自增。"""
    base, _ = _prepare_confirmed_project(client, project)
    # 先降为 draft(真实变化),此后对 draft 条目提交同值 status/lock。
    client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": 2, "operations": [
            {"op": "update", "annotation_id": "ann_001", "patch": {"status": {"content": "draft"}}}]},
    )
    revision = client.get(f"{base}/slides/slide_001").json()["revision"]
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={"expected_revision": revision, "operations": [
            {"op": "update", "annotation_id": "ann_001", "patch": {
                "status": {"content": "draft"}, "protection": {"locked": False}}}]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["revision"] == revision, "同值 status/lock 保存必须是无操作"
    assert body["items"][0]["protection"]["modified_fields"] == ["status.content"], (
        "同值保存不得追加 modified_fields(第一次降 draft 的真实变更除外)"
    )


def test_prepare_with_malformed_audio_timeline_returns_422(client, project):
    """audio_timeline.json 结构损坏(缺 segments)必须返回结构化 422,
    而不是让 AlignmentError 穿透成裸 500。"""
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations/slides/slide_001"
    _make_audio(run_root)
    client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}]})
    # 写入损坏的时间轴:存在但缺 segments 数组。
    (run_root / "slides" / "slide_001" / "audio_timeline.json").write_text(
        json.dumps({"slide_id": "slide_001", "duration_sec": 8.0}), encoding="utf-8"
    )
    resp = client.post(base + "/prepare", json={"expected_revision": 1})
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "annotation_prepare_failed"
    assert detail["items"][0]["reason"] == "audio_timeline_invalid"



def test_lock_toggle_does_not_reset_confirmed_item(client, project):
    base, timeline_path = _prepare_confirmed_project(client, project)
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={
            "expected_revision": 2,
            "operations": [{"op": "update", "annotation_id": "ann_001", "patch": {"protection": {"locked": True}}}],
        },
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["protection"]["locked"] is True
    assert item["status"]["content"] == "confirmed"
    assert timeline_path.is_file()


def test_deleting_confirmed_item_invalidates_timeline(client, project):
    """R4-004(B2): 删除已确认条目同样删除派生 timeline,被删笔迹不得进视频。"""
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations"
    base_resp, timeline_path = _prepare_confirmed_project(client, project)
    resp = client.patch(
        f"{base}/slides/slide_001",
        json={
            "expected_revision": 2,
            "operations": [{"op": "delete", "annotation_id": "ann_001"}],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []
    assert not timeline_path.is_file()


def test_failed_prepare_does_not_confirm_draft(client, project):
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations/slides/slide_001"
    client.patch(base, json={"expected_revision":0,"operations":[{"op":"add","item":MANUAL_REGION_ITEM}]})
    response = client.post(base+"/confirm",json={"expected_revision":1})
    assert response.status_code == 422
    assert client.get(base).json()["items"][0]["status"]["content"] == "draft"
    assert not (run_root/"slides"/"slide_001"/"annotation_timeline.json").exists()


def test_prepared_build_assets_and_stale_audio_rejected(client, project):
    from PIL import Image
    import io
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations/slides/slide_001"
    _make_audio(run_root)
    client.patch(base,json={"expected_revision":0,"operations":[{"op":"add","item":MANUAL_REGION_ITEM}]})
    prepared = client.post(base+"/prepare",json={"expected_revision":1})
    assert prepared.status_code == 200, prepared.json()
    build_id = prepared.json()["build_id"]
    ink_url = f"{base}/ink/{build_id}/ann_001/0/0"
    frame = client.get(ink_url)
    assert frame.status_code == 200
    assert Image.open(io.BytesIO(frame.content)).getchannel("A").getbbox() is None
    assert client.get(base+"/scene-asset",params={"asset":"../narration_beats.json"}).status_code == 404
    assert client.get(ink_url.replace(build_id,"wrong")).status_code == 404
    assert client.get(base).json()["revision"] == 1
    (run_root/"slides"/"slide_001"/"voice.mp3").write_bytes(b"replacement audio")
    response = client.post(base+"/confirm",json={"expected_revision":1,"prepared_build_id":build_id})
    assert response.status_code == 409
    assert client.get(base).json()["items"][0]["status"]["content"] == "draft"


def test_formal_export_loader_accepts_confirmed_and_blocks_missing_ink(client, project):
    from scripts.build_remotion_props import _load_annotation_timeline_for_render, BuildError
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations"
    directory = run_root / "slides" / "slide_001"
    client.put(base+"/settings",json={"expected_revision":0,"enabled":True})
    assert _load_annotation_timeline_for_render(directory,"slide_001") is None
    _make_audio(run_root)
    client.patch(base+"/slides/slide_001",json={"expected_revision":0,"operations":[{"op":"add","item":MANUAL_REGION_ITEM}]})
    response=client.post(base+"/slides/slide_001/confirm",json={"expected_revision":1})
    assert response.status_code == 200, response.json()
    timeline=_load_annotation_timeline_for_render(directory,"slide_001")
    stroke=timeline["events"][0]["strokes"][0]
    (directory/"annotation_ink"/"ann_001"/stroke["ink"]["dir"]/"frame_001.png").unlink()
    with pytest.raises(BuildError,match="ink_asset_missing"):
        _load_annotation_timeline_for_render(directory,"slide_001")


def test_audio_regeneration_requires_manual_recalibration_before_prepare(client, project):
    from annotation_invalidation import invalidate_for_audio_change
    from types import SimpleNamespace
    project_id, run_root = project
    base = f"/api/projects/{project_id}/annotations/slides/slide_001"
    _make_audio(run_root)
    response = client.patch(base,json={"expected_revision":0,"operations":[{"op":"add","item":MANUAL_REGION_ITEM}]})
    assert response.status_code == 200
    invalidate_for_audio_change(SimpleNamespace(run_dir=run_root), "slide_001")
    page = client.get(base).json()
    assert page["items"][0]["timing"]["calibration_stale"] is True
    original_start = page["items"][0]["timing"]["manual_start_sec"]
    response = client.post(base+"/prepare",json={"expected_revision":page["revision"]})
    assert response.status_code == 422
    assert "manual_calibration_stale" in response.text
    timing = {**page["items"][0]["timing"], "draw_duration_sec":0.8}
    timing.pop("calibration_stale")  # Legacy clients must not clear the marker by omission.
    response = client.patch(base,json={"expected_revision":page["revision"],"operations":[
        {"op":"update","annotation_id":"ann_001","patch":{"timing":timing}}]})
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["items"][0]["timing"]["manual_start_sec"] == original_start
    assert page["items"][0]["timing"]["calibration_stale"] is True
    timing["calibration_stale"] = False
    response = client.patch(base,json={"expected_revision":page["revision"],"operations":[
        {"op":"update","annotation_id":"ann_001","patch":{"timing":timing}}]})
    assert response.status_code == 200, response.text
    response = client.post(base+"/prepare",json={"expected_revision":response.json()["revision"]})
    assert response.status_code == 200, response.text


def test_replaced_image_requires_explicit_retarget_before_confirmation(client, project):
    from annotation_invalidation import invalidate_for_image_change

    project_id, run_root = project
    base, timeline_path = _prepare_confirmed_project(client, project)
    slide_url = base + "/slides/slide_001"
    previous = client.get(slide_url).json()
    timeline_path.with_name("visual_draft.png").write_bytes(b"changed image")
    # Fail closed even if another input path did not run its invalidation yet.
    premature = client.post(slide_url + "/confirm", json={"expected_revision": previous["revision"]})
    assert premature.status_code == 422 and premature.json()["detail"]["code"] == "spatial_review_required"
    with SessionLocal() as db:
        invalidate_for_image_change(db.get(Project, project_id), "slide_001")
    after = client.get(slide_url).json()
    assert after["items"][0]["status"]["spatial"] == "stale"
    summary = client.get(base).json()
    assert not summary["readiness"]["can_render"]
    assert summary["readiness"]["blocking"][0]["reason"] == "stale_target"
    target = after["items"][0]["target"]
    operation = {"op": "update", "annotation_id": "ann_001", "patch": {"target": target}}
    outdated = client.patch(slide_url, json={"expected_revision": after["revision"],
                           "operations": [{**operation, "expected_image_hash": previous["image"]["hash"]}]})
    assert outdated.status_code == 422
    redrawn = client.patch(slide_url, json={"expected_revision": after["revision"],
                         "operations": [{**operation, "expected_image_hash": after["image"]["hash"]}]})
    assert redrawn.status_code == 200, redrawn.text
    updated = redrawn.json()["items"][0]
    assert updated["status"]["spatial"] == "valid" and updated["inputs"]["image_hash"] == after["image"]["hash"]
    confirmed = client.post(slide_url + "/confirm", json={"expected_revision": redrawn.json()["revision"]})
    assert confirmed.status_code == 200 and confirmed.json()["readiness"]["can_render"], confirmed.text


def test_annotation_preview_does_not_change_confirmed_audio_clock(client, project, monkeypatch):
    import mask_manifest_service
    from annotation_runtime import _annotation_prepare_playback
    from tts_artifacts import build_confirmation_payload, confirmation_path, confirmation_status

    project_id, run_root = project
    slide_dir = run_root / "slides" / "slide_001"
    base = f"/api/projects/{project_id}/annotations/slides/slide_001"
    write_json_atomic(run_root / "reveal_manifest.json", {"version": "reveal_v1"})
    write_json_atomic(slide_dir / "audio_timeline.json", {
        "audio_content_duration_sec": 6, "duration_sec": 6.1, "audio_start_sec": 0.1,
        "segments": [{"id": "slide_001_beat_001", "start": 0.35, "end": 5.9}],
    })
    write_json_atomic(slide_dir / "animation_timeline.json", {
        "events": [{"action": "show", "target": "layer", "duration": 0.8, "narration_beat_id": "slide_001_beat_001"}]
    })
    for name in ("voice.mp3", "tts_metadata.json", "subtitles.srt", "tts_text.txt"):
        (slide_dir / name).write_text("offline fixture", encoding="utf-8")
    audio_hash = hashlib.sha256((slide_dir / "voice.mp3").read_bytes()).hexdigest()
    narration_hash = hashlib.sha256((slide_dir / "narration_beats.json").read_bytes()).hexdigest()
    write_json_atomic(slide_dir / "word_alignment.json", {
        "schema_version": 1, "time_reference": "audio", "audio_hash": audio_hash, "narration_hash": narration_hash,
        "tokens": [{"beat_id": "slide_001_beat_001", "range": [0, 1], "precision": "character",
                    "source": "qwen_alignment", "start": 0.05, "end": 0.22, "text": "报"}],
    })
    write_json_atomic(confirmation_path(run_root), build_confirmation_payload(run_root, ["slide_001"], confirmation_mode="user_reviewed"))
    assert confirmation_status(run_root)["confirmed"]
    before = (slide_dir / "audio_timeline.json").read_bytes()
    builds = []
    monkeypatch.setattr(mask_manifest_service, "build_current_reveal_assets", lambda _project, *, slide_id: builds.append(slide_id))
    monkeypatch.setattr(get_annotation_service(), "_prepare_playback", _annotation_prepare_playback)
    add = client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": _manual_item()}]})
    assert add.status_code == 200, add.text
    conflict = client.post(base + "/prepare", json={"expected_revision": 0})
    assert conflict.status_code == 409 and not builds
    preview = client.post(base + "/prepare", json={"expected_revision": 1})
    assert preview.status_code == 200, preview.text
    assert builds == ["slide_001"]
    assert (slide_dir / "audio_timeline.json").read_bytes() == before
    assert preview.json()["audio_timeline"]["audio_start_sec"] == 0.1
    assert confirmation_status(run_root)["confirmed"]


def test_only_manual_annotation_keeps_confirmation_after_word_alignment_update(client, project):
    base, timeline_path = _prepare_confirmed_project(client, project)
    before = timeline_path.read_bytes()
    write_json_atomic(timeline_path.with_name("word_alignment.json"), {"schema_version": 1, "tokens": []})
    assert client.get(base).json()["readiness"]["can_render"] is True
    assert timeline_path.read_bytes() == before


def test_preview_of_older_ocr_target_returns_structured_reselection_error(client, project):
    project_id, run_root = project
    _make_audio(run_root)
    base = f"/api/projects/{project_id}/annotations/slides/slide_001"
    add = client.patch(base, json={"expected_revision": 0, "operations": [{"op": "add", "item": TEXT_ITEM}]})
    assert add.status_code == 200, add.text
    write_json_atomic(run_root / "slides" / "slide_001" / "text_layout.json", {"layout_revision": 2, "lines": []})
    prepared = client.post(base + "/prepare", json={"expected_revision": 1})
    assert prepared.status_code == 422, prepared.text
    assert prepared.json()["detail"] == {"code": "annotation_prepare_failed",
                                        "items": [{"annotation_id": "ann_001", "reason": "stale_layout"}]}
