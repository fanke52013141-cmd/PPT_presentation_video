from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.pipeline_profiles import read_pipeline_profile
from scripts.validate_visual_contract import ContractError, validate_contract
import server


def make_contract(body_count: int = 1, *, body_has_narration: bool = True) -> dict:
    groups = [
        {
            "id": "title",
            "role": "title",
            "visible_text": "标题",
            "visual_anchor": "标题",
            "narration_function": "点题",
            "content_unit_id": "title_unit",
            "mask_target": "标题",
        }
    ]
    beats = [
        {
            "id": "title_beat",
            "group_id": "title",
            "content_unit_id": "title_unit",
            "visible_anchor": "标题",
            "spoken_intent": "点题",
            "spoken_text": "先看标题。",
        }
    ]
    for index in range(1, body_count + 1):
        group_id = f"body_{index}"
        unit_id = f"body_unit_{index}"
        groups.append(
            {
                "id": group_id,
                "role": "content_body",
                "visible_text": f"正文{index}",
                "visual_anchor": f"正文视觉{index}",
                "narration_function": f"解释正文{index}",
                "content_unit_id": unit_id,
                "mask_target": f"正文视觉岛{index}",
            }
        )
        if body_has_narration:
            beats.append(
                {
                    "id": f"body_beat_{index}",
                    "group_id": group_id,
                    "content_unit_id": unit_id,
                    "visible_anchor": f"正文{index}",
                    "spoken_intent": "解释正文",
                    "spoken_text": "这里讲解正文。",
                }
            )
    return {
        "version": "visual_contract_v1",
        "presentation_policy": {
            "subtitle_policy": "no_slides_have_subtitle",
            "visual_narration_mapping": "one_visual_element_to_one_narration_beat_v1",
        },
        "slides": [
            {
                "slide_id": "slide_001",
                "main_title": "标题",
                "visual_groups": groups,
                "narration_beats": beats,
            }
        ],
    }


def test_one_semantic_body_group_is_valid() -> None:
    assert validate_contract(make_contract(), 1, 10, read_pipeline_profile()) == 1


def test_one_group_cannot_describe_multiple_independent_visual_islands() -> None:
    contract = make_contract()
    contract["slides"][0]["visual_groups"][1]["visual_anchor"] = (
        "页面纵向排列四个独立的条件卡片，每张卡片表达不同约束。"
    )
    with pytest.raises(ContractError, match="describes multiple independent visual islands"):
        validate_contract(contract, 1, 10, read_pipeline_profile())


def test_unified_continuous_structure_remains_valid() -> None:
    contract = make_contract()
    contract["slides"][0]["visual_groups"][1]["visual_anchor"] = (
        "一个统一连续结构，在同一连续外框内排列四个步骤节点并整体 Reveal。"
    )
    assert validate_contract(contract, 1, 10, read_pipeline_profile()) == 1


def test_together_reveal_mode_allows_multiple_independent_islands() -> None:
    contract = make_contract()
    group = contract["slides"][0]["visual_groups"][1]
    group["visual_anchor"] = "页面横向排列三个独立的场景卡片，分别展示输入、处理和输出。"
    group["reveal_mode"] = "together"
    assert validate_contract(contract, 1, 10, read_pipeline_profile()) == 1


def test_mask_disabled_validation_can_allow_combined_groups() -> None:
    contract = make_contract()
    contract["slides"][0]["visual_groups"][1]["visual_anchor"] = (
        "页面纵向排列四个独立的条件卡片，每张卡片表达不同约束。"
    )
    assert validate_contract(
        contract,
        1,
        10,
        read_pipeline_profile(),
        enforce_reveal_atomicity=False,
    ) == 1


def test_zero_body_groups_remains_invalid() -> None:
    with pytest.raises(ContractError, match="Expected at least 1 revealable visual group"):
        validate_contract(make_contract(body_count=0), 1, 10, read_pipeline_profile())


def test_title_only_narration_binding_is_invalid() -> None:
    with pytest.raises(ContractError, match="must have exactly one non-empty narration beat"):
        validate_contract(make_contract(body_has_narration=False), 1, 10, read_pipeline_profile())


def test_seven_groups_pass_without_an_arbitrary_common_range_warning(capsys: pytest.CaptureFixture[str]) -> None:
    contract = make_contract(body_count=7)
    assert validate_contract(contract, 1, 10, read_pipeline_profile()) == 1
    stderr = capsys.readouterr().err
    assert "common range" not in stderr
    assert "density guide" not in stderr


def test_more_than_density_guide_warns_but_remains_valid(capsys: pytest.CaptureFixture[str]) -> None:
    contract = deepcopy(make_contract(body_count=11))
    assert validate_contract(contract, 1, 10, read_pipeline_profile()) == 1
    assert "exceeds the configured density guide of 10" in capsys.readouterr().err


def test_step2_prompt_compatibility_detects_legacy_field_dependencies() -> None:
    assert server.step2_script_prompt_uses_legacy_contract(
        "body_points 必须包含屏幕要点；讲解分段要求如下"
    )
    assert server.step2_visual_prompt_uses_legacy_contract(
        "narration_segments[] 是视觉元素绑定口播的唯一依据；第 i 个 body_point 对应 seg_(i+1)"
    )
    defaults = server.default_step2_prompts()
    assert server.step2_prompt_compatibility(defaults) == {
        "contract_version": "step2_narration_visual_v5_speech_atomic",
        "script_prompt_legacy": False,
        "visual_prompt_legacy": False,
        "compatible": True,
    }


def test_atomicity_catches_left_right_and_parallel_card_collapses() -> None:
    contract_lr = make_contract()
    contract_lr["slides"][0]["visual_groups"][1]["visual_anchor"] = (
        "左右分两组对比展示：左侧为中文示例，右侧为英文示例。"
    )
    with pytest.raises(ContractError, match="describes multiple independent visual islands"):
        validate_contract(contract_lr, 1, 10, read_pipeline_profile())

    contract_cards = make_contract()
    contract_cards["slides"][0]["visual_groups"][1]["visual_anchor"] = (
        "三个并列场景卡片：第一张为计算机网络，第二张为区块链，第三张为英文本义。"
    )
    with pytest.raises(ContractError, match="describes multiple independent visual islands"):
        validate_contract(contract_cards, 1, 10, read_pipeline_profile())


def test_step3_production_rules_enforce_title_isolation_and_island_gap() -> None:
    from image_workflow_service import step3_non_overridable_rules_prompt

    landscape_rules = step3_non_overridable_rules_prompt("16:9")
    assert "y=210..235" in landscape_rules
    assert "纯白水平隔离带" in landscape_rules
    assert "body_elements" in landscape_rules and "60px" in landscape_rules
    assert "箭头外轮廓止步" in landscape_rules
    assert "经典 PPT 结构规范" in landscape_rules
    open_rules = step3_non_overridable_rules_prompt("16:9", title_enabled=False, layout_mode="open_canvas")
    assert "开放画布信息图规范" in open_rules

    portrait_rules = step3_non_overridable_rules_prompt("9:16")
    assert "y=170..180" in portrait_rules
    assert "纯白水平隔离带" in portrait_rules
    assert "暖白" in portrait_rules
    assert "70%" in portrait_rules


