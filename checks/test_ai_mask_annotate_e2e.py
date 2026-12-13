"""End-to-end regression for the real ``_annotate_project`` orchestration body.

历史回归背景：``checks/test_ai_mask_services.py`` 把 ``_annotate_project`` 整体
monkeypatch 掉，导致 ``ai_mask_engine.py`` 在 2026-09-26 引入的"定义前引用
``match_slide``"（NameError，ruff F821）随提交入库而所有必需验证全绿。本文件
驱动真实编排体：只注入视觉匹配边界（返回 None 走确定性回退），图片检测、
匹配、质量门禁与 Manifest 落盘全部走生产实现。
"""

import json
import logging
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import ai_mask_engine
from visual_contract_service import normalize_visual_contract


def _capabilities(logs: list) -> ai_mask_engine.AiMaskEngineDependencies:
    return ai_mask_engine.AiMaskEngineDependencies(
        get_setting=lambda key, default="": default,
        get_openai_client=lambda **_kwargs: None,
        read_style_tokens_data=lambda: {},
        step2_llm_vendor_options=lambda *_args, **_kwargs: {},
        clean_json_markdown=lambda value: value,
        is_timeout_exception=lambda _exc: False,
        write_project_log=lambda project, event, **fields: logs.append(
            (project.id, event, fields)
        ),
        logger=logging.getLogger("ai-mask-annotate-e2e"),
    )


