"""Deterministic ownership rules for flow connectors and split text lines."""

from __future__ import annotations

from typing import Any

import numpy as np

from ai_mask_contracts import ASSIGNMENT_SOURCE_RULE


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
