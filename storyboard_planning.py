"""Pure Step 2 plan normalization and Visual Contract composition."""

from __future__ import annotations

from copy import deepcopy
import json
import hashlib
import logging
import re
from typing import Any, Dict, List, Optional

from scripts.visual_reveal_modes import normalize_reveal_mode

from visual_contract_service import narration_dedupe_key, normalize_visual_type

logger = logging.getLogger("PPTStudio.StoryboardPlanning")


class PlanningError(ValueError):
    """纯层规划/校验失败。

    纯层不得依赖 FastAPI：携带可选 status_code 供 service 层映射——
    status_code=400 表示确定的结构错误；status_code=0 表示由调用方
    按上下文决定（手动编辑→400，LLM 输出→502）。
    """

    def __init__(self, detail: str, status_code: int = 0) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def stable_plan_id(value: Any, prefix: str, index: int) -> str:
    text = re.sub(r"[^a-zA-Z0-9_\\-]+", "_", str(value or "").strip())
    return text or f"{prefix}_{index:03d}"


def clean_planning_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def clean_planning_block(value: Any) -> str:
    if isinstance(value, list):
        parts = [clean_planning_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        parts = [clean_planning_text(item) for item in value.values()]
        return "\n".join(part for part in parts if part)
    return "\n".join(
        line
        for line in (clean_planning_text(line) for line in str(value or "").replace("\r", "\n").split("\n"))
        if line
    )


def normalize_target_duration_sec(value: Any) -> Optional[int]:
    """Validate the optional project-level Step 2 narration duration target."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("target_duration_sec 必须为 30 到 600 之间、且每 30 秒递增的整数")
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("target_duration_sec 必须为 30 到 600 之间、且每 30 秒递增的整数") from exc
    if seconds < 30 or seconds > 600 or seconds % 30 != 0:
        raise ValueError("target_duration_sec 必须为 30 到 600 之间、且每 30 秒递增的整数")
    return seconds


def target_duration_requirement(value: Any) -> Optional[Dict[str, Any]]:
    """Return only the variable duration context required by the Step 2 model."""
    seconds = normalize_target_duration_sec(value)
    if seconds is None:
        return None
    minutes = seconds / 60
    if seconds < 60:
        label = f"{seconds} 秒"
    elif seconds % 60 == 0:
        label = f"{seconds // 60} 分钟"
    else:
        label = f"{seconds // 60} 分 30 秒"
    return {
        "target_duration_sec": seconds,
        "target_duration_label": label,
        "recommended_narration_chars": int(minutes * 280),
        "narration_chars_range": [int(minutes * 240), int(minutes * 320)],
    }


def target_duration_response(value: Any, script_plan: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Build UI-readable duration guidance without altering the stored plan."""
    requirement = target_duration_requirement(value)
    if requirement is None:
        return None
    if not isinstance(script_plan, dict):
        return requirement
    actual_chars = sum(
        len(re.sub(r"\s+", "", str(slide.get("narration") or "")))
        for slide in (script_plan.get("slides") or [])
        if isinstance(slide, dict)
    )
    estimated_seconds = round(actual_chars / 280 * 60) if actual_chars else 0
    return {
        **requirement,
        "actual_narration_chars": actual_chars,
        "estimated_duration_sec": estimated_seconds,
        "estimated_duration_delta_sec": estimated_seconds - requirement["target_duration_sec"],
    }


def normalize_slide_body(slide: Dict[str, Any]) -> str:
    body = clean_planning_block(slide.get("body") or slide.get("body_content") or slide.get("core_message"))
    if body:
        return body
    return "\n".join(point["text"] for point in normalize_body_points(slide.get("body_points")) if point.get("text"))


def normalize_body_points(value: Any, fallback_body: str = "") -> List[Dict[str, str]]:
    points = value if isinstance(value, list) else []
    normalized: List[Dict[str, str]] = []
    for index, point in enumerate(points, start=1):
        if isinstance(point, dict):
            text = clean_planning_text(point.get("text") or point.get("content") or "")
            purpose = clean_planning_text(point.get("purpose") or "")
            point_id = stable_plan_id(point.get("point_id"), "point", index)
        else:
            text = clean_planning_text(point)
            purpose = ""
            point_id = f"point_{index:03d}"
        if not text:
            continue
        normalized.append({"point_id": point_id, "text": text, "purpose": purpose})
    if not normalized and fallback_body:
        normalized.append({"point_id": "point_001", "text": clean_planning_text(fallback_body), "purpose": "正文"})
    return normalized


def normalize_narration_segments(value: Any, fallback_narration: str = "") -> List[Dict[str, str]]:
    segments = value if isinstance(value, list) else []
    normalized: List[Dict[str, str]] = []
    seen_narration: set[str] = set()
    previous_narration = ""
    for index, segment in enumerate(segments, start=1):
        if isinstance(segment, dict):
            narration = clean_planning_text(segment.get("narration") or segment.get("spoken_text") or "")
            purpose = clean_planning_text(segment.get("purpose") or segment.get("spoken_intent") or "")
            segment_id = stable_plan_id(segment.get("segment_id"), "seg", index)
        else:
            narration = clean_planning_text(segment)
            purpose = ""
            segment_id = f"seg_{index:03d}"
        if not narration or narration == previous_narration:
            continue
        narration_key = narration_dedupe_key(narration)
        if narration_key and narration_key in seen_narration:
            continue
        if narration_key:
            seen_narration.add(narration_key)
        normalized.append({"segment_id": segment_id, "narration": narration, "purpose": purpose})
        previous_narration = narration
    fallback_narration = clean_planning_text(fallback_narration)
    if not normalized and fallback_narration:
        normalized.append({"segment_id": "seg_001", "narration": fallback_narration, "purpose": "完整演讲稿"})
    return normalized


def normalize_slide_script_plan(
    plan: Dict[str, Any],
    project_title: str,
    *,
    allow_empty: bool = False,
) -> Dict[str, Any]:
    """allow_empty 供用户保存入口表达"演讲稿已全部删除"；
    LLM 生成路径（默认 False）仍把空输出视为失败。"""
    slides = plan.get("slides") if isinstance(plan, dict) else []
    if not isinstance(slides, list):
        slides = []
    if not slides and not allow_empty:
        raise PlanningError("AI 没有返回可用的 slide_script_plan.slides")
    normalized_slides: List[Dict[str, Any]] = []
    for index, slide in enumerate(slides, start=1):
        if not isinstance(slide, dict):
            continue
        slide_id = stable_plan_id(slide.get("slide_id"), "slide", index)
        if not slide_id.startswith("slide_"):
            slide_id = f"slide_{index:03d}"
        narration = clean_planning_text(
            slide.get("narration")
            or slide.get("speech")
            or slide.get("script")
            or " ".join(
                clean_planning_text(segment.get("narration") if isinstance(segment, dict) else segment)
                for segment in (slide.get("narration_segments") or [])
            )
        )
        if not narration:
            raise PlanningError(f"{slide_id} 缺少 narration")
        slide_title = clean_planning_text(slide.get("slide_title") or slide.get("title") or f"第 {index} 页")
        normalized_slides.append(
            {
                "slide_id": slide_id,
                "slide_title": slide_title,
                "narration": narration,
            }
        )
    if not normalized_slides and not allow_empty:
        raise PlanningError("AI 没有返回可用的 slide_script_plan.slides")
    return {"title": str(plan.get("title") or project_title).strip() or project_title, "slides": normalized_slides}


DIAGRAM_LAYOUT_CATALOG: tuple[Dict[str, Any], ...] = (
    # 家族 A：流程与演化类
    {
        "id": "linear_flow",
        "family": "process",
        "family_label": "流程与演化",
        "label": "横向递进流",
        "min_body": 2,
        "max_body": 4,
        "dense_max_body": 12,
        "step2_hint": "2–4 个按顺序推进的步骤或因果链（A → B → C）",
        "dense_step2_hint": "6–12 个按顺序推进的多步全景流程/S 形折返工作流（每节点 3–5 字短标）",
    },
    {
        "id": "cycle_loop",
        "family": "process",
        "family_label": "流程与演化",
        "label": "顺时针闭环循环",
        "min_body": 3,
        "max_body": 4,
        "dense_max_body": 8,
        "step2_hint": "3–4 个首尾相连的循环机制、飞轮或反馈闭环",
        "dense_step2_hint": "6–8 个首尾相连的多阶段大闭环飞轮或完整生命周期",
    },
    {
        "id": "timeline_milestones",
        "family": "process",
        "family_label": "流程与演化",
        "label": "时间轴演进",
        "min_body": 3,
        "max_body": 5,
        "dense_max_body": 8,
        "step2_hint": "3–5 个历史阶段、发展时间线或成长里程碑（过去 → 现在 → 未来）",
        "dense_step2_hint": "6–8 个年份/阶段的双排折返历史演进时间轴",
    },
    {
        "id": "funnel_filter",
        "family": "process",
        "family_label": "流程与演化",
        "label": "漏斗筛选转化",
        "min_body": 3,
        "max_body": 4,
        "dense_max_body": 10,
        "step2_hint": "3–4 个逐级收窄的独立漏斗层级（严禁额外生成包含全部子层的“漏斗总览”元素，开场引出句直接并入第 1 层旁白）",
        "dense_step2_hint": "6/8/10 个偶数元素（严禁额外生成“漏斗总览”容器组）：按“第 1 层 → 对应批注 → 第 2 层 → 对应批注…”成对交替，开场引出句直接并入第 1 层旁白",
    },
    # 家族 B：对比与决策类
    {
        "id": "versus_split",
        "family": "comparison",
        "family_label": "对比与决策",
        "label": "左右二元对比",
        "min_body": 2,
        "max_body": 4,
        "dense_max_body": 10,
        "step2_hint": "2 个（或 2 组）直接对照：误区 vs 正解、传统 vs 新法、A vs B",
        "dense_step2_hint": "6–10 个元素：左右双栏 3–5 维度逐行深度对照（或上下双轨对比）",
    },
    {
        "id": "top_flow_bottom_contrast",
        "family": "comparison",
        "family_label": "对比与决策",
        "label": "上因下果破局",
        "min_body": 3,
        "max_body": 4,
        "dense_max_body": 10,
        "step2_hint": "上排 2–3 个痛点/前因横向递进，经居中向下总箭头引出底部 1 个破局正解",
        "dense_step2_hint": "6–10 个元素：上排 3–5 步痛点链经居中向下总箭头对照下排 3–5 步破局链",
    },
    {
        "id": "fork_branching",
        "family": "comparison",
        "family_label": "对比与决策",
        "label": "起点双路径分叉",
        "min_body": 3,
        "max_body": 5,
        "dense_max_body": 9,
        "step2_hint": "第 1 个为共同起点，分叉为上路径（旧法/误区）与下路径（新法/正解）两条对比流",
        "dense_step2_hint": "7–9 个元素：第 1 个为共同起点，分叉为上路径 3–4 步旧法与下路径 3–4 步正解",
    },
    # 家族 C：拆解与层级类
    {
        "id": "radial_anatomy",
        "family": "structure",
        "family_label": "拆解与层级",
        "label": "中心放射解剖",
        "min_body": 3,
        "max_body": 5,
        "dense_max_body": 9,
        "step2_hint": "第 1 个为居中核心主图，其余 2–4 个为四周外圈引线批注（严禁描述箭头穿过内部）",
        "dense_step2_hint": "7–9 个元素：第 1 个为居中核心主图，其余 6–8 个沿外圈多方位环绕批注",
    },
    {
        "id": "pyramid_layers",
        "family": "structure",
        "family_label": "拆解与层级",
        "label": "层级架构/金字塔",
        "min_body": 3,
        "max_body": 4,
        "dense_max_body": 10,
        "step2_hint": "3–4 个独立层级（严禁额外生成包含全部子层的“金字塔/架构总览”元素，开场引出句直接并入第 1 层旁白）",
        "dense_step2_hint": "6–10 个独立模块（严禁额外生成“总览容器”组）：左侧 3–5 层金字塔配右侧成对批注（偶数），或 3 层系统多模块架构；开场引出句直接并入第 1 个实体模块旁白",
    },
    {
        "id": "tree_breakdown",
        "family": "structure",
        "family_label": "拆解与层级",
        "label": "总分树状拆解",
        "min_body": 3,
        "max_body": 5,
        "dense_max_body": 13,
        "step2_hint": "第 1 个为总概念/根因，向右侧（或下方）发散拆解出 2–4 个并列子维度",
        "dense_step2_hint": "7–13 个元素：左核心 → 中列 2–3 个主干 → 右列叶子节点的三级水平发散思维导图",
    },
    # 家族 D：矩阵、要点与聚焦类
    {
        "id": "quadrant_matrix",
        "family": "matrix_focus",
        "family_label": "矩阵与聚焦",
        "label": "2×2 四象限/矩阵",
        "min_body": 4,
        "max_body": 4,
        "dense_max_body": 12,
        "step2_hint": "4 个按双维度划分的象限类别，或 4 个平级无流向箭头的并列要点",
        "dense_step2_hint": "6–12 个平级独立卡片组成的 2×3 / 3×3 / 3×4 全景能力矩阵（无箭头）",
    },
    {
        "id": "hero_focus",
        "family": "matrix_focus",
        "family_label": "矩阵与聚焦",
        "label": "单核聚焦/左图右文",
        "min_body": 1,
        "max_body": 3,
        "dense_max_body": 7,
        "step2_hint": "1 个核心大视觉（引入/隐喻/金句），或 1 个大主视觉配右侧 1–2 个精炼要点",
        "dense_step2_hint": "5–7 个元素：左侧 1 个大核心主图配右侧 2 列多行独立要点卡片",
    },
)

VALID_DIAGRAM_LAYOUTS = tuple(item["id"] for item in DIAGRAM_LAYOUT_CATALOG)

_PORTRAIT_PREFERRED_LAYOUTS = (
    "linear_flow",
    "timeline_milestones",
    "funnel_filter",
    "versus_split",
    "top_flow_bottom_contrast",
    "pyramid_layers",
    "tree_breakdown",
    "radial_anatomy",
    "hero_focus",
)


def diagram_layout_catalog_summary() -> List[Dict[str, Any]]:
    return [dict(item) for item in DIAGRAM_LAYOUT_CATALOG]


def normalize_diagram_layout(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return raw if raw in VALID_DIAGRAM_LAYOUTS else ""


def build_step2_diagram_layout_guide(
    *,
    is_portrait: bool = False,
    layout_density: str = "standard",
) -> str:
    dense = str(layout_density or "standard").strip().lower() == "dense" and not is_portrait
    lines = [
        "请为每页按逻辑关系从以下 12 种信息图蓝图（`diagram_layout`）中选择最贴合的唯一枚举值（无合适结构时可省略）："
    ]
    current_family = ""
    for item in DIAGRAM_LAYOUT_CATALOG:
        if item["family_label"] != current_family:
            current_family = item["family_label"]
            lines.append(f"【{current_family}】")
        hint = item["dense_step2_hint"] if dense else item["step2_hint"]
        lines.append(f"- `{item['id']}`（{item['label']}）：{hint}；")
    lines.append(
        "【防嵌套总览组铁律】画面每个 body 元素必须对应一块互不重叠的独立图形区域（供后续 AI Mask 像素互斥拆分）。"
        "对于 `funnel_filter`、`pyramid_layers`、`linear_flow`、`timeline_milestones`、`versus_split`、`top_flow_bottom_contrast`、`quadrant_matrix`，"
        "严禁为承接开场总领句而额外新建“四层漏斗主体/整体金字塔/整套流程图/整体对比总览”这类包含后续子元素的容器组——"
        "请直接把开场总领句无缝并入第 1 个实体子元素（`el_001`）的 `narration` 开头，确保各元素严格互斥、不吞并子层。"
    )
    if dense:
        lines.append(
            "【高密度全景页规划纪律】当前启用高密度全景模式，单页可规划 6–13 个彼此独立的 body 元素（按逻辑骨架排布）；"
            "为保证清晰度与精准拆分，每个高密度元素的画面短标签严格控制在 3–5 个核心汉字（如“1 找痛点”“意图识别”），避免塞入长句小字。"
        )
    if is_portrait:
        preferred = " / ".join(_PORTRAIT_PREFERRED_LAYOUTS)
        lines.append(
            f"竖屏 9:16 优先选用纵向友好蓝图（{preferred}），系统会自动将其映射为纵向展开结构。"
        )
    return "\n".join(lines)


def normalize_visual_elements(value: Any) -> List[Dict[str, str]]:
    elements = value if isinstance(value, list) else []
    normalized: List[Dict[str, str]] = []
    for index, element in enumerate(elements, start=1):
        if not isinstance(element, dict):
            continue
        role = str(element.get("role") or "body").strip().lower()
        if role in {"content_body", "body_content"}:
            role = "body"
        visual_description = clean_planning_text(
            element.get("visual_description")
            or element.get("visible_text")
            or element.get("text")
            or ""
        )
        narration = clean_planning_text(element.get("narration") or "")
        visual_type = normalize_visual_type(element.get("visual_type"), has_text=bool(visual_description))
        if not visual_description:
            continue
        normalized.append(
            {
                "element_id": stable_plan_id(element.get("element_id"), "el", index),
                "role": role,
                "visual_type": visual_type,
                "visual_description": visual_description,
                "narration": narration,
                # Existing plans did not have this field.  Defaulting to
                # sequential preserves the former strict Mask/reveal contract.
                "reveal_mode": normalize_reveal_mode(element.get("reveal_mode")),
            }
        )
    return normalized


def narration_sequence_key(value: Any) -> str:
    """Compare Step A narration with Step B fragments without hiding punctuation changes."""
    return re.sub(r"\s+", "", clean_planning_text(value))


def validate_slide_visual_mapping(
    slide_id: str,
    elements: List[Dict[str, str]],
    script_slide: Optional[Dict[str, Any]] = None,
    *,
    require_title: bool = True,
) -> None:
    title_elements = [element for element in elements if element.get("role") == "title"]
    body_elements = [element for element in elements if element.get("role") == "body"]
    unsupported_roles = sorted({
        str(element.get("role") or "")
        for element in elements
        if element.get("role") not in {"title", "body"}
    })
    if unsupported_roles:
        raise PlanningError(
            f"{slide_id} 包含不参与一对一旁白映射的 role: {', '.join(unsupported_roles)}。"
            "系统不使用页面副标题；装饰由生图阶段处理，visual_elements 只能包含 title 和 body。"
        )
    if require_title:
        if len(title_elements) != 1 or not elements or elements[0].get("role") != "title":
            raise PlanningError(f"{slide_id} 必须以且仅以一个 title 元素开头")
    else:
        if title_elements:
            raise PlanningError(f"{slide_id} 已关闭页面主标题，不应输出 role=title 元素")
    if not body_elements:
        raise PlanningError(f"{slide_id} 至少需要一个 body 视觉元素")
    title = title_elements[0] if title_elements else None
    if title is not None and title.get("visual_type") != "text":
        raise PlanningError(f"{slide_id} 的 title 必须使用 text 形式")
    for element in elements:
        if not str(element.get("narration") or "").strip():
            raise PlanningError(
                f"{slide_id} 的 {element.get('element_id') or 'visual element'} 没有对应演讲片段"
            )
    if not isinstance(script_slide, dict):
        return
    expected_title = clean_planning_text(script_slide.get("slide_title") or "")
    if title is not None and expected_title and clean_planning_text(title.get("visual_description")) != expected_title:
        # LLM 偶发为标题 visual_description 添加前缀/后缀/装饰说明。
        # 自动用 expected_title 覆盖，保证后续生图/Mask 拿到的是与 slide_title
        # 严格一致的标题文字，避免整个分镜生成因此卡住。
        logger.warning(
            "%s 的标题 visual_description 与 slide_title 不一致，已自动覆盖: %r -> %r",
            slide_id, title.get("visual_description"), expected_title,
        )
        title["visual_description"] = expected_title
    source_narration = clean_planning_text(script_slide.get("narration") or "")
    combined_narration = "".join(str(element.get("narration") or "") for element in elements)
    if narration_sequence_key(combined_narration) != narration_sequence_key(source_narration):
        # LLM 偶发对旁白进行改写或漏字段，导致拼接无法还原 Step A 演讲稿。
        # 自动按元素顺序从源演讲稿重建旁白，避免整个分镜生成因此卡住。
        logger.warning(
            "%s 的视觉元素演讲片段未能完整还原 Step A 演讲稿，已自动从源演讲稿重建",
            slide_id,
        )
        _reassign_narrations_from_source(elements, source_narration)




def _reassign_narrations_from_source(
    elements: List[Dict[str, str]],
    source_narration: str,
) -> None:
    """把源演讲稿按元素顺序切分，重新分配给所有视觉元素。

    当 LLM 返回的旁白片段无法完整还原 Step A 演讲稿时调用，保证每个
    元素都有非空旁白、且拼接后仍能还原原文，避免校验失败导致流水线卡住。
    """
    source = clean_planning_text(source_narration)
    if not source or not elements:
        return
    # Recover original punctuation without moving already aligned words.
    def content(text: str) -> str:
        return re.sub(r"[\s。！？；，、]", "", text)

    keys = [content(str(e.get("narration") or "")) for e in elements]
    if all(keys) and "".join(keys) == content(source):
        positions = [i for i, char in enumerate(source) if content(char)]
        cursor = start = 0
        for key, element in zip(keys, elements):
            cursor += len(key)
            end = positions[cursor] if cursor < len(positions) else len(source)
            element["narration"] = source[start:end].strip()
            start = end
        return

    # Keep verbatim prefix/suffix spans around a localized omission.
    left, right = 0, len(elements)
    remainder = source
    while left + 1 < right:
        prefix = str(elements[left].get("narration") or "").strip()
        if not prefix or not remainder.startswith(prefix):
            break
        remainder = remainder[len(prefix):].lstrip()
        left += 1
    while left + 1 < right:
        suffix = str(elements[right - 1].get("narration") or "").strip()
        if not suffix or not remainder.endswith(suffix):
            break
        remainder = remainder[:-len(suffix)].rstrip()
        right -= 1
    if len(content(remainder)) >= right - left:
        elements = elements[left:right]
        source = remainder

    # A unique interior verbatim span can anchor two independent repairs.
    # Reject repeated phrases and leave enough text on each side.
    count = len(elements)
    for i in sorted(range(1, count - 1), key=lambda i: abs(i - count // 2)):
        anchor = str(elements[i].get("narration") or "").strip()
        if len(content(anchor)) < 3 or source.count(anchor) != 1:
            continue
        before, _, after = source.partition(anchor)
        if len(content(before)) < i or len(content(after)) < count - i - 1:
            continue
        if sum(str(e.get("narration") or "").strip() == anchor for e in elements) != 1:
            continue
        _reassign_narrations_from_source(elements[:i], before)
        _reassign_narrations_from_source(elements[i+1:], after)
        return
    per = len(source) // count
    extra = len(source) % count
    start = 0
    for index, element in enumerate(elements):
        size = per + (1 if index < extra else 0)
        element["narration"] = source[start:start + size].strip()
        start += size


def auto_fill_empty_narrations(
    elements: List[Dict[str, str]],
    source_narration: str,
) -> bool:
    """为 narration 为空的视觉元素自动回填片段。

    LLM 偶发漏掉某个元素的 narration 字段。本函数从原始演讲稿中减去已有非空
    片段，将剩余文本按顺序分配给空 narration 元素，使整体拼接仍能还原原文。

    返回 True 表示全部空元素已回填（或原本就没有空元素）。
    """
    source = clean_planning_text(source_narration)
    if not source:
        return all(clean_planning_text(e.get("narration") or "") for e in elements)

    empty_indices = [
        i for i, e in enumerate(elements)
        if not clean_planning_text(e.get("narration") or "")
    ]
    if not empty_indices:
        return True  # 没有空 narration，无需回填

    # 用占位符在 source 中标记已使用片段
    PLACEHOLDER = "\uFFFF"
    marked = source
    for elem in elements:
        seg = clean_planning_text(elem.get("narration") or "")
        if not seg:
            continue
        # 在尚未标记的部分中查找片段
        search_text = marked.replace(PLACEHOLDER, "")
        pos = search_text.find(seg)
        if pos < 0:
            continue  # 片段不在原文中（可能 LLM 改写了），跳过
        # 将 pos 映射回 marked 中的实际位置
        real_pos = 0
        count = 0
        for ci, ch in enumerate(marked):
            if ch != PLACEHOLDER:
                if count == pos:
                    real_pos = ci
                    break
                count += 1
        marked = marked[:real_pos] + PLACEHOLDER * len(seg) + marked[real_pos + len(seg):]

    # 提取未分配的文本块（非占位符的连续片段）
    remaining_blocks = [b for b in marked.split(PLACEHOLDER) if b.strip()]

    if len(empty_indices) == len(remaining_blocks):
        for idx, block in zip(empty_indices, remaining_blocks):
            elements[idx]["narration"] = block.strip()
        return True

    # 剩余块数与空元素数不匹配时，尝试把全部剩余文本合并给唯一空元素
    if len(empty_indices) == 1 and remaining_blocks:
        elements[empty_indices[0]]["narration"] = "".join(remaining_blocks).strip()
        return True

    # 多个空元素且存在剩余文本时，按元素顺序均分剩余文本，
    # 保证拼接后仍能还原源演讲稿，避免整个分镜生成因此卡住。
    if len(empty_indices) > 1 and remaining_blocks:
        remainder = clean_planning_text("".join(remaining_blocks))
        if remainder:
            count = len(empty_indices)
            per = len(remainder) // count
            extra = len(remainder) % count
            start = 0
            for rank, index in enumerate(empty_indices):
                size = per + (1 if rank < extra else 0)
                elements[index]["narration"] = remainder[start:start + size].strip()
                start += size
            return True

    # 无法精确回填
    return False


def normalize_slide_visual_plan(
    plan: Dict[str, Any],
    script_plan: Optional[Dict[str, Any]] = None,
    *,
    require_title: bool = True,
    layout_mode: Optional[str] = None,
) -> Dict[str, Any]:
    slides = plan.get("slides") if isinstance(plan, dict) else []
    if not isinstance(slides, list) or not slides:
        raise PlanningError("AI 没有返回可用的 slide_visual_plan.slides")
    script_by_id = {
        str(slide.get("slide_id") or "").strip(): slide
        for slide in ((script_plan or {}).get("slides") or [])
        if isinstance(slide, dict)
    }
    normalized_slides: List[Dict[str, Any]] = []
    for index, slide in enumerate(slides, start=1):
        if not isinstance(slide, dict):
            continue
        slide_id = stable_plan_id(slide.get("slide_id"), "slide", index)
        if not slide_id.startswith("slide_"):
            slide_id = f"slide_{index:03d}"
        elements = normalize_visual_elements(slide.get("visual_elements"))
        if not elements:
            raise PlanningError(f"{slide_id} 缺少 visual_elements")
        script_slide = script_by_id.get(slide_id)
        if script_slide:
            source_narration = clean_planning_text(script_slide.get("narration") or "")
            if not auto_fill_empty_narrations(elements, source_narration) and source_narration:
                # 空旁白无法从剩余文本精确回填（如 title 为空旁白，而其余元素已
                # 完整覆盖源演讲稿导致剩余文本为空）时，按元素顺序从源演讲稿等分
                # 重建，保证所有元素旁白非空且拼接仍能还原原文，避免严格校验直接
                # 500 导致整个分镜生成卡死。
                _reassign_narrations_from_source(elements, source_narration)
        validate_slide_visual_mapping(
            slide_id,
            elements,
            script_slide,
            require_title=require_title,
        )
        slide_record: Dict[str, Any] = {"slide_id": slide_id, "visual_elements": elements}
        allow_diagram_layout = str(layout_mode or "").strip().lower() != "classic_ppt"
        if allow_diagram_layout:
            diagram_layout = normalize_diagram_layout(slide.get("diagram_layout"))
            if diagram_layout:
                slide_record["diagram_layout"] = diagram_layout
        normalized_slides.append(slide_record)
    if not normalized_slides:
        raise PlanningError("AI 没有返回可用的 slide_visual_plan.slides")
    # Completeness check: all script_plan slides must be present.
    if script_by_id:
        returned_ids = {s["slide_id"] for s in normalized_slides}
        missing_ids = [sid for sid in script_by_id if sid not in returned_ids]
        if missing_ids:
            raise PlanningError(
                f"AI 只返回了 {len(normalized_slides)}/{len(script_by_id)} 张幻灯片的可视化规划，"
                f"缺少: {', '.join(missing_ids[:5])}{'…' if len(missing_ids) > 5 else ''}"
            )
    return {"slides": normalized_slides}


def _is_portrait_canvas(canvas_profile: Any = None) -> bool:
    if isinstance(canvas_profile, dict):
        return str(canvas_profile.get("orientation") or "").strip().lower() == "portrait"
    if isinstance(canvas_profile, str):
        lowered = canvas_profile.lower()
        return "portrait" in lowered or "9_16" in lowered or "9:16" in lowered
    return False


def _narration_char_count(text: Any) -> int:
    return len(re.sub(r"\s+", "", str(text or "")))


def audit_slide_script_balance(
    script_plan: Dict[str, Any],
    *,
    canvas_profile: Any = None,
    target_duration_sec: Any = None,
    layout_density: str = "standard",
) -> Dict[str, Any]:
    """Audit Step 2A per-slide narration length balance and optional duration target.

    Pure deterministic check used to trigger at most one bounded rebalancing pass
    when an LLM output produces severely overcrowded, overly fragmented, or
    heavily imbalanced slide scripts.
    """
    slides = [s for s in (script_plan.get("slides") or []) if isinstance(s, dict)]
    portrait = _is_portrait_canvas(canvas_profile)
    dense = str(layout_density or "standard").strip().lower() == "dense"
    if dense:
        rec_min, rec_max = (60, 140) if portrait else (90, 220)
        min_hard = 25
        max_hard = 200 if portrait else 320
    else:
        rec_min, rec_max = (35, 75) if portrait else (45, 95)
        min_hard = 20
        max_hard = 115 if portrait else 135

    slide_counts: List[Dict[str, Any]] = []
    counts: List[int] = []
    issues: List[Dict[str, Any]] = []
    penalty = 0.0

    for slide in slides:
        sid = str(slide.get("slide_id") or "")
        n_chars = _narration_char_count(slide.get("narration"))
        counts.append(n_chars)
        slide_counts.append({"slide_id": sid, "chars": n_chars})

    if not counts:
        return {
            "passed": True,
            "issues": [],
            "penalty_score": 0.0,
            "slide_char_counts": [],
            "min_chars": 0,
            "max_chars": 0,
            "median_chars": 0.0,
            "total_chars": 0,
            "recommended_range": [rec_min, rec_max],
        }

    sorted_counts = sorted(counts)
    mid = len(sorted_counts) // 2
    median_chars = (
        float(sorted_counts[mid])
        if len(sorted_counts) % 2 == 1
        else (sorted_counts[mid - 1] + sorted_counts[mid]) / 2.0
    )
    min_chars = sorted_counts[0]
    max_chars = sorted_counts[-1]
    total_chars = sum(counts)

    for item in slide_counts:
        sid = item["slide_id"]
        c = item["chars"]
        if c > max_hard:
            overflow = c - max_hard
            penalty += 1.0 + overflow / 40.0
            issues.append(
                {
                    "type": "slide_too_long",
                    "slide_id": sid,
                    "chars": c,
                    "limit": max_hard,
                    "suggestion": f"{sid} 旁白共 {c} 字（超过上限 {max_hard} 字），建议拆成 2 页以减轻单页视觉压力",
                }
            )
        elif len(counts) >= 2 and c < min_hard:
            deficit = min_hard - c
            penalty += 1.0 + deficit / 15.0
            issues.append(
                {
                    "type": "slide_too_short",
                    "slide_id": sid,
                    "chars": c,
                    "limit": min_hard,
                    "suggestion": f"{sid} 旁白仅 {c} 字（低于下限 {min_hard} 字），建议并入相邻页或补充必要过渡说明",
                }
            )

    if len(counts) >= 3 and median_chars > 0:
        ratio = max_chars / median_chars
        spread = max_chars - min_chars
        if ratio > 2.2 and spread > 85:
            penalty += (ratio - 2.0) * 1.5
            issues.append(
                {
                    "type": "slide_length_imbalanced",
                    "max_chars": max_chars,
                    "min_chars": min_chars,
                    "median_chars": round(median_chars, 1),
                    "ratio": round(ratio, 2),
                    "suggestion": (
                        f"页间旁白长度明显失衡（最长 {max_chars} 字、最短 {min_chars} 字、中位数 {median_chars:.0f} 字），"
                        f"请将偏长页拆匀、过短页合并，使各页尽量落在 {rec_min}–{rec_max} 字区间"
                    ),
                }
            )

    req = target_duration_requirement(target_duration_sec)
    if req is not None:
        est_sec = round(total_chars / 280 * 60) if total_chars else 0
        target_sec = int(req["target_duration_sec"])
        rel_err = abs(est_sec - target_sec) / max(1, target_sec)
        if rel_err > 0.25:
            penalty += rel_err * 3.0
            issues.append(
                {
                    "type": "total_duration_out_of_range",
                    "estimated_sec": est_sec,
                    "target_sec": target_sec,
                    "total_chars": total_chars,
                    "recommended_chars": req["recommended_narration_chars"],
                    "suggestion": (
                        f"整套旁白预估 {est_sec} 秒（{total_chars} 字），偏离目标 {target_sec} 秒"
                        f"（推荐 {req['narration_chars_range'][0]}–{req['narration_chars_range'][1]} 字），请在不虚构事实的前提下调整详略"
                    ),
                }
            )

    return {
        "passed": len(issues) == 0,
        "issues": issues,
        "penalty_score": round(penalty, 4),
        "slide_char_counts": slide_counts,
        "min_chars": min_chars,
        "max_chars": max_chars,
        "median_chars": round(median_chars, 1),
        "total_chars": total_chars,
        "recommended_range": [rec_min, rec_max],
    }


def build_step2_script_user_prompt(
    *,
    project_title: str,
    article_content: str,
    generation_requirement: str,
    target_duration_sec: Any = None,
    canvas_profile: Any = None,
    layout_density: str = "standard",
) -> str:
    user_input = {
        "project_title": project_title,
        "article_content": article_content,
    }
    if str(generation_requirement or "").strip():
        user_input["generation_requirement"] = str(generation_requirement).strip()
    prompt = json.dumps(user_input, ensure_ascii=False, indent=2)
    portrait = _is_portrait_canvas(canvas_profile)
    dense = str(layout_density or "standard").strip().lower() == "dense"
    if dense:
        rec_min, rec_max = (60, 140) if portrait else (90, 220)
        max_hard = 200 if portrait else 320
    else:
        rec_min, rec_max = (35, 75) if portrait else (45, 95)
        max_hard = 115 if portrait else 135
    canvas_label = "9:16 竖屏" if portrait else "16:9 横屏"
    pacing_lines = [
        f"当前画布为 {canvas_label}，单页旁白推荐控制在 {rec_min}–{rec_max} 字（约 {round(rec_min / 4.6)}–{round(rec_max / 4.6)} 秒口播），",
        f"单页严禁超过 {max_hard} 字（避免画面塞满）、尽量不低于 25 字（避免一闪而过），整套各页长度保持相对均衡。",
    ]
    if dense:
        pacing_lines.append(
            "【高密度全景页模式已开启】当文章包含完整的多步工作流、多级思维导图、多层系统架构、多维对比或九宫格能力体系时，"
            "优先把同一完整知识全景收拢在同一页内用清晰分句讲透（便于后续 Step B 拆出 6–12 个独立视觉节点），不要强行拆碎成过多稀疏小页。"
        )
    requirement = target_duration_requirement(target_duration_sec)
    if requirement is not None:
        mid_per_slide = (rec_min + rec_max) / 2.0
        est_slides_lo = max(1, int(round(requirement["narration_chars_range"][0] / max(1.0, rec_max))))
        est_slides_hi = max(est_slides_lo, int(round(requirement["narration_chars_range"][1] / max(1.0, rec_min))))
        pacing_lines.append(
            f"结合目标总时长 {requirement['target_duration_label']}（约 {requirement['recommended_narration_chars']} 字），"
            f"参考页数范围约 {est_slides_lo}–{est_slides_hi} 页（平均每页约 {int(round(mid_per_slide))} 字）。"
        )
    if dense:
        prompt += "\n\n<CanvasDensityMode>dense</CanvasDensityMode>"
    prompt += "\n\n<PacingConstraint>\n" + "\n".join(pacing_lines) + "\n</PacingConstraint>"
    if requirement is None:
        return prompt
    return (
        prompt
        + "\n\n<DurationConstraint>\n"
        + f"本项目整套旁白的目标口播时长为 {requirement['target_duration_label']}（{requirement['target_duration_sec']} 秒）。\n"
        + f"推荐总字数约 {requirement['recommended_narration_chars']} 字，合理范围为 "
        + f"{requirement['narration_chars_range'][0]}–{requirement['narration_chars_range'][1]} 字。\n"
        + "请按内容重要性为各页分配旁白长度，优先讲清关键推理；不得用重复、空话、虚构事实或人为拆碎内容来凑时长。\n"
        + "这只是演讲稿规划目标，最终视频以实际合成音频时长为准，不应通过拉伸或裁切音频满足该目标。\n"
        + "</DurationConstraint>"
    )


def build_step2_script_repair_user_prompt(
    *,
    project_title: str,
    article_content: str,
    generation_requirement: str,
    previous_script_plan: Dict[str, Any],
    audit_result: Dict[str, Any],
    target_duration_sec: Any = None,
    canvas_profile: Any = None,
    layout_density: str = "standard",
) -> str:
    """Build a bounded one-shot rebalancing prompt for Step 2A."""
    base = build_step2_script_user_prompt(
        project_title=project_title,
        article_content=article_content,
        generation_requirement=generation_requirement,
        target_duration_sec=target_duration_sec,
        canvas_profile=canvas_profile,
        layout_density=layout_density,
    )
    issues_text = "\n".join(
        f"- {item.get('suggestion') or item.get('type')}"
        for item in (audit_result.get("issues") or [])
    )
    return (
        base
        + "\n\n<PreviousScriptPlan>\n"
        + json.dumps(previous_script_plan, ensure_ascii=False, indent=2)
        + "\n</PreviousScriptPlan>\n"
        + "\n<BalanceAuditIssues>\n"
        + issues_text
        + "\n</BalanceAuditIssues>\n"
        + "\n请基于上一版演讲稿做一次节奏均衡调整并重新输出完整 JSON（根字段仍只有 title 和 slides）：\n"
        + "- 对超长页按自然语义边界拆分为 2 页；对过短页并入相邻页或补充必要的自然衔接；\n"
        + "- 保持文章事实完整与认知顺序连贯，不得凭空虚构事实，重新连续编号 slide_001..slide_NNN。"
    )


def build_step2_visual_user_prompt(
    script_plan: Dict[str, Any],
    *,
    canvas_profile: Any = None,
    title_enabled: bool = True,
    layout_mode: Optional[str] = None,
    layout_density: str = "standard",
) -> str:
    minimal_script_plan = {
        "title": str(script_plan.get("title") or "").strip(),
        "slides": [
            {
                "slide_id": str(slide.get("slide_id") or "").strip(),
                "slide_title": str(slide.get("slide_title") or "").strip(),
                "narration": str(slide.get("narration") or "").strip(),
            }
            for slide in (script_plan.get("slides") or [])
            if isinstance(slide, dict)
        ],
    }
    base = json.dumps({"slide_script_plan": minimal_script_plan}, ensure_ascii=False, indent=2)
    resolved_layout_mode = str(layout_mode or "").strip().lower()
    if resolved_layout_mode not in {"classic_ppt", "open_canvas"}:
        resolved_layout_mode = "open_canvas" if not title_enabled else "classic_ppt"
    resolved_density = "dense" if str(layout_density or "").strip().lower() == "dense" else "standard"
    if not title_enabled:
        base += (
            "\n\n<TitleDisplayMode>disabled</TitleDisplayMode>\n"
            "当前项目已关闭画面主标题：\n"
            "- 每页不要输出 `role=\"title\"` 元素，`slide_title` 仅作后台页名不画进画面；\n"
            "- `el_001` 直接从第一个 `role=\"body\"` 正文视觉元素开始，全部 `body` 元素的 `narration` 连续无缝拼接逐字还原整页演讲稿（含开场句）。"
        )
    orientation = ""
    if isinstance(canvas_profile, dict):
        orientation = str(canvas_profile.get("orientation") or "").strip().lower()
    elif isinstance(canvas_profile, str):
        lowered = canvas_profile.lower()
        orientation = "portrait" if ("portrait" in lowered or "9_16" in lowered or "9:16" in lowered) else ""
    if resolved_layout_mode == "open_canvas":
        if resolved_density == "dense" and orientation != "portrait":
            base += "\n\n<CanvasDensityMode>dense</CanvasDensityMode>"
        base += (
            "\n\n<LayoutMode>open_canvas</LayoutMode>\n"
            "当前项目启用开放画布信息图模式：\n"
            + build_step2_diagram_layout_guide(
                is_portrait=(orientation == "portrait"),
                layout_density=resolved_density,
            )
        )
    elif not title_enabled:
        base += (
            "\n\n<LayoutMode>classic_ppt</LayoutMode>\n"
            "当前项目使用经典 PPT 版式（规整分栏/卡片/网格）：不要输出 `diagram_layout` 字段。"
        )
    if orientation == "portrait":
        base += (
            "\n\n<CanvasLayoutHint>\n"
            "当前画布为 9:16 竖屏（1080×1920，窄高结构）。\n"
            "请为每个 body 规划适合纵向分层堆叠的简洁视觉单元，严禁设计横向三列并排卡片或宽幅左右对比大图；"
            "画面短标签精炼、字号可读，避免在窄屏内塞入过多细碎节点。\n"
            "</CanvasLayoutHint>"
        )
    return base


def build_step2_visual_repair_user_prompt(
    script_plan: Dict[str, Any],
    previous_visual_plan: Dict[str, Any],
    validation_error: str,
    *,
    canvas_profile: Any = None,
    title_enabled: bool = True,
    layout_mode: Optional[str] = None,
    layout_density: str = "standard",
) -> str:
    """Ask the planner for one bounded, full-plan repair after an atomicity failure."""
    previous_mapping = {
        "slides": [
            {
                "slide_id": slide.get("slide_id"),
                "visual_elements": [
                    {key: value for key, value in element.items() if key != "reveal_mode"}
                    for element in (slide.get("visual_elements") or [])
                    if isinstance(element, dict)
                ],
                **(
                    {"diagram_layout": slide.get("diagram_layout")}
                    if slide.get("diagram_layout") and str(layout_mode or "").strip().lower() != "classic_ppt"
                    else {}
                ),
            }
            for slide in (previous_visual_plan.get("slides") or [])
            if isinstance(slide, dict)
        ]
    }
    return (
        build_step2_visual_user_prompt(
            script_plan,
            canvas_profile=canvas_profile,
            title_enabled=title_enabled,
            layout_mode=layout_mode,
            layout_density=layout_density,
        )
        + "\n\n<PreviousVisualPlan>\n"
        + json.dumps(previous_mapping, ensure_ascii=False, indent=2)
        + "\n</PreviousVisualPlan>\n"
        + "\n<ValidationFailure>\n"
        + str(validation_error or "").strip()
        + "\n</ValidationFailure>\n"
        + "\n请基于上一版完整修复并重新输出全部 slides。对被指出含多个独立语义画面的元素，"
        + "若原旁白有自然边界则拆成多个 body 元素，并连续分配原文；否则设计成统一画面结构。"
        + "本阶段不决定出现方式，不输出 reveal_mode。"
        + "不要省略未报错页面，不要改写 slide_id 或演讲稿。"
    )


def element_visible_text(element: Dict[str, str], index: int) -> str:
    description = str(element.get("visual_description") or "").strip()
    if description:
        return description[:32]
    return f"视觉元素 {index}"


def compose_visual_contract_from_plans(
    script_plan: Dict[str, Any],
    visual_plan: Dict[str, Any],
    project_id: str,
    project_title: str,
    *,
    title_enabled: bool = True,
    layout_mode: Optional[str] = None,
    layout_density: str = "standard",
) -> Dict[str, Any]:
    script_slides = script_plan.get("slides") if isinstance(script_plan, dict) else []
    visual_slides = visual_plan.get("slides") if isinstance(visual_plan, dict) else []
    if not isinstance(script_slides, list) or not script_slides:
        raise PlanningError("slide_script_plan.json 缺少 slides", status_code=400)
    if not isinstance(visual_slides, list) or not visual_slides:
        raise PlanningError("slide_visual_plan.json 缺少 slides", status_code=400)

    visual_by_id = {
        str(slide.get("slide_id") or "").strip(): slide
        for slide in visual_slides
        if isinstance(slide, dict)
    }
    subtitle_policy = "no_slides_have_subtitle"
    slides: List[Dict[str, Any]] = []
    for slide_index, script_slide in enumerate(script_slides, start=1):
        if not isinstance(script_slide, dict):
            continue
        slide_id = str(script_slide.get("slide_id") or f"slide_{slide_index:03d}").strip()
        visual_slide = visual_by_id.get(slide_id)
        if not isinstance(visual_slide, dict):
            raise PlanningError(f"{slide_id} 缺少对应的 visual plan", status_code=400)
        body_points = script_slide.get("body_points") if isinstance(script_slide.get("body_points"), list) else []
        visual_groups: List[Dict[str, Any]] = []
        narration_beats: List[Dict[str, Any]] = []
        for element_index, element in enumerate(visual_slide.get("visual_elements") or [], start=1):
            if not isinstance(element, dict):
                continue
            element_id = stable_plan_id(element.get("element_id"), "el", element_index)
            group_id = f"{slide_id}_{element_id}"
            content_unit_id = f"{slide_id}_unit_{element_index:03d}"
            role = str(element.get("role") or "body").strip().lower()
            role = "decoration" if role == "decoration" else ("title" if role == "title" else ("subtitle" if role == "subtitle" else "content_body"))
            visible_text = element_visible_text(element, element_index)
            description = str(element.get("visual_description") or visible_text).strip()
            narration = str(element.get("narration") or "").strip()
            narration_function_value = str(element.get("narration_function") or element.get("visual_description") or visible_text or "").strip()
            visual_type = normalize_visual_type(element.get("visual_type"))
            reveal_mode = normalize_reveal_mode(element.get("reveal_mode"))
            display_text = description if visual_type == "text" else ""
            group = {
                "id": group_id,
                "element_id": element_id,
                "role": role,
                "visible_text": visible_text,
                "display_text": display_text,
                "visual_anchor": description,
                "narration_function": narration_function_value,
                "reveal_order": element_index,
                "reveal_mode": reveal_mode,
                "content_unit_id": content_unit_id,
                "mask_target": description,
                "visual_type": visual_type,
            }
            visual_groups.append(group)
            if narration:
                narration_beats.append(
                    {
                        "id": f"{slide_id}_beat_{len(narration_beats) + 1:03d}",
                        "group_id": group_id,
                        "visible_anchor": visible_text,
                        "spoken_intent": narration_function_value,
                        "spoken_text": narration,
                        "content_unit_id": content_unit_id,
                    }
                )
        if not visual_groups:
            raise PlanningError(f"{slide_id} 没有可合成的 visual elements", status_code=400)
        if not narration_beats:
            raise PlanningError(f"{slide_id} 没有可合成的 narration beats", status_code=400)
        body_content = [
            str(point.get("text") or "").strip()
            for point in body_points
            if isinstance(point, dict) and point.get("text")
        ]
        if not body_content and str(script_slide.get("body") or "").strip():
            body_content = [str(script_slide.get("body") or "").strip()]
        if not body_content:
            body_content = [
                str(group.get("visible_text") or "").strip()
                for group in visual_groups
                if group.get("role") == "content_body" and str(group.get("visible_text") or "").strip()
            ]
        has_title_group = any(group.get("role") == "title" for group in visual_groups)
        slide_payload: Dict[str, Any] = {
            "slide_id": slide_id,
            "main_title": str(script_slide.get("slide_title") or f"第 {slide_index} 页").strip(),
            "show_title": has_title_group,
            "subtitle": "",
            "core_message": "；".join(body_content),
            "body_content": body_content,
            "visual_groups": visual_groups,
            "narration_beats": narration_beats,
        }
        resolved_layout_mode = str(layout_mode or "").strip().lower()
        if resolved_layout_mode not in {"classic_ppt", "open_canvas"}:
            resolved_layout_mode = "open_canvas" if not title_enabled else "classic_ppt"
        if resolved_layout_mode == "open_canvas":
            diagram_layout = normalize_diagram_layout(visual_slide.get("diagram_layout"))
            if diagram_layout:
                slide_payload["diagram_layout"] = diagram_layout
        slides.append(slide_payload)
    effective_policy_layout_mode = str(layout_mode or "").strip().lower()
    if effective_policy_layout_mode not in {"classic_ppt", "open_canvas"}:
        effective_policy_layout_mode = "open_canvas" if not title_enabled else "classic_ppt"
    effective_policy_density = "dense" if str(layout_density or "").strip().lower() == "dense" else "standard"
    return {
        "version": "visual_contract_v1",
        "presentation_policy": {
            "subtitle_policy": subtitle_policy,
            "subtitle_decided_by": "system_no_subtitle_contract",
            "title_policy": "required" if title_enabled else "disabled",
            "layout_mode": effective_policy_layout_mode,
            "layout_density": effective_policy_density,
            "visual_narration_mapping": "one_visual_element_to_one_narration_beat_v1",
        },
        "topic": {
            "topic_id": "topic_" + project_id,
            "topic_name": project_title,
            "topic_summary": "",
        },
        "slides": slides,
    }



def _step2_script_plan_fingerprint(plan: Dict[str, Any]) -> str:
    source = {
        "title": str(plan.get("title") or ""),
        "slides": [
            {
                "slide_id": str(slide.get("slide_id") or ""),
                "slide_title": str(slide.get("slide_title") or ""),
                "narration": str(slide.get("narration") or ""),
            }
            for slide in (plan.get("slides") or [])
            if isinstance(slide, dict)
        ],
    }
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()




def stamp_step2_contract_topic(
    contract: Dict[str, Any], project_id: str, project_title: str, article_summary: str,
) -> Dict[str, Any]:
    """Prepare a candidate without mutating the original model response."""
    contract = deepcopy(contract)
    contract["version"] = "visual_contract_v1"
    contract["topic"] = {
        "topic_id": "topic_" + project_id,
        "topic_name": project_title,
        "topic_summary": article_summary,
    }
    return contract
