"""Pure-NumPy pixel evidence snapping & zero-overlap arbitration (Stage 3).

Fuses Top-down VLM Grounding regions and optional SAM 3.1 / SAM 2 binary masks
with Bottom-up deterministic ink atoms so that:
  1. White/solid-background slides keep razor-sharp ink edges (zero stroke loss);
  2. Touching or nested ink islands are cleanly split along SAM/region boundaries;
  3. Cross-group pixel overlap is mathematically guaranteed to be 0;
  4. Output remains 100% isomorphic to the downstream ``ai_mask_assignment``
     and ``ai_mask_manifest_apply`` contracts (``row_runs_v1``).
"""

from __future__ import annotations

from typing import Any

import numpy as np

from ai_mask_component_detection import _pad_box, _position, _rle_bounds, _rle_pixel_count
from ai_mask_contracts import (
    ASSIGNMENT_SOURCE_MODEL,
    ASSIGNMENT_SOURCE_RULE,
)


# ---------------------------------------------------------------------------
# Pure RLE <-> mask helpers (NumPy only)
# ---------------------------------------------------------------------------

def rle_to_binary_mask(rle: dict[str, Any], width: int, height: int) -> np.ndarray:
    mask = np.zeros((height, width), dtype=bool)
    for run in (rle or {}).get("runs", []) or []:
        if not isinstance(run, list) or len(run) < 3:
            continue
        y = int(run[0])
        x0 = max(0, min(width, int(run[1])))
        x1 = max(0, min(width, int(run[2])))
        if 0 <= y < height and x1 > x0:
            mask[y, x0:x1] = True
    return mask


def binary_mask_to_rle(mask: np.ndarray) -> dict[str, Any]:
    binary = np.asarray(mask, dtype=bool)
    height, width = binary.shape
    runs: list[list[int]] = []
    ys = np.flatnonzero(binary.any(axis=1))
    for y_idx in ys.tolist():
        row = binary[y_idx]
        # Fast vectorized run detection via edge diffs
        padded = np.empty(width + 2, dtype=np.int8)
        padded[0] = 0
        padded[1:-1] = row.view(np.int8)
        padded[-1] = 0
        diffs = np.diff(padded)
        starts = np.flatnonzero(diffs == 1)
        ends = np.flatnonzero(diffs == -1)
        for s, e in zip(starts.tolist(), ends.tolist()):
            runs.append([y_idx, s, e])
    return {"encoding": "row_runs_v1", "width": width, "height": height, "runs": runs}


def build_elements_ink_mask(elements: list[dict[str, Any]], width: int, height: int) -> np.ndarray:
    canvas = np.zeros((height, width), dtype=bool)
    for element in elements:
        if not isinstance(element, dict):
            continue
        rle = element.get("source_ink_rle") or element.get("mask_rle")
        if not isinstance(rle, dict):
            continue
        for run in rle.get("runs", []) or []:
            if not isinstance(run, list) or len(run) < 3:
                continue
            y = int(run[0])
            x0 = max(0, min(width, int(run[1])))
            x1 = max(0, min(width, int(run[2])))
            if 0 <= y < height and x1 > x0:
                canvas[y, x0:x1] = True
    return canvas


# ---------------------------------------------------------------------------
# Ink-guaranteed point sampling for SAM 3 / SAM 2 prompts
# ---------------------------------------------------------------------------