def test_atomicity_catches_upper_lower_visual_islands_and_portrait_canvas_hint() -> None:
    import storyboard_planning

    contract_ul = make_contract()
    contract_ul["slides"][0]["visual_groups"][1]["visual_anchor"] = (
        "上方是“踩坑”视觉岛：多个品牌各自孤立，标注“不能统一控制”。下方是“正确做法”视觉岛：一个统一生态图标居中连接设备。"
    )
    with pytest.raises(ContractError, match="describes multiple independent visual islands"):
        validate_contract(contract_ul, 1, 10, read_pipeline_profile())

    script_plan = {
        "slides": [
            {"slide_id": "slide_001", "slide_title": "标题", "narration": "第一句。第二句。"}
        ]
    }
    landscape_user = storyboard_planning.build_step2_visual_user_prompt(script_plan, canvas_profile="16:9")
    portrait_user = storyboard_planning.build_step2_visual_user_prompt(script_plan, canvas_profile="9:16")
    assert "<CanvasLayoutHint>" not in landscape_user
    assert "<CanvasLayoutHint>" in portrait_user
    assert "9:16 竖屏" in portrait_user


def test_step3_prompt_migration_layout_skeleton_and_image_audit(tmp_path) -> None:
    from types import SimpleNamespace
    from PIL import Image
    import image_workflow_service as image_workflow
    from image_layout_service import audit_generated_slide_image
    from canvas_profile_service import get_canvas_profile
    from pipeline_lifecycle import write_json_atomic

    # 1. Legacy Step 3 v3 system prompt migrates to v4 while custom text stays intact.
    proj_dir = tmp_path / "proj"
    (proj_dir / "planning").mkdir(parents=True)
    proj = SimpleNamespace(run_dir=str(proj_dir))
    legacy_v3 = (
        "<ContractVersion>step3_image_v3_editable_creative_direction</ContractVersion>\n\n"
        "<Purpose>Generate one coherent, teaching-ready visual for the current Slide from its content, composition requirements, and selected style references.</Purpose>\n\n"
        "# 图片生成创作指引\n\n## 目的\n\n"
        "你是一名擅长信息可视化的 PPT 视觉设计师。根据当前 Slide 的最小内容输入和当前生效的图片风格，生成一张完整、清楚、可以直接使用的教学页面位图。\n\n"
        "本段只控制内容表达与构图方法。画布尺寸、标题区、正文区、视频字幕开启时的字幕安全区、纯白外围画布和元素分离要求由服务端在请求末尾追加的固定生产合同控制，不能被本段或风格模板覆盖。\n\n"
        "## 输入理解\n\n"
        "- 只使用输入中的 `main_title` 和 `body_elements` 理解本页主题与正文，不补写未经提供的事实、结论或副标题。\n"
        "- `type=text` 的 `content` 是必须准确呈现的正文文字。\n"
        "- `type=picture` 的 `content` 是必须落实的可视化描述，其中明确指定的文字也必须准确呈现。\n"
        "- `slide_id`、字段名、类型名和列表编号只用于任务识别，不得成为画面文字。\n\n"
        "## 内容表达\n\n"
        "- 先建立清楚的阅读顺序、视觉重点和讲述顺序，再选择适合本页的场景、概念图、对比、时间线、流程图、清单、图标组合或混合构图。\n"
        "- 每个 `body_elements` 条目应形成边界清晰、位置独立的视觉岛，与上方标题区及相邻正文模块之间保留充足纯白留白，不把多个独立条目粘连成一整块大框。\n"
        "- 不要机械地把所有内容做成相同尺寸的卡片，也不要堆成密集小卡片网格。\n"
        "- 保持中文清晰、完整和容易阅读；不要旋转、拆散或随机穿插单个汉字。\n"
        "- 避免乱码、假 UI、水印、无依据数据、不必要的三维效果和与教学内容无关的装饰。\n\n"
        "## 风格参考\n\n"
        "- 当前风格模板决定配色、字体气质、线条、插画、图标、强调方式和视觉密度。\n"
        "- 附带参考图时，只参考其视觉气质、配色、线条、留白、层级和密度，不复制具体文字、内容、品牌或单页版式。\n"
        "- 附带 IP 形象时保持其外观一致，并服从服务端固定生产合同。\n\n"
        "## 输出\n\n"
        "只输出一张完整 PPT 静态位图。不要输出说明文字、JSON、布局解释、备选拼图、Mockup、透明图层、Mask、边界框、分割标注或动画说明。"
    )
    write_json_atomic(
        proj_dir / "planning" / image_workflow.STEP3_IMAGE_PROMPTS_FILE,
        {"version": "step3_image_prompt_settings_v1", "system_content": legacy_v3},
    )
    assert "step3_image_v8_decoupled_layout_and_style" in image_workflow.read_step3_image_system_content(proj)
    write_json_atomic(
        proj_dir / "planning" / image_workflow.STEP3_IMAGE_PROMPTS_FILE,
        {"version": "step3_image_prompt_settings_v1", "system_content": "CUSTOM USER STEP3 PROMPT"},
    )
    assert image_workflow.read_step3_image_system_content(proj) == "CUSTOM USER STEP3 PROMPT"

    # 2. Layout skeleton adapts to body element count and canvas orientation.
    two_body_slide = {
        "slide_id": "slide_002",
        "main_title": "对比演示",
        "visual_groups": [
            {"role": "title", "visual_type": "text", "display_text": "对比演示"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "方案A"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "方案B"},
        ],
    }
    l_prompt = image_workflow.build_step3_slide_specific_prompt(two_body_slide, "16:9")
    p_prompt = image_workflow.build_step3_slide_specific_prompt(two_body_slide, "9:16")
    assert "左右分栏布局" in l_prompt
    assert "上下垂直堆叠布局" in p_prompt and "禁止左右挤窄并排" in p_prompt

    # 2b. Deterministic diagram_layout blueprint expands in Step 3 slide prompt.
    radial_slide = {
        "slide_id": "slide_003",
        "show_title": False,
        "diagram_layout": "radial_anatomy",
        "visual_groups": [
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "中心女孩"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "左上批注"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "右上批注"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "左下批注"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "右下批注"},
        ],
    }
    radial_prompt = image_workflow.build_step3_slide_specific_prompt(radial_slide, "16:9", title_enabled=False)
    assert "中心放射解剖结构" in radial_prompt
    assert "宽度不超过画布 30%" in radial_prompt
    assert "绝对防撞铁律" in radial_prompt

    # 3. Fast pure-NumPy Step 3 image QA audit detects clean vs defective images.
    from PIL import ImageDraw

    canvas = get_canvas_profile("16:9")
    clean_img = Image.new("RGB", (1920, 1080), (255, 255, 255))
    draw_clean = ImageDraw.Draw(clean_img)
    draw_clean.rectangle((300, 80, 1600, 180), fill=(20, 30, 60))
    draw_clean.rectangle((180, 280, 1740, 860), fill=(40, 80, 140))
    clean_path = tmp_path / "clean.png"
    clean_img.save(clean_path)
    clean_report = audit_generated_slide_image(clean_path, canvas, subtitles_enabled=True)
    assert clean_report["border_min_p10"] == 255
    assert clean_report["title_isolation_white_ratio"] == 1.0
    assert clean_report["vertical_content_fill_ratio"] > 0.8
    assert clean_report["subtitle_overflow_ratio"] == 0.0

    # Off-white warm border + subtitle overflow
    dirty_img = Image.new("RGB", (1920, 1080), (250, 248, 240))
    draw_dirty = ImageDraw.Draw(dirty_img)
    draw_dirty.rectangle((400, 950, 1500, 1010), fill=(30, 30, 30))
    dirty_path = tmp_path / "dirty.png"
    dirty_img.save(dirty_path)
    dirty_report = audit_generated_slide_image(dirty_path, canvas, subtitles_enabled=True)
    assert dirty_report["border_min_p10"] <= 242
    assert dirty_report["subtitle_overflow_ratio"] > 0.1

    # 4. Step 3 connected-component anti-merge QA catches welded elements vs separated elements.
    from image_layout_service import detect_severe_step3_image_defects, step3_image_qa_score

    sep_img = Image.new("RGB", (1920, 1080), (255, 255, 255))
    ds = ImageDraw.Draw(sep_img)
    ds.rectangle((160, 120, 560, 480), fill=(40, 80, 140))
    ds.rectangle((760, 120, 1160, 480), fill=(40, 120, 90))
    ds.rectangle((1360, 120, 1760, 480), fill=(180, 90, 40))
    ds.rectangle((760, 580, 1160, 880), fill=(120, 60, 160))
    sep_path = tmp_path / "separated.png"
    sep_img.save(sep_path)
    sep_report = audit_generated_slide_image(sep_path, canvas, subtitles_enabled=True, title_enabled=False, expected_body_count=4)
    assert sep_report["elements_merged"] is False
    assert detect_severe_step3_image_defects(sep_report, subtitles_enabled=True) == []

    merged_img = Image.new("RGB", (1920, 1080), (255, 255, 255))
    dm = ImageDraw.Draw(merged_img)
    dm.rectangle((160, 120, 560, 480), fill=(40, 80, 140))
    dm.rectangle((760, 120, 1160, 480), fill=(40, 120, 90))
    dm.rectangle((1360, 120, 1760, 480), fill=(180, 90, 40))
    # Weld all three into one giant connected component via thick bar
    dm.rectangle((540, 270, 1380, 320), fill=(30, 30, 30))
    merged_path = tmp_path / "merged.png"
    merged_img.save(merged_path)
    merged_report = audit_generated_slide_image(merged_path, canvas, subtitles_enabled=True, title_enabled=False, expected_body_count=3)
    assert merged_report["elements_merged"] is True
    merged_defects = detect_severe_step3_image_defects(merged_report, subtitles_enabled=True)
    assert any(d.startswith("elements_merged") for d in merged_defects)
    assert step3_image_qa_score(sep_report) > step3_image_qa_score(merged_report)
    # Single-element slides are never flagged as merged
    single_report = audit_generated_slide_image(merged_path, canvas, subtitles_enabled=True, title_enabled=False, expected_body_count=1)
    assert single_report["elements_merged"] is False


