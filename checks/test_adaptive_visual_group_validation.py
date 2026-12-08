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
    assert "支持插图配文字批注" in landscape_rules
    assert "流向/分支/指向箭头" in landscape_rules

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
    assert "step3_image_v6_structured_atomic_elements" in image_workflow.read_step3_image_system_content(proj)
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