def sample_foreground_points(
    ink_mask: np.ndarray | None,
    bbox_px: dict[str, int],
    other_boxes: list[dict[str, int]] | None = None,
    *,
    max_pos: int = 5,
    max_neg: int = 4,
) -> tuple[list[dict[str, int]], list[dict[str, int]]]:
    """Sample positive points guaranteed to sit on foreground ink inside bbox_px
    and negative points on neighboring groups' ink outside bbox_px.

    Eliminates the failure mode where a hollow card or multi-line text block's
    geometric center lands on blank background.
    """
    x1 = int(bbox_px["x1"])
    y1 = int(bbox_px["y1"])
    x2 = int(bbox_px["x2"])
    y2 = int(bbox_px["y2"])
    cx = max(0, (x1 + x2) // 2)
    cy = max(0, (y1 + y2) // 2)

    if ink_mask is None or ink_mask.size == 0:
        return [{"x": cx, "y": cy}], []

    height, width = ink_mask.shape
    x1c = max(0, min(width - 1, x1))
    y1c = max(0, min(height - 1, y1))
    x2c = max(x1c + 1, min(width, x2))
    y2c = max(y1c + 1, min(height, y2))

    sub = ink_mask[y1c:y2c, x1c:x2c]
    pos_points: list[dict[str, int]] = []
    if sub.any():
        sh, sw = sub.shape
        # Stratified 3x3 grid cells prioritized by ink density so sampled points
        # span across the whole object rather than clumping on one letter.
        grid = 3
        cell_candidates: list[tuple[int, int, int]] = []
        for gy in range(grid):
            ry0 = (gy * sh) // grid
            ry1 = max(ry0 + 1, ((gy + 1) * sh) // grid)
            for gx in range(grid):
                rx0 = (gx * sw) // grid
                rx1 = max(rx0 + 1, ((gx + 1) * sw) // grid)
                cell = sub[ry0:ry1, rx0:rx1]
                ys, xs = np.nonzero(cell)
                count = int(ys.size)
                if count == 0:
                    continue
                # Pick the ink pixel closest to the cell's ink centroid so it is
                # guaranteed to be True inside ink_mask (never an interior hole).
                my = float(ys.mean())
                mx = float(xs.mean())
                dist2 = (ys - my) ** 2 + (xs - mx) ** 2
                best = int(np.argmin(dist2))
                px = x1c + rx0 + int(xs[best])
                py = y1c + ry0 + int(ys[best])
                cell_candidates.append((count, px, py))
        cell_candidates.sort(key=lambda item: -item[0])
        for _, px, py in cell_candidates[:max_pos]:
            pos_points.append({"x": px, "y": py})
    if not pos_points:
        pos_points = [{"x": min(width - 1, cx), "y": min(height - 1, cy)}]

    neg_points: list[dict[str, int]] = []
    if other_boxes and max_neg > 0:
        margin = 6
        candidates: list[tuple[float, int, int]] = []
        for obox in other_boxes:
            ox1 = max(0, min(width - 1, int(obox["x1"])))
            oy1 = max(0, min(height - 1, int(obox["y1"])))
            ox2 = max(ox1 + 1, min(width, int(obox["x2"])))
            oy2 = max(oy1 + 1, min(height, int(obox["y2"])))
            osub = ink_mask[oy1:oy2, ox1:ox2]
            if not osub.any():
                continue
            ys, xs = np.nonzero(osub)
            # Subsample for speed on very large boxes
            step = max(1, int(ys.size // 400))
            ys_s = ys[::step] + oy1
            xs_s = xs[::step] + ox1
            outside = (
                (xs_s < x1c - margin)
                | (xs_s > x2c + margin)
                | (ys_s < y1c - margin)
                | (ys_s > y2c + margin)
            )
            ys_out = ys_s[outside]
            xs_out = xs_s[outside]
            if ys_out.size == 0:
                continue
            # Closest outside neighbor ink pixel to the target box boundary
            dx = np.maximum(0, np.maximum(x1c - xs_out, xs_out - x2c))
            dy = np.maximum(0, np.maximum(y1c - ys_out, ys_out - y2c))
            dist2 = dx.astype(np.float64) ** 2 + dy.astype(np.float64) ** 2
            best = int(np.argmin(dist2))
            candidates.append((float(dist2[best]), int(xs_out[best]), int(ys_out[best])))
        candidates.sort(key=lambda item: item[0])
        seen: set[tuple[int, int]] = set()
        for _, nx, ny in candidates:
            if (nx, ny) in seen:
                continue
            seen.add((nx, ny))
            neg_points.append({"x": nx, "y": ny})
            if len(neg_points) >= max_neg:
                break

    return pos_points, neg_points


# ---------------------------------------------------------------------------
# Background complexity check (solid/white vs textured/gradient)
# ---------------------------------------------------------------------------

def is_complex_background(image_rgb: np.ndarray, border_width: int = 8) -> tuple[bool, dict[str, float]]:
    """Measure border-band color variance to decide solid-bg snapping vs neural mask."""
    h, w = image_rgb.shape[:2]
    bw = max(2, min(border_width, h // 10, w // 10))
    strips = [
        image_rgb[:bw, :, :].reshape(-1, 3),
        image_rgb[h - bw:, :, :].reshape(-1, 3),
        image_rgb[bw:h - bw, :bw, :].reshape(-1, 3),
        image_rgb[bw:h - bw, w - bw:, :].reshape(-1, 3),
    ]
    border = np.concatenate(strips, axis=0).astype(np.float32)
    median = np.median(border, axis=0)
    dist = np.max(np.abs(border - median), axis=1)
    border_std = float(np.std(dist))
    outlier_ratio = float(np.mean(dist > 18.0))
    complex_bg = border_std > 12.0 or outlier_ratio > 0.18
    return complex_bg, {
        "border_std": round(border_std, 3),
        "border_outlier_ratio": round(outlier_ratio, 4),
    }


# ---------------------------------------------------------------------------
# Stage 3 core: Atom-level snapping + SAM pixel split + zero-overlap arbitration
# ---------------------------------------------------------------------------

def _group_union_box(regions: list[dict[str, Any]]) -> dict[str, int] | None:
    boxes = [r["bbox_px"] for r in regions if isinstance(r, dict) and isinstance(r.get("bbox_px"), dict)]
    if not boxes:
        return None
    x1 = min(int(b["x1"]) for b in boxes)
    y1 = min(int(b["y1"]) for b in boxes)
    x2 = max(int(b["x2"]) for b in boxes)
    y2 = max(int(b["y2"]) for b in boxes)
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": max(1, x2 - x1), "h": max(1, y2 - y1)}


def _rle_overlap_count(rle: dict[str, Any], mask: np.ndarray) -> int:
    height, width = mask.shape
    hits = 0
    for run in (rle or {}).get("runs", []) or []:
        if not isinstance(run, list) or len(run) < 3:
            continue
        y = int(run[0])
        if y < 0 or y >= height:
            continue
        x0 = max(0, min(width, int(run[1])))
        x1 = max(0, min(width, int(run[2])))
        if x1 > x0:
            hits += int(np.count_nonzero(mask[y, x0:x1]))
    return hits


def _rle_box_overlap_count(rle: dict[str, Any], boxes: list[dict[str, int]], pad: int = 0) -> int:
    """Count RLE pixels inside the union of one group's boxes (expanded by pad)."""
    if not boxes:
        return 0
    hits = 0
    for run in (rle or {}).get("runs", []) or []:
        if not isinstance(run, list) or len(run) < 3:
            continue
        y = int(run[0])
        rx0 = int(run[1])
        rx1 = int(run[2])
        if rx1 <= rx0:
            continue
        intervals: list[tuple[int, int]] = []
        for b in boxes:
            if int(b["y1"]) - pad <= y < int(b["y2"]) + pad:
                ix0 = max(rx0, int(b["x1"]) - pad)
                ix1 = min(rx1, int(b["x2"]) + pad)
                if ix1 > ix0:
                    intervals.append((ix0, ix1))
        if not intervals:
            continue
        if len(intervals) == 1:
            hits += intervals[0][1] - intervals[0][0]
            continue
        intervals.sort()
        cur0, cur1 = intervals[0]
        for a, b_end in intervals[1:]:
            if a <= cur1:
                cur1 = max(cur1, b_end)
            else:
                hits += cur1 - cur0
                cur0, cur1 = a, b_end
        hits += cur1 - cur0
    return hits


def _build_sub_element(
    parent: dict[str, Any],
    sub_mask: np.ndarray,
    sub_id: str,
    width: int,
    height: int,
    padding: int,
) -> dict[str, Any] | None:
    rle = binary_mask_to_rle(sub_mask)
    raw_bbox = _rle_bounds(rle)
    if raw_bbox is None:
        return None
    bbox = _pad_box(raw_bbox, width, height, padding)
    cx = bbox["x"] + bbox["w"] / 2.0
    cy = bbox["y"] + bbox["h"] / 2.0
    px_count = _rle_pixel_count(rle)
    return {
        "element_id": sub_id,
        "parent_element_id": str(parent.get("element_id") or ""),
        "bbox": bbox,
        "raw_bbox": raw_bbox,
        "center": {"x": round(cx, 2), "y": round(cy, 2)},
        "area": px_count,
        "mask_pixel_count": px_count,
        "source_ink_pixel_count": px_count,
        "position": _position(cx, cy, width, height),
        "ocr_text": str(parent.get("ocr_text") or ""),
        "source_ink_rle": rle,
        "mask_rle": rle,
    }


def _arbitrate_pixel_ownership(
    pixel_mask: np.ndarray,
    candidate_groups: list[dict[str, Any]],
    sam_masks: dict[str, np.ndarray],
) -> dict[str, np.ndarray]:
    """Deterministically assign every True pixel in ``pixel_mask`` to at most
    one group, guaranteeing zero cross-group overlap.

    Priority rules:
      1. Smaller nested region beats enclosing parent container (area <= 0.45x).
      2. Higher ``confidence * (1 - 0.35 * norm_dist_to_center)``.
      3. Deterministic group order tie-break.
    """
    height, width = pixel_mask.shape
    ys, xs = np.nonzero(pixel_mask)
    if ys.size == 0 or not candidate_groups:
        return {}

    n = ys.size
    best_group_idx = np.full(n, -1, dtype=np.int32)
    best_score = np.full(n, -1e9, dtype=np.float64)
    best_area = np.full(n, 1e18, dtype=np.float64)

    for idx, ginfo in enumerate(candidate_groups):
        gid = ginfo["group_id"]
        conf = float(ginfo.get("confidence", 0.85))
        gmask = sam_masks.get(gid)
        ubox = ginfo.get("union_box")
        if ubox is None:
            continue
        area = float(max(1, ubox["w"] * ubox["h"]))
        cx = ubox["x1"] + ubox["w"] / 2.0
        cy = ubox["y1"] + ubox["h"] / 2.0
        diag = max(1.0, float(np.hypot(ubox["w"], ubox["h"])))

        if gmask is not None:
            hits = gmask[ys, xs]
        else:
            hits = np.zeros(n, dtype=bool)
            for reg in ginfo.get("regions", []):
                b = reg["bbox_px"]
                hits |= (
                    (xs >= int(b["x1"]))
                    & (xs < int(b["x2"]))
                    & (ys >= int(b["y1"]))
                    & (ys < int(b["y2"]))
                )
        if not hits.any():
            continue

        dist = np.hypot(xs - cx, ys - cy) / diag
        score = conf * (1.0 - 0.35 * np.minimum(1.0, dist))

        # Nested child priority: if current group is substantially smaller than
        # the existing winner AND both claim this pixel, prefer the nested child.
        nested_win = (best_group_idx >= 0) & (area <= 0.45 * best_area)
        parent_loss = (best_group_idx >= 0) & (best_area <= 0.45 * area)
        better = hits & (
            (best_group_idx < 0)
            | nested_win
            | ((~parent_loss) & (score > best_score))
        )
        best_group_idx[better] = idx
        best_score[better] = score[better]
        best_area[better] = area

    # Attach any unclaimed pixel inside pixel_mask to nearest claimed candidate
    # so splitting an atom never drops a single ink pixel.
    unclaimed = best_group_idx < 0
    if unclaimed.any():
        ux = xs[unclaimed]
        uy = ys[unclaimed]
        nearest_idx = np.zeros(ux.size, dtype=np.int32)
        nearest_dist = np.full(ux.size, 1e18, dtype=np.float64)
        for idx, ginfo in enumerate(candidate_groups):
            ubox = ginfo.get("union_box")
            if ubox is None:
                continue
            dx = np.maximum(0.0, np.maximum(ubox["x1"] - ux, ux - ubox["x2"]))
            dy = np.maximum(0.0, np.maximum(ubox["y1"] - uy, uy - ubox["y2"]))
            d2 = dx * dx + dy * dy
            closer = d2 < nearest_dist
            nearest_dist[closer] = d2[closer]
            nearest_idx[closer] = idx
        best_group_idx[unclaimed] = nearest_idx

    out: dict[str, np.ndarray] = {}
    for idx, ginfo in enumerate(candidate_groups):
        sel = best_group_idx == idx
        if not sel.any():
            continue
        sub = np.zeros((height, width), dtype=bool)
        sub[ys[sel], xs[sel]] = True
        out[ginfo["group_id"]] = sub
    return out


def snap_grounding_and_masks(
    slide: dict[str, Any],
    elements_payload: dict[str, Any],
    grounding_payload: dict[str, Any],
    sam_group_masks: dict[str, np.ndarray] | None = None,
    settings: dict[str, Any] | None = None,
    *,
    complex_background: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Fuse Stage 1 Grounding + Stage 2 SAM masks + Bottom-up ink atoms.

    Returns ``(updated_elements_payload, raw_match_payload, snap_diagnostics)``.
    ``raw_match_payload`` has the exact schema expected by
    ``ai_mask_assignment._clean_match`` and downstream pipeline stages.
    """
    settings = settings or {}
    sam_masks = sam_group_masks or {}
    canvas = elements_payload.get("canvas") or grounding_payload.get("canvas") or {}
    width = max(1, int(canvas.get("width", 1920)))
    height = max(1, int(canvas.get("height", 1080)))
    padding = int(settings.get("component_padding_px", 12))

    # Build normalized candidate group metadata from Stage 1 grounding
    group_infos: list[dict[str, Any]] = []
    for g in grounding_payload.get("groups", []) or []:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("group_id") or "").strip()
        regions = [r for r in (g.get("regions") or []) if isinstance(r, dict) and isinstance(r.get("bbox_px"), dict)]
        if not gid or not regions:
            continue
        ubox = _group_union_box(regions)
        if ubox is None:
            continue
        group_infos.append({
            "group_id": gid,
            "narration_beat_id": str(g.get("narration_beat_id") or ""),
            "confidence": float(g.get("confidence", 0.85)),
            "regions": regions,
            "boxes": [r["bbox_px"] for r in regions],
            "union_box": ubox,
            "area": float(max(1, ubox["w"] * ubox["h"])),
        })

    # Special path: complex/non-white background with SAM masks available and
    # deterministic foreground collapsed into a huge single blob or empty.
    raw_elements = list(elements_payload.get("elements", []) or [])
    raw_residuals = list(elements_payload.get("residual_elements", []) or [])
    if complex_background and sam_masks:
        union_sam = np.zeros((height, width), dtype=bool)
        for m in sam_masks.values():
            if isinstance(m, np.ndarray) and m.shape == (height, width):
                union_sam |= m.astype(bool)
        if union_sam.any():
            arbitrated = _arbitrate_pixel_ownership(union_sam, group_infos, sam_masks)
            new_elements: list[dict[str, Any]] = []
            matches: list[dict[str, Any]] = []
            for ginfo in group_infos:
                gid = ginfo["group_id"]
                gmask = arbitrated.get(gid)
                if gmask is None or not gmask.any():
                    continue
                el = _build_sub_element(
                    {"element_id": f"sam_{gid}"},
                    gmask,
                    f"el_sam_{len(new_elements):03d}",
                    width,
                    height,
                    padding,
                )
                if el is None:
                    continue
                new_elements.append(el)
                matches.append({
                    "group_id": gid,
                    "narration_beat_id": ginfo["narration_beat_id"],
                    "element_ids": [el["element_id"]],
                    "assignment_source": ASSIGNMENT_SOURCE_MODEL,
                    "element_origins": {el["element_id"]: ASSIGNMENT_SOURCE_MODEL},
                    "confidence": round(max(0.75, ginfo["confidence"]), 4),
                    "reason": "vlm_grounding+sam_neural_evidence",
                })
            total_fg = sum(int(e["area"]) for e in new_elements)
            updated_elements = {
                **elements_payload,
                "elements": new_elements,
                "residual_elements": [],
                "source_foreground_pixel_count": total_fg,
                "grouping_pixel_count": total_fg,
                "foreground_pixel_count": total_fg,
            }
            matched_gids = {m["group_id"] for m in matches}
            unmatched_groups = [
                g["group_id"] for g in (grounding_payload.get("groups") or [])
                if str(g.get("group_id") or "") and str(g.get("group_id") or "") not in matched_gids
            ]
            return (
                updated_elements,
                {
                    "slide_id": slide.get("slide_id"),
                    "matches": matches,
                    "unmatched_elements": [],
                    "unmatched_groups": unmatched_groups,
                    "warnings": [],
                    "matching_method": "vlm_grounding+sam_neural_snap",
                },
                {
                    "mode": "neural_evidence",
                    "split_atom_count": 0,
                    "snapped_atom_count": len(new_elements),
                    "padded_rule_atom_count": 0,
                    "unclaimed_atom_count": 0,
                },
            )

    # Standard white / solid-background pixel-evidence snapping path
    all_atoms: list[tuple[str, dict[str, Any]]] = [
        ("elements", el) for el in raw_elements if isinstance(el, dict)
    ] + [
        ("residual_elements", el) for el in raw_residuals if isinstance(el, dict)
    ]

    kept_elements: list[dict[str, Any]] = []
    kept_residuals: list[dict[str, Any]] = []
    group_eids: dict[str, list[str]] = {g["group_id"]: [] for g in group_infos}
    group_origins: dict[str, dict[str, str]] = {g["group_id"]: {} for g in group_infos}
    unclaimed_eids: list[str] = []

    split_atom_count = 0
    snapped_atom_count = 0
    padded_rule_count = 0
    split_seq = 0
    has_sam = bool(sam_masks)
    soft_pad_px = max(14, min(32, int(round(min(width, height) * 0.020))))
    peripheral_pad_px = max(40, min(72, int(round(min(width, height) * 0.055))))
    title_band_y = 220.0 * height / 1080.0
    title_group_ids = {
        str(g.get("id") or "")
        for g in (slide.get("visual_groups") or [])
        if isinstance(g, dict) and str(g.get("role") or "").strip().lower() == "title"
    }
    title_ginfo = next((g for g in group_infos if g["group_id"] in title_group_ids), None)
    if slide.get("show_title") is False:
        title_ginfo = None
    # On portrait (9:16) or open-canvas slides the title often lives in the mid
    # canvas rather than the top 220px landscape band. Only activate top-band
    # snapping when the grounded title itself actually sits in the top band.
    title_in_top_band = bool(
        title_ginfo
        and any(
            box["y1"] < title_band_y and box["y2"] <= title_band_y * 1.35
            for box in title_ginfo["boxes"]
        )
    )
    header_roles = {"title", "subtitle"}
    header_ids = {
        str(g.get("id") or "") for g in slide.get("visual_groups", []) or []
        if isinstance(g, dict) and str(g.get("role") or "").strip().lower() in header_roles
    }
    header_boxes = [box for group in group_infos if group["group_id"] in header_ids for box in group["boxes"]]
    # A tall or off-band box is insufficient evidence to override the layout rules.
    top_title_anchor = None
    if title_in_top_band and title_ginfo and title_ginfo["confidence"] >= 0.85:
        top_title_anchor = max(
            (box for box in title_ginfo["boxes"]
             if box["y1"] < title_band_y * 0.65 and box["y2"] <= title_band_y),
            key=lambda box: (box["x2"] - box["x1"]) * (box["y2"] - box["y1"]),
            default=None,
        )
    separated_body_owners: dict[str, str] = {}
    exclusive_grounding_owners: dict[str, str] = {}
    detached_title_elements: list[str] = []

    # Detect thin full/wide horizontal decorative divider lines right below the
    # title band (e.g., y=190..245 on 1080p) so they stay with the title group
    # instead of being split across left/right body cards.
    divider_y_min = 0.14 * height
    divider_y_max = 0.24 * height
    divider_max_h = max(18.0, 32.0 * height / 1080.0)
    divider_min_w = 0.28 * width
    divider_bands: list[tuple[float, float]] = []
    if title_ginfo is not None and title_in_top_band:
        for _bkt, _at in all_atoms:
            _rb = _at.get("raw_bbox") if isinstance(_at.get("raw_bbox"), dict) else _at.get("bbox")
            if not isinstance(_rb, dict):
                continue
            _ay1 = float(_rb.get("y", 0))
            _ah = float(_rb.get("h", 0))
            _aw = float(_rb.get("w", 0))
            _ay2 = _ay1 + _ah
            if _ay1 >= divider_y_min and _ay2 <= divider_y_max and _ah <= divider_max_h and _aw >= divider_min_w:
                divider_bands.append((_ay1 - 14.0, _ay2 + 14.0))

    def _in_title_divider_band(ay1: float, ay2: float, aw: float, ah: float) -> bool:
        if not divider_bands or ah > divider_max_h:
            return False
        if ay1 >= divider_y_min and ay2 <= divider_y_max and aw >= divider_min_w:
            return True
        acy = 0.5 * (ay1 + ay2)
        return any(lo <= acy <= hi for lo, hi in divider_bands) and ah <= divider_max_h

    def _box_edge_distance(ax1: float, ay1: float, ax2: float, ay2: float, boxes: list[dict[str, int]]) -> float:
        best_d = 1e18
        for b in boxes:
            dx = max(0.0, float(b["x1"]) - ax2, ax1 - float(b["x2"]))
            dy = max(0.0, float(b["y1"]) - ay2, ay1 - float(b["y2"]))
            d = float(np.hypot(dx, dy))
            if d < best_d:
                best_d = d
        return best_d

    for bucket, atom in all_atoms:
        eid = str(atom.get("element_id") or "")
        rle = atom.get("mask_rle") or atom.get("source_ink_rle")
        if not eid or not isinstance(rle, dict):
            continue
        atom_px = max(1, int(atom.get("mask_pixel_count") or _rle_pixel_count(rle) or 1))

        scored: list[tuple[float, float, float, dict[str, Any]]] = []
        multi_sam_hits: list[dict[str, Any]] = []
        multi_box_hits: list[dict[str, Any]] = []

        for ginfo in group_infos:
            gid = ginfo["group_id"]
            box_hits = _rle_box_overlap_count(rle, ginfo["boxes"], pad=0)
            r_box = box_hits / float(atom_px)
            if has_sam and gid in sam_masks:
                sam_hits = _rle_overlap_count(rle, sam_masks[gid])
                r_sam = sam_hits / float(atom_px)
                score = 0.75 * r_sam + 0.25 * r_box
                if r_sam >= 0.12:
                    multi_sam_hits.append(ginfo)
            else:
                r_sam = 0.0
                score = r_box
            if r_box >= 0.15:
                multi_box_hits.append(ginfo)
            if score > 0.0:
                scored.append((score, r_sam, r_box, ginfo))

        # Check Case B: a touching/nested atom genuinely spans >= 2 groups.
        # With SAM, split along real pixel masks; without SAM (CPU-only), allow
        # box-guided splitting ONLY when >= 2 confident, mutually non-nested
        # group boxes (intersection-over-min-area <= 0.20) jointly cover the
        # touching atom (e.g., two side-by-side cards sharing a border). This
        # preserves intact hollow enclosing frames (where nested iomin >> 0.20).
        split_candidates = multi_sam_hits if (has_sam and len(multi_sam_hits) >= 2) else []
        should_split = False
        if len(split_candidates) >= 2:
            # Do not split if the top group already covers almost the entire atom
            # cleanly and the second candidate is merely a large enclosing parent.
            scored.sort(key=lambda item: (-item[0], item[3]["area"]))
            top_score = scored[0][0]
            second_score = scored[1][0]
            top_area = scored[0][3]["area"]
            second_area = scored[1][3]["area"]
            nested_enclosing_only = (
                top_score >= 0.88 and top_area <= 0.45 * second_area
            )
            if not nested_enclosing_only and second_score >= 0.15:
                should_split = True
        elif not has_sam and len(multi_box_hits) >= 2 and atom_px >= max(2500, int(0.015 * width * height)):
            box_ranked = [
                (r_box, ginfo)
                for _, _, r_box, ginfo in scored
                if r_box >= 0.20 and float(ginfo.get("confidence", 0.0)) >= 0.70 and ginfo.get("union_box")
            ]
            box_ranked.sort(key=lambda item: -item[0])
            if len(box_ranked) >= 2 and box_ranked[0][0] <= 0.82 and box_ranked[1][0] >= 0.22:
                def _union_iomin(g1: dict[str, Any], g2: dict[str, Any]) -> float:
                    b1, b2 = g1["union_box"], g2["union_box"]
                    ix = max(0, min(b1["x2"], b2["x2"]) - max(b1["x1"], b2["x1"]))
                    iy = max(0, min(b1["y2"], b2["y2"]) - max(b1["y1"], b2["y1"]))
                    inter = ix * iy
                    min_area = max(1, min(b1["w"] * b1["h"], b2["w"] * b2["h"]))
                    return inter / float(min_area)

                non_nested: list[dict[str, Any]] = [box_ranked[0][1]]
                covered_ratio = box_ranked[0][0]
                for r_box, cand in box_ranked[1:]:
                    if all(_union_iomin(cand, existing) <= 0.20 for existing in non_nested):
                        non_nested.append(cand)
                        covered_ratio += r_box
                if len(non_nested) >= 2 and covered_ratio >= 0.65:
                    split_candidates = non_nested
                    should_split = True

        if should_split:
            atom_mask = rle_to_binary_mask(rle, width, height)
            arbitrated = _arbitrate_pixel_ownership(atom_mask, split_candidates, sam_masks)
            if len(arbitrated) >= 2:
                split_atom_count += 1
                for gid, sub_mask in arbitrated.items():
                    split_seq += 1
                    sub_el = _build_sub_element(
                        atom,
                        sub_mask,
                        f"el_snap_{split_seq:04d}",
                        width,
                        height,
                        padding,
                    )
                    if sub_el is None:
                        continue
                    if bucket == "elements":
                        kept_elements.append(sub_el)
                    else:
                        kept_residuals.append(sub_el)
                    group_eids[gid].append(sub_el["element_id"])
                    group_origins[gid][sub_el["element_id"]] = ASSIGNMENT_SOURCE_MODEL
                continue

        # Preserve intact atom (100% original sharp ink edge)
        if bucket == "elements":
            kept_elements.append(atom)
        else:
            kept_residuals.append(atom)

        # Title-band guard: when a narrated title group exists and a compact
        # atom sits wholly inside the top title band, prefer the title group so
        # a slightly tall content_body VLM box never steals header underlines or
        # title glyphs and triggers ``dynamic_group_owns_title_region_pixels``.
        raw_b = atom.get("raw_bbox") if isinstance(atom.get("raw_bbox"), dict) else atom.get("bbox")
        if title_ginfo is not None and title_in_top_band and isinstance(raw_b, dict):
            ax1 = float(raw_b.get("x", 0))
            ay1 = float(raw_b.get("y", 0))
            ax2 = ax1 + float(raw_b.get("w", 0))
            ay2 = ay1 + float(raw_b.get("h", 0))
            acy = (ay1 + ay2) / 2.0
            aw = ax2 - ax1
            ah = ay2 - ay1
            in_divider = _in_title_divider_band(ay1, ay2, aw, ah)
            if top_title_anchor and acy < title_band_y and not in_divider:
                clearance = max(6, round(0.005 * min(width, height)))
                box_scores = sorted(scored, key=lambda value: value[2], reverse=True)
                if box_scores:
                    _, _, hit, best = box_scores[0]
                    runner_up = box_scores[1][2] if len(box_scores) > 1 else 0.0
                    if (
                        best["group_id"] not in header_ids and best["confidence"] >= 0.85
                        and hit >= 0.90 and runner_up <= 0.10
                        and _box_edge_distance(ax1, ay1, ax2, ay2, header_boxes) >= clearance
                    ):
                        gid = best["group_id"]
                        separated_body_owners[eid] = gid
                        group_eids[gid].append(eid)
                        group_origins[gid][eid] = ASSIGNMENT_SOURCE_MODEL
                        snapped_atom_count += 1
                        continue
                    if (best["group_id"] == title_ginfo["group_id"] and hit >= 0.90
                            and _box_edge_distance(ax1, ay1, ax2, ay2, [top_title_anchor]) >= clearance
                            and atom_px >= 120):
                        detached_title_elements.append(eid)
            if (
                (acy < title_band_y and ay2 <= title_band_y * 1.18 and ah <= title_band_y)
                or in_divider
            ):
                gid = title_ginfo["group_id"]
                group_eids[gid].append(eid)
                group_origins[gid][eid] = ASSIGNMENT_SOURCE_MODEL
                snapped_atom_count += 1
                continue

        if scored:
            atom_box_area = float(max(1, int((raw_b or {}).get("w", 1)) * int((raw_b or {}).get("h", 1))))
            # Nested-child tie-break: if two groups both cover >= 0.75 of this
            # atom and one is substantially smaller (<= 0.45x area) AND the atom
            # itself actually fits inside that smaller group (not an enclosing
            # hollow container frame), child wins.
            scored.sort(key=lambda item: (-item[0], item[3]["area"]))
            chosen = scored[0]
            for alt in scored[1:]:
                if (
                    alt[0] >= 0.75
                    and chosen[0] >= 0.75
                    and alt[3]["area"] <= 0.45 * chosen[3]["area"]
                    and atom_box_area <= 1.25 * alt[3]["area"]
                ):
                    chosen = alt
                    break
            best_score, _, box_ratio, winner = chosen
            if best_score >= 0.25:
                gid = winner["group_id"]
                if (
                    not complex_background
                    and winner["confidence"] >= 0.85
                    and box_ratio >= 0.90
                    and all(other is winner or other_ratio <= 0.10 for _, _, other_ratio, other in scored)
                ):
                    exclusive_grounding_owners[eid] = gid
                group_eids[gid].append(eid)
                group_origins[gid][eid] = ASSIGNMENT_SOURCE_MODEL
                snapped_atom_count += 1
                continue

        # Soft-margin snap: VLM boxes can sit shy of a thin stroke or hand-drawn
        # peripheral detail; claim cleanly when a single group unambiguously owns
        # the padded neighborhood.
        padded_scores: list[tuple[float, dict[str, Any]]] = []
        for ginfo in group_infos:
            pad_hits = _rle_box_overlap_count(rle, ginfo["boxes"], pad=soft_pad_px)
            r_pad = pad_hits / float(atom_px)
            if r_pad >= 0.40:
                padded_scores.append((r_pad, ginfo))
        if padded_scores:
            padded_scores.sort(key=lambda item: (-item[0], item[1]["area"]))
            gid = padded_scores[0][1]["group_id"]
            group_eids[gid].append(eid)
            group_origins[gid][eid] = ASSIGNMENT_SOURCE_MODEL if padded_scores[0][0] >= 0.75 else ASSIGNMENT_SOURCE_RULE
            padded_rule_count += 1
            continue

        # Unambiguous peripheral stroke snap (e.g. hand-drawn arrows/dots 20-60px
        # outside a tight VLM box with no competing neighbor group nearby).
        if isinstance(raw_b, dict) and group_infos and atom_px <= 0.15 * width * height:
            ax1 = float(raw_b.get("x", 0))
            ay1 = float(raw_b.get("y", 0))
            ax2 = ax1 + float(raw_b.get("w", 0))
            ay2 = ay1 + float(raw_b.get("h", 0))
            dists = sorted(
                ((_box_edge_distance(ax1, ay1, ax2, ay2, ginfo["boxes"]), ginfo) for ginfo in group_infos),
                key=lambda item: item[0],
            )
            best_d, best_g = dists[0]
            second_d = dists[1][0] if len(dists) > 1 else 1e18
            aw = ax2 - ax1
            ah = ay2 - ay1
            is_boundary_micro = atom_px <= 1800 and max(aw, ah) <= 56.0 and best_d <= 14.0 and best_d < second_d
            if is_boundary_micro or (best_d <= peripheral_pad_px and (len(dists) == 1 or best_d <= 0.55 * second_d)):
                gid = best_g["group_id"]
                group_eids[gid].append(eid)
                group_origins[gid][eid] = ASSIGNMENT_SOURCE_MODEL
                padded_rule_count += 1
                continue

        unclaimed_eids.append(eid)

    matches: list[dict[str, Any]] = []
    unmatched_groups: list[str] = []
    for ginfo in group_infos:
        gid = ginfo["group_id"]
        eids = group_eids.get(gid) or []
        if not eids:
            unmatched_groups.append(gid)
            continue
        origins = group_origins[gid]
        has_model = any(v == ASSIGNMENT_SOURCE_MODEL for v in origins.values())
        matches.append({
            "group_id": gid,
            "narration_beat_id": ginfo["narration_beat_id"],
            "element_ids": eids,
            "assignment_source": ASSIGNMENT_SOURCE_MODEL if has_model else ASSIGNMENT_SOURCE_RULE,
            "element_origins": origins,
            "confidence": round(max(0.0, min(1.0, float(ginfo["confidence"]))), 4),
            "reason": (
                "vlm_grounding+sam_pixel_snap"
                if has_sam
                else "vlm_grounding+pixel_evidence_snap"
            ),
            "grounding_regions": ginfo["regions"],
        })

    # Include any expected groups that grounding marked missing
    seen_gids = {m["group_id"] for m in matches} | set(unmatched_groups)
    for g in grounding_payload.get("groups", []) or []:
        gid = str(g.get("group_id") or "").strip()
        if gid and gid not in seen_gids:
            unmatched_groups.append(gid)
            seen_gids.add(gid)

    updated_elements = {
        **elements_payload,
        "elements": kept_elements,
        "residual_elements": kept_residuals,
    }
    raw_match = {
        "slide_id": slide.get("slide_id"),
        "matches": matches,
        "separated_body_owners": separated_body_owners,
        "exclusive_grounding_owners": exclusive_grounding_owners,
        "detached_title_elements": detached_title_elements,
        "unmatched_elements": sorted(unclaimed_eids),
        "unmatched_groups": unmatched_groups,
        "warnings": [
            str(c.get("reason") or c.get("type") or "")
            for c in (grounding_payload.get("layout_conflicts") or [])
            if isinstance(c, dict)
        ],
        "matching_method": (
            "vlm_grounding+sam_pixel_snap"
            if has_sam
            else "vlm_grounding+pixel_evidence_snap"
        ),
        "vision_batches": {
            "request_count": int(grounding_payload.get("vlm_request_count", 0) or 0),
            "usage": dict(grounding_payload.get("usage") or {}),
            "cache_hit": bool(grounding_payload.get("cache_hit", False)),
            "mode": "vlm_grounding_v1",
        },
    }
    diagnostics = {
        "mode": "sam_pixel_snap" if has_sam else "box_pixel_snap",
        "split_atom_count": split_atom_count,
        "snapped_atom_count": snapped_atom_count,
        "padded_rule_atom_count": padded_rule_count,
        "unclaimed_atom_count": len(unclaimed_eids),
    }
    return updated_elements, raw_match, diagnostics