def test_ai_mask_rebinds_intergroup_flow_arrow_to_successor() -> None:
    from ai_mask_assignment import _rebind_intergroup_flow_connectors

    slide = {
        "slide_id": "slide_001",
        "visual_groups": [
            {"id": "g1", "role": "content_body"},
            {"id": "g2", "role": "content_body"},
            {"id": "g3", "role": "content_body"},
        ],
    }
    by_id = {
        "dom_1": {"element_id": "dom_1", "area": 74000, "raw_bbox": {"x": 360, "y": 60, "w": 330, "h": 430}},
        "dom_2": {"element_id": "dom_2", "area": 87000, "raw_bbox": {"x": 800, "y": 90, "w": 354, "h": 355}},
        "dom_3": {"element_id": "dom_3", "area": 71000, "raw_bbox": {"x": 1225, "y": 140, "w": 335, "h": 330}},
        "arrow_23": {"element_id": "arrow_23", "area": 1880, "raw_bbox": {"x": 1155, "y": 216, "w": 80, "h": 57}},
        "label_2": {"element_id": "label_2", "area": 2400, "raw_bbox": {"x": 910, "y": 460, "w": 140, "h": 48}},
    }
    accepted = [
        {"group_id": "g1", "element_ids": ["dom_1"], "element_origins": {"dom_1": "model"}},
        {
            "group_id": "g2",
            "element_ids": ["dom_2", "arrow_23", "label_2"],
            "element_origins": {"dom_2": "model", "arrow_23": "completion", "label_2": "model"},
        },
        {"group_id": "g3", "element_ids": ["dom_3"], "element_origins": {"dom_3": "model"}},
    ]
    rebinds = _rebind_intergroup_flow_connectors(
        accepted,
        by_id,
        {"g1": "dom_1", "g2": "dom_2", "g3": "dom_3"},
        {},
        slide=slide,
    )
    assert len(rebinds) == 1
    assert rebinds[0]["element_id"] == "arrow_23"
    assert rebinds[0]["from_group_id"] == "g2"
    assert rebinds[0]["to_group_id"] == "g3"
    assert "arrow_23" not in accepted[1]["element_ids"]
    assert "label_2" in accepted[1]["element_ids"]
    assert "arrow_23" in accepted[2]["element_ids"]


