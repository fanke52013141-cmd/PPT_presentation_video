"""Unit tests for optional slide titles, default reveal presets, Step 3 QA retry gate, and Step 6 one-click annotation."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

import ai_mask_assignment as assignment
import creation_config_defaults
import creation_config_service
import image_workflow_service as img_wf
import one_click_orchestrator as one_click
import storyboard_planning
from canvas_profile_service import get_canvas_profile
from image_layout_service import (
    audit_generated_slide_image,
    detect_severe_step3_image_defects,
    step3_image_qa_score,
)
from project_config_runtime import (
    project_default_reveal_config,
    project_default_reveal_preset,
    project_slide_title_enabled,
)
from scripts import write_reveal_manifest_template, write_visual_prompts
from scripts.pipeline_profiles import read_pipeline_profile
from scripts.validate_visual_contract import ContractError, validate_contract


def test_creation_config_validates_slide_title_and_default_reveal() -> None:
    default_payload = creation_config_defaults.default_creation_config_payload()
    assert default_payload["slide_title"] == {"enabled": True}
    assert default_payload["mask"]["default_reveal"] == "crop_fade_up"

    handdrawn_payload = {
        "schema_version": "creation_config_v1",
        "slide_title": {"enabled": False},
        "mask": {"enabled": True, "default_reveal": "scratch_reveal"},
    }
    validated = creation_config_service.validate_payload(handdrawn_payload)
    assert validated["slide_title"] == {"enabled": False}
    assert validated["mask"]["default_reveal"] == "scratch_reveal"

    with pytest.raises(creation_config_service.CreationConfigValidationError):
        creation_config_service.validate_payload(
            {"schema_version": "creation_config_v1", "slide_title": {"enabled": "nope"}}
        )

    with pytest.raises(creation_config_service.CreationConfigValidationError):
        creation_config_service.validate_payload(
            {"schema_version": "creation_config_v1", "mask": {"default_reveal": "unknown_fx"}}
        )


def test_project_slide_title_and_default_reveal_inheritance(tmp_path: Path) -> None:
    run_dir = tmp_path / "proj"
    (run_dir / "planning").mkdir(parents=True)
    proj = SimpleNamespace(run_dir=str(run_dir))

    # Default legacy project without config keeps title enabled & crop_fade_up.
    assert project_slide_title_enabled(proj) is True
    assert project_default_reveal_preset(proj) == "crop_fade_up"

    # Creation package disables slide_title and sets scratch_reveal.
    (run_dir / "planning" / "project_config.json").write_text(
        json.dumps(
            {
                "payload": {
                    "schema_version": "creation_config_v1",
                    "slide_title": {"enabled": False},
                    "mask": {"enabled": True, "default_reveal": "scratch_reveal"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert project_slide_title_enabled(proj) is False
    assert project_default_reveal_preset(proj) == "scratch_reveal"
    reveal_cfg = project_default_reveal_config(proj)
    assert reveal_cfg["type"] == "scratch_reveal"
    assert reveal_cfg["angle"] == 100

    # Explicit project-level visual_settings.json overrides creation package.
    (run_dir / "visual_settings.json").write_text(
        json.dumps({"slide_title": {"enabled": True}, "slide_title_source": "project"}),
        encoding="utf-8",
    )
    assert project_slide_title_enabled(proj) is True


def test_step2_titleless_planning_and_contract_validation() -> None:
    script_plan = {
        "title": "手绘白板科普",
        "slides": [
            {
                "slide_id": "slide_001",
                "slide_title": "第一页后台页名",
                "narration": "先看左边的小灯泡，再看右边的电池。",
            }
        ],
    }
    user_prompt = storyboard_planning.build_step2_visual_user_prompt(
        script_plan,
        canvas_profile="16:9",
        title_enabled=False,
    )
    assert "<TitleDisplayMode>disabled</TitleDisplayMode>" in user_prompt

    raw_visual_plan = {
        "slides": [
            {
                "slide_id": "slide_001",
                "visual_elements": [
                    {
                        "element_id": "el_001",
                        "role": "body",
                        "visual_type": "picture",
                        "visual_description": "手绘简笔画小灯泡，标注“小灯泡”。",
                        "narration": "先看左边的小灯泡，",
                    },
                    {
                        "element_id": "el_002",
                        "role": "body",
                        "visual_type": "picture",
                        "visual_description": "手绘简笔画电池，标注“电池”。",
                        "narration": "再看右边的电池。",
                    },
                ],
            }
        ]
    }
    normalized = storyboard_planning.normalize_slide_visual_plan(
        raw_visual_plan,
        script_plan,
        require_title=False,
    )
    assert len(normalized["slides"][0]["visual_elements"]) == 2
    assert all(el["role"] == "body" for el in normalized["slides"][0]["visual_elements"])

    # In require_title=True mode, the same titleless plan must still be rejected.
    with pytest.raises(storyboard_planning.PlanningError):
        storyboard_planning.normalize_slide_visual_plan(
            raw_visual_plan,
            script_plan,
            require_title=True,
        )

    contract = storyboard_planning.compose_visual_contract_from_plans(
        script_plan,
        normalized,
        "proj_whiteboard",
        "手绘白板科普",
        title_enabled=False,
    )
    assert contract["presentation_policy"]["title_policy"] == "disabled"
    assert contract["slides"][0]["show_title"] is False
    assert contract["slides"][0]["main_title"] == "第一页后台页名"
    assert validate_contract(contract, 1, 10, read_pipeline_profile()) == 1

    # Adding a stray title group when title_policy=disabled fails contract validation.
    bad_contract = json.loads(json.dumps(contract))
    bad_contract["slides"][0]["visual_groups"][0]["role"] = "title"
    with pytest.raises(ContractError, match="Expected zero title visual groups"):
        validate_contract(bad_contract, 1, 10, read_pipeline_profile())


def test_step3_titleless_input_rules_and_qa_defect_detection(tmp_path: Path) -> None:
    titleless_slide = {
        "slide_id": "slide_001",
        "main_title": "仅作后台页名",
        "show_title": False,
        "visual_groups": [
            {"id": "slide_001_el_001", "role": "content_body", "visual_type": "picture", "visual_anchor": "手绘齿轮"},
            {"id": "slide_001_el_002", "role": "content_body", "visual_type": "picture", "visual_anchor": "手绘杠杆"},
        ],
    }
    payload = img_wf.step3_slide_input_payload(titleless_slide)
    assert "main_title" not in payload
    assert payload == write_visual_prompts.compact_visual_input(titleless_slide)

    prompt = img_wf.compose_step3_single_slide_prompt("手绘风格", titleless_slide, canvas_profile="16:9")
    assert "仅作后台页名" not in prompt
    assert "无标题开放画布" in prompt
    assert "y=60..930" in prompt

    # Titleless QA skips title_isolation_white_ratio and flags severe defects cleanly.
    canvas_p = get_canvas_profile("9:16")
    collapsed = Image.new("RGB", (1080, 1920), (255, 255, 255))
    ImageDraw.Draw(collapsed).rectangle((100, 800, 980, 1100), fill=(30, 30, 30))
    collapsed_path = tmp_path / "collapsed.png"
    collapsed.save(collapsed_path)
    audit = audit_generated_slide_image(collapsed_path, canvas_p, subtitles_enabled=False, title_enabled=False)
    assert audit["title_isolation_white_ratio"] is None
    defects = detect_severe_step3_image_defects(audit, subtitles_enabled=False, is_portrait=True)
    assert any(d.startswith("portrait_vertical_collapse") for d in defects)
    assert step3_image_qa_score(audit, subtitles_enabled=False, is_portrait=True) < 3.0


def test_step4_titleless_slide_keeps_top_elements_dynamic_and_applies_scratch_reveal(tmp_path: Path) -> None:
    def _el(eid: str, x: int, y: int, w: int, h: int) -> dict:
        return {
            "element_id": eid,
            "bbox": {"x": x, "y": y, "w": w, "h": h},
            "raw_bbox": {"x": x, "y": y, "w": w, "h": h},
            "center": {"x": x + w / 2, "y": y + h / 2},
            "area": w * h,
            "mask_rle": {
                "encoding": "row_runs_v1",
                "width": 1920,
                "height": 1080,
                "runs": [[row, x, x + w] for row in range(y, y + h)],
            },
        }

    # Element placed directly inside historical title zone (y=60..140 on 1920x1080)!
    elements_payload = {
        "canvas": {"width": 1920, "height": 1080},
        "elements": [_el("top_sketch", 200, 60, 420, 120), _el("mid_sketch", 1100, 380, 420, 260)],
        "residual_elements": [],
    }
    slide = {
        "slide_id": "slide_001",
        "main_title": "后台页名",
        "show_title": False,
        "visual_groups": [
            {"id": "g1", "role": "content_body", "visual_anchor": "上方手绘元素"},
            {"id": "g2", "role": "content_body", "visual_anchor": "右侧手绘元素"},
        ],
        "narration_beats": [
            {"id": "b1", "group_id": "g1", "spoken_text": "第一句"},
            {"id": "b2", "group_id": "g2", "spoken_text": "第二句"},
        ],
    }
    raw_match = {
        "matches": [
            {"group_id": "g1", "element_ids": ["top_sketch"], "confidence": 0.96},
            {"group_id": "g2", "element_ids": ["mid_sketch"], "confidence": 0.96},
        ],
        "unmatched_groups": [],
    }
    regions = {"main_title": {"x": 110, "y": 55, "w": 1600, "h": 86}, "subtitle": {"x": 110, "y": 145, "w": 1600, "h": 55}}
    consolidated = assignment._consolidate_title_regions(raw_match, elements_payload, slide, regions, title_enabled=False)
    assert consolidated["title_region_policy"] == "no_title_region"
    assert not consolidated.get("static_element_ids")

    completed = assignment._complete_component_coverage(
        consolidated,
        elements_payload,
        slide,
        subtitles_enabled=True,
        has_title_region=False,
    )
    assert completed["semantic_quality"]["blocking_errors"] == []
    assert completed["semantic_quality"]["passed"] is True
    assert completed["quality"]["passed"] is True

    # Manifest template inherits mask.default_reveal = scratch_reveal from project_config.json.
    run_dir = tmp_path / "wb_run"
    (run_dir / "planning").mkdir(parents=True)
    (run_dir / "planning" / "project_config.json").write_text(
        json.dumps({"payload": {"mask": {"enabled": True, "default_reveal": "scratch_reveal"}}}),
        encoding="utf-8",
    )
    contract = {"version": "visual_contract_v1", "slides": [slide]}
    manifest = write_reveal_manifest_template.build_manifest(contract, run_dir)
    assert manifest["animation_defaults"]["reveal"]["type"] == "scratch_reveal"
    assert all(g["reveal"]["type"] == "scratch_reveal" for g in manifest["slides"][0]["groups"])


def test_one_click_annotation_stage_opt_in_and_opt_out(monkeypatch) -> None:
    proj = SimpleNamespace(id="p1")
    monkeypatch.setattr(one_click, "get_config_value", lambda *_args: False)
    assert one_click._should_annotate_handdrawn_markup(proj) is False
    monkeypatch.setattr(one_click, "get_config_value", lambda *_args: True)
    assert one_click._should_annotate_handdrawn_markup(proj) is True

    calls: list[tuple[str, object]] = []

    class _FakeAnnotationService:
        def get_summary(self, _db, _pid):
            return {"settings": {"revision": 0, "enabled": False, "decision": "none"}}

        def update_settings(self, _db, _pid, payload):
            calls.append(("update_settings", payload))
            return {"revision": 1, "enabled": payload["enabled"], "decision": payload.get("decision", "none")}

        def submit_job(self, _db, _pid, payload):
            calls.append(("submit_job", payload["operation"]))
            return {"job_id": f"job_{payload['operation']}"}

        def get_job(self, _db, _pid, job_id):
            return {"job_id": job_id, "job_type": job_id, "status": "succeeded", "result": {"slides": [
                {"slide_id": sid, "status": "cached" if job_id == "job_detect_text" else "planned", "added": 1}
                for sid in ("slide_001", "slide_002")
            ]}}

        def get_slide(self, _db, _pid, sid):
            items = [{"status": {"content": "draft"}}] if ("submit_job", "plan") in calls else []
            return {"slide_id": sid, "revision": 2, "items": items}

        def confirm_slide(self, _db, _pid, sid, payload):
            calls.append(("confirm_slide", (sid, payload["expected_revision"])))
            return {"confirmed": True}

    import annotation_service

    monkeypatch.setattr(annotation_service, "get_annotation_service", lambda: _FakeAnnotationService())

    # Opt-out records explicit no_annotations skip decision and skips OCR/plan.
    msg_off = one_click._run_auto_annotation_stage(proj, None, "p1", ["slide_001"], enabled=False)
    assert "跳过" in msg_off
    assert calls == [("update_settings", {"expected_revision": 0, "enabled": False, "decision": "no_annotations"})]

    # Without an unresolved anchor, confirmation needs no alignment job.
    calls.clear()
    msg_on = one_click._run_auto_annotation_stage(proj, None, "p1", ["slide_001", "slide_002"], enabled=True)
    assert "2/2" in msg_on
    assert calls == [
        ("update_settings", {"expected_revision": 0, "enabled": True, "decision": "none"}),
        ("submit_job", "detect_text"),
        ("submit_job", "plan"),
        ("confirm_slide", ("slide_001", 2)),
        ("confirm_slide", ("slide_002", 2)),
    ]


def test_step2a_balance_audit_and_pacing_prompt() -> None:
    prompt_portrait = storyboard_planning.build_step2_script_user_prompt(
        project_title="测试",
        article_content="正文内容",
        generation_requirement="",
        target_duration_sec=120,
        canvas_profile={"orientation": "portrait"},
    )
    assert "<PacingConstraint>" in prompt_portrait
    assert "9:16 竖屏" in prompt_portrait
    assert "参考页数范围" in prompt_portrait

    balanced = {
        "title": "测试",
        "slides": [
            {"slide_id": "slide_001", "slide_title": "页1", "narration": "这是一段五十多字的正常口播旁白，节奏平稳，信息量适中，方便后续拆成两到三个清晰画面元素来呈现。"},
            {"slide_id": "slide_002", "slide_title": "页2", "narration": "第二页同样保持在五十多字左右的合理区间，核心概念单一明确，既不会一闪而过也不会把页面塞太满。"},
            {"slide_id": "slide_003", "slide_title": "页3", "narration": "第三页总结落地方法，用清晰自然的口语收尾，让观众听完就能记住关键结论并直接应用到实际工作里。"},
        ],
    }
    ok_audit = storyboard_planning.audit_slide_script_balance(balanced, canvas_profile={"orientation": "landscape"})
    assert ok_audit["passed"] is True
    assert ok_audit["penalty_score"] == 0.0

    imbalanced = {
        "title": "测试",
        "slides": [
            {"slide_id": "slide_001", "slide_title": "超长页", "narration": "字" * 160},
            {"slide_id": "slide_002", "slide_title": "过短页", "narration": "太短了"},
            {"slide_id": "slide_003", "slide_title": "正常页", "narration": "字" * 55},
        ],
    }
    bad_audit = storyboard_planning.audit_slide_script_balance(imbalanced, canvas_profile={"orientation": "landscape"})
    assert bad_audit["passed"] is False
    issue_types = {item["type"] for item in bad_audit["issues"]}
    assert "slide_too_long" in issue_types
    assert "slide_too_short" in issue_types
    assert "slide_length_imbalanced" in issue_types
    repair_prompt = storyboard_planning.build_step2_script_repair_user_prompt(
        project_title="测试",
        article_content="正文内容",
        generation_requirement="",
        previous_script_plan=imbalanced,
        audit_result=bad_audit,
    )
    assert "<BalanceAuditIssues>" in repair_prompt
    assert "slide_001" in repair_prompt


def test_step3_ocr_text_fidelity_audit_and_qa_score() -> None:
    import image_layout_service

    slide = {
        "slide_id": "slide_001",
        "main_title": "番茄工作法核心三步",
        "visual_groups": [
            {"id": "g1", "role": "content_body", "visual_type": "text", "visual_anchor": "专注二十五分钟"},
            {"id": "g2", "role": "content_body", "visual_type": "text", "visual_anchor": "短休五分钟"},
        ],
    }
    good_ocr = [
        SimpleNamespace(text="番茄工作法核心三步"),
        SimpleNamespace(text="专注二十五分钟"),
        SimpleNamespace(text="短休五分钟"),
    ]
    good = image_layout_service.audit_step3_ocr_text_fidelity(good_ocr, slide, title_enabled=True)
    assert good["checked"] is True
    assert good["severe_defect"] is False
    assert good["avg_ratio"] == 1.0

    bad_title_ocr = [
        SimpleNamespace(text="乱码标题XXXX"),
        SimpleNamespace(text="专注二十五分钟"),
    ]
    bad = image_layout_service.audit_step3_ocr_text_fidelity(bad_title_ocr, slide, title_enabled=True)
    assert bad["severe_defect"] is True
    assert str(bad["defect_code"]).startswith("ocr_title_garbled_or_missing")

    # Titleless slide ignores main_title and only audits body text anchors.
    titleless_ok = image_layout_service.audit_step3_ocr_text_fidelity(
        [SimpleNamespace(text="专注二十五分钟"), SimpleNamespace(text="短休五分钟")],
        slide,
        title_enabled=False,
    )
    assert titleless_ok["severe_defect"] is False
    assert titleless_ok["title_ratio"] is None

    s_good = image_layout_service.step3_image_qa_score({"border_pure_white_ratio": 1.0, "ocr_text_avg_ratio": 1.0})
    s_bad = image_layout_service.step3_image_qa_score({"border_pure_white_ratio": 1.0, "ocr_text_avg_ratio": 0.4})
    assert s_good > s_bad


def test_audio_fx_synth_and_remotion_audio_mix_props(tmp_path: Path) -> None:
    import wave
    from scripts import audio_fx_synth, build_remotion_props

    scratch_wav = audio_fx_synth.synthesize_scratch_sfx_wav(tmp_path / "scratch.wav")
    pen_wav = audio_fx_synth.synthesize_pen_stroke_sfx_wav(tmp_path / "pen.wav")
    for wav_path in (scratch_wav, pen_wav):
        assert wav_path.is_file() and wav_path.stat().st_size > 1000
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getnframes() > 0

    run_dir = tmp_path / "run_mix"
    (run_dir / "planning").mkdir(parents=True)
    public_dir = tmp_path / "public"
    store = build_remotion_props.RuntimeAssetStore(public_dir=public_dir, run_id="run_mix")

    # Without annotations, scratch-pen animation and SFX stay silent; no sine-wave BGM.
    slides_no_ann = [
        {
            "slide_id": "slide_001",
            "animation_timeline": {"events": [{"action": "scratch_reveal", "at": 0.5, "duration": 1.8}]},
        }
    ]
    default_mix = build_remotion_props.prepare_audio_mix_assets(run_dir, slides_no_ann, store)
    assert default_mix["bgm_enabled"] is False
    assert default_mix["scratch_pen_enabled"] is False
    assert "scratch_sfx_asset" not in default_mix
    assert "bgm_asset" not in default_mix

    # With annotations enabled, paper-stroke SFX & scratch-pen activate automatically;
    # BGM only activates if a real bgm_path audio file is provided.
    slides_with_ann = [
        {
            "slide_id": "slide_001",
            "animation_timeline": {"events": [{"action": "scratch_reveal", "at": 0.5, "duration": 1.8}]},
            "annotation_timeline": {"events": [{"annotation_id": "a1", "start_sec": 1.2, "draw_end_sec": 1.7}]},
        }
    ]
    mix = build_remotion_props.prepare_audio_mix_assets(run_dir, slides_with_ann, store)
    assert mix["sfx_enabled"] is True
    assert mix["bgm_enabled"] is False
    assert mix["scratch_pen_enabled"] is True
    assert mix["transition_type"] == "crossfade"
    assert (public_dir / mix["scratch_sfx_asset"]).is_file()
    assert (public_dir / mix["pen_sfx_asset"]).is_file()
    assert "bgm_asset" not in mix


def test_step4_zero_overlap_arbitration_and_default_reveal_inheritance() -> None:
    import ai_mask_assignment as assignment
    import ai_mask_manifest_apply as apply_mod

    # Two elements whose RLE pixels overlap heavily on rows 200..260, x=200..320.
    el1 = {
        "element_id": "el_a",
        "bbox": {"x": 100, "y": 200, "w": 220, "h": 120},
        "raw_bbox": {"x": 100, "y": 200, "w": 220, "h": 120},
        "mask_rle": {"encoding": "row_runs_v1", "width": 1920, "height": 1080, "runs": [[y, 100, 320] for y in range(200, 320)]},
        "mask_pixel_count": 220 * 120,
        "area": 220 * 120,
    }
    el2 = {
        "element_id": "el_b",
        "bbox": {"x": 200, "y": 200, "w": 300, "h": 120},
        "raw_bbox": {"x": 200, "y": 200, "w": 300, "h": 120},
        "mask_rle": {"encoding": "row_runs_v1", "width": 1920, "height": 1080, "runs": [[y, 200, 500] for y in range(200, 320)]},
        "mask_pixel_count": 300 * 120,
        "area": 300 * 120,
    }
    elements_payload = {
        "canvas": {"width": 1920, "height": 1080, "subtitle_safe_y": 930},
        "elements": [el1, el2],
        "residual_elements": [],
    }
    slide = {
        "slide_id": "slide_001",
        "show_title": False,
        "visual_groups": [
            {"id": "g1", "role": "content_body", "visual_anchor": "左图"},
            {"id": "g2", "role": "content_body", "visual_anchor": "右图"},
        ],
        "narration_beats": [
            {"id": "b1", "group_id": "g1", "spoken_text": "第一句"},
            {"id": "b2", "group_id": "g2", "spoken_text": "第二句"},
        ],
    }
    match_payload = {
        "matches": [
            {"group_id": "g1", "element_ids": ["el_a"], "confidence": 0.95},
            {"group_id": "g2", "element_ids": ["el_b"], "confidence": 0.95},
        ],
        "unmatched_groups": [],
        "title_region_policy": "no_title_region",
    }
    completed = assignment._complete_component_coverage(
        match_payload, elements_payload, slide, subtitles_enabled=True, has_title_region=False
    )
    assert completed["quality"]["overlap_pixel_count"] == 0
    assert completed["quality"]["exclusive_component_ownership"] is True
    assert completed["quality"]["pixel_contract_passed"] is True

    # Default reveal inheritance preserves scratch_reveal from manifest defaults.
    grp: dict = {"id": "g1"}
    apply_mod._migrate_legacy_default_reveal(grp, default_reveal={"type": "scratch_reveal", "duration": 1.8})
    assert grp["reveal"]["type"] == "scratch_reveal"
    assert grp["reveal"]["duration"] == 1.8


def test_step3_auto_style_anchor_and_ocr_cache_reuse(tmp_path: Path) -> None:
    import hashlib
    from PIL import Image
    import image_workflow_service as img_wf
    from annotation_ocr_baidu import BaiduOcrChar, BaiduOcrEngineConfig, BaiduOcrLine, BaiduOcrResult
    from annotation_text_layout import TextLayoutBuilder, TextLayoutDependencies
    from pipeline_lifecycle import read_json_file, write_json_atomic

    run_dir = tmp_path / "proj_anchor"
    (run_dir / "planning").mkdir(parents=True)
    (run_dir / "slides" / "slide_001").mkdir(parents=True)
    (run_dir / "slides" / "slide_002").mkdir(parents=True)
    (run_dir / "planning" / "visual_contract.json").write_text(
        json.dumps({"slides": [{"slide_id": "slide_001"}, {"slide_id": "slide_002"}]}),
        encoding="utf-8",
    )
    s1_img = run_dir / "slides" / "slide_001" / "visual_draft.png"
    # Create a non-trivial PNG (>1KB)
    im = Image.new("RGB", (640, 360), (255, 255, 255))
    for x in range(100, 500):
        im.putpixel((x, 180), (20, 40, 80))
    im.save(s1_img)
    proj = SimpleNamespace(id="p_anchor", run_dir=str(run_dir))

    assert img_wf._auto_slide1_style_anchor_path(proj, "slide_001") is None
    assert img_wf._auto_slide1_style_anchor_path(proj, "slide_002") == str(s1_img)

    # Seed Step 6 text_layout.json from Step 3 OCR result and verify 0-call cache hit.
    ocr_cfg = BaiduOcrEngineConfig(api_key="test-key", recognize_granularity="small")
    ocr_res = BaiduOcrResult(
        lines=(BaiduOcrLine(text="番茄工作法", left=10, top=10, width=100, height=30, chars=(BaiduOcrChar("番", 10, 10, 20, 30),)),),
        direction=0,
        log_id=1,
        granularity="char",
    )
    img_bytes = s1_img.read_bytes()
    assert img_wf._seed_step6_text_layout_cache(proj, "slide_001", str(s1_img), ocr_res, ocr_cfg, img_bytes) is True

    builder = TextLayoutBuilder(
        TextLayoutDependencies(
            write_json_atomic=write_json_atomic,
            read_json_file=read_json_file,
            ocr_config_provider=lambda: BaiduOcrEngineConfig(api_key="test-key", recognize_granularity="small"),
        )
    )
    calls = []
    layout, detected = builder.get_or_detect(
        str(run_dir),
        "slide_001",
        img_bytes,
        hashlib.sha256(img_bytes).hexdigest(),
        (640, 360),
        recognize=lambda _b, _c: calls.append(1) or ocr_res,
    )
    assert detected is False
    assert calls == []
    assert layout["lines"][0]["text"] == "番茄工作法"


def test_built_in_creation_presets_are_valid() -> None:
    import creation_config_defaults
    import creation_config_service

    presets = creation_config_defaults.built_in_creation_presets()
    assert {
        "standard_ppt",
        "whiteboard_handdrawn",
        "handdrawn_science",
        "modern_infographic",
    }.issubset(presets)
    assert presets["standard_ppt"]["payload"]["layout"] == {"mode": "classic_ppt", "density": "standard"}
    assert presets["standard_ppt"]["payload"]["slide_title"]["enabled"] is True
    assert presets["whiteboard_handdrawn"]["payload"]["layout"] == {"mode": "open_canvas", "density": "standard"}
    assert presets["whiteboard_handdrawn"]["payload"]["slide_title"]["enabled"] is False
    assert presets["whiteboard_handdrawn"]["payload"]["mask"]["default_reveal"] == "scratch_reveal"
    assert presets["whiteboard_handdrawn"]["payload"]["audio_mix"]["scratch_pen_enabled"] is True
    assert presets["handdrawn_science"]["payload"]["layout"] == {"mode": "open_canvas", "density": "standard"}
    assert presets["handdrawn_science"]["payload"]["slide_title"]["enabled"] is False
    assert presets["handdrawn_science"]["payload"]["image_style"]["template_id"] == "handdrawn_science"
    assert presets["handdrawn_science"]["payload"]["automation"]["ai_mask_annotation"] is True
    assert presets["handdrawn_science"]["payload"]["automation"]["annotation_annotation"] is True
    assert presets["modern_infographic"]["payload"]["layout"] == {"mode": "open_canvas", "density": "standard"}
    assert presets["modern_infographic"]["payload"]["slide_title"]["enabled"] is False
    assert presets["modern_infographic"]["payload"]["image_style"]["template_id"] == "science_fresh"
    for entry in presets.values():
        validated = creation_config_service.validate_payload(entry["payload"])
        assert isinstance(validated, dict)


def test_layout_mode_validation_and_runtime_precedence(tmp_path: Path) -> None:
    from project_config_runtime import project_layout_mode

    default_payload = creation_config_defaults.default_creation_config_payload()
    assert default_payload["layout"] == {"mode": "classic_ppt", "density": "standard"}
    assert creation_config_service.validate_payload(
        {"schema_version": "creation_config_v1", "layout": {"mode": "open_canvas"}}
    )["layout"] == {"mode": "open_canvas", "density": "standard"}
    assert creation_config_service.validate_payload(
        {"schema_version": "creation_config_v1", "layout": {"mode": "open_canvas", "density": "dense"}}
    )["layout"] == {"mode": "open_canvas", "density": "dense"}

    with pytest.raises(creation_config_service.CreationConfigValidationError):
        creation_config_service.validate_payload(
            {"schema_version": "creation_config_v1", "layout": {"mode": "unknown_mode"}}
        )

    run_dir = tmp_path / "layout_proj"
    (run_dir / "planning").mkdir(parents=True)
    proj = SimpleNamespace(run_dir=str(run_dir))

    # 1. Legacy project with no config defaults to classic_ppt.
    assert project_layout_mode(proj) == "classic_ppt"

    # 2. Legacy untitled project without explicit layout.mode infers open_canvas.
    (run_dir / "planning" / "project_config.json").write_text(
        json.dumps(
            {
                "payload": {
                    "schema_version": "creation_config_v1",
                    "slide_title": {"enabled": False},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert project_layout_mode(proj) == "open_canvas"

    # 3. Explicit creation package layout.mode takes precedence over slide_title=False.
    (run_dir / "planning" / "project_config.json").write_text(
        json.dumps(
            {
                "payload": {
                    "schema_version": "creation_config_v1",
                    "slide_title": {"enabled": False},
                    "layout": {"mode": "classic_ppt"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert project_layout_mode(proj) == "classic_ppt"

    # 4. Project-level visual_settings.json override beats creation package.
    (run_dir / "visual_settings.json").write_text(
        json.dumps({"layout": {"mode": "open_canvas"}, "layout_source": "project"}),
        encoding="utf-8",
    )
    assert project_layout_mode(proj) == "open_canvas"

