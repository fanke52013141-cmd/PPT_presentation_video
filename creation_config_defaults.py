"""Canonical defaults used when a new creation package is started.

The defaults stay owned by the modules that execute each pipeline stage.  This
module only assembles them for the creation-package editor; it does not copy
credentials or model connections into a package.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any


def default_creation_config_payload() -> dict[str, Any]:
    """Return a fresh, editable payload populated from current built-ins."""
    from ai_mask_engine import DEFAULT_METHODOLOGY, DEFAULT_OUTPUT_STRUCTURE
    from article_service import DEFAULT_ARTICLE_GENERATION_SYSTEM_CONTENT
    from annotation_prompt_templates import BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT
    from narration_service import (
        DEFAULT_NARRATION_ANNOTATION_OUTPUT_EXAMPLE,
        DEFAULT_NARRATION_ANNOTATION_SYSTEM_CONTENT,
    )
    from repository_paths import STEP3_IMAGE_PROMPT_TEMPLATE_PATH
    from storyboard_prompt_templates import default_step2_prompts, read_prompt_template

    step2 = default_step2_prompts()
    ai_mask_system = "\n\n".join(
        [
            str(DEFAULT_METHODOLOGY).strip(),
            "--- OUTPUT STRUCTURE / 输出结构 ---",
            str(DEFAULT_OUTPUT_STRUCTURE).strip(),
        ]
    ).strip()
    payload: dict[str, Any] = {
        "schema_version": "creation_config_v1",
        "prompts": {
            "article_generation": {
                "system_content": DEFAULT_ARTICLE_GENERATION_SYSTEM_CONTENT.strip(),
            },
            "storyboard": {
                "system_content": step2["script_system"],
                "output_example": step2["script_output_example"],
            },
            "visualization": {
                "system_content": step2["visual_system"],
                "output_example": step2["visual_output_example"],
            },
            "image_generation": {
                "system_content": read_prompt_template(STEP3_IMAGE_PROMPT_TEMPLATE_PATH),
            },
            "ai_mask": {
                "system_content": ai_mask_system,
            },
            "narration_annotation": {
                "system_content": DEFAULT_NARRATION_ANNOTATION_SYSTEM_CONTENT.strip(),
                "output_example": DEFAULT_NARRATION_ANNOTATION_OUTPUT_EXAMPLE.strip(),
            },
            "annotation_planning": {
                "system_content": BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT.strip(),
                "output_example": '{"schema_version":"annotation_plan_v2","suggestions":[{"beat_id":"slide_001_beat_001","range":[0,4],"quote":"关键结论","target_lines":[{"line_id":"line_001_001","text":"关键结论"}],"category":"conclusion","priority":1,"style":"ellipse","reason":"本页希望观众记住的核心判断","ambiguous":false}]}',
            },
        },
        "model_bindings": {},
        "image_style": {
            "template_id": "government_brief",
            "version": 1,
            "reference_policy": "preferred",
            "minimum_reference_images": 1,
            "auto_style_anchor": True,
        },
        "subtitle": {"enabled": True},
        "slide_title": {"enabled": True},
        "layout": {"mode": "classic_ppt", "density": "standard"},
        "mask": {"enabled": True, "default_reveal": "crop_fade_up"},
        "audio_mix": {
            "sfx_enabled": True,
            "scratch_pen_enabled": None,
            "transition_type": "crossfade",
        },
        "automation": {
            "mode": "auto",
            # 项目级子配额：上游额度是**网关全局**的（生图默认 500 请求/分钟），
            # 多账号同时生成时由 generation_governor 统一排队，项目配置不能
            # 把它当成唯一闸门。
            "image_concurrency": 5,
            "ai_narration_annotation": False,
            # Automatic AI Mask is opt-in.  A newly created package keeps the
            # existing full-frame production behavior until its owner enables
            # the additional annotation stage explicitly.
            "ai_mask_annotation": False,
            # 勾画标注（可见步骤 6）默认不需要：是否使用由项目内该步骤的
            # 开关决策决定，配置包字段只是记录包级意向，缺省关闭。
            "annotation_annotation": False,
            # AI 批注在一键生成中遇到需人工核对页面时的策略：
            # pause_on_review（默认暂停等待核对）| confirm_clean_skip_review（跳过核对页）| confirm_clean_items_drop_dirty（单条剔除脏项并自动确认干净批注）
            "annotation_review_policy": "pause_on_review",
            # 数字人讲解（可见步骤 7）默认关闭；启用后一键生成会在渲染前
            # 自动拼接整课音频并调用数字人服务合成口型视频。
            "digital_human_generation": False,
        },
        "tts": {
            # MiniMax 的网关额度是 10 请求/分钟，而单页**异步**合成要消耗
            # 上传 + 提交 + 取回 + 轮询约 4-7 次请求，所以真正决定页速的是额度
            # 而不是线程数；并发开到 10 只会造成超发与被限流。
            "concurrency": 4,
            # Seed Audio has a lower provider concurrency entitlement than
            # MiniMax.  Keep this separate so a package can safely use either
            # provider without changing MiniMax's established fan-out.
            "seed_audio_concurrency": 5,
            "requests_per_minute": 10,
        },
        "render": {"acceleration": "auto", "output_formats": ["video"]},
    }
    return deepcopy(payload)


def built_in_creation_presets() -> dict[str, dict[str, Any]]:
    """Return ready-to-use system creation package presets."""
    base_ppt = default_creation_config_payload()
    base_ppt["layout"] = {"mode": "classic_ppt", "density": "standard"}
    base_ppt["slide_title"] = {"enabled": True}
    base_ppt["mask"] = {"enabled": True, "default_reveal": "crop_fade_up"}
    base_ppt["automation"]["ai_mask_annotation"] = True
    base_ppt["automation"]["annotation_annotation"] = True
    base_ppt["audio_mix"] = {
        "sfx_enabled": True,
        "scratch_pen_enabled": None,
        "transition_type": "crossfade",
    }

    base_wb = default_creation_config_payload()
    base_wb["layout"] = {"mode": "open_canvas", "density": "standard"}
    base_wb["slide_title"] = {"enabled": False}
    base_wb["image_style"]["template_id"] = "handdrawn"
    base_wb["image_style"]["auto_style_anchor"] = True
    base_wb["mask"] = {"enabled": True, "default_reveal": "scratch_reveal"}
    base_wb["automation"]["ai_mask_annotation"] = True
    base_wb["automation"]["annotation_annotation"] = False
    base_wb["audio_mix"] = {
        "sfx_enabled": True,
        "scratch_pen_enabled": True,
        "transition_type": "crossfade",
    }

    base_hs = default_creation_config_payload()
    base_hs["layout"] = {"mode": "open_canvas", "density": "standard"}
    base_hs["slide_title"] = {"enabled": False}
    base_hs["image_style"]["template_id"] = "handdrawn_science"
    base_hs["image_style"]["auto_style_anchor"] = True
    base_hs["mask"] = {"enabled": True, "default_reveal": "crop_fade_up"}
    base_hs["automation"]["ai_mask_annotation"] = True
    base_hs["automation"]["annotation_annotation"] = True
    base_hs["audio_mix"] = {
        "sfx_enabled": True,
        "scratch_pen_enabled": None,
        "transition_type": "crossfade",
    }

    base_infographic = default_creation_config_payload()
    base_infographic["layout"] = {"mode": "open_canvas", "density": "standard"}
    base_infographic["slide_title"] = {"enabled": False}
    base_infographic["image_style"]["template_id"] = "science_fresh"
    base_infographic["image_style"]["auto_style_anchor"] = True
    base_infographic["mask"] = {"enabled": True, "default_reveal": "crop_fade_up"}
    base_infographic["automation"]["ai_mask_annotation"] = True
    base_infographic["automation"]["annotation_annotation"] = True
    base_infographic["audio_mix"] = {
        "sfx_enabled": True,
        "scratch_pen_enabled": None,
        "transition_type": "crossfade",
    }

    return {
        "standard_ppt": {
            "name": "标准 PPT 精讲（经典模式 + 标题 + 淡入 + AI 勾画）",
            "payload": base_ppt,
        },
        "whiteboard_handdrawn": {
            "name": "白底手绘科普（开放画布 + 45° 粗马克笔 + 纸面音效）",
            "payload": base_wb,
        },
        "handdrawn_science": {
            "name": "手绘科普信息图（开放画布 + 12 蓝图 + AI Mask + 批注）",
            "payload": base_hs,
        },
        "modern_infographic": {
            "name": "现代扁平信息图（开放画布 + 12 蓝图 + 清新扁平风）",
            "payload": base_infographic,
        },
    }