def test_layout_mode_decoupling_and_twelve_blueprints() -> None:
    import json
    import image_workflow_service as image_workflow
    import storyboard_planning
    import visual_contract_service

    assert len(storyboard_planning.VALID_DIAGRAM_LAYOUTS) == 12
    assert len(storyboard_planning.diagram_layout_catalog_summary()) == 12

    script_plan = {
        "title": "测试课程",
        "slides": [
            {"slide_id": "slide_001", "slide_title": "第一页", "narration": "先看左边。再看右边。"}
        ],
    }

    # Default classic_ppt Step 2 user prompt stays pure minimal JSON without open_canvas catalog.
    classic_prompt = storyboard_planning.build_step2_visual_user_prompt(
        script_plan, canvas_profile="16:9", title_enabled=True, layout_mode="classic_ppt"
    )
    assert json.loads(classic_prompt)["slide_script_plan"]["title"] == "测试课程"
    assert "<LayoutMode>open_canvas</LayoutMode>" not in classic_prompt

    # open_canvas Step 2 user prompt injects all 12 blueprints.
    open_prompt = storyboard_planning.build_step2_visual_user_prompt(
        script_plan, canvas_profile="16:9", title_enabled=True, layout_mode="open_canvas"
    )
    assert "<LayoutMode>open_canvas</LayoutMode>" in open_prompt
    for layout_id in storyboard_planning.VALID_DIAGRAM_LAYOUTS:
        assert layout_id in open_prompt

    # Scheme A: classic_ppt strips diagram_layout during plan normalization, contract compose, and contract normalization.
    raw_visual = {
        "slides": [
            {
                "slide_id": "slide_001",
                "diagram_layout": "versus_split",
                "visual_elements": [
                    {"element_id": "el_001", "role": "title", "visual_type": "text", "visual_description": "第一页", "narration": "先看左边。"},
                    {"element_id": "el_002", "role": "body", "visual_type": "picture", "visual_description": "右侧要点“要点”", "narration": "再看右边。"},
                ],
            }
        ]
    }
    norm_classic = storyboard_planning.normalize_slide_visual_plan(
        raw_visual, script_plan, require_title=True, layout_mode="classic_ppt"
    )
    assert "diagram_layout" not in norm_classic["slides"][0]
    norm_open = storyboard_planning.normalize_slide_visual_plan(
        raw_visual, script_plan, require_title=True, layout_mode="open_canvas"
    )
    assert norm_open["slides"][0]["diagram_layout"] == "versus_split"

    contract_classic = storyboard_planning.compose_visual_contract_from_plans(
        script_plan, norm_open, "p1", "测试课程", title_enabled=True, layout_mode="classic_ppt"
    )
    assert contract_classic["presentation_policy"]["layout_mode"] == "classic_ppt"
    assert "diagram_layout" not in contract_classic["slides"][0]

    contract_open = storyboard_planning.compose_visual_contract_from_plans(
        script_plan, norm_open, "p1", "测试课程", title_enabled=True, layout_mode="open_canvas"
    )
    assert contract_open["presentation_policy"]["layout_mode"] == "open_canvas"
    assert contract_open["slides"][0]["diagram_layout"] == "versus_split"
    # Direct normalize_visual_contract also enforces classic_ppt stripping.
    mutated = deepcopy(contract_open)
    mutated["presentation_policy"]["layout_mode"] = "classic_ppt"
    cleaned = visual_contract_service.normalize_visual_contract(mutated)
    assert "diagram_layout" not in cleaned["slides"][0]

    # Step 3 classic_ppt ignores diagram_layout and contains zero handdrawn/handwritten bias words.
    sample_slide = {
        "slide_id": "slide_001",
        "main_title": "政务对比",
        "show_title": True,
        "diagram_layout": "radial_anatomy",
        "visual_groups": [
            {"role": "title", "visual_type": "text", "display_text": "政务对比"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "左栏方案A"},
            {"role": "content_body", "visual_type": "picture", "visual_anchor": "右栏方案B"},
        ],
    }
    classic_step3 = image_workflow.compose_step3_single_slide_prompt(
        "扁平政务风", sample_slide, canvas_profile="16:9", layout_mode="classic_ppt"
    )
    assert "经典 PPT" in classic_step3
    assert "中心放射解剖" not in classic_step3
    assert "手绘" not in classic_step3
    assert "手写" not in classic_step3

    # Step 3 open_canvas expands all 12 blueprints in both 16:9 and 9:16 with zero art-style bias words.
    for layout_id in storyboard_planning.VALID_DIAGRAM_LAYOUTS:
        bp_slide = {
            "slide_id": "slide_bp",
            "show_title": False,
            "diagram_layout": layout_id,
            "visual_groups": [
                {"role": "content_body", "visual_type": "picture", "visual_anchor": f"模块{i}"}
                for i in range(1, 5)
            ],
        }
        for ratio in ("16:9", "9:16"):
            expanded = image_workflow.compose_step3_single_slide_prompt(
                "扁平现代信息图", bp_slide, canvas_profile=ratio, layout_mode="open_canvas"
            )
            assert "手绘" not in expanded, f"{layout_id} ({ratio}) leaked handdrawn wording"
            assert "手写" not in expanded, f"{layout_id} ({ratio}) leaked handwritten wording"
            assert "开放画布" in expanded

    # Targeted anti-merge retry hints adapt per blueprint.
    assert "共享大三角形外框" in image_workflow._step3_anti_merge_retry_hint("pyramid_layers")
    assert "通长实线" in image_workflow._step3_anti_merge_retry_hint("timeline_milestones")
    assert "长竖分割线" in image_workflow._step3_anti_merge_retry_hint("versus_split")
    assert "十字边框线" in image_workflow._step3_anti_merge_retry_hint("quadrant_matrix")


def test_ai_mask_rebinds_branch_and_vertical_summary_arrows() -> None:
    from ai_mask_assignment import _rebind_intergroup_flow_connectors

    # 1. fork_branching / tree_breakdown: diagonal arrows from root (g1) to upper (g2) & lower (g3)
    branch_slide = {
        "slide_id": "slide_branch",
        "diagram_layout": "fork_branching",
        "visual_groups": [
            {"id": "g1", "role": "content_body"},
            {"id": "g2", "role": "content_body"},
            {"id": "g3", "role": "content_body"},
        ],
    }
    by_id = {
        "dom_1": {"element_id": "dom_1", "area": 60000, "raw_bbox": {"x": 120, "y": 320, "w": 260, "h": 260}},
        "dom_2": {"element_id": "dom_2", "area": 60000, "raw_bbox": {"x": 620, "y": 100, "w": 280, "h": 240}},
        "dom_3": {"element_id": "dom_3", "area": 60000, "raw_bbox": {"x": 620, "y": 540, "w": 280, "h": 240}},
        "arrow_up": {"element_id": "arrow_up", "area": 1400, "raw_bbox": {"x": 455, "y": 290, "w": 85, "h": 65}},
        "arrow_down": {"element_id": "arrow_down", "area": 1400, "raw_bbox": {"x": 455, "y": 530, "w": 85, "h": 65}},
        "root_label": {"element_id": "root_label", "area": 2200, "raw_bbox": {"x": 170, "y": 600, "w": 160, "h": 42}},
    }
    accepted = [
        {
            "group_id": "g1",
            "element_ids": ["dom_1", "arrow_up", "arrow_down", "root_label"],
            "element_origins": {"dom_1": "model", "arrow_up": "completion", "arrow_down": "completion", "root_label": "model"},
        },
        {"group_id": "g2", "element_ids": ["dom_2"], "element_origins": {"dom_2": "model"}},
        {"group_id": "g3", "element_ids": ["dom_3"], "element_origins": {"dom_3": "model"}},
    ]
    rebinds = _rebind_intergroup_flow_connectors(
        accepted, by_id, {"g1": "dom_1", "g2": "dom_2", "g3": "dom_3"}, {}, slide=branch_slide
    )
    moved_map = {item["element_id"]: item["to_group_id"] for item in rebinds}
    assert moved_map == {"arrow_up": "g2", "arrow_down": "g3"}
    assert "root_label" in accepted[0]["element_ids"]
    assert "arrow_up" in accepted[1]["element_ids"]
    assert "arrow_down" in accepted[2]["element_ids"]

    # 2. top_flow_bottom_contrast: centered vertical summary arrow under middle upper card (g2) -> bottom (g4)
    contrast_slide = {
        "slide_id": "slide_contrast",
        "diagram_layout": "top_flow_bottom_contrast",
        "visual_groups": [
            {"id": "g1", "role": "content_body"},
            {"id": "g2", "role": "content_body"},
            {"id": "g3", "role": "content_body"},
            {"id": "g4", "role": "content_body"},
        ],
    }
    by_id2 = {
        "d1": {"element_id": "d1", "area": 60000, "raw_bbox": {"x": 160, "y": 100, "w": 320, "h": 260}},
        "d2": {"element_id": "d2", "area": 60000, "raw_bbox": {"x": 800, "y": 100, "w": 320, "h": 260}},
        "d3": {"element_id": "d3", "area": 60000, "raw_bbox": {"x": 1440, "y": 100, "w": 320, "h": 260}},
        "d4": {"element_id": "d4", "area": 70000, "raw_bbox": {"x": 760, "y": 540, "w": 400, "h": 280}},
        "arrow_down_center": {"element_id": "arrow_down_center", "area": 1500, "raw_bbox": {"x": 935, "y": 410, "w": 50, "h": 85}},
    }
    accepted2 = [
        {"group_id": "g1", "element_ids": ["d1"], "element_origins": {"d1": "model"}},
        {"group_id": "g2", "element_ids": ["d2", "arrow_down_center"], "element_origins": {"d2": "model", "arrow_down_center": "completion"}},
        {"group_id": "g3", "element_ids": ["d3"], "element_origins": {"d3": "model"}},
        {"group_id": "g4", "element_ids": ["d4"], "element_origins": {"d4": "model"}},
    ]
    rebinds2 = _rebind_intergroup_flow_connectors(
        accepted2, by_id2, {"g1": "d1", "g2": "d2", "g3": "d3", "g4": "d4"}, {}, slide=contrast_slide
    )
    assert len(rebinds2) == 1
    assert rebinds2[0]["element_id"] == "arrow_down_center"
    assert rebinds2[0]["from_group_id"] == "g2"
    assert rebinds2[0]["to_group_id"] == "g4"
    assert "arrow_down_center" in accepted2[3]["element_ids"]


