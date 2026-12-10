"""Semantic ownership cleanup and deterministic component completion for AI Mask."""

from __future__ import annotations

from typing import Any

import numpy as np

from ai_mask_component_detection import _merge_row_runs, _rle_pixel_count
from ai_mask_contracts import (
    AI_MASK_MIN_FOREGROUND_COVERAGE,
    ASSIGNMENT_SOURCE_COMPLETION,
    ASSIGNMENT_SOURCE_MODEL,
    ASSIGNMENT_SOURCE_RULE,
    ASSIGNMENT_SOURCES,
)
from scripts.visual_group_semantics import visual_group_atomicity_issues


# A group whose ownership the model never confirmed is only a risk when the
# narration contract expected a model decision there.  Title and subtitle bands
# are owned by geometry on purpose, so they stay out of the review queue.
_MODEL_DECIDED_ROLES_EXCLUDED = frozenset({"title", "subtitle"})
# One forced component this large inside a group is a decision a human should
# see, because coverage was closed with a real content island, not an
# antialiasing fragment.
LARGE_FORCED_COMPONENT_AREA_RATIO = 0.2


def _float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = float(str(value).strip())
    except Exception:
        parsed = default
    return max(lo, min(hi, parsed))


def _box_xyxy(value: Any) -> tuple[float, float, float, float] | None:
    if isinstance(value, dict):
        try:
            x1 = float(value.get("x", 0))
            y1 = float(value.get("y", 0))
            return x1, y1, x1 + float(value.get("w", 0)), y1 + float(value.get("h", 0))
        except (TypeError, ValueError):
            return None
    if isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            return tuple(float(item) for item in value[:4])  # type: ignore[return-value]
        except (TypeError, ValueError):
            return None
    return None


def _manifest_group_for_visual_id(manifest_slide: dict[str, Any], group_id: str) -> dict[str, Any] | None:
    for field in ("semantic_blocks", "groups"):
        for group in manifest_slide.get(field, []) or []:
            if not isinstance(group, dict):
                continue
            identifiers = {
                str(group.get("id") or ""),
                str(group.get("group_id") or ""),
                str(group.get("visual_group_id") or ""),
            }
            if group_id in identifiers:
                return group
    return None


def _declared_origin(item: dict[str, Any]) -> str:
    declared = str(item.get("assignment_source") or "")
    if declared not in ASSIGNMENT_SOURCES:
        # An unstamped payload is never assumed to be a model decision: the
        # provenance layer defaults to the weakest claim.
        return ASSIGNMENT_SOURCE_RULE
    return declared


def _element_origins(item: dict[str, Any], element_ids: list[str], default: str) -> dict[str, str]:
    """Read one match's per-component provenance, defaulting to the weakest claim."""
    declared = _declared_origin(item) if item.get("assignment_source") else default
    stored = item.get("element_origins") if isinstance(item.get("element_origins"), dict) else {}
    origins: dict[str, str] = {}
    for element_id in element_ids:
        value = str(stored.get(element_id) or declared)
        origins[element_id] = value if value in ASSIGNMENT_SOURCES else declared
    return origins


def _fallback_match(
    slide: dict[str, Any],
    elements: list[dict[str, Any]],
    manifest_slide: dict[str, Any] | None = None,
) -> dict[str, Any]:
    narrated_group_ids = {
        str(beat.get("group_id") or "")
        for beat in slide.get("narration_beats", []) or []
        if isinstance(beat, dict) and str(beat.get("group_id") or "")
    }
    groups = [
        group for group in slide.get("visual_groups", []) or []
        if isinstance(group, dict)
        and str(group.get("role") or "") != "decoration"
        and str(group.get("id") or "") in narrated_group_ids
    ]
    beat_by_group = {
        str(beat.get("group_id") or ""): str(beat.get("id") or "")
        for beat in slide.get("narration_beats", []) or []
        if isinstance(beat, dict)
    }
    matches: list[dict[str, Any]] = []
    used: set[str] = set()
    unmatched_groups: list[str] = []
    for group in groups:
        gid = str(group.get("id") or "")
        prior = _manifest_group_for_visual_id(manifest_slide or {}, gid)
        prior_box = _box_xyxy((prior or {}).get("box"))
        selected: list[str] = []
        if prior_box:
            px1, py1, px2, py2 = prior_box
            for element in elements:
                eid = str(element.get("element_id") or "")
                if not eid or eid in used:
                    continue
                box = _box_xyxy(element.get("bbox"))
                if not box:
                    continue
                ex1, ey1, ex2, ey2 = box
                cx, cy = (ex1 + ex2) / 2, (ey1 + ey2) / 2
                intersects = min(px2, ex2) > max(px1, ex1) and min(py2, ey2) > max(py1, ey1)
                if (px1 <= cx <= px2 and py1 <= cy <= py2) or intersects:
                    selected.append(eid)
        if not selected:
            unmatched_groups.append(gid)
            continue
        used.update(selected)
        matches.append({
            "group_id": gid,
            "narration_beat_id": beat_by_group.get(gid, ""),
            "element_ids": selected,
            "assignment_source": ASSIGNMENT_SOURCE_RULE,
            "confidence": 0.86 if prior_box else 0.74,
            "reason": "deterministic prior-box match" if prior_box else "deterministic reading-order match",
        })
    all_ids = {str(element.get("element_id") or "") for element in elements if str(element.get("element_id") or "")}
    return {
        "slide_id": slide.get("slide_id"),
        "matches": matches,
        "unmatched_elements": sorted(all_ids - used),
        "unmatched_groups": unmatched_groups,
        "warnings": [],
        "matching_method": "deterministic_prior",
    }


