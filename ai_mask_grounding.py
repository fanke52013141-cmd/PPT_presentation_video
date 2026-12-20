"""Top-down VLM Grounding for AI Mask annotation (Stage 1).

Instead of blindly chopping a slide and sending dozens of isolated crops to a
vision model, this module sends the single full slide image together with the
minimum necessary narrated visual-group contract and receives normalized
bounding boxes plus optional SAM 3 concept prompts per group.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
from pathlib import Path
from typing import Any

from PIL import Image

from ai_mask_contracts import AI_MASK_VISION_TIMEOUT_SEC
from llm_concurrency import governed_llm_request, is_llm_format_incompatibility
from pipeline_lifecycle import write_json_atomic

GROUNDING_SCHEMA_VERSION = "vlm_grounding_v1"
GROUNDING_PROMPT_VERSION = "vlm_grounding_prompt_v2"
GROUNDING_MAX_IMAGE_WIDTH = 960
GROUNDING_DENSE_IMAGE_WIDTH = 1440
GROUNDING_DENSE_GROUP_THRESHOLD = 8
MAX_REGIONS_PER_GROUP = 4

VALID_SEGMENT_STRATEGIES = frozenset(
    {"box_only", "box_and_concept", "nested_container"}
)
VALID_REGION_KINDS = frozenset(
    {
        "title_text",
        "text_block",
        "card_with_text",
        "icon_or_illustration",
        "connector_or_arrow",
        "nested_container",
        "chart_or_table",
        "visual_unit",
    }
)

GROUNDING_SYSTEM_PROMPT_COMPACT = """你是中文 PPT 信息图视觉定位专家（vlm_grounding_prompt_v2）。
任务：根据整页原图与 `visual_groups`，为每个 `group_id` 输出它在图中的紧凑边界框列表 `boxes`（0~1000 归一化整数，格式 `[x1, y1, x2, y2]`，左上到右下，`x1<x2`、`y1<y2`）。
规则：
1. 按画面可见文字锁定每个 `group_id`，将其专属图标、卡片边框、编号徽章和专属装饰/箭头一并框入；若同组元素在画面上分离（如图标与文字分开），拆为 2~4 个紧凑框，绝不用大框吞掉相邻组。
2. 若存在 `role="title"` 组，顶部标题区（约 `y < 205`）的主标题、副标题及标题下划线归该组；`content_body` 组的框不得向上侵占标题文字带。
3. 严禁发明不存在的 `group_id`；图中缺失时 `boxes` 留空 `[]`。
4. 仅输出合法 JSON，不输出多余字段与解释：
{"groups":[{"id":"group_id","conf":0.95,"boxes":[[x1,y1,x2,y2]]}],"conflicts":[]}"""

GROUNDING_SYSTEM_PROMPT = """你是中文 PPT 信息图视觉定位专家（vlm_grounding_prompt_v2_sam3）。
任务：根据整页原图与 `visual_groups`，为每个 `group_id` 输出它在图中的紧凑子区域 `regions`（1~4 个，0~1000 归一化整数 `{"x1":int,"y1":int,"x2":int,"y2":int}`），供 SAM 3.1 分割与像素吸附使用。
规则：
1. 按画面可见文字锁定每个 `group_id`，将其专属图标、卡片边框、编号徽章和专属装饰/箭头纳入；分离的同组元素拆为多个紧凑框，避免吞入相邻组。
2. `segment_strategy`：文字/标题/文字卡片用 `box_only`（`concept_prompt` 留空）；紧邻他物的独立图标/插画/箭头用 `box_and_concept` 并给 ≤8 词英文 `concept_prompt`；空心外框用 `nested_container`。
3. 严禁发明 `group_id`；图中缺失时 `regions` 留空 `[]`。
4. 仅输出合法 JSON：
{"groups":[{"group_id":"id","confidence":0.95,"regions":[{"bbox_1000":{"x1":60,"y1":220,"x2":340,"y2":780},"segment_strategy":"box_only","concept_prompt":""}]}],"layout_conflicts":[]}"""


def _prepare_grounding_image(image_path: Path, max_width: int = GROUNDING_MAX_IMAGE_WIDTH) -> tuple[bytes, str, int, int]:
    """Encode the slide as a crisp resized JPEG (<= max_width) to minimize VLM prefill latency."""
    with Image.open(image_path) as handle:
        rgb = handle.convert("RGB")
        orig_w, orig_h = rgb.size
        if orig_w > max_width:
            scale = max_width / float(orig_w)
            resized = rgb.resize((max_width, max(1, round(orig_h * scale))), Image.Resampling.LANCZOS)
        else:
            resized = rgb
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue(), "image/jpeg", orig_w, orig_h


def _narrated_groups_input(slide: dict[str, Any]) -> list[dict[str, Any]]:
    """Build minimum necessary group descriptors for Top-down Grounding."""
    beat_by_group: dict[str, dict[str, Any]] = {}
    for beat in slide.get("narration_beats", []) or []:
        if not isinstance(beat, dict):
            continue
        gid = str(beat.get("group_id") or "").strip()
        if gid and gid not in beat_by_group:
            beat_by_group[gid] = beat

    groups_out: list[dict[str, Any]] = []
    for group in slide.get("visual_groups", []) or []:
        if not isinstance(group, dict):
            continue
        gid = str(group.get("id") or "").strip()
        if not gid:
            continue
        role = str(group.get("role") or "").strip()
        if role == "decoration":
            continue
        if beat_by_group and gid not in beat_by_group:
            continue
        beat = beat_by_group.get(gid, {})
        anchor = str(
            group.get("visible_text")
            or group.get("display_text")
            or group.get("visual_anchor")
            or group.get("mask_target")
            or ""
        ).strip()
        narration = str(beat.get("spoken_text") or group.get("narration_function") or "").strip()
        item: dict[str, Any] = {
            "group_id": gid,
            "narration_beat_id": str(beat.get("id") or ""),
            "role": role or "content_body",
        }
        if anchor:
            item["visual_anchor"] = anchor[:160]
        if narration and narration != anchor:
            item["narration"] = narration[:240]
        elif not anchor and narration:
            item["narration"] = narration[:240]
        groups_out.append(item)
    return groups_out


def _parse_bbox_to_px(
    raw_bbox: Any,
    width: int,
    height: int,
    *,
    y_first_array: bool = False,
) -> tuple[dict[str, int], dict[str, int]] | None:
    """Parse named dict or 4-element box into (bbox_1000, bbox_px)."""
    x1 = y1 = x2 = y2 = None
    if isinstance(raw_bbox, dict):
        if all(k in raw_bbox for k in ("x1", "y1", "x2", "y2")):
            try:
                x1 = float(raw_bbox["x1"])
                y1 = float(raw_bbox["y1"])
                x2 = float(raw_bbox["x2"])
                y2 = float(raw_bbox["y2"])
            except (TypeError, ValueError):
                return None
        elif all(k in raw_bbox for k in ("xmin", "ymin", "xmax", "ymax")):
            try:
                x1 = float(raw_bbox["xmin"])
                y1 = float(raw_bbox["ymin"])
                x2 = float(raw_bbox["xmax"])
                y2 = float(raw_bbox["ymax"])
            except (TypeError, ValueError):
                return None
        elif all(k in raw_bbox for k in ("x", "y", "w", "h")):
            try:
                x1 = float(raw_bbox["x"])
                y1 = float(raw_bbox["y"])
                x2 = x1 + float(raw_bbox["w"])
                y2 = y1 + float(raw_bbox["h"])
            except (TypeError, ValueError):
                return None
    elif isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) >= 4:
        try:
            a, b, c, d = (float(raw_bbox[i]) for i in range(4))
        except (TypeError, ValueError):
            return None
        if y_first_array:
            y1, x1, y2, x2 = a, b, c, d
        else:
            x1, y1, x2, y2 = a, b, c, d
    else:
        return None

    if x1 is None or y1 is None or x2 is None or y2 is None:
        return None
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1

    max_val = max(x1, y1, x2, y2)
    if max_val <= 1.0:
        # 0..1 normalized floats
        nx1, ny1, nx2, ny2 = x1 * 1000.0, y1 * 1000.0, x2 * 1000.0, y2 * 1000.0
    elif max_val > 1005.0 and (width > 1000 or height > 1000):
        # Model returned absolute pixel coordinates directly
        nx1 = (x1 / max(1.0, float(width))) * 1000.0
        ny1 = (y1 / max(1.0, float(height))) * 1000.0
        nx2 = (x2 / max(1.0, float(width))) * 1000.0
        ny2 = (y2 / max(1.0, float(height))) * 1000.0
    else:
        # Standard 0..1000 integer/float space
        nx1, ny1, nx2, ny2 = x1, y1, x2, y2

    ix1 = max(0, min(1000, int(round(nx1))))
    iy1 = max(0, min(1000, int(round(ny1))))
    ix2 = max(0, min(1000, int(round(nx2))))
    iy2 = max(0, min(1000, int(round(ny2))))
    if ix2 - ix1 < 2 or iy2 - iy1 < 2:
        return None

    px1 = max(0, min(width - 1, int(round(ix1 * width / 1000.0))))
    py1 = max(0, min(height - 1, int(round(iy1 * height / 1000.0))))
    px2 = max(px1 + 1, min(width, int(round(ix2 * width / 1000.0))))
    py2 = max(py1 + 1, min(height, int(round(iy2 * height / 1000.0))))
    if (px2 - px1) < 4 or (py2 - py1) < 4:
        return None

    return (
        {"x1": ix1, "y1": iy1, "x2": ix2, "y2": iy2},
        {"x1": px1, "y1": py1, "x2": px2, "y2": py2, "w": px2 - px1, "h": py2 - py1},
    )


def normalize_grounding_response(
    raw_value: dict[str, Any],
    expected_groups: list[dict[str, Any]],
    width: int,
    height: int,
    *,
    model: str = "",
) -> dict[str, Any]:
    """Validate and normalize a raw VLM grounding response into pixel space."""
    valid_group_ids = {str(g["group_id"]) for g in expected_groups}
    beat_by_group = {str(g["group_id"]): str(g.get("narration_beat_id") or "") for g in expected_groups}
    y_first_array = "gemini" in model.lower()

    groups_by_id: dict[str, dict[str, Any]] = {}
    rejected_group_ids: list[str] = []

    raw_groups = raw_value.get("groups") if isinstance(raw_value.get("groups"), list) else []
    for entry in raw_groups:
        if not isinstance(entry, dict):
            continue
        gid = str(entry.get("group_id") or entry.get("id") or "").strip()
        if not gid or gid not in valid_group_ids:
            if gid:
                rejected_group_ids.append(gid)
            continue
        raw_conf = entry.get("confidence") if entry.get("confidence") is not None else entry.get("conf", 0.88)
        try:
            confidence = float(raw_conf)
        except (TypeError, ValueError):
            confidence = 0.88
        confidence = max(0.0, min(1.0, confidence))

        raw_regions = entry.get("regions") if isinstance(entry.get("regions"), list) else []
        if not raw_regions and isinstance(entry.get("boxes"), list):
            raw_regions = list(entry.get("boxes") or [])
        if not raw_regions and entry.get("bbox_1000") is not None:
            raw_regions = [{"bbox_1000": entry.get("bbox_1000")}]
        regions: list[dict[str, Any]] = []
        for idx, reg in enumerate(raw_regions[:MAX_REGIONS_PER_GROUP], start=1):
            if not isinstance(reg, dict):
                parsed = _parse_bbox_to_px(reg, width, height, y_first_array=y_first_array)
                if not parsed:
                    continue
                b1000, bpx = parsed
                regions.append({
                    "region_id": f"{gid}_r{idx}",
                    "kind": "visual_unit",
                    "bbox_1000": b1000,
                    "bbox_px": bpx,
                    "concept_prompt": "",
                    "segment_strategy": "box_only",
                })
                continue
            raw_box = (
                reg.get("bbox_1000")
                if reg.get("bbox_1000") is not None
                else reg.get("bbox")
                if reg.get("bbox") is not None
                else reg.get("box_2d")
            )
            parsed = _parse_bbox_to_px(raw_box, width, height, y_first_array=y_first_array)
            if not parsed:
                continue
            b1000, bpx = parsed
            kind = str(reg.get("kind") or "visual_unit").strip()
            if kind not in VALID_REGION_KINDS:
                kind = "visual_unit"
            strategy = str(reg.get("segment_strategy") or "box_only").strip()
            if strategy not in VALID_SEGMENT_STRATEGIES:
                strategy = "box_only"
            concept = str(reg.get("concept_prompt") or "").strip()[:120]
            if strategy == "box_and_concept" and not concept:
                strategy = "box_only"
            regions.append({
                "region_id": f"{gid}_r{len(regions) + 1}",
                "kind": kind,
                "bbox_1000": b1000,
                "bbox_px": bpx,
                "concept_prompt": concept,
                "segment_strategy": strategy,
            })

        status = str(entry.get("status") or ("found" if regions else "missing")).strip().lower()
        if status not in {"found", "partial", "missing"}:
            status = "found" if regions else "missing"
        if not regions:
            status = "missing"
            confidence = min(confidence, 0.3)

        groups_by_id[gid] = {
            "group_id": gid,
            "narration_beat_id": beat_by_group.get(gid, str(entry.get("narration_beat_id") or "")),
            "status": status,
            "confidence": round(confidence, 4),
            "regions": regions,
        }

    normalized_groups: list[dict[str, Any]] = []
    missing_group_ids: list[str] = []
    for expected in expected_groups:
        gid = str(expected["group_id"])
        item = groups_by_id.get(gid)
        if item is None:
            missing_group_ids.append(gid)
            normalized_groups.append({
                "group_id": gid,
                "narration_beat_id": beat_by_group.get(gid, ""),
                "status": "missing",
                "confidence": 0.0,
                "regions": [],
            })
        else:
            if item["status"] == "missing":
                missing_group_ids.append(gid)
            normalized_groups.append(item)

    conflicts: list[dict[str, Any]] = []
    raw_conflicts = raw_value.get("layout_conflicts") or raw_value.get("conflicts") or []
    for conflict in raw_conflicts:
        if not isinstance(conflict, dict):
            continue
        c_type = str(conflict.get("type") or "").strip()
        c_gids = [
            str(g) for g in (conflict.get("group_ids") or [])
            if str(g) in valid_group_ids
        ]
        reason = str(conflict.get("reason") or "").strip()[:200]
        if c_type or reason:
            conflicts.append({"type": c_type or "ambiguous_overlap", "group_ids": c_gids, "reason": reason})

    found_count = sum(1 for g in normalized_groups if g["regions"])
    return {
        "schema_version": GROUNDING_SCHEMA_VERSION,
        "prompt_version": GROUNDING_PROMPT_VERSION,
        "canvas": {"width": width, "height": height},
        "groups": normalized_groups,
        "found_group_count": found_count,
        "expected_group_count": len(expected_groups),
        "missing_group_ids": missing_group_ids,
        "rejected_group_ids": rejected_group_ids,
        "layout_conflicts": conflicts,
    }


def _cache_fingerprint(
    image_path: Path,
    groups_input: list[dict[str, Any]],
    model: str,
) -> str:
    h = hashlib.sha256()
    h.update(GROUNDING_SCHEMA_VERSION.encode("utf-8"))
    h.update(GROUNDING_PROMPT_VERSION.encode("utf-8"))
    h.update(model.encode("utf-8"))
    h.update(image_path.read_bytes())
    h.update(json.dumps(groups_input, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def _extract_usage(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt_t = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_t = int(getattr(usage, "completion_tokens", 0) or 0)
    total_t = int(getattr(usage, "total_tokens", 0) or (prompt_t + completion_t))
    return {
        "prompt_tokens": prompt_t,
        "completion_tokens": completion_t,
        "total_tokens": total_t,
    }


_VLM_TRANSIENT_MAX_ATTEMPTS = 3
_VLM_RETRY_BASE_DELAY_SEC = 2.0


def _is_transient_vlm_error(exc: BaseException) -> bool:
    import generation_governor

    if isinstance(exc, (generation_governor.GovernorTimeout, generation_governor.GovernorCancelled)):
        return False
    if generation_governor.is_rate_limit_error(exc):
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status in {429, 500, 502, 503, 504}:
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(marker in text for marker in (
        "502", "503", "504", "bad gateway", "service unavailable",
        "gateway timeout", "overloaded", "internal server error",
    ))


def _vlm_retry_delay(exc: BaseException, attempt: int) -> float:
    import generation_governor

    if generation_governor.is_rate_limit_error(exc):
        return generation_governor.rate_limit_delay_seconds(exc, attempt)
    return min(20.0, _VLM_RETRY_BASE_DELAY_SEC * (2 ** max(0, attempt)))


def _call_grounding_once(
    capabilities: Any,
    client: Any,
    *,
    model: str,
    temperature: float,
    vendor_options: dict[str, Any],
    base_url: str,
    system_prompt: str,
    user_content: list[dict[str, Any]],
    timeout_sec: float,
) -> tuple[dict[str, Any], dict[str, int], int]:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    max_tokens = 6144
    request_count = 0
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _accumulate(resp: Any) -> None:
        nonlocal request_count
        request_count += 1
        u = _extract_usage(resp)
        for k in total_usage:
            total_usage[k] += u[k]

    def _create_with_retries(*, use_json_format: bool) -> Any:
        kwargs: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout": timeout_sec,
            "messages": messages,
            **vendor_options,
        }
        if use_json_format:
            kwargs["response_format"] = {"type": "json_object"}
        for attempt in range(_VLM_TRANSIENT_MAX_ATTEMPTS):
            try:
                with governed_llm_request(base_url):
                    resp = client.chat.completions.create(**kwargs)
                _accumulate(resp)
                return resp
            except Exception as exc:
                if _is_transient_vlm_error(exc) and attempt + 1 < _VLM_TRANSIENT_MAX_ATTEMPTS:
                    time.sleep(_vlm_retry_delay(exc, attempt))
                    continue
                raise

    try:
        response = _create_with_retries(use_json_format=True)
    except Exception as exc:
        import generation_governor

        if isinstance(exc, (generation_governor.GovernorTimeout, generation_governor.GovernorCancelled)):
            raise
        if not is_llm_format_incompatibility(exc):
            raise
        response = _create_with_retries(use_json_format=False)

    content = str(response.choices[0].message.content or "").strip()
    cleaned = capabilities.clean_json_markdown(content)
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        response = _create_with_retries(use_json_format=False)
        content = str(response.choices[0].message.content or "").strip()
        cleaned = capabilities.clean_json_markdown(content)
        value = json.loads(cleaned)

    if not isinstance(value, dict):
        raise ValueError("VLM Grounding returned a non-object JSON payload")
    return value, total_usage, request_count


def _box_iou_px(a: dict[str, int], b: dict[str, int]) -> float:
    ix1 = max(int(a["x1"]), int(b["x1"]))
    iy1 = max(int(a["y1"]), int(b["y1"]))
    ix2 = min(int(a["x2"]), int(b["x2"]))
    iy2 = min(int(a["y2"]), int(b["y2"]))
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = float((ix2 - ix1) * (iy2 - iy1))
    area_a = float(max(1, (int(a["x2"]) - int(a["x1"])) * (int(a["y2"]) - int(a["y1"]))))
    area_b = float(max(1, (int(b["x2"]) - int(b["x1"])) * (int(b["y2"]) - int(b["y1"]))))
    return inter / max(1.0, area_a + area_b - inter)


def _detect_grounding_conflicts(
    normalized: dict[str, Any],
    expected_groups: list[dict[str, Any]],
) -> dict[str, Any]:
    """Detect high-signal round-1 grounding conflicts worth a 1-shot SoM refine."""
    role_by_gid = {str(g["group_id"]): str(g.get("role") or "body").lower() for g in expected_groups}
    missing_body_ids: list[str] = []
    body_union: dict[str, dict[str, int]] = {}
    for g in normalized.get("groups", []) or []:
        gid = str(g.get("group_id") or "")
        if role_by_gid.get(gid) == "title":
            continue
        regions = g.get("regions") or []
        if g.get("status") == "missing" or not regions:
            missing_body_ids.append(gid)
            continue
        x1 = min(int(r["bbox_px"]["x1"]) for r in regions if isinstance(r.get("bbox_px"), dict))
        y1 = min(int(r["bbox_px"]["y1"]) for r in regions if isinstance(r.get("bbox_px"), dict))
        x2 = max(int(r["bbox_px"]["x2"]) for r in regions if isinstance(r.get("bbox_px"), dict))
        y2 = max(int(r["bbox_px"]["y2"]) for r in regions if isinstance(r.get("bbox_px"), dict))
        body_union[gid] = {"x1": x1, "y1": y1, "x2": x2, "y2": y2}

    overlap_pairs: list[tuple[str, str, float]] = []
    gids = sorted(body_union)
    for i in range(len(gids)):
        for j in range(i + 1, len(gids)):
            ga, gb = gids[i], gids[j]
            ba, bb = body_union[ga], body_union[gb]
            iou = _box_iou_px(ba, bb)
            if iou < 0.55:
                continue
            area_a = float(max(1, (ba["x2"] - ba["x1"]) * (ba["y2"] - ba["y1"])))
            area_b = float(max(1, (bb["x2"] - bb["x1"]) * (bb["y2"] - bb["y1"])))
            # Exempt genuine nested child-inside-parent layouts
            if min(area_a, area_b) / max(area_a, area_b) <= 0.40:
                continue
            overlap_pairs.append((ga, gb, round(iou, 3)))

    conflicted_ids = sorted(set(missing_body_ids) | {g for pair in overlap_pairs for g in pair[:2]})
    return {
        "has_conflict": bool(conflicted_ids),
        "conflict_score": len(missing_body_ids) * 2 + len(overlap_pairs),
        "missing_body_ids": missing_body_ids,
        "overlap_pairs": overlap_pairs,
        "conflicted_ids": conflicted_ids,
    }


def _render_grounding_som_overlay(
    image_path: Path,
    normalized: dict[str, Any],
    max_edge: int = 1280,
) -> tuple[bytes, str]:
    """Draw numbered round-1 grounding boxes onto the slide for 1-shot SoM refinement."""
    from PIL import ImageDraw

    palette = [
        (238, 93, 54),
        (37, 99, 235),
        (16, 185, 129),
        (168, 85, 247),
        (245, 158, 11),
    ]
    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        draw = ImageDraw.Draw(rgb)
        for idx, g in enumerate(normalized.get("groups", []) or []):
            gid = str(g.get("group_id") or "")
            color = palette[idx % len(palette)]
            for r in g.get("regions", []) or []:
                b = r.get("bbox_px")
                if not isinstance(b, dict):
                    continue
                x1, y1, x2, y2 = int(b["x1"]), int(b["y1"]), int(b["x2"]), int(b["y2"])
                draw.rectangle([x1, y1, x2, y2], outline=color, width=5)
                draw.rectangle([x1, max(0, y1 - 24), min(rgb.width, x1 + max(80, len(gid) * 10)), y1], fill=color)
                draw.text((x1 + 4, max(0, y1 - 20)), gid, fill=(255, 255, 255))
        w, h = rgb.size
        scale = min(1.0, float(max_edge) / float(max(w, h)))
        if scale < 1.0:
            rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=85, optimize=True)
        return buf.getvalue(), "image/jpeg"


def _merge_som_refinement(
    base: dict[str, Any],
    refined: dict[str, Any],
    conflicted_ids: set[str],
) -> dict[str, Any]:
    refined_by_id = {
        str(g.get("group_id") or ""): g
        for g in (refined.get("groups") or [])
        if isinstance(g, dict) and g.get("status") != "missing" and g.get("regions")
    }
    merged_groups: list[dict[str, Any]] = []
    for g in base.get("groups", []) or []:
        gid = str(g.get("group_id") or "")
        if gid in conflicted_ids and gid in refined_by_id:
            merged_groups.append(refined_by_id[gid])
        else:
            merged_groups.append(g)
    out = dict(base)
    out["groups"] = merged_groups
    out["found_group_count"] = sum(1 for g in merged_groups if g.get("status") != "missing" and g.get("regions"))
    return out


def run_vlm_grounding(
    capabilities: Any,
    slide: dict[str, Any],
    image_path: Path,
    slide_dir: Path,
    settings: dict[str, Any],
    *,
    resolved_model: str,
    need_sam_concepts: bool = False,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Run Stage 1 Top-down VLM Grounding for one slide.

    Returns ``None`` when no API key is configured or the slide has no narrated
    visual groups. Raises on network/timeout/governor errors so the caller can
    log and fall back cleanly.
    """
    api_key = capabilities.get_setting("llm_api_key")
    if not api_key:
        return None
    groups_input = _narrated_groups_input(slide)
    if not groups_input:
        return None

    started = time.perf_counter()
    cache_path = slide_dir / "auto_mask" / "vlm_grounding.json"
    mode_tag = "sam3" if need_sam_concepts else "compact"
    grounding_width = (
        GROUNDING_DENSE_IMAGE_WIDTH
        if len(groups_input) >= GROUNDING_DENSE_GROUP_THRESHOLD
        else GROUNDING_MAX_IMAGE_WIDTH
    )
    cache_model_key = (
        f"{resolved_model}:{mode_tag}:{grounding_width}"
        if grounding_width != GROUNDING_MAX_IMAGE_WIDTH
        else f"{resolved_model}:{mode_tag}"
    )
    fingerprint = _cache_fingerprint(image_path, groups_input, cache_model_key)
    if use_cache and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("cache_fingerprint") == fingerprint
                and cached.get("schema_version") == GROUNDING_SCHEMA_VERSION
            ):
                cached["cache_hit"] = True
                cached["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
                return cached
        except Exception:
            pass

    image_bytes, mime_type, orig_w, orig_h = _prepare_grounding_image(
        image_path, max_width=grounding_width
    )
    # Minimal necessary user input: drop redundant narration_beat_id from model
    # prompt because the system maps beat_by_group deterministically.
    prompt_groups = [
        {k: v for k, v in g.items() if k != "narration_beat_id"}
        for g in groups_input
    ]
    payload = {
        "canvas": [orig_w, orig_h],
        "visual_groups": prompt_groups,
    }
    system_prompt = GROUNDING_SYSTEM_PROMPT if need_sam_concepts else GROUNDING_SYSTEM_PROMPT_COMPACT
    user_content: list[dict[str, Any]] = [
        {"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
        {
            "type": "image_url",
            "image_url": {
                "url": f"data:{mime_type};base64," + base64.b64encode(image_bytes).decode("ascii")
            },
        },
    ]

    base_url = str(capabilities.get_setting("llm_base_url") or "")
    vendor_options = capabilities.step2_llm_vendor_options(resolved_model, base_url) or {}
    temperature = float(settings.get("llm_temperature", 0.1))
    client = capabilities.get_openai_client(
        api_key=api_key,
        base_url=base_url,
        timeout=AI_MASK_VISION_TIMEOUT_SEC,
        max_retries=0,
    )
    try:
        raw_value, usage, request_count = _call_grounding_once(
            capabilities,
            client,
            model=resolved_model,
            temperature=temperature,
            vendor_options=vendor_options,
            base_url=base_url,
            system_prompt=system_prompt,
            user_content=user_content,
            timeout_sec=AI_MASK_VISION_TIMEOUT_SEC,
        )
        normalized = normalize_grounding_response(
            raw_value,
            groups_input,
            orig_w,
            orig_h,
            model=resolved_model,
        )
        # On-demand 1-round Set-of-Marks conflict refinement (0ms / 0 extra calls on clean slides)
        conflicts = _detect_grounding_conflicts(normalized, groups_input)
        som_meta: dict[str, Any] = {
            "triggered": False,
            "applied": False,
            "missing_body_ids": conflicts["missing_body_ids"],
            "overlap_pairs": conflicts["overlap_pairs"],
        }
        if conflicts["has_conflict"]:
            som_meta["triggered"] = True
            try:
                som_bytes, som_mime = _render_grounding_som_overlay(image_path, normalized)
                refine_groups = [
                    g for g in prompt_groups if str(g.get("group_id") or "") in set(conflicts["conflicted_ids"])
                ]
                refine_payload = {
                    "canvas": [orig_w, orig_h],
                    "task": "refine_conflicted_boxes_only",
                    "missing_group_ids": conflicts["missing_body_ids"],
                    "overlapping_pairs": [[a, b] for a, b, _ in conflicts["overlap_pairs"]],
                    "visual_groups": refine_groups,
                }
                refine_content: list[dict[str, Any]] = [
                    {
                        "type": "text",
                        "text": (
                            "图中已画出第一轮定位框并标注了 group_id。请只修正以下漏框或严重重叠的语块，"
                            "确保每个语块对应画面上独立且不与其它语块大面积重叠的准确边界框：\n"
                            + json.dumps(refine_payload, ensure_ascii=False, separators=(",", ":"))
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{som_mime};base64," + base64.b64encode(som_bytes).decode("ascii")
                        },
                    },
                ]
                ref_raw, ref_usage, ref_reqs = _call_grounding_once(
                    capabilities,
                    client,
                    model=resolved_model,
                    temperature=temperature,
                    vendor_options=vendor_options,
                    base_url=base_url,
                    system_prompt=system_prompt,
                    user_content=refine_content,
                    timeout_sec=AI_MASK_VISION_TIMEOUT_SEC,
                )
                request_count += ref_reqs
                for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    usage[k] = int(usage.get(k, 0)) + int(ref_usage.get(k, 0))
                ref_norm = normalize_grounding_response(
                    ref_raw,
                    groups_input,
                    orig_w,
                    orig_h,
                    model=resolved_model,
                )
                candidate_merged = _merge_som_refinement(
                    normalized, ref_norm, set(conflicts["conflicted_ids"])
                )
                after_conflicts = _detect_grounding_conflicts(candidate_merged, groups_input)
                if after_conflicts["conflict_score"] < conflicts["conflict_score"]:
                    normalized = candidate_merged
                    som_meta["applied"] = True
                    som_meta["after_conflict_score"] = after_conflicts["conflict_score"]
            except Exception as som_exc:
                som_meta["error"] = str(som_exc)[:200]
    finally:
        try:
            client.close()
        except Exception:
            pass

    normalized["som_refinement"] = som_meta
    normalized["slide_id"] = str(slide.get("slide_id") or "")
    normalized["vision_model"] = resolved_model
    normalized["cache_fingerprint"] = fingerprint
    normalized["cache_hit"] = False
    normalized["vlm_request_count"] = request_count
    normalized["usage"] = usage
    normalized["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(cache_path, normalized)
    except Exception:
        pass
    return normalized