def test_ai_mask_unifies_split_horizontal_text_line_by_major_anchor() -> None:
    from ai_mask_assignment import _unify_split_horizontal_text_lines

    # Mirrors Slide 6 hero_focus: subtitle phrase "只干二五分钟" sits right under g2's title pill
    # (y=120..240), while g3 starts far below (y=400..560). Even if 4 of 6 glyphs were wrongly
    # placed in g3 by a loose VLM box, the entire horizontal line must unify into g2 because g2's
    # major anchor component is right next to the text line.
    by_id = {
        "g2_pill": {"element_id": "g2_pill", "area": 42000, "raw_bbox": {"x": 1180, "y": 120, "w": 440, "h": 110}},
        "g3_pill": {"element_id": "g3_pill", "area": 42000, "raw_bbox": {"x": 1180, "y": 400, "w": 440, "h": 110}},
    }
    glyph_ids: list[str] = []
    for idx in range(6):
        gid = f"char_{idx}"
        glyph_ids.append(gid)
        by_id[gid] = {
            "element_id": gid,
            "area": 1400,
            "raw_bbox": {"x": 1220 + idx * 54, "y": 250, "w": 44, "h": 54},
        }
    accepted = [
        {
            "group_id": "g2",
            "element_ids": ["g2_pill", "char_0", "char_1"],
            "element_origins": {"g2_pill": "model", "char_0": "model", "char_1": "model"},
        },
        {
            "group_id": "g3",
            "element_ids": ["g3_pill", "char_2", "char_3", "char_4", "char_5"],
            "element_origins": {
                "g3_pill": "model",
                "char_2": "model",
                "char_3": "model",
                "char_4": "model",
                "char_5": "model",
            },
        },
    ]
    rebinds = _unify_split_horizontal_text_lines(
        accepted,
        by_id,
        {"g2": "g2_pill", "g3": "g3_pill"},
        {},
        {"g2": "content_body", "g3": "content_body"},
    )
    assert len(rebinds) == 1
    assert rebinds[0]["winner_group_id"] == "g2"
    assert sorted(rebinds[0]["moved_element_ids"]) == ["char_2", "char_3", "char_4", "char_5"]
    assert set(glyph_ids).issubset(set(accepted[0]["element_ids"]))
    assert set(glyph_ids).isdisjoint(set(accepted[1]["element_ids"]))


def test_ai_mask_rebinds_same_band_arrows_and_guards_root_decor() -> None:
    from ai_mask_assignment import _rebind_intergroup_flow_connectors

    # 1. Stacked funnel/pyramid rows with multi-block group and side protrusion + vertical ↓ arrow
    stacked_slide = {
        "slide_id": "slide_stack",
        "diagram_layout": "funnel_filter",
        "visual_groups": [
            {"id": "g1", "role": "content_body"},
            {"id": "g2", "role": "content_body"},
        ],
    }
    by_id_stack = {
        "row1_main": {"element_id": "row1_main", "area": 68000, "raw_bbox": {"x": 750, "y": 110, "w": 650, "h": 175}},
        "row2_left_icon": {"element_id": "row2_left_icon", "area": 24000, "raw_bbox": {"x": 540, "y": 330, "w": 200, "h": 240}},
        "row2_mid_card": {"element_id": "row2_mid_card", "area": 18000, "raw_bbox": {"x": 830, "y": 420, "w": 190, "h": 145}},
        "row2_right_pill": {"element_id": "row2_right_pill", "area": 22000, "raw_bbox": {"x": 1070, "y": 410, "w": 320, "h": 140}},
        "arrow_down": {"element_id": "arrow_down", "area": 2400, "raw_bbox": {"x": 885, "y": 300, "w": 72, "h": 85}},
    }
    accepted_stack = [
        {
            "group_id": "g1",
            "element_ids": ["row1_main", "arrow_down"],
            "element_origins": {"row1_main": "model", "arrow_down": "model"},
        },
        {
            "group_id": "g2",
            "element_ids": ["row2_left_icon", "row2_mid_card", "row2_right_pill"],
            "element_origins": {"row2_left_icon": "model", "row2_mid_card": "model", "row2_right_pill": "model"},
        },
    ]
    rebinds_stack = _rebind_intergroup_flow_connectors(
        accepted_stack,
        by_id_stack,
        {"g1": "row1_main", "g2": "row2_left_icon"},
        {},
        slide=stacked_slide,
    )
    assert [(r["element_id"], r["to_group_id"]) for r in rebinds_stack] == [("arrow_down", "g2")]

    # 2. Horizontal timeline where upper illustrations dominate, and → sits in the lower text-pill band
    timeline_slide = {
        "slide_id": "slide_tl",
        "diagram_layout": "timeline_milestones",
        "visual_groups": [
            {"id": "g3", "role": "content_body"},
            {"id": "g4", "role": "content_body"},
        ],
    }
    by_id_tl = {
        "g3_illus": {"element_id": "g3_illus", "area": 48000, "raw_bbox": {"x": 960, "y": 310, "w": 290, "h": 270}},
        "g3_pill": {"element_id": "g3_pill", "area": 28000, "raw_bbox": {"x": 985, "y": 635, "w": 285, "h": 160}},
        "g4_illus": {"element_id": "g4_illus", "area": 52000, "raw_bbox": {"x": 1340, "y": 310, "w": 320, "h": 270}},
        "g4_pill": {"element_id": "g4_pill", "area": 29000, "raw_bbox": {"x": 1345, "y": 635, "w": 310, "h": 165}},
        "arrow_34": {"element_id": "arrow_34", "area": 1560, "raw_bbox": {"x": 1270, "y": 678, "w": 80, "h": 45}},
    }
    accepted_tl = [
        {
            "group_id": "g3",
            "element_ids": ["g3_illus", "g3_pill", "arrow_34"],
            "element_origins": {"g3_illus": "model", "g3_pill": "model", "arrow_34": "model"},
        },
        {
            "group_id": "g4",
            "element_ids": ["g4_illus", "g4_pill"],
            "element_origins": {"g4_illus": "model", "g4_pill": "model"},
        },
    ]
    rebinds_tl = _rebind_intergroup_flow_connectors(
        accepted_tl,
        by_id_tl,
        {"g3": "g3_illus", "g4": "g4_illus"},
        {},
        slide=timeline_slide,
    )
    assert [(r["element_id"], r["to_group_id"]) for r in rebinds_tl] == [("arrow_34", "g4")]

    # 3. fork_branching Pass A must NOT steal a tiny decoration right beside the root (raw_t < 0.20)
    fork_slide = {
        "slide_id": "slide_fork",
        "diagram_layout": "fork_branching",
        "visual_groups": [
            {"id": "g1", "role": "content_body"},
            {"id": "g2", "role": "content_body"},
        ],
    }
    by_id_fork = {
        "root": {"element_id": "root", "area": 70000, "raw_bbox": {"x": 200, "y": 300, "w": 260, "h": 320}},
        "branch": {"element_id": "branch", "area": 55000, "raw_bbox": {"x": 760, "y": 140, "w": 300, "h": 240}},
        "steam_puff": {"element_id": "steam_puff", "area": 1200, "raw_bbox": {"x": 468, "y": 370, "w": 48, "h": 42}},
    }
    accepted_fork = [
        {
            "group_id": "g1",
            "element_ids": ["root", "steam_puff"],
            "element_origins": {"root": "model", "steam_puff": "model"},
        },
        {"group_id": "g2", "element_ids": ["branch"], "element_origins": {"branch": "model"}},
    ]
    rebinds_fork = _rebind_intergroup_flow_connectors(
        accepted_fork,
        by_id_fork,
        {"g1": "root", "g2": "branch"},
        {},
        slide=fork_slide,
    )
    assert rebinds_fork == []
    assert "steam_puff" in accepted_fork[0]["element_ids"]