def _merge_match_results(primary: Any, fallback: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(primary, dict):
        return fallback
    result = dict(primary)
    matches: list[dict[str, Any]] = []
    for item in result.get("matches", []) or []:
        if not isinstance(item, dict):
            continue
        # The multimodal answer is the only source that may claim semantic
        # confirmation, so it is stamped before anything else sees this payload.
        stamped = dict(item)
        stamped.setdefault("assignment_source", ASSIGNMENT_SOURCE_MODEL)
        matches.append(stamped)
    primary_groups = {str(item.get("group_id") or "") for item in matches}
    used_elements = {str(eid) for item in matches for eid in (item.get("element_ids") or [])}
    for item in fallback.get("matches", []) or []:
        gid = str(item.get("group_id") or "")
        if gid in primary_groups:
            continue
        candidate_ids = [str(eid) for eid in item.get("element_ids", []) if str(eid) not in used_elements]
        if not candidate_ids:
            continue
        merged = dict(item)
        merged["element_ids"] = candidate_ids
        merged["assignment_source"] = ASSIGNMENT_SOURCE_RULE
        matches.append(merged)
        used_elements.update(candidate_ids)
    result["matches"] = matches
    result["matching_method"] = "multimodal_with_deterministic_fallback"
    return result


def _clean_match(
    result: Any,
    slide: dict[str, Any],
    elements: list[dict[str, Any]],
    settings: dict[str, Any],
    fallback: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(result, dict):
        result = fallback
    known_beats = {str(b.get("id") or "") for b in slide.get("narration_beats", []) or [] if isinstance(b, dict)}
    narrated_group_ids = {
        str(b.get("group_id") or "")
        for b in slide.get("narration_beats", []) or []
        if isinstance(b, dict) and str(b.get("group_id") or "")
    }
    known_groups = {
        str(g.get("id") or "")
        for g in slide.get("visual_groups", []) or []
        if isinstance(g, dict) and str(g.get("id") or "") in narrated_group_ids
    }
    known_elements = {str(e.get("element_id") or "") for e in elements}
    matches = []
    used = set()
    for item in result.get("matches", []) or []:
        if not isinstance(item, dict):
            continue
        gid = str(item.get("group_id") or "")
        if gid not in known_groups:
            continue
        bid = str(item.get("narration_beat_id") or "")
        if bid and bid not in known_beats:
            bid = ""
        object_ids = [str(value) for value in item.get("object_ids", []) or [] if str(value)]
        # The semantic matcher resolves validated object IDs into their complete
        # component sets. Applying the legacy direct-component cap here breaks
        # those objects apart and lets coverage completion reassign their tails.
        # Keep the cap for direct/legacy claims and deterministic priors.
        resolved_objects = (
            bool(object_ids)
            and item.get("expanded_from_object_ids") == object_ids
            and _declared_origin(item) == ASSIGNMENT_SOURCE_MODEL
        )
        resolved_grounding = (
            bool(item.get("grounding_regions"))
            and _declared_origin(item) == ASSIGNMENT_SOURCE_MODEL
        )
        eids = [
            str(e) for e in item.get("element_ids", [])
            if str(e) in known_elements and str(e) not in used
        ]
        if not (resolved_objects or resolved_grounding):
            eids = eids[: int(settings["max_group_elements"])]
        if not eids:
            continue
        try:
            conf = float(item.get("confidence", 0))
        except Exception:
            conf = 0
        declared = _declared_origin(item)
        matches.append({"group_id": gid, "narration_beat_id": bid, "object_ids": object_ids, "expanded_from_object_ids": object_ids, "element_ids": eids, "seed_element_ids": list(eids), "assignment_source": declared, "element_origins": {element_id: declared for element_id in eids}, "confidence": conf, "reason": str(item.get("reason") or ""), "below_threshold": conf < float(settings["llm_confidence_threshold"])})
        used.update(eids)
    matched_groups = {str(item.get("group_id") or "") for item in matches}
    payload = {
        "slide_id": slide.get("slide_id"),
        "matches": matches,
        "unmatched_elements": sorted(known_elements - used),
        "unmatched_groups": sorted(known_groups - matched_groups),
        "warnings": result.get("warnings", []) if isinstance(result.get("warnings"), list) else [],
        "matching_method": result.get("matching_method") or fallback.get("matching_method") or "unknown",
    }
    # The batching record has to survive cleanup: "budget exhausted" and "a
    # later batch failed" are review facts, and dropping them here would hide
    # exactly the objects a human must look at.
    for field in ("separated_body_owners", "detached_title_elements", "exclusive_grounding_owners"):
        if field in result:
            payload[field] = result[field]
    if isinstance(result.get("vision_batches"), dict):
        payload["vision_batches"] = dict(result["vision_batches"])
    return payload


def _rebind_shared_containers(
    match_payload: dict[str, Any],
    elements_payload: dict[str, Any],
    slide: dict[str, Any],
) -> dict[str, Any]:
    """Move page-level shared frames off a single content group.

    A sparse component (fill ratio <= 0.25) whose bbox contains the centers of
    two or more other groups' components is page furniture such as an outer
    frame or common border.  It may only belong to the narrated title group;
    one card must never exclusively own the frame that wraps its neighbours.
    """
    matches = [dict(item) for item in match_payload.get("matches", []) or [] if isinstance(item, dict)]
    if len(matches) < 2:
        return match_payload
    lookup: dict[str, dict[str, Any]] = {}
    for element in [
        *(elements_payload.get("elements", []) or []),
        *(elements_payload.get("residual_elements", []) or []),
    ]:
        if isinstance(element, dict) and str(element.get("element_id") or ""):
            lookup[str(element.get("element_id"))] = element

    def bounds(element_id: str) -> tuple[float, float, float, float] | None:
        element = lookup.get(element_id)
        return _box_xyxy(element.get("bbox")) if element else None

    group_boxes: dict[str, list[tuple[float, float, float, float]]] = {}
    for item in matches:
        gid = str(item.get("group_id") or "")
        for element_id in item.get("element_ids", []) or []:
            box = bounds(str(element_id))
            if box:
                group_boxes.setdefault(gid, []).append(box)

    visual_groups = [group for group in slide.get("visual_groups", []) or [] if isinstance(group, dict)]
    narrated_group_ids = {
        str(beat.get("group_id") or "")
        for beat in slide.get("narration_beats", []) or []
        if isinstance(beat, dict) and str(beat.get("group_id") or "")
    }
    title_target = next(
        (
            str(group.get("id") or "")
            for group in visual_groups
            if str(group.get("role") or "").strip().lower() == "title"
            and str(group.get("id") or "") in narrated_group_ids
        ),
        "",
    )
    if not title_target:
        return match_payload

    moved: list[dict[str, str]] = []
    for item in matches:
        gid = str(item.get("group_id") or "")
        if gid == title_target:
            continue
        keep: list[str] = []
        for element_id in [str(e) for e in item.get("element_ids", []) or []]:
            box = bounds(element_id)
            element = lookup.get(element_id)
            if not box or not element:
                keep.append(element_id)
                continue
            x1, y1, x2, y2 = box
            bbox_area = max(1.0, (x2 - x1) * (y2 - y1))
            if int(element.get("area", 0) or 0) / bbox_area > 0.25:
                keep.append(element_id)
                continue
            other_groups = 0
            for other_gid, other_boxes in group_boxes.items():
                if other_gid == gid:
                    continue
                if any(
                    x1 < (ox1 + ox2) / 2 < x2 and y1 < (oy1 + oy2) / 2 < y2
                    for ox1, oy1, ox2, oy2 in other_boxes
                ):
                    other_groups += 1
            if other_groups >= 2:
                moved.append({"element_id": element_id, "from_group_id": gid})
            else:
                keep.append(element_id)
        item["element_ids"] = keep
    if not moved:
        return match_payload

    title_item = next((item for item in matches if str(item.get("group_id") or "") == title_target), None)
    if title_item is None:
        beat_by_group = {
            str(beat.get("group_id") or ""): str(beat.get("id") or "")
            for beat in slide.get("narration_beats", []) or []
            if isinstance(beat, dict)
        }
        title_item = {
            "group_id": title_target,
            "narration_beat_id": beat_by_group.get(title_target, ""),
            "object_ids": [],
            "element_ids": [],
            "confidence": 1.0,
            "reason": "shared_container_geometry",
            "below_threshold": False,
        }
        matches.append(title_item)
    forced_owners = dict(match_payload.get("forced_element_owners") or {})
    warnings = list(match_payload.get("warnings", []) or [])
    for move in moved:
        if move["element_id"] not in title_item["element_ids"]:
            title_item["element_ids"].append(move["element_id"])
        forced_owners[move["element_id"]] = title_target
        warnings.append({
            "type": "shared_container_rebound",
            "group_id": move["from_group_id"],
            "to_group_id": title_target,
            "element_id": move["element_id"],
            "message": "共享外框/容器组件按几何包含关系改归标题组，请检查。",
        })
    result = dict(match_payload)
    surviving: list[dict[str, Any]] = []
    emptied_group_ids: list[str] = []
    for item in matches:
        if item.get("element_ids"):
            surviving.append(item)
        elif str(item.get("group_id") or ""):
            emptied_group_ids.append(str(item.get("group_id")))
    result["matches"] = surviving
    used = {str(eid) for item in surviving for eid in item.get("element_ids", []) or []}
    result["unmatched_elements"] = sorted(set(lookup) - used)
    result["unmatched_groups"] = list(dict.fromkeys([
        *(match_payload.get("unmatched_groups", []) or []),
        *(
            gid for gid in emptied_group_ids
            if gid not in {str(item.get("group_id") or "") for item in surviving}
        ),
    ]))
    result["forced_element_owners"] = forced_owners
    result["warnings"] = warnings
    return result


def _box_center(box: dict[str, Any]) -> tuple[float, float]:
    return (
        float(box.get("x", 0)) + float(box.get("w", 0)) / 2,
        float(box.get("y", 0)) + float(box.get("h", 0)) / 2,
    )


def _union_bounds(bounds_list: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float] | None:
    valid = [bounds for bounds in bounds_list if bounds]
    if not valid:
        return None
    return (
        min(bounds[0] for bounds in valid),
        min(bounds[1] for bounds in valid),
        max(bounds[2] for bounds in valid),
        max(bounds[3] for bounds in valid),
    )


def _layout_region(
    cx: float,
    cy: float,
    width: int,
    height: int,
    subtitle_safe_y: float | None = None,
    *,
    has_title_region: bool = True,
) -> str:
    if has_title_region and cy < 220 * height / 1080:
        return "title"
    if subtitle_safe_y is not None:
        sub_y = float(subtitle_safe_y)
    elif height > width:
        # Portrait 9:16 slides place content cards down into the lower canvas;
        # avoid projecting landscape 930/1080 (=1653px on 1920p) as a hard block.
        sub_y = 0.94 * height
    else:
        sub_y = 930 * height / 1080
    if sub_y < height and cy >= sub_y:
        return "subtitle"
    if cx < width / 3:
        return "content_left"
    if cx > width * 2 / 3:
        return "content_right"
    return "content_center"


def _compatible_regions(a: str, b: str) -> bool:
    if a == b:
        return True
    if "title" in {a, b} or "subtitle" in {a, b}:
        return False
    pairs = {frozenset({"content_left", "content_center"}), frozenset({"content_center", "content_right"})}
    return frozenset({a, b}) in pairs


def _configured_title_regions(capabilities: Any, width: int, height: int) -> dict[str, dict[str, int]]:
    """Read the canonical title/subtitle zones and scale them to this slide."""
    defaults = {
        "main_title": {"x": 110, "y": 55, "w": 1600, "h": 86},
        "subtitle": {"x": 110, "y": 150, "w": 1600, "h": 52},
    }
    canvas_width, canvas_height = 1920, 1080
    try:
        tokens = capabilities.read_style_tokens_data()
        canvas = tokens.get("canvas") if isinstance(tokens.get("canvas"), dict) else {}
        layout = tokens.get("layout") if isinstance(tokens.get("layout"), dict) else {}
        title_block = layout.get("title_block") if isinstance(layout.get("title_block"), dict) else {}
        canvas_width = max(1, int(canvas.get("width", canvas_width)))
        canvas_height = max(1, int(canvas.get("height", canvas_height)))
        for key in defaults:
            if isinstance(title_block.get(key), dict):
                defaults[key] = {**defaults[key], **title_block[key]}
    except Exception:
        pass

    scale_x, scale_y = width / canvas_width, height / canvas_height
    padding_x = max(4, round(24 * scale_x))
    padding_y = max(4, round(18 * scale_y))

    def scaled(source: dict[str, Any]) -> dict[str, int]:
        x1 = max(0, round(float(source.get("x", 0)) * scale_x) - padding_x)
        y1 = max(0, round(float(source.get("y", 0)) * scale_y) - padding_y)
        x2 = min(width, round((float(source.get("x", 0)) + float(source.get("w", 0))) * scale_x) + padding_x)
        y2 = min(height, round((float(source.get("y", 0)) + float(source.get("h", 0))) * scale_y) + padding_y)
        return {"x": x1, "y": y1, "w": max(1, x2 - x1), "h": max(1, y2 - y1)}

    main = scaled(defaults["main_title"])
    subtitle = scaled(defaults["subtitle"])
    x1 = min(main["x"], subtitle["x"])
    y1 = min(main["y"], subtitle["y"])
    x2 = max(main["x"] + main["w"], subtitle["x"] + subtitle["w"])
    y2 = max(main["y"] + main["h"], subtitle["y"] + subtitle["h"])
    return {
        "main_title": main,
        "subtitle": subtitle,
        "combined": {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1},
    }


def _element_ids_in_region(elements_payload: dict[str, Any], region: dict[str, Any]) -> list[str]:
    result: list[str] = []
    rx1, ry1, rx2, ry2 = _box_xyxy(region) or (0, 0, 0, 0)
    for element in [
        *(elements_payload.get("elements", []) or []),
        *(elements_payload.get("residual_elements", []) or []),
    ]:
        if not isinstance(element, dict):
            continue
        box = element.get("raw_bbox") if isinstance(element.get("raw_bbox"), dict) else element.get("bbox", {})
        bounds = _box_xyxy(box)
        if not bounds:
            continue
        x1, y1, x2, y2 = bounds
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if rx1 <= cx <= rx2 and ry1 <= cy <= ry2:
            element_id = str(element.get("element_id") or "")
            if element_id:
                result.append(element_id)
    return result


def _consolidate_title_regions(
    match_payload: dict[str, Any],
    elements_payload: dict[str, Any],
    slide: dict[str, Any],
    regions: dict[str, dict[str, int]],
    *,
    title_enabled: bool | None = None,
) -> dict[str, Any]:
    """Assign title-band components to narrated title groups when available."""
    visual_groups = [group for group in slide.get("visual_groups", []) or [] if isinstance(group, dict)]
    group_roles = {
        str(group.get("id") or ""): str(group.get("role") or "").strip().lower()
        for group in visual_groups
        if str(group.get("id") or "")
    }
    title_group_ids = {group_id for group_id, role in group_roles.items() if role in {"title", "subtitle"}}
    slide_is_titleless = (
        slide.get("show_title") is False
        or (title_enabled is False and not title_group_ids)
    )
    if slide_is_titleless:
        result = dict(match_payload)
        result["title_region_policy"] = "no_title_region"
        return result
    beats = [beat for beat in slide.get("narration_beats", []) or [] if isinstance(beat, dict)]
    beat_by_group = {
        str(beat.get("group_id") or ""): beat
        for beat in beats
        if str(beat.get("group_id") or "")
    }
    narrated_group_ids = list(beat_by_group)
    narrated_title_groups = [
        group_id for group_id in narrated_group_ids if group_roles.get(group_id) == "title"
    ]
    narrated_subtitle_groups = [
        group_id for group_id in narrated_group_ids if group_roles.get(group_id) == "subtitle"
    ]
    # A title band may only belong to a narrated title group. Falling back to
    # the first narrated body group makes one visual title leak into several
    # body Masks during component completion. Legacy contracts without a
    # narrated title therefore keep the whole header static.
    main_target = narrated_title_groups[0] if narrated_title_groups else ""
    subtitle_target = (narrated_subtitle_groups or [main_target])[0] if main_target else ""

    main_ids = set(_element_ids_in_region(elements_payload, regions["main_title"]))
    # Include thin horizontal decorative divider lines (and inline dashes) in
    # the title-separation band so they stay with the title group instead of
    # being torn across left/right body cards.
    if main_target:
        canvas_d = elements_payload.get("canvas", {}) if isinstance(elements_payload.get("canvas"), dict) else {}
        cw = max(1, int(canvas_d.get("width", 1920)))
        ch = max(1, int(canvas_d.get("height", 1080)))
        div_y_min = 0.14 * ch
        div_y_max = 0.24 * ch
        div_max_h = max(18.0, 32.0 * ch / 1080.0)
        div_min_w = 0.28 * cw
        all_pool = [
            *(elements_payload.get("elements", []) or []),
            *(elements_payload.get("residual_elements", []) or []),
        ]
        div_bands: list[tuple[float, float]] = []
        for el in all_pool:
            if not isinstance(el, dict):
                continue
            b = el.get("raw_bbox") if isinstance(el.get("raw_bbox"), dict) else el.get("bbox")
            if not isinstance(b, dict):
                continue
            y1 = float(b.get("y", 0))
            bh = float(b.get("h", 0))
            bw = float(b.get("w", 0))
            if y1 >= div_y_min and (y1 + bh) <= div_y_max and bh <= div_max_h and bw >= div_min_w:
                div_bands.append((y1 - 14.0, y1 + bh + 14.0))
        if div_bands:
            for el in all_pool:
                if not isinstance(el, dict):
                    continue
                eid = str(el.get("element_id") or "")
                b = el.get("raw_bbox") if isinstance(el.get("raw_bbox"), dict) else el.get("bbox")
                if not eid or not isinstance(b, dict):
                    continue
                y1 = float(b.get("y", 0))
                bh = float(b.get("h", 0))
                cy = y1 + 0.5 * bh
                if bh <= div_max_h and any(lo <= cy <= hi for lo, hi in div_bands):
                    main_ids.add(eid)
    subtitle_ids = (
        set(_element_ids_in_region(elements_payload, regions["subtitle"])) - main_ids
        if str(slide.get("subtitle") or "").strip()
        else set()
    )
    separate_owners = {
        eid: str(item["group_id"])
        for item in match_payload.get("matches", [])
        if not item.get("below_threshold")
        for eid in item.get("element_ids", [])
        if (match_payload.get("separated_body_owners") or {}).get(eid) == item.get("group_id")
    }
    main_ids.difference_update(separate_owners)
    subtitle_ids.difference_update(separate_owners)
    header_ids = main_ids | subtitle_ids
    dynamic_owners: dict[str, str] = {}
    if main_target:
        dynamic_owners.update({element_id: main_target for element_id in main_ids})
        dynamic_owners.update({element_id: subtitle_target for element_id in subtitle_ids})

    static_ids = {
        str(value)
        for value in match_payload.get("static_element_ids", []) or []
        if str(value) and str(value) not in dynamic_owners
    }
    if not dynamic_owners:
        static_ids.update(header_ids)

    matches: list[dict[str, Any]] = []
    for original in match_payload.get("matches", []) or []:
        if not isinstance(original, dict):
            continue
        item = dict(original)
        kept_ids = [
            str(element_id)
            for element_id in item.get("element_ids", []) or []
            if str(element_id) and str(element_id) not in header_ids
        ]
        item["element_ids"] = kept_ids
        stored_origins = item.get("element_origins") if isinstance(item.get("element_origins"), dict) else {}
        item["element_origins"] = {
            element_id: str(stored_origins.get(element_id) or _declared_origin(item))
            for element_id in kept_ids
        }
        matches.append(item)

    # Preserve page-level sparse shared frames (fill <= 0.25 wrapping >= 2
    # other groups) when already owned by the narrated title group, matching the
    # exact invariant enforced by ``_rebind_shared_containers``.
    el_lookup: dict[str, dict[str, Any]] = {
        str(el.get("element_id") or ""): el
        for el in [
            *(elements_payload.get("elements", []) or []),
            *(elements_payload.get("residual_elements", []) or []),
        ]
        if isinstance(el, dict) and str(el.get("element_id") or "")
    }
    other_centers_by_group: dict[str, list[tuple[float, float]]] = {}
    for m in matches:
        mgid = str(m.get("group_id") or "")
        for eid in m.get("element_ids", []) or []:
            el = el_lookup.get(str(eid))
            box = _box_xyxy(el.get("bbox")) if el else None
            if box:
                other_centers_by_group.setdefault(mgid, []).append(
                    ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)
                )

    def _is_shared_sparse_container(element_id: str, owner_gid: str) -> bool:
        el = el_lookup.get(element_id)
        box = _box_xyxy(el.get("bbox")) if el else None
        if not el or not box:
            return False
        x1, y1, x2, y2 = box
        bbox_area = max(1.0, (x2 - x1) * (y2 - y1))
        if int(el.get("area", 0) or 0) / bbox_area > 0.25:
            return False
        wrapped = sum(
            1
            for ogid, centers in other_centers_by_group.items()
            if ogid != owner_gid and any(x1 < cx < x2 and y1 < cy < y2 for cx, cy in centers)
        )
        return wrapped >= 2

    matches_by_group = {str(item.get("group_id") or ""): item for item in matches}
    for target_group in dict.fromkeys(dynamic_owners.values()):
        owned_ids = sorted(element_id for element_id, owner in dynamic_owners.items() if owner == target_group)
        item = matches_by_group.get(target_group)
        if item is None:
            beat = beat_by_group.get(target_group, {})
            item = {
                "group_id": target_group,
                "narration_beat_id": str(beat.get("id") or ""),
                "element_ids": [],
                "element_origins": {},
                "assignment_source": ASSIGNMENT_SOURCE_RULE,
                "confidence": 1.0,
                "reason": "title_region_geometry",
            }
            matches.append(item)
            matches_by_group[target_group] = item
        if group_roles.get(target_group) in {"title", "subtitle"}:
            existing_ids = [
                str(eid)
                for eid in (item.get("element_ids", []) or [])
                if _is_shared_sparse_container(str(eid), target_group)
            ]
        else:
            existing_ids = item.get("element_ids", [])
        item["element_ids"] = list(dict.fromkeys([*existing_ids, *owned_ids]))
        # The header band is a contract rule, not a model decision, so the ids it
        # places keep their weaker provenance even though the group is accepted.
        origins = item.get("element_origins") if isinstance(item.get("element_origins"), dict) else {}
        for element_id in owned_ids:
            origins.setdefault(str(element_id), ASSIGNMENT_SOURCE_RULE)
        item["element_origins"] = origins
        item["below_threshold"] = False

    forced_owners = {
        str(element_id): str(group_id)
        for element_id, group_id in (match_payload.get("forced_element_owners") or {}).items()
        if str(element_id) not in header_ids
    }
    forced_owners.update(dynamic_owners)
    forced_owners.update(separate_owners)
    result = dict(match_payload)
    result["matches"] = matches
    result["forced_element_owners"] = forced_owners
    result["separated_body_owners"] = separate_owners
    result["static_element_ids"] = sorted(static_ids)
    result["static_group_ids"] = sorted(title_group_ids) if not dynamic_owners else []
    result["title_region_policy"] = (
        "narrated_title_and_subtitle_masks"
        if dynamic_owners
        else "static_header_without_narration"
    )
    result["unmatched_groups"] = [
        group_id for group_id in result.get("unmatched_groups", []) or []
        if str(group_id) not in title_group_ids and str(group_id) not in dynamic_owners.values()
    ]
    return result


def _ensure_narrated_group_anchors(
    match_payload: dict[str, Any],
    elements_payload: dict[str, Any],
    slide: dict[str, Any],
) -> dict[str, Any]:
    """Guarantee one independent visual-island seed per narrated group."""
    beats = [beat for beat in slide.get("narration_beats", []) or [] if isinstance(beat, dict)]
    static_group_ids = {str(value) for value in match_payload.get("static_group_ids", []) or [] if str(value)}
    narrated_group_ids = list(dict.fromkeys(
        str(beat.get("group_id") or "") for beat in beats
        if str(beat.get("group_id") or "") and str(beat.get("group_id") or "") not in static_group_ids
    ))
    if not narrated_group_ids:
        return match_payload
    beat_by_group = {
        str(beat.get("group_id") or ""): str(beat.get("id") or "")
        for beat in beats
        if str(beat.get("group_id") or "")
    }
    matches = [dict(item) for item in match_payload.get("matches", []) or [] if isinstance(item, dict)]
    accepted_by_group = {
        str(item.get("group_id") or ""): item
        for item in matches
        if str(item.get("group_id") or "") in narrated_group_ids
        and not item.get("below_threshold")
        and item.get("element_ids")
    }
    missing_group_ids = [group_id for group_id in narrated_group_ids if group_id not in accepted_by_group]
    if not missing_group_ids:
        return match_payload

    all_elements = [
        element for element in [
            *(elements_payload.get("elements", []) or []),
            *(elements_payload.get("residual_elements", []) or []),
        ] if isinstance(element, dict) and str(element.get("element_id") or "")
    ]
    forced_owners = dict(match_payload.get("forced_element_owners") or {})
    title_locked_ids = set(forced_owners) | {
        str(value) for value in match_payload.get("static_element_ids", []) or [] if str(value)
    }
    canvas = elements_payload.get("canvas", {}) if isinstance(elements_payload.get("canvas"), dict) else {}
    canvas_area = max(1, int(canvas.get("width", 1920))) * max(1, int(canvas.get("height", 1080)))
    prominent_area = max(400, round(canvas_area * 0.003))
    # Protect ALL element_ids from already-accepted groups. When the semantic
    # patch is active, VL matches objects as wholes; stealing any element from
    # an accepted group would break the semantic_object boundary and cause the
    # same label/card to be split across multiple narration beats.
    protected_anchor_ids: set[str] = set()
    for item in accepted_by_group.values():
        protected_anchor_ids.update(
            str(element_id) for element_id in item.get("element_ids", []) or []
            if str(element_id)
        )
    unavailable_ids = title_locked_ids | protected_anchor_ids
    available = [element for element in all_elements if str(element.get("element_id") or "") not in unavailable_ids]
    available.sort(key=lambda element: int(element.get("area", 0)), reverse=True)
    prominent = [element for element in available if int(element.get("area", 0)) >= prominent_area]
    candidates = [*prominent, *[element for element in available if element not in prominent]]

    claimed_seed_ids: set[str] = set()
    for group_id in missing_group_ids:
        seed = next(
            (
                element for element in candidates
                if str(element.get("element_id") or "") not in claimed_seed_ids
                and str(element.get("element_id") or "") not in forced_owners
            ),
            None,
        )
        if seed is None:
            continue
        seed_id = str(seed.get("element_id") or "")
        claimed_seed_ids.add(seed_id)
        for item in matches:
            item["element_ids"] = [str(element_id) for element_id in item.get("element_ids", []) or [] if str(element_id) != seed_id]
            origins = item.get("element_origins") if isinstance(item.get("element_origins"), dict) else None
            if origins is not None:
                origins.pop(seed_id, None)
        seeded = {
            "group_id": group_id,
            "narration_beat_id": beat_by_group.get(group_id, ""),
            "element_ids": [seed_id],
            "element_origins": {seed_id: ASSIGNMENT_SOURCE_RULE},
            "assignment_source": ASSIGNMENT_SOURCE_RULE,
            "confidence": 0.82,
            "reason": "deterministic prominent visual-island anchor",
            "below_threshold": False,
        }
        matches.append(seeded)
        forced_owners[seed_id] = group_id

    anchored_groups = {
        str(item.get("group_id") or "") for item in matches
        if not item.get("below_threshold") and item.get("element_ids")
    }
    result = dict(match_payload)
    result["matches"] = matches
    result["forced_element_owners"] = forced_owners
    result["unmatched_groups"] = [group_id for group_id in narrated_group_ids if group_id not in anchored_groups]
    result["anchor_policy"] = "one_visual_island_per_narrated_group"
    return result


def _finalize_ownership_provenance(
    accepted: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    group_roles: dict[str, str],
    model_participated: bool,
) -> dict[str, Any]:
    """Freeze per-group ownership evidence and prove coverage bought no confidence.

    Coverage completion can hand a component an owner; it can never make that
    ownership semantically certain.  Each group therefore reports which source
    decided every one of its components, keeps the confidence it had before the
    completion passes (any later inflation is clamped back), and is listed as
    unconfirmed when the multimodal model never claimed any of its pixels.
    """
    groups: list[dict[str, Any]] = []
    unconfirmed_group_ids: list[str] = []
    large_forced_components: list[dict[str, Any]] = []
    for item in accepted:
        group_id = str(item.get("group_id") or "")
        element_ids = [str(value) for value in item.get("element_ids", []) or [] if str(value) in by_id]
        origins = _element_origins(item, element_ids, ASSIGNMENT_SOURCE_MODEL)
        item["element_origins"] = origins
        areas = {element_id: max(0, int(by_id[element_id].get("area", 0))) for element_id in element_ids}
        total_area = sum(areas.values())
        model_ids = [element_id for element_id in element_ids if origins[element_id] == ASSIGNMENT_SOURCE_MODEL]
        rule_ids = [element_id for element_id in element_ids if origins[element_id] == ASSIGNMENT_SOURCE_RULE]
        completion_ids = [
            element_id for element_id in element_ids
            if origins[element_id] == ASSIGNMENT_SOURCE_COMPLETION
        ]
        # Snapshot-first: the completion passes above never rewrite confidence, and
        # this guard keeps it that way for any future closer.
        before = _float(item.get("confidence_before_completion"), -1.0, -1.0, 1.0)
        if before < 0:
            before = _float(item.get("confidence"), 0.0, 0.0, 1.0)
        confidence = _float(item.get("confidence"), 0.0, 0.0, 1.0)
        if confidence > before:
            item["confidence"] = before
            item["confidence_capped"] = True
            confidence = before
        item["confidence_before_completion"] = before
        distinct_sources = set(origins.values())
        item["assignment_source"] = (
            next(iter(distinct_sources))
            if len(distinct_sources) == 1 and distinct_sources
            else "mixed"
        )
        item["model_element_count"] = len(model_ids)
        item["completion_element_count"] = len(completion_ids)
        item["semantically_confirmed"] = bool(model_ids) and len(model_ids) == len(element_ids) and not item.get("below_threshold")
        model_area = sum(areas[element_id] for element_id in model_ids)
        record = {
            "group_id": group_id,
            "role": group_roles.get(group_id, ""),
            "assignment_source": item["assignment_source"],
            "element_count": len(element_ids),
            "model_element_count": len(model_ids),
            "rule_element_count": len(rule_ids),
            "completion_element_count": len(completion_ids),
            "model_ownership_ratio": round(model_area / total_area, 4) if total_area else 0.0,
            "semantically_confirmed": item["semantically_confirmed"],
            "confidence": round(confidence, 4),
            "confidence_capped": bool(item.get("confidence_capped")),
        }
        groups.append(record)
        # Title and subtitle bands are owned by the narration contract's geometry
        # on purpose; only a body group without a single model claim is a real
        # ambiguity, because that group's whole story-to-pixel link is a guess.
        if (
            element_ids
            and not model_ids
            and record["role"] not in _MODEL_DECIDED_ROLES_EXCLUDED
        ):
            unconfirmed_group_ids.append(group_id)
        for element_id in completion_ids:
            ratio = areas[element_id] / total_area if total_area else 0.0
            if ratio >= LARGE_FORCED_COMPONENT_AREA_RATIO:
                large_forced_components.append({
                    "group_id": group_id,
                    "element_id": element_id,
                    "component_area": areas[element_id],
                    "group_area_ratio": round(ratio, 4),
                })
    return {
        "version": "ai_mask_assignment_provenance_v1",
        "groups": groups,
        "unconfirmed_group_ids": unconfirmed_group_ids,
        # Whether a multimodal answer contributed to this page at all.  The
        # evidence above is always recorded; this says whether an unconfirmed
        # group is something a person can act on, or simply the expected shape
        # of a page that ran on rules because no model answered.
        "model_participated": bool(model_participated),
        "large_forced_components": large_forced_components,
        "confidence_policy": "completion_never_raises_semantic_confidence",
    }


def _rebind_intergroup_flow_connectors(
    accepted: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    dominant_ids: dict[str, str],
    forced_owners: dict[str, str],
    *,
    slide: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Reassign small standalone flow arrows between consecutive body groups to the successor.

    In sequential explainer diagrams (`A -> B -> C`), a short independent arrow
    drawn between node `k` and node `k+1` sometimes lands a few pixels closer to
    `k`'s illustration than to `k+1`, causing `A ->` to reveal pointing at empty
    space before `B` appears. Rebinding only small, stroke-like components that
    sit strictly inside the corridor between consecutive dominant islands fixes
    progressive reveal order without ever moving labels or illustration parts.
    """
    if len(accepted) < 2:
        return []
    by_group = {
        str(item.get("group_id") or ""): item
        for item in accepted
        if str(item.get("group_id") or "")
    }
    ordered_body_ids: list[str] = []
    if isinstance(slide, dict):
        for group in slide.get("visual_groups", []) or []:
            if not isinstance(group, dict):
                continue
            gid = str(group.get("id") or "")
            role = str(group.get("role") or "").strip().lower()
            if gid and gid in by_group and role not in {"title", "subtitle"}:
                ordered_body_ids.append(gid)
    if len(ordered_body_ids) < 2:
        ordered_body_ids = [
            str(item.get("group_id") or "")
            for item in accepted
            if str(item.get("group_id") or "")
        ]
    if len(ordered_body_ids) < 2:
        return []

    dominant_bounds: dict[str, tuple[float, float, float, float]] = {}
    dominant_areas: dict[str, int] = {}
    major_boxes_by_group: dict[str, list[tuple[float, float, float, float]]] = {}
    group_union_bounds: dict[str, tuple[float, float, float, float]] = {}
    for gid in ordered_body_ids:
        dom_id = dominant_ids.get(gid)
        dom_elem = by_id.get(dom_id) if dom_id else None
        if not dom_elem:
            continue
        box = dom_elem.get("raw_bbox") if isinstance(dom_elem.get("raw_bbox"), dict) else dom_elem.get("bbox", {})
        bounds = _box_xyxy(box)
        if bounds:
            dominant_bounds[gid] = bounds
            dom_area = max(1, int(dom_elem.get("area", 0)))
            dominant_areas[gid] = dom_area
            major_thresh = max(4000, int(dom_area * 0.05))
            majors: list[tuple[float, float, float, float]] = [bounds]
            for raw_eid in by_group[gid].get("element_ids", []) or []:
                eid = str(raw_eid)
                if eid == dom_id or eid not in by_id:
                    continue
                elem = by_id[eid]
                if int(elem.get("area", 0)) < major_thresh:
                    continue
                ebox = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
                eb = _box_xyxy(ebox)
                if eb:
                    majors.append(eb)
            major_boxes_by_group[gid] = majors
            group_union_bounds[gid] = (
                min(b[0] for b in majors),
                min(b[1] for b in majors),
                max(b[2] for b in majors),
                max(b[3] for b in majors),
            )

    def _same_band_bounds(
        gid: str,
        *,
        axis: str,
        lo: float,
        hi: float,
    ) -> tuple[float, float, float, float] | None:
        """Return union of major components in `gid` overlapping the candidate's band."""
        majors = major_boxes_by_group.get(gid) or []
        if not majors:
            return dominant_bounds.get(gid)
        matched = [
            b for b in majors
            if (b[3] >= lo - 24.0 and b[1] <= hi + 24.0)
            if axis == "horizontal"
        ] if axis == "horizontal" else [
            b for b in majors
            if (b[2] >= lo - 24.0 and b[0] <= hi + 24.0)
        ]
        target = matched or majors
        return (
            min(b[0] for b in target),
            min(b[1] for b in target),
            max(b[2] for b in target),
            max(b[3] for b in target),
        )

    rebinds: list[dict[str, Any]] = []
    for idx in range(len(ordered_body_ids) - 1):
        prev_gid = ordered_body_ids[idx]
        next_gid = ordered_body_ids[idx + 1]
        prev_bounds = group_union_bounds.get(prev_gid) or dominant_bounds.get(prev_gid)
        next_bounds = group_union_bounds.get(next_gid) or dominant_bounds.get(next_gid)
        if not prev_bounds or not next_bounds:
            continue
        dx1, dy1, dx2, dy2 = prev_bounds
        nx1, ny1, nx2, ny2 = next_bounds
        dw, dh = max(1.0, dx2 - dx1), max(1.0, dy2 - dy1)
        nw, nh = max(1.0, nx2 - nx1), max(1.0, ny2 - ny1)
        min_dom_area = min(dominant_areas.get(prev_gid, 1), dominant_areas.get(next_gid, 1))

        # Detect whether consecutive body groups form a clear horizontal (L->R or R->L) or vertical flow corridor.
        y_overlap = min(dy2, ny2) - max(dy1, ny1)
        horiz_corridor_lr = (nx1 >= dx2 - 36.0) and (y_overlap >= 0.30 * min(dh, nh))
        horiz_corridor_rl = (dx1 >= nx2 - 36.0) and (y_overlap >= 0.30 * min(dh, nh))
        x_overlap = min(dx2, nx2) - max(dx1, nx1)
        vert_corridor = (ny1 >= dy2 - 50.0) and (x_overlap >= 0.30 * min(dw, nw))
        if not (horiz_corridor_lr or horiz_corridor_rl or vert_corridor):
            continue

        prev_item = by_group[prev_gid]
        next_item = by_group[next_gid]
        to_move: list[tuple[str, str]] = []
        for raw_eid in list(prev_item.get("element_ids", []) or []):
            eid = str(raw_eid)
            if (
                eid not in by_id
                or eid == dominant_ids.get(prev_gid)
                or eid in forced_owners
            ):
                continue
            elem = by_id[eid]
            area = int(elem.get("area", 0))
            if area <= 0 or area > min_dom_area * 0.12:
                continue
            box = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
            eb = _box_xyxy(box)
            if not eb:
                continue
            ex1, ey1, ex2, ey2 = eb
            ew, eh = max(1.0, ex2 - ex1), max(1.0, ey2 - ey1)
            cx, cy = (ex1 + ex2) * 0.5, (ey1 + ey2) * 0.5
            fill_ratio = area / max(1.0, ew * eh)

            if horiz_corridor_lr:
                pb = _same_band_bounds(prev_gid, axis="horizontal", lo=ey1, hi=ey2) or prev_bounds
                nb = _same_band_bounds(next_gid, axis="horizontal", lo=ey1, hi=ey2) or next_bounds
                pdx2, nxx1 = pb[2], nb[0]
                corridor_w = max(1.0, nxx1 - pdx2)
                if (
                    nxx1 >= pdx2 - 12.0
                    and ew >= 16.0
                    and eh >= 10.0
                    and ew >= eh * 0.75
                    and ew <= max(180.0, corridor_w * 1.4 + 40.0)
                    and fill_ratio <= 0.65
                    and ex1 >= pdx2 - 24.0
                    and ex2 <= nxx1 + 24.0
                    and (pdx2 - 8.0) <= cx <= (nxx1 + 8.0)
                    and max(dy1, ny1) <= cy <= min(dy2, ny2)
                    and max(0.0, nxx1 - ex2) <= max(120.0, corridor_w * 0.75 + 24.0)
                ):
                    to_move.append((eid, "horizontal"))
                    continue
            if horiz_corridor_rl:
                pb = _same_band_bounds(prev_gid, axis="horizontal", lo=ey1, hi=ey2) or prev_bounds
                nb = _same_band_bounds(next_gid, axis="horizontal", lo=ey1, hi=ey2) or next_bounds
                pdx1, nxx2 = pb[0], nb[2]
                corridor_w = max(1.0, pdx1 - nxx2)
                if (
                    pdx1 >= nxx2 - 12.0
                    and ew >= 16.0
                    and eh >= 10.0
                    and ew >= eh * 0.75
                    and ew <= max(180.0, corridor_w * 1.4 + 40.0)
                    and fill_ratio <= 0.65
                    and ex1 >= nxx2 - 24.0
                    and ex2 <= pdx1 + 24.0
                    and (nxx2 - 8.0) <= cx <= (pdx1 + 8.0)
                    and max(dy1, ny1) <= cy <= min(dy2, ny2)
                    and max(0.0, ex1 - nxx2) <= max(120.0, corridor_w * 0.75 + 24.0)
                ):
                    to_move.append((eid, "horizontal_rtl"))
                    continue
            if vert_corridor:
                pb = _same_band_bounds(prev_gid, axis="vertical", lo=ex1, hi=ex2) or prev_bounds
                nb = _same_band_bounds(next_gid, axis="vertical", lo=ex1, hi=ex2) or next_bounds
                pdy2, nyy1 = pb[3], nb[1]
                corridor_h = max(1.0, nyy1 - pdy2)
                mid_y = (pdy2 + nyy1) * 0.5
                if (
                    nyy1 >= pdy2 - 48.0
                    and eh >= 16.0
                    and ew >= 10.0
                    and eh >= ew * 0.75
                    and eh <= max(180.0, corridor_h * 1.4 + 60.0)
                    and fill_ratio <= 0.75
                    and ey1 >= pdy2 - 40.0
                    and ey2 <= nyy1 + 64.0
                    and abs(cy - mid_y) <= max(48.0, corridor_h * 0.55)
                    and max(dx1, nx1) <= cx <= min(dx2, nx2)
                    and max(0.0, nyy1 - ey2) <= max(120.0, corridor_h * 0.75 + 24.0)
                ):
                    to_move.append((eid, "vertical"))

        for eid, axis in to_move:
            prev_item["element_ids"] = [v for v in (prev_item.get("element_ids") or []) if str(v) != eid]
            prev_item["residual_element_ids"] = [v for v in (prev_item.get("residual_element_ids") or []) if str(v) != eid]
            if isinstance(prev_item.get("element_origins"), dict):
                prev_item["element_origins"].pop(eid, None)
            next_item["element_ids"] = list(dict.fromkeys([*(next_item.get("element_ids") or []), eid]))
            next_origins = next_item.setdefault("element_origins", {})
            if isinstance(next_origins, dict):
                next_origins[eid] = ASSIGNMENT_SOURCE_RULE
            rebinds.append({
                "element_id": eid,
                "from_group_id": prev_gid,
                "to_group_id": next_gid,
                "axis": axis,
            })

    diagram_layout = str((slide or {}).get("diagram_layout") or "").strip().lower()

    def _box_gap_xyxy(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
        gx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
        gy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
        return (gx * gx + gy * gy) ** 0.5

    def _move_component(from_gid: str, to_gid: str, eid: str, axis: str) -> None:
        src_item = by_group[from_gid]
        dst_item = by_group[to_gid]
        src_item["element_ids"] = [v for v in (src_item.get("element_ids") or []) if str(v) != eid]
        src_item["residual_element_ids"] = [v for v in (src_item.get("residual_element_ids") or []) if str(v) != eid]
        if isinstance(src_item.get("element_origins"), dict):
            src_item["element_origins"].pop(eid, None)
        dst_item["element_ids"] = list(dict.fromkeys([*(dst_item.get("element_ids") or []), eid]))
        dst_origins = dst_item.setdefault("element_origins", {})
        if isinstance(dst_origins, dict):
            dst_origins[eid] = ASSIGNMENT_SOURCE_RULE
        rebinds.append({
            "element_id": eid,
            "from_group_id": from_gid,
            "to_group_id": to_gid,
            "axis": axis,
        })

    # Layout-aware pass A: diverging branch arrows from root (group 0) to any later target
    # in fork_branching / tree_breakdown layouts.
    if diagram_layout in {"fork_branching", "tree_breakdown"} and len(ordered_body_ids) >= 3:
        root_gid = ordered_body_ids[0]
        root_bounds = dominant_bounds.get(root_gid)
        if root_bounds:
            rx1, ry1, rx2, ry2 = root_bounds
            rcy = (ry1 + ry2) * 0.5
            rcx = (rx1 + rx2) * 0.5
            root_item = by_group[root_gid]
            branch_moves: list[tuple[str, str]] = []
            for raw_eid in list(root_item.get("element_ids", []) or []):
                eid = str(raw_eid)
                if eid not in by_id or eid == dominant_ids.get(root_gid) or eid in forced_owners:
                    continue
                elem = by_id[eid]
                area = int(elem.get("area", 0))
                box = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
                eb = _box_xyxy(box)
                if not eb or area <= 0:
                    continue
                ex1, ey1, ex2, ey2 = eb
                ew, eh = max(1.0, ex2 - ex1), max(1.0, ey2 - ey1)
                cx, cy = (ex1 + ex2) * 0.5, (ey1 + ey2) * 0.5
                fill_ratio = area / max(1.0, ew * eh)
                if max(ew, eh) < 16.0 or max(ew, eh) > 260.0 or fill_ratio > 0.65:
                    continue
                best_target: tuple[float, str] | None = None
                for target_gid in ordered_body_ids[1:]:
                    tb = dominant_bounds.get(target_gid)
                    if not tb:
                        continue
                    tx1, ty1, tx2, ty2 = tb
                    min_dom_area = min(dominant_areas.get(root_gid, 1), dominant_areas.get(target_gid, 1))
                    if area > min_dom_area * 0.12:
                        continue
                    # Horizontal branching (root on left, target on right)
                    if tx1 >= rx2 - 12.0 and (rx2 - 6.0) <= cx <= (tx1 + 12.0):
                        sx, sy = rx2, rcy
                        dx, dy = tx1, (ty1 + ty2) * 0.5
                        band_min_y = min(ry1, ty1) - 24.0
                        band_max_y = max(ry2, ty2) + 24.0
                        if not (band_min_y <= cy <= band_max_y):
                            continue
                    # Vertical branching (root on top, target below)
                    elif ty1 >= ry2 - 12.0 and (ry2 - 6.0) <= cy <= (ty1 + 12.0):
                        sx, sy = rcx, ry2
                        dx, dy = (tx1 + tx2) * 0.5, ty1
                        band_min_x = min(rx1, tx1) - 24.0
                        band_max_x = max(rx2, tx2) + 24.0
                        if not (band_min_x <= cx <= band_max_x):
                            continue
                    else:
                        continue
                    seg_dx, seg_dy = dx - sx, dy - sy
                    seg_len_sq = max(1.0, seg_dx * seg_dx + seg_dy * seg_dy)
                    raw_t = ((cx - sx) * seg_dx + (cy - sy) * seg_dy) / seg_len_sq
                    # Must sit in the middle corridor between root and target (not hugging
                    # root's silhouette like a cheek steam puff or sparkle at t < 0.20).
                    if not (0.20 <= raw_t <= 0.88):
                        continue
                    t = max(0.0, min(1.0, raw_t))
                    proj_x, proj_y = sx + t * seg_dx, sy + t * seg_dy
                    perp_dist = ((cx - proj_x) ** 2 + (cy - proj_y) ** 2) ** 0.5
                    max_perp = max(65.0, 0.45 * min(max(1.0, ty2 - ty1), max(1.0, tx2 - tx1)))
                    if perp_dist <= max_perp:
                        score = perp_dist + 0.25 * (((cx - dx) ** 2 + (cy - dy) ** 2) ** 0.5)
                        if best_target is None or score < best_target[0]:
                            best_target = (score, target_gid)
                if best_target is not None:
                    branch_moves.append((eid, best_target[1]))
            for eid, target_gid in branch_moves:
                _move_component(root_gid, target_gid, eid, "branch")

    # Layout-aware pass B: centered vertical summary arrow from upper row (or mis-bound
    # sibling) to the first bottom-row solution group in top_flow_bottom_contrast.
    if diagram_layout == "top_flow_bottom_contrast" and len(ordered_body_ids) >= 3:
        bounds_list = [
            (gid, group_union_bounds.get(gid) or dominant_bounds.get(gid))
            for gid in ordered_body_ids
        ]
        valid_bounds = [(gid, b) for gid, b in bounds_list if b is not None]
        if len(valid_bounds) >= 3:
            ys_mid = sorted(((b[1] + b[3]) * 0.5) for _, b in valid_bounds)
            # Split into upper row vs bottom row at the largest vertical center gap.
            split_y = (ys_mid[0] + ys_mid[-1]) * 0.5
            best_gap = -1.0
            for k in range(len(ys_mid) - 1):
                gap_y = ys_mid[k + 1] - ys_mid[k]
                if gap_y > best_gap:
                    best_gap = gap_y
                    split_y = (ys_mid[k] + ys_mid[k + 1]) * 0.5
            upper_gids = [gid for gid, b in valid_bounds if (b[1] + b[3]) * 0.5 <= split_y]
            bottom_gids = [gid for gid, b in valid_bounds if (b[1] + b[3]) * 0.5 > split_y]
            if upper_gids and bottom_gids:
                bottom_target_gid = bottom_gids[0]
                upper_y2 = max(
                    dominant_bounds[g][3]
                    for g in upper_gids
                    if g in dominant_bounds
                )
                bottom_y1 = min(
                    dominant_bounds[g][1]
                    for g in bottom_gids
                    if g in dominant_bounds
                )
                all_x1 = min((group_union_bounds.get(g) or dominant_bounds[g])[0] for g, _ in valid_bounds)
                all_x2 = max((group_union_bounds.get(g) or dominant_bounds[g])[2] for g, _ in valid_bounds)
                if bottom_y1 >= upper_y2 - 20.0:
                    corridor_h = max(1.0, bottom_y1 - upper_y2)
                    candidate_sources = [g for g in ordered_body_ids if g != bottom_target_gid]
                    for src_gid in candidate_sources:
                        src_item = by_group[src_gid]
                        min_dom_area = min(
                            dominant_areas.get(src_gid, 1),
                            dominant_areas.get(bottom_target_gid, 1),
                        )
                        summary_moves: list[str] = []
                        for raw_eid in list(src_item.get("element_ids", []) or []):
                            eid = str(raw_eid)
                            if eid not in by_id or eid == dominant_ids.get(src_gid) or eid in forced_owners:
                                continue
                            elem = by_id[eid]
                            area = int(elem.get("area", 0))
                            if area <= 0 or area > min_dom_area * 0.48:
                                continue
                            box = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
                            eb = _box_xyxy(box)
                            if not eb:
                                continue
                            ex1, ey1, ex2, ey2 = eb
                            ew, eh = max(1.0, ex2 - ex1), max(1.0, ey2 - ey1)
                            cx, cy = (ex1 + ex2) * 0.5, (ey1 + ey2) * 0.5
                            fill_ratio = area / max(1.0, ew * eh)
                            # Must sit cleanly inside the inter-row corridor without overlapping src dominant box
                            src_dom = dominant_bounds.get(src_gid)
                            if src_dom and _box_gap_xyxy(eb, src_dom) < 6.0:
                                continue
                            if (
                                eh >= 16.0
                                and ew >= 10.0
                                and eh >= ew * 0.70
                                and eh <= max(180.0, corridor_h * 1.4 + 40.0)
                                and fill_ratio <= 0.65
                                and ey1 >= upper_y2 - 20.0
                                and ey2 <= bottom_y1 + 24.0
                                and (upper_y2 - 4.0) <= cy <= (bottom_y1 + 4.0)
                                and all_x1 <= cx <= all_x2
                            ):
                                summary_moves.append(eid)
                        for eid in summary_moves:
                            _move_component(src_gid, bottom_target_gid, eid, "vertical_summary")

    # Layout-aware pass C: radial_anatomy outer pointer arrows straying onto the center hub.
    if diagram_layout == "radial_anatomy" and len(ordered_body_ids) >= 3:
        hub_gid = ordered_body_ids[0]
        hub_bounds = dominant_bounds.get(hub_gid)
        if hub_bounds:
            hx1, hy1, hx2, hy2 = hub_bounds
            hcx, hcy = (hx1 + hx2) * 0.5, (hy1 + hy2) * 0.5
            hub_item = by_group[hub_gid]
            radial_moves: list[tuple[str, str]] = []
            for raw_eid in list(hub_item.get("element_ids", []) or []):
                eid = str(raw_eid)
                if eid not in by_id or eid == dominant_ids.get(hub_gid) or eid in forced_owners:
                    continue
                elem = by_id[eid]
                area = int(elem.get("area", 0))
                box = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
                eb = _box_xyxy(box)
                if not eb or area <= 0:
                    continue
                ex1, ey1, ex2, ey2 = eb
                ew, eh = max(1.0, ex2 - ex1), max(1.0, ey2 - ey1)
                cx, cy = (ex1 + ex2) * 0.5, (ey1 + ey2) * 0.5
                fill_ratio = area / max(1.0, ew * eh)
                # Must be a sparse pointer arrow completely outside the hub's dominant silhouette
                if (
                    max(ew, eh) < 20.0
                    or max(ew, eh) > 180.0
                    or fill_ratio > 0.45
                    or _box_gap_xyxy(eb, hub_bounds) < 10.0
                ):
                    continue
                best_outer: tuple[float, str] | None = None
                for outer_gid in ordered_body_ids[1:]:
                    ob = group_union_bounds.get(outer_gid) or dominant_bounds.get(outer_gid)
                    if not ob:
                        continue
                    min_dom_area = min(dominant_areas.get(hub_gid, 1), dominant_areas.get(outer_gid, 1))
                    if area > min_dom_area * 0.12:
                        continue
                    ocx, ocy = (ob[0] + ob[2]) * 0.5, (ob[1] + ob[3]) * 0.5
                    seg_dx, seg_dy = ocx - hcx, ocy - hcy
                    seg_len_sq = max(1.0, seg_dx * seg_dx + seg_dy * seg_dy)
                    raw_t = ((cx - hcx) * seg_dx + (cy - hcy) * seg_dy) / seg_len_sq
                    if not (0.28 <= raw_t <= 0.85):
                        continue
                    proj_x, proj_y = hcx + raw_t * seg_dx, hcy + raw_t * seg_dy
                    perp_dist = ((cx - proj_x) ** 2 + (cy - proj_y) ** 2) ** 0.5
                    if perp_dist <= 65.0:
                        score = perp_dist + 0.25 * _box_gap_xyxy(eb, ob)
                        if best_outer is None or score < best_outer[0]:
                            best_outer = (score, outer_gid)
                if best_outer is not None:
                    radial_moves.append((eid, best_outer[1]))
            for eid, target_gid in radial_moves:
                _move_component(hub_gid, target_gid, eid, "radial_pointer")

    # Layout-aware pass D: cycle_loop clockwise arc arrows between consecutive orbital nodes.
    if diagram_layout == "cycle_loop" and len(ordered_body_ids) >= 4:
        for idx in range(len(ordered_body_ids) - 1):
            prev_gid = ordered_body_ids[idx]
            next_gid = ordered_body_ids[idx + 1]
            pb = dominant_bounds.get(prev_gid)
            nb = dominant_bounds.get(next_gid)
            if not pb or not nb:
                continue
            pcx, pcy = (pb[0] + pb[2]) * 0.5, (pb[1] + pb[3]) * 0.5
            ncx, ncy = (nb[0] + nb[2]) * 0.5, (nb[1] + nb[3]) * 0.5
            seg_dx, seg_dy = ncx - pcx, ncy - pcy
            seg_len_sq = max(1.0, seg_dx * seg_dx + seg_dy * seg_dy)
            min_dom_area = min(dominant_areas.get(prev_gid, 1), dominant_areas.get(next_gid, 1))
            prev_item = by_group[prev_gid]
            arc_moves: list[str] = []
            for raw_eid in list(prev_item.get("element_ids", []) or []):
                eid = str(raw_eid)
                if eid not in by_id or eid == dominant_ids.get(prev_gid) or eid in forced_owners:
                    continue
                elem = by_id[eid]
                area = int(elem.get("area", 0))
                if area <= 0 or area > min_dom_area * 0.14:
                    continue
                box = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
                eb = _box_xyxy(box)
                if not eb:
                    continue
                ex1, ey1, ex2, ey2 = eb
                ew, eh = max(1.0, ex2 - ex1), max(1.0, ey2 - ey1)
                cx, cy = (ex1 + ex2) * 0.5, (ey1 + ey2) * 0.5
                fill_ratio = area / max(1.0, ew * eh)
                if (
                    max(ew, eh) < 18.0
                    or max(ew, eh) > 220.0
                    or fill_ratio > 0.50
                    or _box_gap_xyxy(eb, pb) < 8.0
                ):
                    continue
                raw_t = ((cx - pcx) * seg_dx + (cy - pcy) * seg_dy) / seg_len_sq
                if not (0.24 <= raw_t <= 0.88):
                    continue
                proj_x, proj_y = pcx + raw_t * seg_dx, pcy + raw_t * seg_dy
                perp_dist = ((cx - proj_x) ** 2 + (cy - proj_y) ** 2) ** 0.5
                if perp_dist <= 95.0:
                    arc_moves.append(eid)
            for eid in arc_moves:
                _move_component(prev_gid, next_gid, eid, "cycle_arc")

    # Layout-aware pass E: non-consecutive same-column or inter-layer vertical ↓ arrows
    # in high-density multi-column / layered diagrams (e.g. left funnel/pyramid tiers
    # alternating with right callouts, or 3+4+3 layered system architectures).
    if len(ordered_body_ids) >= 6 and diagram_layout not in {"cycle_loop", "radial_anatomy"}:
        for u_idx, upper_gid in enumerate(ordered_body_ids[:-1]):
            ub = dominant_bounds.get(upper_gid)
            if not ub:
                continue
            ux1, uy1, ux2, uy2 = ub
            upper_item = by_group[upper_gid]
            upper_boxes: dict[str, tuple[float, float, float, float]] = {}
            for _raw in upper_item.get("element_ids", []) or []:
                _sid = str(_raw)
                if _sid in by_id:
                    _bx = by_id[_sid].get("raw_bbox") if isinstance(by_id[_sid].get("raw_bbox"), dict) else by_id[_sid].get("bbox", {})
                    _xy = _box_xyxy(_bx)
                    if _xy:
                        upper_boxes[_sid] = _xy
            layer_moves: list[tuple[str, str]] = []
            for raw_eid in list(upper_item.get("element_ids", []) or []):
                eid = str(raw_eid)
                if eid not in by_id or eid == dominant_ids.get(upper_gid) or eid in forced_owners:
                    continue
                elem = by_id[eid]
                area = int(elem.get("area", 0))
                if area <= 0 or area > 6500:
                    continue
                eb = upper_boxes.get(eid)
                if not eb:
                    continue
                ex1, ey1, ex2, ey2 = eb
                ew, eh = max(1.0, ex2 - ex1), max(1.0, ey2 - ey1)
                cx, cy = (ex1 + ex2) * 0.5, (ey1 + ey2) * 0.5
                fill_ratio = area / max(1.0, ew * eh)
                # Must have exited upper_gid's dominant bottom edge (allowing up to 16px
                # bbox overlap from slanted/curved hand-drawn card bottoms) and look like
                # an isolated vertical connector arrow rather than a horizontal text glyph.
                if (
                    eh < 24.0
                    or ew < 10.0
                    or eh < ew * 0.72
                    or eh > 160.0
                    or fill_ratio > 0.65
                    or ey1 < uy2 - 16.0
                    or cy < uy2 + 2.0
                ):
                    continue
                # Reject characters belonging to a horizontal caption line under upper_gid
                # (must be a real glyph-sized neighbor strictly to the left/right, not tiny
                # pencil-outline specks nested inside the arrow's own bounding box).
                has_same_row_sibling = False
                for other_eid, obx in upper_boxes.items():
                    if other_eid == eid or other_eid == dominant_ids.get(upper_gid):
                        continue
                    other_elem = by_id.get(other_eid) or {}
                    other_area = int(other_elem.get("area", 0))
                    ow, oh = max(1.0, obx[2] - obx[0]), max(1.0, obx[3] - obx[1])
                    if other_area < 80 or ow < 8.0 or oh < 12.0:
                        continue
                    ocy = (obx[1] + obx[3]) * 0.5
                    if abs(ocy - cy) <= max(14.0, eh * 0.55):
                        x_gap = max(ex1 - obx[2], obx[0] - ex2, 0.0)
                        if 0.0 < x_gap <= 32.0:
                            has_same_row_sibling = True
                            break
                if has_same_row_sibling:
                    continue
                # Find the closest lower-row group (appearing later in reveal order) directly under the arrow
                best_lower: tuple[float, str] | None = None
                for lower_gid in ordered_body_ids[u_idx + 1:]:
                    lb = group_union_bounds.get(lower_gid) or dominant_bounds.get(lower_gid)
                    if not lb:
                        continue
                    lx1, ly1, lx2, ly2 = lb
                    if ly1 < uy2 + 8.0:
                        continue
                    min_dom_area = min(dominant_areas.get(upper_gid, 1), dominant_areas.get(lower_gid, 1))
                    if area > min_dom_area * 0.26:
                        continue
                    corridor_h = ly1 - uy2
                    if corridor_h > 220.0:
                        continue
                    if not (ey2 <= ly1 + 20.0 and (uy2 + 2.0) <= cy <= (ly1 + 4.0)):
                        continue
                    if eh < max(36.0, corridor_h * 0.35) and ey2 < ly1 - 28.0:
                        continue
                    # Horizontal alignment: arrow center must fall near lower group's horizontal span
                    horiz_pad = max(60.0, (lx2 - lx1) * 0.35)
                    if not (lx1 - horiz_pad <= cx <= lx2 + horiz_pad):
                        continue
                    v_gap_lower = max(0.0, ly1 - ey2)
                    if v_gap_lower > max(95.0, corridor_h * 0.75 + 16.0):
                        continue
                    h_dist = max(0.0, max(lx1 - cx, cx - lx2))
                    score = v_gap_lower + h_dist * 1.2
                    if best_lower is None or score < best_lower[0]:
                        best_lower = (score, lower_gid)
                if best_lower is not None:
                    layer_moves.append((eid, best_lower[1]))
                    # Bring along any tiny pencil-stroke specks nested inside the arrow's box
                    for other_eid, obx in upper_boxes.items():
                        if (
                            other_eid == eid
                            or other_eid == dominant_ids.get(upper_gid)
                            or other_eid in forced_owners
                        ):
                            continue
                        other_area = int((by_id.get(other_eid) or {}).get("area", 0))
                        if other_area <= 600:
                            ocx = (obx[0] + obx[2]) * 0.5
                            ocy = (obx[1] + obx[3]) * 0.5
                            if (ex1 - 4.0) <= ocx <= (ex2 + 4.0) and (ey1 - 4.0) <= ocy <= (ey2 + 4.0):
                                layer_moves.append((other_eid, best_lower[1]))
            seen_layer_moves: set[str] = set()
            for eid, target_gid in layer_moves:
                if eid in seen_layer_moves:
                    continue
                seen_layer_moves.add(eid)
                _move_component(upper_gid, target_gid, eid, "vertical_layer")

    return rebinds


def _unify_split_horizontal_text_lines(
    accepted: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    dominant_ids: dict[str, str],
    forced_owners: dict[str, str],
    group_roles: dict[str, str],
) -> list[dict[str, Any]]:
    """Keep characters of the same horizontal text line owned by a single body group.

    When adjacent rows (e.g. stacked right-side bullet items in `hero_focus`) sit
    close together, a VLM grounding box can cut horizontally through a subtitle line,
    splitting glyphs of one Chinese phrase across two consecutive groups. Clustering
    tightly aligned glyph-sized components into horizontal lines and assigning any
    split line to the competing group with the nearest major anchor component fixes
    split words cleanly across all styles.
    """
    body_items = [
        item for item in accepted
        if str(item.get("group_id") or "")
        and group_roles.get(str(item.get("group_id") or "")) not in {"title", "subtitle"}
    ]
    if len(body_items) < 2:
        return []
    by_group = {str(item.get("group_id") or ""): item for item in body_items}
    dominant_set = {str(v) for v in dominant_ids.values() if v}

    # Precompute major non-glyph anchor boxes per body group.
    major_anchors: dict[str, list[tuple[float, float, float, float]]] = {}
    glyphs: list[tuple[str, str, tuple[float, float, float, float], int]] = []
    for item in body_items:
        gid = str(item.get("group_id") or "")
        dom_id = dominant_ids.get(gid)
        dom_area = max(1, int((by_id.get(dom_id) or {}).get("area", 1))) if dom_id else 1
        anchors_g: list[tuple[float, float, float, float]] = []
        for raw_eid in item.get("element_ids", []) or []:
            eid = str(raw_eid)
            elem = by_id.get(eid)
            if not elem:
                continue
            box = elem.get("raw_bbox") if isinstance(elem.get("raw_bbox"), dict) else elem.get("bbox", {})
            eb = _box_xyxy(box)
            if not eb:
                continue
            area = int(elem.get("area", 0))
            ew, eh = max(1.0, eb[2] - eb[0]), max(1.0, eb[3] - eb[1])
            if eid == dom_id or area >= max(4500, int(dom_area * 0.08)) or max(ew, eh) >= 130.0:
                anchors_g.append(eb)
            elif (
                eid not in dominant_set
                and eid not in forced_owners
                and 6.0 <= eh <= 92.0
                and 4.0 <= ew <= 115.0
                and ew <= eh * 3.0
                and area <= 5000
            ):
                glyphs.append((eid, gid, eb, area))
        major_anchors[gid] = anchors_g

    if len(glyphs) < 2:
        return []

    parent = list(range(len(glyphs)))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _union(i: int, j: int) -> None:
        ri, rj = _find(i), _find(j)
        if ri != rj:
            parent[rj] = ri

    for i in range(len(glyphs)):
        _, _, (ax1, ay1, ax2, ay2), _ = glyphs[i]
        ah = max(1.0, ay2 - ay1)
        acy = (ay1 + ay2) * 0.5
        for j in range(i + 1, len(glyphs)):
            _, _, (bx1, by1, bx2, by2), _ = glyphs[j]
            bh = max(1.0, by2 - by1)
            bcy = (by1 + by2) * 0.5
            max_h = max(ah, bh)
            min_h = min(ah, bh)
            y_ov = min(ay2, by2) - max(ay1, by1)
            if y_ov < 0.40 * min_h or abs(acy - bcy) > 0.42 * max_h:
                continue
            x_gap = max(ax1 - bx2, bx1 - ax2, 0.0)
            if x_gap <= max(18.0, 0.90 * max_h):
                _union(i, j)

    clusters: dict[int, list[int]] = {}
    for idx in range(len(glyphs)):
        clusters.setdefault(_find(idx), []).append(idx)

    def _rect_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
        dx = max(a[0] - b[2], 0.0, b[0] - a[2])
        dy = max(a[1] - b[3], 0.0, b[1] - a[3])
        return float(np.hypot(dx, dy))

    unified: list[dict[str, Any]] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        owners = {glyphs[idx][1] for idx in members}
        if len(owners) < 2:
            continue
        lx1 = min(glyphs[idx][2][0] for idx in members)
        ly1 = min(glyphs[idx][2][1] for idx in members)
        lx2 = max(glyphs[idx][2][2] for idx in members)
        ly2 = max(glyphs[idx][2][3] for idx in members)
        lw, lh = lx2 - lx1, ly2 - ly1
        if lw < 55.0 or lw < lh * 1.1:
            continue
        line_box = (lx1, ly1, lx2, ly2)

        scored: list[tuple[float, int, str]] = []
        for gid in sorted(owners):
            anchors_g = major_anchors.get(gid) or []
            if not anchors_g:
                continue
            dist = min(_rect_gap(line_box, ab) for ab in anchors_g)
            area_vote = -sum(glyphs[idx][3] for idx in members if glyphs[idx][1] == gid)
            scored.append((dist, area_vote, gid))
        if not scored:
            continue
        scored.sort()
        winner_gid = scored[0][2]
        moved_ids: list[str] = []
        for idx in members:
            eid, cur_gid, _, _ = glyphs[idx]
            if cur_gid == winner_gid:
                continue
            src_item = by_group[cur_gid]
            dst_item = by_group[winner_gid]
            src_item["element_ids"] = [v for v in (src_item.get("element_ids") or []) if str(v) != eid]
            src_item["residual_element_ids"] = [v for v in (src_item.get("residual_element_ids") or []) if str(v) != eid]
            if isinstance(src_item.get("element_origins"), dict):
                src_item["element_origins"].pop(eid, None)
            dst_item["element_ids"] = list(dict.fromkeys([*(dst_item.get("element_ids") or []), eid]))
            dst_origins = dst_item.setdefault("element_origins", {})
            if isinstance(dst_origins, dict):
                dst_origins[eid] = ASSIGNMENT_SOURCE_RULE
            moved_ids.append(eid)
        if moved_ids:
            unified.append({
                "winner_group_id": winner_gid,
                "moved_element_ids": moved_ids,
                "line_bbox": [round(lx1, 1), round(ly1, 1), round(lx2, 1), round(ly2, 1)],
            })
    return unified


def _complete_component_coverage(
    match_payload: dict[str, Any],
    elements_payload: dict[str, Any],
    slide: dict[str, Any] | None = None,
    *,
    subtitles_enabled: bool = True,
    has_title_region: bool | None = None,
) -> dict[str, Any]:
    """Assign every foreground component to exactly one accepted narration group.

    The multimodal model chooses semantic anchors. Remaining visual-only,
    decorative, and tiny antialiased components are attached to the closest
    anchor by reading-row proximity. Anchor boxes are frozen before completion
    so a large decoration cannot pull later components into the wrong group.

    Ownership is recorded per component as a model claim, a deterministic rule,
    or coverage completion, and completion never raises a group's confidence.
    """
    candidates = [e for e in elements_payload.get("elements", []) or [] if isinstance(e, dict)]
    residual = [e for e in elements_payload.get("residual_elements", []) or [] if isinstance(e, dict)]
    complete_foreground = candidates + residual
    static_element_ids = {
        str(value) for value in match_payload.get("static_element_ids", []) or [] if str(value)
    }
    static_elements = [
        element for element in complete_foreground
        if str(element.get("element_id") or "") in static_element_ids
    ]
    all_elements = [
        element for element in complete_foreground
        if str(element.get("element_id") or "") not in static_element_ids
    ]
    by_id = {str(e.get("element_id") or ""): e for e in all_elements if str(e.get("element_id") or "")}
    accepted = [
        item for item in match_payload.get("matches", []) or []
        if isinstance(item, dict) and not item.get("below_threshold") and item.get("element_ids")
    ]
    for item in accepted:
        # Snapshot the incoming certainty so the completion passes below can be
        # proven not to have inflated it.
        item["confidence_before_completion"] = _float(item.get("confidence"), 0.0, 0.0, 1.0)
    assigned: set[str] = set()
    forced_owners = {
        str(element_id): str(group_id)
        for element_id, group_id in (match_payload.get("forced_element_owners") or {}).items()
        if str(element_id) and str(group_id)
    }
    anchors: dict[str, dict[str, float]] = {}
    member_boxes: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = {}
    canvas = elements_payload.get("canvas", {}) if isinstance(elements_payload.get("canvas"), dict) else {}
    width = max(1, int(canvas.get("width", 1920)))
    height = max(1, int(canvas.get("height", 1080)))
    is_portrait = height > width
    subtitle_safe_y: float | None = float(height) if not subtitles_enabled else None
    if has_title_region is None:
        effective_has_title = not (
            (isinstance(slide, dict) and slide.get("show_title") is False)
            or match_payload.get("title_region_policy") == "no_title_region"
        )
    else:
        effective_has_title = bool(has_title_region)
    group_roles = {
        str(group.get("id") or ""): str(group.get("role") or "").strip().lower()
        for group in ((slide or {}).get("visual_groups", []) or [])
        if isinstance(group, dict) and str(group.get("id") or "")
    }
    for item in accepted:
        anchor_elements = [
            by_id[str(element_id)]
            for element_id in item.get("element_ids", []) or []
            if str(element_id) in by_id
        ]
        boxes = [element.get("raw_bbox", element.get("bbox", {})) for element in anchor_elements]
        if not boxes:
            continue
        largest = max(anchor_elements, key=lambda element: int(element.get("area", 0)))
        largest_box = largest.get("raw_bbox", largest.get("bbox", {}))
        largest_bounds = _box_xyxy(largest_box)
        if not largest_bounds:
            continue
        lx1, ly1, lx2, ly2 = largest_bounds
        dominant_w, dominant_h = lx2 - lx1, ly2 - ly1
        dominant_area = max(1, int(largest.get("area", 0)))
        absorb_padding = max(28.0, min(140.0, 0.18 * max(dominant_w, dominant_h)))

        # Build an island envelope from the dominant component plus only the
        # seed components that are genuinely adjacent to it. A stray semantic
        # ID on the other side of the page must not stretch the envelope.
        clustered_bounds: list[tuple[float, float, float, float]] = [largest_bounds]
        for box in boxes:
            bounds = _box_xyxy(box)
            if not bounds or bounds == largest_bounds:
                continue
            cx, cy = _box_center(box)
            dx = max(lx1 - cx, 0.0, cx - lx2)
            dy = max(ly1 - cy, 0.0, cy - ly2)
            if float(np.hypot(dx, dy)) <= absorb_padding:
                clustered_bounds.append(bounds)
        ax1 = min(value[0] for value in clustered_bounds)
        ay1 = min(value[1] for value in clustered_bounds)
        ax2 = max(value[2] for value in clustered_bounds)
        ay2 = max(value[3] for value in clustered_bounds)
        group_id = str(item.get("group_id") or "")
        anchors[group_id] = {
            "x": ax1,
            "y": ay1,
            "w": max(1.0, ax2 - ax1),
            "h": max(1.0, ay2 - ay1),
            "absorb_padding": absorb_padding,
            "dominant_area": float(dominant_area),
        }
        member_boxes[group_id] = [
            (str(element.get("element_id") or ""), bounds)
            for element in anchor_elements
            for bounds in (
                _box_xyxy(element.get("raw_bbox") if isinstance(element.get("raw_bbox"), dict) else element.get("bbox", {})),
            )
            if bounds
        ]

    # Recheck only small secondary components that the multimodal model placed
    # far from their group's dominant visual island. This is deliberately
    # conservative: dominant components never move, and a new owner must be at
    # least 1.5x closer to avoid geometry overriding a plausible semantic link.
    dominant_ids: dict[str, str] = {}
    for item in accepted:
        group_id = str(item.get("group_id") or "")
        owned = [by_id[str(value)] for value in item.get("element_ids", []) or [] if str(value) in by_id]
        if owned:
            dominant_ids[group_id] = str(max(owned, key=lambda element: int(element.get("area", 0))).get("element_id") or "")

    def anchor_distance(element: dict[str, Any], anchor: dict[str, float]) -> float:
        element_bounds = _box_xyxy(element.get("raw_bbox") if isinstance(element.get("raw_bbox"), dict) else element.get("bbox", {}))
        anchor_bounds = _box_xyxy(anchor)
        if not element_bounds or not anchor_bounds:
            return float("inf")
        ex1, ey1, ex2, ey2 = element_bounds
        ax1, ay1, ax2, ay2 = anchor_bounds
        return float(np.hypot(max(ax1 - ex2, 0.0, ex1 - ax2), max(ay1 - ey2, 0.0, ey1 - ay2)))

    def group_gap(element: dict[str, Any], group_id: str, anchor: dict[str, float]) -> float:
        """Distance to a group = closer of its frozen envelope or any owned member box.

        The envelope only clusters members adjacent to the dominant component,
        so a group's sparse periphery (e.g. the left column of a card whose
        dominant block sits right of centre) can sit farther away than the
        neighbouring group's envelope. Comparing against the group's own
        accepted member boxes keeps gap-filling ownership local.
        """
        element_bounds = _box_xyxy(element.get("raw_bbox") if isinstance(element.get("raw_bbox"), dict) else element.get("bbox", {}))
        best = anchor_distance(element, anchor)
        if element_bounds:
            element_id = str(element.get("element_id") or "")
            for member_id, bounds in member_boxes.get(group_id, []):
                if member_id == element_id:
                    continue
                ex1, ey1, ex2, ey2 = element_bounds
                bx1, by1, bx2, by2 = bounds
                best = min(best, float(np.hypot(max(bx1 - ex2, 0.0, ex1 - bx2), max(by1 - ey2, 0.0, ey1 - by2))))
        return best

    moves: list[tuple[str, str, str]] = []
    exclusive_owners = match_payload.get("exclusive_grounding_owners") or {}
    retained_grounding = []
    for item in accepted:
        current_group = str(item.get("group_id") or "")
        current_anchor = anchors.get(current_group)
        if not current_anchor:
            continue
        for value in list(item.get("element_ids", []) or []):
            element_id = str(value)
            if (
                element_id == dominant_ids.get(current_group)
                or element_id not in by_id
                or element_id in forced_owners
            ):
                continue
            element = by_id[element_id]
            if int(element.get("area", 0)) > float(current_anchor.get("dominant_area", 0)) * 0.35:
                continue
            # This pass must stay envelope-only. Comparing against the current
            # owner's own member boxes is circular: a mis-bound element sitting
            # next to its wrong group's cards would defend that wrong binding
            # and never be corrected. Only the frozen anchor envelope decides
            # whether a better-anchored group should steal the component.
            distances = sorted(
                (anchor_distance(element, anchor), group_id)
                for group_id, anchor in anchors.items()
            )
            if not distances or distances[0][1] == current_group:
                continue
            best_distance, best_group = distances[0]
            current_distance = anchor_distance(element, current_anchor)
            if current_distance >= max(24.0, best_distance * 1.5):
                if exclusive_owners.get(element_id) == current_group:
                    retained_grounding.append({
                        "element_id": element_id, "group_id": current_group,
                        "nearest_group_id": best_group,
                    })
                else:
                    moves.append((element_id, current_group, best_group))
    if retained_grounding:
        match_payload["retained_grounding"] = retained_grounding
    for element_id, old_group, new_group in moves:
        old_item = next((item for item in accepted if str(item.get("group_id") or "") == old_group), None)
        new_item = next((item for item in accepted if str(item.get("group_id") or "") == new_group), None)
        if old_item is None or new_item is None:
            continue
        old_item["element_ids"] = [value for value in old_item.get("element_ids", []) or [] if str(value) != element_id]
        new_item["element_ids"] = list(dict.fromkeys([*(new_item.get("element_ids", []) or []), element_id]))
        if isinstance(old_item.get("element_origins"), dict):
            old_item["element_origins"].pop(element_id, None)
        # Geometry overrode the first answer, so this ownership is no longer a
        # model claim even when the matcher originally proposed the pair.
        new_origins = new_item.setdefault("element_origins", {})
        if isinstance(new_origins, dict):
            new_origins[element_id] = ASSIGNMENT_SOURCE_RULE

    for item in accepted:
        seed_ids = [str(element_id) for element_id in item.get("element_ids", []) or [] if str(element_id) in by_id]
        existing_seed_ids = item.get("seed_element_ids", []) or []
        item["seed_element_ids"] = list(dict.fromkeys([*existing_seed_ids, *seed_ids]))
        item["element_ids"] = list(dict.fromkeys(seed_ids))
        item["element_origins"] = _element_origins(item, item["element_ids"], ASSIGNMENT_SOURCE_MODEL)
        item["residual_element_ids"] = []
        assigned.update(item["element_ids"])

    residual_assignment_report: list[dict[str, Any]] = []
    # When the semantic_object patch is active, residual fragments are absorbed
    # into semantic_objects BEFORE VL matching and expanded via _expand_matches.
    # In that case most/all residual elements are already in 'assigned' and the
    # distance convergence below is a no-op.  We still run it for any truly
    # unassigned fragments (edge cases where absorption missed something).
    unassigned_residual = [
        element for element in residual
        if str(element.get("element_id") or "") not in assigned
        and str(element.get("element_id") or "") in by_id
    ]
    has_body_groups = any(
        group_roles.get(str(item.get("group_id") or "")) not in {"title", "subtitle"}
        for item in accepted
    )
    def _effective_anchor_region(group_id: str, anchor: dict[str, float]) -> str:
        # When body groups exist, a title/subtitle group's anchor must stay
        # anchored to the title region so a stray seed near the divider cannot
        # turn it into a body-region magnet that swallows whole body cards.
        if has_body_groups and group_roles.get(group_id) in {"title", "subtitle"}:
            return "title"
        acx, acy = _box_center(anchor)
        return _layout_region(
            acx,
            acy,
            width,
            height,
            subtitle_safe_y=subtitle_safe_y,
            has_title_region=effective_has_title,
        )

    if accepted and anchors and unassigned_residual:
        CONVERGENCE_RATIO = 1.5

        def box_to_box_distance(anchor: dict[str, float], elem_bounds: tuple[float, float, float, float]) -> float:
            """Shortest gap between two axis-aligned rectangles (0 if overlapping)."""
            anchor_bounds = _box_xyxy(anchor)
            if not anchor_bounds:
                return float("inf")
            ax1, ay1, ax2, ay2 = anchor_bounds
            ex1, ey1, ex2, ey2 = elem_bounds
            dx = max(ax1 - ex2, 0.0, ex1 - ax2)
            dy = max(ay1 - ey2, 0.0, ey1 - ay2)
            return float(np.hypot(dx, dy))

        for element in sorted(unassigned_residual, key=lambda item: (
            float((item.get("center") or {}).get("y", 0)),
            float((item.get("center") or {}).get("x", 0))
        )):
            element_id = str(element.get("element_id") or "")
            if not element_id or element_id in assigned or element_id not in by_id:
                continue
            box = element.get("raw_bbox") if isinstance(element.get("raw_bbox"), dict) else element.get("bbox", {})
            bounds = _box_xyxy(box)
            if not bounds:
                continue
            cx, cy = _box_center(box)
            element_region = _layout_region(
                cx,
                cy,
                width,
                height,
                subtitle_safe_y=subtitle_safe_y,
                has_title_region=effective_has_title,
            )

            # Compute box-to-box distance to every accepted group anchor
            dist_list = []
            for item in accepted:
                group_id = str(item.get("group_id") or "")
                anchor = anchors.get(group_id)
                if not anchor:
                    continue
                anchor_region = _effective_anchor_region(group_id, anchor)
                if not _compatible_regions(element_region, anchor_region):
                    continue
                dist = min(box_to_box_distance(anchor, bounds), group_gap(element, group_id, anchor))
                dist_list.append((dist, item, anchor))

            dist_list.sort(key=lambda value: value[0])
            if not dist_list:
                residual_assignment_report.append({
                    "element_id": element_id,
                    "status": "unassigned",
                    "reason": "no_compatible_anchor",
                    "region": element_region
                })
                continue

            d1 = dist_list[0][0]
            d2 = dist_list[1][0] if len(dist_list) > 1 else float("inf")
            best = dist_list[0][1]

            # 1.5x convergence rule: converge if d2 >= 1.5 * d1, or only one anchor
            should_converge = (d2 >= CONVERGENCE_RATIO * d1) or len(dist_list) == 1
            if not should_converge:
                residual_assignment_report.append({
                    "element_id": element_id,
                    "status": "unassigned",
                    "reason": "ambiguous_zone",
                    "d1": round(d1, 2),
                    "d2": round(d2, 2),
                    "ratio": round(d2 / max(d1, 0.01), 3),
                    "region": element_region
                })
                continue

            best.setdefault("element_ids", []).append(element_id)
            best.setdefault("residual_element_ids", []).append(element_id)
            best.setdefault("element_origins", {})[element_id] = ASSIGNMENT_SOURCE_COMPLETION
            assigned.add(element_id)
            residual_assignment_report.append({
                "element_id": element_id,
                "status": "assigned",
                "group_id": str(best.get("group_id") or ""),
                "distance": round(d1, 2),
                "d2": round(d2, 2) if d2 != float("inf") else None,
                "ratio": round(d2 / max(d1, 0.01), 3) if d2 != float("inf") else None,
                "region": element_region
            })

    # The production contract requires every foreground component to have one
    # owner.  The vision model chooses semantic anchors; this final deterministic
    # pass only closes coverage gaps by attaching any remaining component to the
    # nearest compatible anchor.  It never changes an existing owner.
    forced_completion_assignments: list[dict[str, Any]] = []
    if accepted and anchors:
        residual_ids = {
            str(element.get("element_id") or "")
            for element in residual
            if str(element.get("element_id") or "")
        }
        for element_id in sorted(set(by_id) - assigned):
            element = by_id[element_id]
            box = element.get("raw_bbox") if isinstance(element.get("raw_bbox"), dict) else element.get("bbox", {})
            cx, cy = _box_center(box)
            element_region = _layout_region(
                cx,
                cy,
                width,
                height,
                subtitle_safe_y=subtitle_safe_y,
                has_title_region=effective_has_title,
            )
            ranked: list[tuple[int, int, float, dict[str, Any]]] = []
            for item in accepted:
                group_id = str(item.get("group_id") or "")
                anchor = anchors.get(group_id)
                if not anchor:
                    continue
                anchor_region = _effective_anchor_region(group_id, anchor)
                compatible = _compatible_regions(element_region, anchor_region)
                # Never let a title/subtitle group steal body-region elements
                # during fallback completion when body groups exist.
                role_penalty = (
                    1
                    if has_body_groups
                    and element_region != "title"
                    and group_roles.get(group_id) in {"title", "subtitle"}
                    else 0
                )
                ranked.append((role_penalty, 0 if compatible else 1, group_gap(element, group_id, anchor), item))
            if not ranked:
                continue
            _role_pen, compatibility_rank, distance, owner = min(
                ranked,
                key=lambda value: (value[0], value[1], value[2], str(value[3].get("group_id") or "")),
            )
            owner.setdefault("element_ids", []).append(element_id)
            if element_id in residual_ids:
                owner.setdefault("residual_element_ids", []).append(element_id)
            owner.setdefault("element_origins", {})[element_id] = ASSIGNMENT_SOURCE_COMPLETION
            assigned.add(element_id)
            assignment = {
                "element_id": element_id,
                "status": "assigned",
                "group_id": str(owner.get("group_id") or ""),
                "distance": round(distance, 2),
                "region": element_region,
                "forced": True,
                "compatible_region": compatibility_rank == 0,
                "reason": "nearest_compatible_anchor_after_ambiguity" if compatibility_rank == 0 else "nearest_anchor_without_compatible_region",
                "candidate_component": element_id not in residual_ids,
            }
            previous = next(
                (item for item in residual_assignment_report if item.get("element_id") == element_id),
                None,
            )
            if previous is not None:
                previous.clear()
                previous.update(assignment)
            else:
                residual_assignment_report.append(assignment)
            forced_completion_assignments.append(assignment)

    # Step 1: guarantee exclusive element_id ownership across accepted groups.
    seen_element_owners: dict[str, int] = {}
    for g_idx, item in enumerate(accepted):
        deduped_eids: list[str] = []
        origins = item.get("element_origins") if isinstance(item.get("element_origins"), dict) else {}
        for raw_eid in item.get("element_ids", []) or []:
            eid = str(raw_eid)
            if eid not in by_id:
                continue
            prev_idx = seen_element_owners.get(eid)
            if prev_idx is None:
                seen_element_owners[eid] = g_idx
                deduped_eids.append(eid)
            elif prev_idx != g_idx:
                prev_item = accepted[prev_idx]
                prev_origins = prev_item.get("element_origins") if isinstance(prev_item.get("element_origins"), dict) else {}
                cur_is_model = origins.get(eid) == ASSIGNMENT_SOURCE_MODEL
                prev_is_model = prev_origins.get(eid) == ASSIGNMENT_SOURCE_MODEL
                if cur_is_model and not prev_is_model:
                    prev_item["element_ids"] = [x for x in (prev_item.get("element_ids") or []) if str(x) != eid]
                    seen_element_owners[eid] = g_idx
                    deduped_eids.append(eid)
        item["element_ids"] = deduped_eids

    connector_rebinds = _rebind_intergroup_flow_connectors(
        accepted,
        by_id,
        dominant_ids,
        forced_owners,
        slide=slide,
    )
    if connector_rebinds:
        match_payload["intergroup_connector_rebinds"] = connector_rebinds

    text_line_unifications = _unify_split_horizontal_text_lines(
        accepted,
        by_id,
        dominant_ids,
        forced_owners,
        group_roles,
    )
    if text_line_unifications:
        match_payload["text_line_unifications"] = text_line_unifications

    provenance = _finalize_ownership_provenance(
        accepted,
        by_id,
        group_roles,
        # ``multimodal`` is only in the method name once the vision answer has
        # been merged in; a deterministic-prior page never claims model evidence.
        str(match_payload.get("matching_method") or "").startswith("multimodal"),
    )

    unassigned_ids = sorted(set(by_id) - assigned)
    target_rle = _merge_row_runs(complete_foreground, width, height)
    foreground_pixels = _rle_pixel_count(target_rle)
    group_rles = [
        _merge_row_runs(
            [by_id[str(element_id)] for element_id in item.get("element_ids", []) or [] if str(element_id) in by_id],
            width,
            height,
        )
        for item in accepted
    ]
    assigned_elements = [by_id[element_id] for element_id in assigned if element_id in by_id]
    dynamic_assigned_rle = _merge_row_runs(assigned_elements, width, height)
    dynamic_assigned_pixels = _rle_pixel_count(dynamic_assigned_rle)
    assigned_rle = _merge_row_runs([*assigned_elements, *static_elements], width, height)
    assigned_pixels = _rle_pixel_count(assigned_rle)
    group_pixel_sum = sum(_rle_pixel_count(rle) for rle in group_rles)
    overlap_pixels = max(0, group_pixel_sum - dynamic_assigned_pixels)

    # Step 2: if distinct elements still share overlapping RLE pixels (e.g. from
    # dense hand-drawn strokes), deterministically arbitrate pixel ownership so
    # every foreground pixel belongs to exactly one group (overlap_pixels == 0).
    if overlap_pixels > 0 and len(accepted) >= 2:
        from ai_mask_component_detection import _rle

        def _rle_to_bool_mask(rle_obj: dict[str, Any]) -> np.ndarray:
            arr = np.zeros((height, width), dtype=bool)
            for run in rle_obj.get("runs") or []:
                if isinstance(run, (list, tuple)) and len(run) >= 3:
                    y, x0, x1 = int(run[0]), int(run[1]), int(run[2])
                    if 0 <= y < height:
                        arr[y, max(0, x0) : min(width, x1)] = True
            return arr

        def _bool_mask_to_runs(arr: np.ndarray) -> list[list[int]]:
            runs: list[list[int]] = []
            row_ids = np.flatnonzero(arr.any(axis=1))
            for y in row_ids.tolist():
                padded = np.concatenate(([False], arr[y], [False]))
                edges = np.flatnonzero(padded[1:] != padded[:-1])
                for i in range(0, len(edges), 2):
                    runs.append([int(y), int(edges[i]), int(edges[i + 1])])
            return runs

        claimed = np.zeros((height, width), dtype=bool)
        # Smaller / more specific groups claim shared boundary pixels first
        group_order = sorted(
            range(len(accepted)),
            key=lambda idx: (_rle_pixel_count(group_rles[idx]), str(accepted[idx].get("group_id") or "")),
        )
        for g_idx in group_order:
            item = accepted[g_idx]
            kept_eids: list[str] = []
            for raw_eid in item.get("element_ids", []) or []:
                eid = str(raw_eid)
                el = by_id.get(eid)
                if not isinstance(el, dict) or not isinstance(el.get("mask_rle"), dict):
                    continue
                mask_arr = _rle_to_bool_mask(el["mask_rle"])
                if np.any(mask_arr & claimed):
                    exclusive = mask_arr & (~claimed)
                    if not np.any(exclusive):
                        continue
                    el["mask_rle"] = _rle(_bool_mask_to_runs(exclusive), width, height)
                    el["mask_pixel_count"] = int(exclusive.sum())
                    claimed |= exclusive
                else:
                    claimed |= mask_arr
                kept_eids.append(eid)
            item["element_ids"] = kept_eids
        group_rles = [
            _merge_row_runs(
                [by_id[str(element_id)] for element_id in item.get("element_ids", []) or [] if str(element_id) in by_id],
                width,
                height,
            )
            for item in accepted
        ]
        assigned_elements = [
            by_id[str(eid)]
            for item in accepted
            for eid in (item.get("element_ids") or [])
            if str(eid) in by_id
        ]
        dynamic_assigned_rle = _merge_row_runs(assigned_elements, width, height)
        dynamic_assigned_pixels = _rle_pixel_count(dynamic_assigned_rle)
        assigned_rle = _merge_row_runs([*assigned_elements, *static_elements], width, height)
        assigned_pixels = _rle_pixel_count(assigned_rle)
        group_pixel_sum = sum(_rle_pixel_count(rle) for rle in group_rles)
        overlap_pixels = max(0, group_pixel_sum - dynamic_assigned_pixels)
    coverage = assigned_pixels / foreground_pixels if foreground_pixels else 0.0
    semantic_group_checks: list[dict[str, Any]] = []
    semantic_warnings: list[dict[str, Any]] = []
    def _is_nontrivial_forced_candidate(entry: dict[str, Any]) -> bool:
        if not entry.get("candidate_component"):
            return False
        el = by_id.get(str(entry.get("element_id") or ""))
        area = int((el or {}).get("mask_pixel_count") or (el or {}).get("area") or 0)
        dist = float(entry.get("distance") or 0.0)
        # Tiny antialiased specks/dots sitting right on their anchor edge (<120px, <=18px)
        # do not warrant blocking human review; keep real ambiguous components flagged.
        if area < 120 and dist <= 18.0:
            return False
        return True

    forced_candidate_groups = sorted({
        str(item.get("group_id") or "")
        for item in forced_completion_assignments
        if _is_nontrivial_forced_candidate(item) and str(item.get("group_id") or "")
    })
    for group_id in forced_candidate_groups:
        semantic_warnings.append({
            "type": "forced_low_confidence_components",
            "group_id": group_id,
            "component_count": sum(
                1 for item in forced_completion_assignments
                if _is_nontrivial_forced_candidate(item) and str(item.get("group_id") or "") == group_id
            ),
        })
    provenance_records = {str(record["group_id"]): record for record in provenance["groups"]}
    if provenance["model_participated"]:
        for group_id in provenance["unconfirmed_group_ids"]:
            record = provenance_records.get(group_id) or {}
            semantic_warnings.append({
                "type": "unconfirmed_semantic_ownership",
                "group_id": group_id,
                "assignment_source": record.get("assignment_source", ASSIGNMENT_SOURCE_RULE),
                "element_count": int(record.get("element_count", 0)),
                "completion_element_count": int(record.get("completion_element_count", 0)),
            })
    for component in provenance["large_forced_components"]:
        semantic_warnings.append({
            "type": "forced_large_component_completed",
            "group_id": str(component["group_id"]),
            "element_id": component["element_id"],
            "component_area": component["component_area"],
            "group_area_ratio": component["group_area_ratio"],
        })
    detached_title = match_payload.get("detached_title_elements") or []
    if detached_title:
        semantic_warnings.append({
            "type": "detached_title_grounding",
            "group_id": next((gid for gid, role in group_roles.items() if role == "title"), ""),
            "element_ids": detached_title,
        })
    existing_warnings = list(match_payload.get("warnings", []) or [])
    structural_model_warnings = [
        dict(warning)
        for warning in existing_warnings
        if isinstance(warning, dict)
        and warning.get("type") == "insufficient_visual_groups_for_independent_objects"
    ]
    blocking_errors: list[dict[str, Any]] = [
        dict(issue)
        for issue in visual_group_atomicity_issues(slide)
    ] + structural_model_warnings
    for item in accepted:
        group_id = str(item.get("group_id") or "")
        element_ids = [str(element_id) for element_id in item.get("element_ids", []) or [] if str(element_id) in by_id]
        residual_ids = [str(element_id) for element_id in item.get("residual_element_ids", []) or [] if str(element_id)]
        bounds_list = [
            _box_xyxy(by_id[element_id].get("raw_bbox") if isinstance(by_id[element_id].get("raw_bbox"), dict) else by_id[element_id].get("bbox", {}))
            for element_id in element_ids
        ]
        regions = sorted({
            _layout_region(
                *_box_center(by_id[element_id].get("raw_bbox") if isinstance(by_id[element_id].get("raw_bbox"), dict) else by_id[element_id].get("bbox", {})),
                width,
                height,
                subtitle_safe_y=subtitle_safe_y,
                has_title_region=effective_has_title,
            )
            for element_id in element_ids
        })
        residual_ratio = len(residual_ids) / max(1, len(element_ids))
        provenance_record = provenance_records.get(group_id, {})
        check = {
            "group_id": group_id,
            "element_count": len(element_ids),
            "residual_count": len(residual_ids),
            "residual_ratio": round(residual_ratio, 3),
            "regions": regions,
            # Pixels owned and narration confirmed are two different statements:
            # the fields above describe the Mask geometry, this block reports how
            # much of that geometry the multimodal answer actually vouched for.
            "narration": {
                "assignment_source": provenance_record.get("assignment_source", ASSIGNMENT_SOURCE_RULE),
                "model_element_count": int(provenance_record.get("model_element_count", 0)),
                "rule_element_count": int(provenance_record.get("rule_element_count", 0)),
                "completion_element_count": int(provenance_record.get("completion_element_count", 0)),
                "model_ownership_ratio": float(provenance_record.get("model_ownership_ratio", 0.0)),
                "semantically_confirmed": bool(provenance_record.get("semantically_confirmed")),
                "confidence": float(provenance_record.get("confidence", 0.0)),
                "confidence_capped": bool(provenance_record.get("confidence_capped")),
            },
        }
        semantic_group_checks.append(check)
        if subtitles_enabled and "subtitle" in regions:
            blocking_errors.append({"type": "dynamic_group_enters_subtitle_safe_zone", "group_id": group_id})
        title_element_ids = [
            element_id
            for element_id in element_ids
            if _layout_region(
                *_box_center(
                    by_id[element_id].get("raw_bbox")
                    if isinstance(by_id[element_id].get("raw_bbox"), dict)
                    else by_id[element_id].get("bbox", {})
                ),
                width,
                height,
                subtitle_safe_y=subtitle_safe_y,
                has_title_region=effective_has_title,
            ) == "title"
        ]
        item_origins = item.get("element_origins") if isinstance(item.get("element_origins"), dict) else {}
        narrated_title_ownership = (
            match_payload.get("title_region_policy") == "narrated_title_and_subtitle_masks"
            and title_element_ids
            and group_roles.get(group_id) == "title"
            and (
                all(forced_owners.get(element_id) == group_id for element_id in title_element_ids)
                or _declared_origin(item) == ASSIGNMENT_SOURCE_MODEL
                or (
                    any(
                        forced_owners.get(element_id) == group_id
                        or item_origins.get(element_id) == ASSIGNMENT_SOURCE_MODEL
                        for element_id in title_element_ids
                    )
                    and all(
                        forced_owners.get(element_id) == group_id
                        or item_origins.get(element_id) in {ASSIGNMENT_SOURCE_MODEL, ASSIGNMENT_SOURCE_COMPLETION}
                        for element_id in title_element_ids
                    )
                )
            )
        )
        separated = match_payload.get("separated_body_owners") or {}
        has_unexplained_title_pixels = any(separated.get(eid) != group_id for eid in title_element_ids)
        if effective_has_title and has_unexplained_title_pixels and not narrated_title_ownership:
            blocking_errors.append({"type": "dynamic_group_owns_title_region_pixels", "group_id": group_id})
        content_regions = [region for region in regions if region.startswith("content_")]
        if (
            not is_portrait
            and group_roles.get(group_id) != "title"
            and "content_left" in content_regions
            and "content_right" in content_regions
        ):
            # Wide comparisons and process diagrams legitimately span both
            # sides of a slide. Geometry alone is not strong enough evidence
            # to reject the multimodal semantic ownership, so route this to
            # human review instead of failing an otherwise exact Mask.
            # On portrait 9:16 canvases, vertically stacked full-width cards
            # naturally span left-to-right and are not cross-column merges.
            semantic_warnings.append({"type": "group_crosses_left_and_right_regions", "group_id": group_id})
        if residual_ratio > 0.85:
            blocking_errors.append({"type": "too_many_residual_components", "group_id": group_id, "residual_ratio": round(residual_ratio, 3)})
        elif residual_ratio > 0.5:
            semantic_warnings.append({"type": "many_residual_components", "group_id": group_id, "residual_ratio": round(residual_ratio, 3)})
        union = _union_bounds(bounds_list)
        if union:
            check["bbox"] = {"x": round(union[0]), "y": round(union[1]), "w": round(union[2] - union[0]), "h": round(union[3] - union[1])}
    confirmed_group_count = sum(1 for record in provenance["groups"] if record["semantically_confirmed"])
    narration_contract_passed = bool(accepted) and not blocking_errors
    semantic_quality = {
        "version": "ai_mask_semantic_quality_v3",
        # Narration constraint: whether each group's ownership is defensible as
        # story-to-pixel mapping.  Kept apart from ``quality.pixel_contract_passed``
        # because a page can hold every foreground pixel and still group the
        # narration wrongly.
        "narration_contract_passed": narration_contract_passed,
        # Compatibility alias: existing advance logic only understands `passed`.
        "passed": narration_contract_passed,
        "confirmed_group_count": confirmed_group_count,
        "model_participated": provenance["model_participated"],
        "unconfirmed_group_ids": list(provenance["unconfirmed_group_ids"]),
        "group_checks": semantic_group_checks,
        "warnings": semantic_warnings,
        "blocking_errors": blocking_errors,
        "residual_assignment_summary": {
            "assigned": sum(1 for item in residual_assignment_report if item.get("status") == "assigned"),
            "unassigned": sum(1 for item in residual_assignment_report if item.get("status") == "unassigned"),
        },
    }
    pixel_contract_passed = (
        bool(accepted)
        and coverage >= AI_MASK_MIN_FOREGROUND_COVERAGE
        and len(unassigned_ids) == 0
        and overlap_pixels == 0
    )
    quality = {
        "version": "ai_mask_quality_v3",
        "foreground_pixel_count": foreground_pixels,
        "assigned_foreground_pixel_count": assigned_pixels,
        "static_header_pixel_count": _rle_pixel_count(_merge_row_runs(static_elements, width, height)),
        "foreground_coverage_ratio": round(coverage, 6),
        "unassigned_component_count": len(unassigned_ids),
        "overlap_pixel_count": overlap_pixels,
        "exclusive_component_ownership": overlap_pixels == 0,
        # Pixel constraint: every foreground component has exactly one owner.
        "pixel_contract_passed": pixel_contract_passed,
        "semantic_quality_passed": semantic_quality["passed"],
        "minimum_foreground_coverage_ratio": AI_MASK_MIN_FOREGROUND_COVERAGE,
        "passed": pixel_contract_passed and semantic_quality["passed"],
    }
    match_payload["unmatched_elements"] = unassigned_ids
    match_payload["quality"] = quality
    match_payload["semantic_quality"] = semantic_quality
    match_payload["assignment_provenance"] = provenance
    match_payload["residual_assignment_report"] = residual_assignment_report
    if quality["passed"] and not semantic_warnings and not existing_warnings:
        match_payload["warnings"] = []
    else:
        non_structural_model_warnings = [
            warning
            for warning in existing_warnings
            if not (
                isinstance(warning, dict)
                and warning.get("type") == "insufficient_visual_groups_for_independent_objects"
            )
        ]
        match_payload["warnings"] = [*non_structural_model_warnings, *semantic_warnings, *blocking_errors]
    match_payload["matching_method"] = str(match_payload.get("matching_method") or "unknown") + "+constrained_component_completion"
    match_payload["component_assignment_policy"] = "dominant_island_2d_absorption_v2"
    return match_payload