def _build_project(run_dir: Path, *, with_slide: bool = True) -> None:
    slide_dir = run_dir / "slides" / "slide_001"
    planning_dir = run_dir / "planning"
    planning_dir.mkdir(parents=True, exist_ok=True)
    if not with_slide:
        contract = normalize_visual_contract(
            {"version": "visual_contract_v1", "slides": []}
        )
        (planning_dir / "visual_contract.json").write_text(
            json.dumps(contract, ensure_ascii=False), encoding="utf-8"
        )
        (run_dir / "reveal_manifest.json").write_text(
            json.dumps({"slides": []}, ensure_ascii=False), encoding="utf-8"
        )
        return

    slide_dir.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (96, 64), "#ffffff")
    for x in range(12, 36):
        for y in range(12, 36):
            image.putpixel((x, y), (17, 17, 17))
    image.save(slide_dir / "visual_draft.png")

    narration = "重点结论是迁移必须先验证回滚。"
    contract = normalize_visual_contract(
        {
            "version": "visual_contract_v1",
            "slides": [
                {
                    "slide_id": "slide_001",
                    "main_title": "重点结论",
                    "subtitle": "",
                    "core_message": narration,
                    "body_content": [narration],
                    "visual_groups": [
                        {
                            "id": "group_001",
                            "element_id": "group_001",
                            "role": "content_body",
                            "visible_text": narration,
                            "display_text": narration,
                            "visual_anchor": narration,
                            "narration_function": narration,
                            "reveal_order": 1,
                            "reveal_mode": "sequential",
                            "content_unit_id": "unit_001",
                            "mask_target": narration,
                            "visual_type": "text",
                        }
                    ],
                    "narration_beats": [
                        {
                            "id": "beat_001",
                            "group_id": "group_001",
                            "visible_anchor": narration,
                            "spoken_intent": narration,
                            "spoken_text": narration,
                            "content_unit_id": "unit_001",
                        }
                    ],
                }
            ],
        }
    )
    (planning_dir / "visual_contract.json").write_text(
        json.dumps(contract, ensure_ascii=False), encoding="utf-8"
    )
    manifest = {
        "slides": [
            {
                "slide_id": "slide_001",
                "groups": [
                    {
                        "id": "group_001",
                        "group_id": "group_001",
                        "role": "content_body",
                        "box": {"x": 10, "y": 10, "w": 28, "h": 28},
                    }
                ],
            }
        ]
    }
    (run_dir / "reveal_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )


def test_annotate_project_matches_scheduled_slide_and_writes_manifest(
    tmp_path,
) -> None:
    run_dir = tmp_path / "run"
    _build_project(run_dir)
    logs: list = []
    project = SimpleNamespace(id="proj-e2e", run_dir=str(run_dir))
    settings = ai_mask_engine.normalize_settings({"doclayout_enabled": False})

    result = ai_mask_engine._annotate_project(
        _capabilities(logs),
        project,
        settings,
        "methodology",
        "output",
        lambda *_args, **_kwargs: None,
        None,
    )

    assert result["success"] is True
    assert result["processed_slide_count"] == 1
    # 确定性回退必须命中先验框内的元素并至少更新一个语块。
    assert result["updated_group_count"] >= 1
    assert result["complete"] is True

    manifest = json.loads(
        (run_dir / "reveal_manifest.json").read_text(encoding="utf-8")
    )
    annotation = manifest.get("ai_mask_annotation")
    assert isinstance(annotation, dict)
    assert annotation["status"] == "completed"
    assert annotation["processed_slide_count"] == 1
    assert annotation["scope_slide_ids"] == ["slide_001"]

    slide_dir = run_dir / "slides" / "slide_001" / "auto_mask"
    auto_match = json.loads((slide_dir / "auto_match.json").read_text(encoding="utf-8"))
    assert auto_match["matches"], "prior-box fallback must produce one match"
    assert auto_match["matches"][0]["group_id"] == "group_001"


def test_annotate_project_with_no_slides_finishes_cleanly(tmp_path) -> None:
    run_dir = tmp_path / "run"
    _build_project(run_dir, with_slide=False)
    logs: list = []
    project = SimpleNamespace(id="proj-empty", run_dir=str(run_dir))
    settings = ai_mask_engine.normalize_settings({"doclayout_enabled": False})

    result = ai_mask_engine._annotate_project(
        _capabilities(logs),
        project,
        settings,
        "methodology",
        "output",
        lambda *_args, **_kwargs: None,
        None,
    )

    assert result["success"] is True
    assert result["processed_slide_count"] == 0
    assert result["complete"] is False
    manifest = json.loads(
        (run_dir / "reveal_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["ai_mask_annotation"]["quality_status"] == "failed"


def _replace_master(run_dir: Path, *, background: str) -> Path:
    from PIL import ImageDraw

    width, height = 480, 270
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        color = (
            ((5, 20, 32) if y < 54 else (14, 41, 55))
            if background == "deep"
            else (255, 255, 255)
        )
        draw.line((0, y, width, y), fill=color)
    if background == "deep":
        for x in range(20, width, 20):
            draw.line((x, 0, x, height), fill=(20, 46, 55))
        for y in range(20, height, 20):
            draw.line((0, y, width, y), fill=(20, 46, 55))
    for x in (27, 246):
        draw.rounded_rectangle((x, 92, x + 207, 218), radius=7, fill=(46, 89, 102))
        draw.rectangle((x + 12, 105, x + 50, 116), fill=(233, 244, 231))
    image_path = run_dir / "slides" / "slide_001" / "visual_draft.png"
    image.save(image_path)
    return image_path


def test_deep_grid_background_uses_whole_page_before_paid_vision(tmp_path) -> None:
    from ai_mask_component_detection import detect_elements
    from mask_background_guard import MODE
    from scripts.build_reveal_scene import compose_slide

    run_dir = tmp_path / "run"
    _build_project(run_dir)
    master = _replace_master(run_dir, background="deep")
    source_hash = master.read_bytes()
    manifest_path = run_dir / "reveal_manifest.json"
    previous = json.loads(manifest_path.read_text())
    previous["slides"][0]["groups"][0]["manual_mask"] = {
        "source": "ai_auto_mask_v3_exact_rle",
        "rle": {"encoding": "row_runs_v1", "width": 480, "height": 270, "runs": [[105, 38, 78]]},
        "strokes": [],
    }
    manifest_path.write_text(json.dumps(previous))
    calls = []
    project = SimpleNamespace(id="proj-guard", run_dir=str(run_dir))
    settings = ai_mask_engine.normalize_settings({"doclayout_enabled": False, "segmentation_device_mode": "cpu"})
    result = ai_mask_engine._annotate_project(_capabilities([]), project, settings,
        "methodology", "output", lambda *_args, **_kwargs: calls.append(1), None)

    assert result["complete"] and result["whole_page_slide_ids"] == ["slide_001"]
    assert result["updated_group_count"] == 0 and not calls
    assert result["slides"][0]["background_guard"]["edge_foreground_ratio"] > .18
    current = json.loads(manifest_path.read_text())
    slide = current["slides"][0]
    assert slide["groups"] == previous["slides"][0]["groups"]
    assert slide["mask_background_guard"]["mode"] == MODE
    compose_slide(slide, run_dir, Path(__file__).resolve().parent.parent,
                  {"width": 480, "height": 270, "background": "#FFFFFF", "subtitle_safe_y": 245})
    slide_dir = master.parent
    with Image.open(slide_dir / "assets" / "full_slide.png") as output, Image.open(master) as original:
        assert output.tobytes() == original.tobytes()
    assert json.loads((slide_dir / "animation_timeline.json").read_text())["events"] == []
    assert master.read_bytes() == source_hash
    detected = detect_elements(master, slide_dir, settings)
    assert detected["cache_hit"] and detected["background_guard"]["type"] == "background_leakage"

    white = _replace_master(run_dir, background="white")
    assert detect_elements(white, slide_dir, settings)["background_guard"] is None


def test_background_guard_preserves_manual_or_locked_overrides(tmp_path) -> None:
    from hashlib import sha256

    from mask_background_guard import MODE, applied_guard
    from mask_manifest_versions import effective_mask_slide

    run_dir = tmp_path / "run"
    _build_project(run_dir)
    master = _replace_master(run_dir, background="deep")
    manifest_path = run_dir / "reveal_manifest.json"
    previous = json.loads(manifest_path.read_text())
    group = previous["slides"][0]["groups"][0]
    group["manual_mask"] = {
        "source": "ai_auto_mask_v3_exact_rle",
        "rle": {"encoding": "row_runs_v1", "width": 480, "height": 270, "runs": [[105, 38, 78]]},
        "strokes": [],
    }
    group["review_status"] = "approved"
    manifest_path.write_text(json.dumps(previous))
    calls = []
    result = ai_mask_engine._annotate_project(_capabilities([]),
        SimpleNamespace(id="proj-guard", run_dir=str(run_dir)),
        ai_mask_engine.normalize_settings({"doclayout_enabled": False, "segmentation_device_mode": "cpu"}),
        "methodology", "output", lambda *_args, **_kwargs: calls.append(1), None)
    assert result["complete"] and result["protected_background_slide_ids"] == ["slide_001"]
    assert result["quality_status"] == "needs_review"
    assert result["whole_page_slide_ids"] == [] and not calls
    slide = json.loads(manifest_path.read_text())["slides"][0]
    assert slide["groups"] == previous["slides"][0]["groups"]
    guard = slide["mask_background_guard"]
    assert guard["mode"] == MODE and guard["disposition"] == "preserved_manual"
    assert guard["source_sha256"] == sha256(master.read_bytes()).hexdigest()
    assert applied_guard(slide, guard["source_sha256"]) is None
    initial = effective_mask_slide(slide)
    slide["groups"][0]["review_status"] = "ai_suggested"
    assert applied_guard(slide, guard["source_sha256"]) == guard
    assert applied_guard(slide, "replaced-visual-draft") is None
    assert effective_mask_slide(slide) != initial