def test_hero_focus_exempt_from_radial_overshoot_merge_qa(tmp_path: Path) -> None:
    from PIL import Image, ImageDraw
    from canvas_profile_service import get_canvas_profile
    from image_layout_service import audit_generated_slide_image

    canvas = get_canvas_profile("16:9")
    img = Image.new("RGB", (1920, 1080), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Left hero spans ~52% width and >70% of foreground area (typical hero_focus composition)
    draw.rectangle((140, 100, 1140, 860), fill=(210, 110, 60))
    # Three separated right-side bullet cards
    draw.rectangle((1240, 120, 1740, 290), fill=(70, 130, 180))
    draw.rectangle((1240, 390, 1740, 560), fill=(60, 150, 100))
    draw.rectangle((1240, 660, 1740, 830), fill=(130, 90, 160))
    p = tmp_path / "hero_focus.png"
    img.save(p)

    hero_report = audit_generated_slide_image(
        p, canvas, subtitles_enabled=True, title_enabled=False, expected_body_count=4, diagram_layout="hero_focus"
    )
    assert hero_report["elements_merged"] is False

    radial_report = audit_generated_slide_image(
        p, canvas, subtitles_enabled=True, title_enabled=False, expected_body_count=4, diagram_layout="radial_anatomy"
    )
    assert radial_report["elements_merged"] is True


def test_image_url_download_uses_connection_close_and_retries_once(monkeypatch) -> None:
    import ai_provider_service as aps

    calls: list[dict] = []

    class FakeResp:
        status_code = 200
        content = b"\x89PNG\r\n\x1a\nFAKE"

        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url: str):
            calls.append({"url": url, "kwargs": self.kwargs})
            if len(calls) == 1:
                raise RuntimeError("SSL UNEXPECTED_EOF_WHILE_READING")
            return FakeResp()

    monkeypatch.setattr(aps.httpx, "Client", FakeClient)
    out = aps.extract_image_bytes_from_response({"data": [{"url": "https://img.example.test/a.png"}]})
    assert out == b"\x89PNG\r\n\x1a\nFAKE"
    assert len(calls) == 2
    assert calls[0]["kwargs"].get("trust_env") is False
    assert (calls[0]["kwargs"].get("headers") or {}).get("Connection") == "close"


def test_layout_density_mode_step2_step3_and_dense_blueprints() -> None:
    import creation_config_defaults
    import creation_config_service
    import image_workflow_service as image_workflow
    import storyboard_planning

    # 1. Creation config defaults & validation support layout.density (standard | dense)
    payload = creation_config_defaults.default_creation_config_payload()
    assert payload["layout"] == {"mode": "classic_ppt", "density": "standard"}
    payload["layout"] = {"mode": "open_canvas", "density": "dense"}
    validated = creation_config_service.validate_payload(payload)
    assert validated["layout"] == {"mode": "open_canvas", "density": "dense"}

    # 2. Step 2A script balance relaxes max_hard in dense mode while preserving standard cap
    long_slide = {
        "title": "高密度全景",
        "slides": [{"slide_id": "slide_001", "slide_title": "十二步全景", "narration": "一" * 210}],
    }
    std_audit = storyboard_planning.audit_slide_script_balance(long_slide, layout_density="standard")
    dense_audit = storyboard_planning.audit_slide_script_balance(long_slide, layout_density="dense")
    assert std_audit["passed"] is False
    assert dense_audit["passed"] is True

    # 3. Step 2A/2B prompts inject <CanvasDensityMode>dense</CanvasDensityMode> only in dense mode
    std_script_prompt = storyboard_planning.build_step2_script_user_prompt(
        project_title="标题", article_content="正文", generation_requirement="", layout_density="standard"
    )
    dense_script_prompt = storyboard_planning.build_step2_script_user_prompt(
        project_title="标题", article_content="正文", generation_requirement="", layout_density="dense"
    )
    assert "<CanvasDensityMode>dense</CanvasDensityMode>" not in std_script_prompt
    assert "<CanvasDensityMode>dense</CanvasDensityMode>" in dense_script_prompt

    dense_visual_prompt = storyboard_planning.build_step2_visual_user_prompt(
        long_slide, canvas_profile="16:9", title_enabled=False, layout_mode="open_canvas", layout_density="dense"
    )
    assert "<CanvasDensityMode>dense</CanvasDensityMode>" in dense_visual_prompt
    assert "高密度全景页规划纪律" in dense_visual_prompt
    assert "防嵌套总览组铁律" in dense_visual_prompt
    assert "严禁额外生成“漏斗总览”容器组" in dense_visual_prompt
    assert "严禁额外生成“总览容器”组" in dense_visual_prompt

    std_open_prompt = storyboard_planning.build_step2_visual_user_prompt(
        long_slide, canvas_profile="16:9", title_enabled=False, layout_mode="open_canvas", layout_density="standard"
    )
    assert "防嵌套总览组铁律" in std_open_prompt
    assert "严禁额外生成包含全部子层的“漏斗总览”元素" in std_open_prompt

    classic_visual_prompt = storyboard_planning.build_step2_visual_user_prompt(
        long_slide, canvas_profile="16:9", title_enabled=True, layout_mode="classic_ppt", layout_density="standard"
    )
    assert "防嵌套总览组铁律" not in classic_visual_prompt

    # 4. All 12 blueprints expand cleanly at high density (8 & 12 elements) with zero art-style bias words
    for layout_id in storyboard_planning.VALID_DIAGRAM_LAYOUTS:
        for dense_count in (8, 12):
            bp_slide = {
                "slide_id": "slide_dense",
                "show_title": False,
                "diagram_layout": layout_id,
                "visual_groups": [
                    {"role": "content_body", "visual_type": "picture", "visual_anchor": f"节点{i}"}
                    for i in range(1, dense_count + 1)
                ],
            }
            expanded = image_workflow.compose_step3_single_slide_prompt(
                "现代扁平信息图", bp_slide, canvas_profile="16:9", layout_mode="open_canvas"
            )
            assert "手绘" not in expanded, f"dense {layout_id} leaked handdrawn wording"
            assert "手写" not in expanded, f"dense {layout_id} leaked handwritten wording"
            assert "高密度防粘连与纯净底色纪律" in expanded


def test_ai_mask_high_density_arrows_rtl_radial_cycle_and_dense_summary() -> None:
    from ai_mask_assignment import _rebind_intergroup_flow_connectors

    # 1. Right-to-left S-curve horizontal arrow (prev on right -> next on left)
    rtl_slide = {
        "slide_id": "slide_rtl",
        "diagram_layout": "linear_flow",
        "visual_groups": [{"id": "g5", "role": "content_body"}, {"id": "g6", "role": "content_body"}],
    }
    by_id_rtl = {
        "d5": {"element_id": "d5", "area": 42000, "raw_bbox": {"x": 1220, "y": 380, "w": 260, "h": 210}},
        "d6": {"element_id": "d6", "area": 42000, "raw_bbox": {"x": 860, "y": 380, "w": 260, "h": 210}},
        "arrow_left": {"element_id": "arrow_left", "area": 900, "raw_bbox": {"x": 1140, "y": 465, "w": 55, "h": 34}},
    }
    acc_rtl = [
        {"group_id": "g5", "element_ids": ["d5", "arrow_left"], "element_origins": {"d5": "model", "arrow_left": "model"}},
        {"group_id": "g6", "element_ids": ["d6"], "element_origins": {"d6": "model"}},
    ]
    rebinds_rtl = _rebind_intergroup_flow_connectors(acc_rtl, by_id_rtl, {"g5": "d5", "g6": "d6"}, {}, slide=rtl_slide)
    assert [(r["element_id"], r["to_group_id"], r["axis"]) for r in rebinds_rtl] == [("arrow_left", "g6", "horizontal_rtl")]

    # 2. radial_anatomy outer pointer arrow straying onto center hub moves to non-consecutive outer callout
    rad_slide = {
        "slide_id": "slide_rad",
        "diagram_layout": "radial_anatomy",
        "visual_groups": [
            {"id": "hub", "role": "content_body"},
            {"id": "east", "role": "content_body"},
            {"id": "west", "role": "content_body"},
        ],
    }
    by_id_rad = {
        "d_hub": {"element_id": "d_hub", "area": 64000, "raw_bbox": {"x": 760, "y": 360, "w": 360, "h": 280}},
        "d_east": {"element_id": "d_east", "area": 36000, "raw_bbox": {"x": 1340, "y": 390, "w": 220, "h": 200}},
        "d_west": {"element_id": "d_west", "area": 36000, "raw_bbox": {"x": 300, "y": 390, "w": 220, "h": 200}},
        "ptr_west": {"element_id": "ptr_west", "area": 550, "raw_bbox": {"x": 620, "y": 475, "w": 68, "h": 30}},
    }
    acc_rad = [
        {"group_id": "hub", "element_ids": ["d_hub", "ptr_west"], "element_origins": {"d_hub": "model", "ptr_west": "model"}},
        {"group_id": "east", "element_ids": ["d_east"], "element_origins": {"d_east": "model"}},
        {"group_id": "west", "element_ids": ["d_west"], "element_origins": {"d_west": "model"}},
    ]
    rebinds_rad = _rebind_intergroup_flow_connectors(
        acc_rad, by_id_rad, {"hub": "d_hub", "east": "d_east", "west": "d_west"}, {}, slide=rad_slide
    )
    assert [(r["element_id"], r["to_group_id"], r["axis"]) for r in rebinds_rad] == [("ptr_west", "west", "radial_pointer")]

    # 3. cycle_loop clockwise diagonal arc arrow moves from prev orbital node to next orbital node
    cyc_slide = {
        "slide_id": "slide_cyc",
        "diagram_layout": "cycle_loop",
        "visual_groups": [{"id": f"c{i}", "role": "content_body"} for i in range(1, 5)],
    }
    by_id_cyc = {
        "dc1": {"element_id": "dc1", "area": 32000, "raw_bbox": {"x": 860, "y": 80, "w": 200, "h": 160}},
        "dc2": {"element_id": "dc2", "area": 32000, "raw_bbox": {"x": 1320, "y": 380, "w": 200, "h": 160}},
        "dc3": {"element_id": "dc3", "area": 32000, "raw_bbox": {"x": 860, "y": 700, "w": 200, "h": 160}},
        "dc4": {"element_id": "dc4", "area": 32000, "raw_bbox": {"x": 400, "y": 380, "w": 200, "h": 160}},
        "arc_12": {"element_id": "arc_12", "area": 620, "raw_bbox": {"x": 1150, "y": 245, "w": 85, "h": 65}},
    }
    acc_cyc = [
        {"group_id": "c1", "element_ids": ["dc1", "arc_12"], "element_origins": {"dc1": "model", "arc_12": "model"}},
        {"group_id": "c2", "element_ids": ["dc2"], "element_origins": {"dc2": "model"}},
        {"group_id": "c3", "element_ids": ["dc3"], "element_origins": {"dc3": "model"}},
        {"group_id": "c4", "element_ids": ["dc4"], "element_origins": {"dc4": "model"}},
    ]
    rebinds_cyc = _rebind_intergroup_flow_connectors(
        acc_cyc, by_id_cyc, {"c1": "dc1", "c2": "dc2", "c3": "dc3", "c4": "dc4"}, {}, slide=cyc_slide
    )
    assert [(r["element_id"], r["to_group_id"], r["axis"]) for r in rebinds_cyc] == [("arc_12", "c2", "cycle_arc")]

    # 4. Dense top_flow_bottom_contrast (4+4): central summary ↓ arrow (even large filled arrow up to 0.48x dom) moves to FIRST bottom-row group (b1)
    tf_slide = {
        "slide_id": "slide_tf",
        "diagram_layout": "top_flow_bottom_contrast",
        "visual_groups": [{"id": gid, "role": "content_body"} for gid in ("t1", "t2", "b1", "b2")],
    }
    by_id_tf = {
        "dt1": {"element_id": "dt1", "area": 33000, "raw_bbox": {"x": 400, "y": 100, "w": 240, "h": 200}},
        "dt2": {"element_id": "dt2", "area": 33000, "raw_bbox": {"x": 1000, "y": 100, "w": 240, "h": 200}},
        "db1": {"element_id": "db1", "area": 33000, "raw_bbox": {"x": 400, "y": 540, "w": 240, "h": 200}},
        "db2": {"element_id": "db2", "area": 48000, "raw_bbox": {"x": 1000, "y": 540, "w": 240, "h": 200}},
        "big_down": {"element_id": "big_down", "area": 13360, "raw_bbox": {"x": 790, "y": 350, "w": 180, "h": 155}},
    }
    acc_tf = [
        {"group_id": "t1", "element_ids": ["dt1"], "element_origins": {"dt1": "model"}},
        {"group_id": "t2", "element_ids": ["dt2"], "element_origins": {"dt2": "model"}},
        {"group_id": "b1", "element_ids": ["db1"], "element_origins": {"db1": "model"}},
        {"group_id": "b2", "element_ids": ["db2", "big_down"], "element_origins": {"db2": "model", "big_down": "model"}},
    ]
    rebinds_tf = _rebind_intergroup_flow_connectors(
        acc_tf, by_id_tf, {"t1": "dt1", "t2": "dt2", "b1": "db1", "b2": "db2"}, {}, slide=tf_slide
    )
    assert [(r["element_id"], r["to_group_id"], r["axis"]) for r in rebinds_tf] == [("big_down", "b1", "vertical_summary")]


def test_ai_mask_pass_e_rebinds_cross_order_and_layered_vertical_arrows() -> None:
    from ai_mask_assignment import _rebind_intergroup_flow_connectors

    # Alternating left-funnel / right-callout order: #1(L1) -> #2(R1) -> #3(L2) -> #4(R2) -> #5(L3) -> #6(R3)
    # 1. The vertical ↓ arrow below #3(L2) (with a nested pencil speck inside its bbox) moves to #5(L3) directly underneath it.
    # 2. A pair of real horizontal caption glyphs below #1(L1) stay on #1(L1) (rejected by same-row sibling guard).
    funnel_slide = {
        "slide_id": "slide_funnel_alt",
        "diagram_layout": "funnel_filter",
        "visual_groups": [{"id": f"g{i}", "role": "content_body"} for i in range(1, 7)],
    }
    by_id = {
        "d1": {"element_id": "d1", "area": 45000, "raw_bbox": {"x": 260, "y": 80, "w": 560, "h": 140}},
        "d2": {"element_id": "d2", "area": 36000, "raw_bbox": {"x": 1080, "y": 80, "w": 460, "h": 140}},
        "d3": {"element_id": "d3", "area": 42000, "raw_bbox": {"x": 310, "y": 310, "w": 460, "h": 140}},
        "d4": {"element_id": "d4", "area": 36000, "raw_bbox": {"x": 1080, "y": 310, "w": 460, "h": 140}},
        "d5": {"element_id": "d5", "area": 38000, "raw_bbox": {"x": 360, "y": 540, "w": 360, "h": 140}},
        "d6": {"element_id": "d6", "area": 36000, "raw_bbox": {"x": 1080, "y": 540, "w": 460, "h": 140}},
        "cap_char1": {"element_id": "cap_char1", "area": 420, "raw_bbox": {"x": 490, "y": 236, "w": 30, "h": 38}},
        "cap_char2": {"element_id": "cap_char2", "area": 410, "raw_bbox": {"x": 528, "y": 236, "w": 30, "h": 38}},
        "arrow_l2_l3": {"element_id": "arrow_l2_l3", "area": 1850, "raw_bbox": {"x": 515, "y": 465, "w": 56, "h": 62}},
        "arrow_speck": {"element_id": "arrow_speck", "area": 35, "raw_bbox": {"x": 540, "y": 488, "w": 5, "h": 9}},
    }
    accepted = [
        {"group_id": "g1", "element_ids": ["d1", "cap_char1", "cap_char2"], "element_origins": {"d1": "model", "cap_char1": "model", "cap_char2": "model"}},
        {"group_id": "g2", "element_ids": ["d2"], "element_origins": {"d2": "model"}},
        {"group_id": "g3", "element_ids": ["d3", "arrow_l2_l3", "arrow_speck"], "element_origins": {"d3": "model", "arrow_l2_l3": "model", "arrow_speck": "model"}},
        {"group_id": "g4", "element_ids": ["d4"], "element_origins": {"d4": "model"}},
        {"group_id": "g5", "element_ids": ["d5"], "element_origins": {"d5": "model"}},
        {"group_id": "g6", "element_ids": ["d6"], "element_origins": {"d6": "model"}},
    ]
    rebinds = _rebind_intergroup_flow_connectors(
        accepted, by_id, {f"g{i}": f"d{i}" for i in range(1, 7)}, {}, slide=funnel_slide
    )
    assert [(r["element_id"], r["from_group_id"], r["to_group_id"], r["axis"]) for r in rebinds] == [
        ("arrow_l2_l3", "g3", "g5", "vertical_layer"),
        ("arrow_speck", "g3", "g5", "vertical_layer"),
    ]
    assert "cap_char1" in accepted[0]["element_ids"]
    assert "cap_char2" in accepted[0]["element_ids"]


def test_text_style_fingerprint_palette_and_dense_annotation_limits(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from PIL import Image, ImageDraw
    import annotation_planner
    import image_workflow_service as iw

    # 1. Dense annotation cap scales smoothly for >=6 beats while preserving standard 1/2/3 caps
    assert annotation_planner.effective_max_suggestions("moderate", 4) == 2
    assert annotation_planner.effective_max_suggestions("strong", 5) == 3
    assert annotation_planner.effective_max_suggestions("moderate", 8) == 4
    assert annotation_planner.effective_max_suggestions("strong", 10) == 6

    # 2. Slide-1 text style fingerprint extracts deterministic palette and caches on disk
    run_dir = tmp_path / "run_fp"
    (run_dir / "planning").mkdir(parents=True)
    img_path = run_dir / "slide_001.png"
    img = Image.new("RGB", (640, 360), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 260, 200), fill=(244, 106, 56))
    draw.rectangle((320, 40, 560, 200), fill=(62, 148, 212))
    img.save(img_path)

    monkeypatch.setattr(iw, "get_setting", lambda key, default="": "")
    proj = SimpleNamespace(run_dir=str(run_dir))
    first = iw._get_or_extract_text_style_fingerprint(proj, str(img_path))
    assert first is not None
    assert first["cache_hit"] is False
    assert first["source"] == "palette_only"
    assert len(first["palette_hexes"]) >= 2
    assert first["palette_hexes"][0] in first["fingerprint_text"]

    second = iw._get_or_extract_text_style_fingerprint(proj, str(img_path))
    assert second is not None
    assert second["cache_hit"] is True
    assert second["fingerprint_text"] == first["fingerprint_text"]





