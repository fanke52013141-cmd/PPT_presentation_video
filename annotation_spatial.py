# -*- coding: utf-8 -*-
"""Spatial enrichment and ink-tight polygon snapping for Step 6 annotations.

Bridges Step 4 AI Mask ownership (`reveal_manifest.json`) with Step 6 OCR
candidates so the annotation planner knows which visual group and role
(`title` vs `body`) each OCR token belongs to, and trims loose OCR boxes to
actual rendered glyph ink bounds.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from annotation_precision import cuts_measurement, label_matches, occurrences


__all__ = [
    "enrich_candidates_with_mask_groups",
    "snap_polygons_to_ink",
    "compact_line_candidates",
    "expand_target_lines",
    "selection_review_issue",
    "check_spatial_target_continuity",
]

_PUNCT_ONLY_RE = re.compile(r"^[\s，。、；：！？,.!?:;（）()\[\]【】「」『』“”\"'·—\-~～/\\|]+$")


def _read_json_optional(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def annotation_planning_context_digest(run_dir: str, slide_id: str) -> str:
    """Fingerprint the per-slide Mask and contract semantics consumed by planning."""
    from artifact_fingerprint import sha256_json
    from mask_manifest_versions import effective_mask_slide

    root = Path(run_dir)
    manifest = _read_json_optional(root / "reveal_manifest.json") or {}
    visual = _read_json_optional(root / "planning" / "visual_contract.json") or {}

    def current_slide(payload):
        return next((slide for slide in payload.get("slides", [])
                     if isinstance(slide, dict) and str(slide.get("slide_id")) == slide_id), {})

    mask_slide = current_slide(manifest)
    groups = mask_slide.get("groups") or []
    planner_fields = [{"visual_group_id": group.get("visual_group_id"), "bbox": group.get("bbox")}
                      for group in groups if isinstance(group, dict)]
    visual_slide = current_slide(visual)
    return sha256_json({
        "mask": effective_mask_slide(mask_slide), "mask_canvas": manifest.get("canvas"),
        "mask_planner_fields": planner_fields,
        "visual_groups": visual_slide.get("visual_groups"),
        "narration_beats": visual_slide.get("narration_beats"),
    })


def _decode_rle_mask(group: Dict[str, Any], width: int, height: int) -> Optional[np.ndarray]:
    from scripts.build_reveal_scene import manual_mask_alpha

    manual = group.get("manual_mask") or {}
    if (manual.get("rle") or {}).get("encoding") == "row_runs_v1" or manual.get("strokes"):
        alpha = manual_mask_alpha(manual, width, height)
        return np.asarray(alpha) > 0 if alpha is not None else None
    rle = manual.get("rle") or {}
    runs = rle.get("runs")
    if not isinstance(runs, list) or not runs:
        return None
    mask = np.zeros((height, width), dtype=bool)
    for run in runs:
        if len(run) == 3:
            y, x0, x1 = int(run[0]), int(run[1]), int(run[2])
            if 0 <= y < height:
                xa = max(0, min(width, x0))
                xb = max(0, min(width, x1))
                if xb > xa:
                    mask[y, xa:xb] = True
    return mask if np.any(mask) else None


def _poly_bbox(poly: Any) -> Optional[Tuple[int, int, int, int]]:
    if not poly or len(poly) < 3:
        return None
    xs = [int(round(p[0])) for p in poly]
    ys = [int(round(p[1])) for p in poly]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def enrich_candidates_with_mask_groups(
    run_dir: str,
    slide_id: str,
    candidates: List[Dict[str, Any]],
    beats: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Attach optional Step 4 Mask `group_id`, `group_role`, and `reveal_order`.

    Returns shallow copies when `reveal_manifest.json` provides groups for
    `slide_id`; otherwise returns inputs untouched so static slides and minimal
    unit tests keep their exact payload shape.
    """
    if not run_dir or not slide_id or not candidates:
        return beats, candidates

    root = Path(run_dir)
    manifest = _read_json_optional(root / "reveal_manifest.json")
    if not manifest:
        return beats, candidates

    mslide = next(
        (s for s in (manifest.get("slides") or []) if isinstance(s, dict) and str(s.get("slide_id") or "") == slide_id),
        None,
    )
    groups = (mslide.get("groups") or []) if isinstance(mslide, dict) else []
    groups = [g for g in groups if isinstance(g, dict) and str(g.get("id") or "").strip()]
    if not groups:
        return beats, candidates

    canvas = mslide.get("canvas") if isinstance(mslide.get("canvas"), dict) else manifest.get("canvas")
    width = int((canvas or {}).get("width") or 1920)
    height = int((canvas or {}).get("height") or 1080)

    group_masks: Dict[str, np.ndarray] = {}
    group_bboxes: Dict[str, Tuple[int, int, int, int]] = {}
    group_roles: Dict[str, str] = {}
    canonical_ids = {str(g["id"]): str(g.get("visual_group_id") or g["id"]) for g in groups}
    for g in groups:
        gid = str(g["id"])
        role_raw = str(g.get("role") or "").strip().lower()
        group_roles[canonical_ids[gid]] = "title" if role_raw == "title" else "body"
        mask = _decode_rle_mask(g, width, height)
        if mask is not None:
            group_masks[gid] = mask
            ys, xs = np.nonzero(mask)
            group_bboxes[gid] = (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))
        elif not g.get("manual_mask"):
            bbox = g.get("bbox")
            if isinstance(bbox, dict) and bbox.get("w") and bbox.get("h"):
                bx = int(bbox.get("x", 0))
                by = int(bbox.get("y", 0))
                group_bboxes[gid] = (bx, by, bx + int(bbox["w"]), by + int(bbox["h"]))

    if not group_masks and not group_bboxes:
        return beats, candidates

    # Map beat_id -> group_id & reveal_order from visual_contract.json (or beats themselves)
    beat_to_group: Dict[str, str] = {}
    group_reveal_order: Dict[str, int] = {}
    vc = _read_json_optional(root / "planning" / "visual_contract.json")
    if vc:
        vslide = next(
            (s for s in (vc.get("slides") or []) if isinstance(s, dict) and str(s.get("slide_id") or "") == slide_id),
            None,
        )
        if isinstance(vslide, dict):
            for g in vslide.get("visual_groups") or []:
                if isinstance(g, dict) and g.get("id"):
                    group_roles[str(g["id"])] = "title" if g.get("role") == "title" else "body"
            for idx, nb in enumerate(vslide.get("narration_beats") or []):
                if not isinstance(nb, dict):
                    continue
                bid = str(nb.get("id") or nb.get("beat_id") or "").strip()
                gid = str(nb.get("group_id") or "").strip()
                if bid and gid:
                    beat_to_group[bid] = gid
                    group_reveal_order.setdefault(gid, idx)

    enriched_beats: List[Dict[str, Any]] = []
    for idx, b in enumerate(beats):
        bid = str(b.get("beat_id") or "")
        gid = str(b.get("group_id") or beat_to_group.get(bid) or "").strip()
        copy_b = dict(b)
        if gid:
            copy_b["group_id"] = gid
            copy_b["group_role"] = group_roles.get(gid, "body")
            copy_b["reveal_order"] = group_reveal_order.get(gid, idx)
        enriched_beats.append(copy_b)

    enriched_candidates: List[Dict[str, Any]] = []
    for cand in candidates:
        copy_c = dict(cand)
        box = _poly_bbox(cand.get("polygon"))
        owner_gid = ""
        if box:
            x0, y0, x1, y1 = max(0, box[0]), max(0, box[1]), min(width, box[2]), min(height, box[3])
            best_hits = 0
            for gid, mask in group_masks.items():
                hits = int(mask[y0:y1, x0:x1].sum())
                if hits > best_hits:
                    best_hits = hits
                    owner_gid = gid
            if not owner_gid and group_bboxes and not group_masks:
                cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
                best_dist = float("inf")
                for gid, (gx0, gy0, gx1, gy1) in group_bboxes.items():
                    dx = max(0.0, max(gx0 - cx, cx - gx1))
                    dy = max(0.0, max(gy0 - cy, cy - gy1))
                    d = math.hypot(dx, dy)
                    if d < best_dist:
                        best_dist = d
                        owner_gid = gid
        if owner_gid:
            copy_c["mask_group_id"] = owner_gid
            owner_gid = canonical_ids[owner_gid]
            copy_c["group_id"] = owner_gid
            copy_c["group_role"] = group_roles.get(owner_gid, "body")
            if owner_gid in group_reveal_order:
                copy_c["reveal_order"] = group_reveal_order[owner_gid]
        enriched_candidates.append(copy_c)

    return enriched_beats, enriched_candidates


def snap_polygons_to_ink(
    image_path: str | Path,
    polygons: Sequence[Sequence[Sequence[int | float]]],
    *,
    pad_px: int = 1,
) -> Tuple[Tuple[Tuple[int, int], ...], ...]:
    """Tighten loose OCR token polygons to actual rendered glyph ink bounds.

    Never expands beyond the original OCR polygon; preserves polygons unchanged
    when the image is unavailable or ink bounds are degenerate.
    """
    normalized = tuple(
        tuple((int(round(p[0])), int(round(p[1]))) for p in poly)
        for poly in polygons
        if len(poly) == 4
    )
    if not normalized:
        return normalized
    path = Path(image_path)
    if not path.is_file():
        return normalized
    try:
        with Image.open(path) as img:
            rgb = np.asarray(img.convert("RGB"))
    except (OSError, ValueError):
        return normalized

    h, w, _ = rgb.shape
    snapped: List[Tuple[Tuple[int, int], ...]] = []
    for poly in normalized:
        box = _poly_bbox(poly)
        if not box:
            snapped.append(poly)
            continue
        x0, y0, x1, y1 = max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3])
        cw, ch = x1 - x0, y1 - y0
        if cw < 6 or ch < 8:
            snapped.append(poly)
            continue
        crop = rgb[y0:y1, x0:x1]
        border = np.concatenate(
            [crop[0, :], crop[-1, :], crop[:, 0], crop[:, -1]], axis=0
        )
        bg = np.median(border, axis=0)
        diff = np.max(np.abs(crop.astype(np.int16) - bg.astype(np.int16)), axis=2)
        ink = (crop.min(axis=2) < 235) & (diff > 22)
        if not np.any(ink):
            ink = diff > 25
        ys, xs = np.nonzero(ink)
        if ys.size < 4:
            snapped.append(poly)
            continue
        ix0 = max(0, int(xs.min()) - pad_px)
        ix1 = min(cw, int(xs.max()) + 1 + pad_px)
        iy0 = max(0, int(ys.min()) - pad_px)
        iy1 = min(ch, int(ys.max()) + 1 + pad_px)
        if (ix1 - ix0) < 4 or (iy1 - iy0) < 6:
            snapped.append(poly)
            continue
        nx0, ny0, nx1, ny1 = x0 + ix0, y0 + iy0, x0 + ix1, y0 + iy1
        snapped.append(((nx0, ny0), (nx1, ny0), (nx1, ny1), (nx0, ny1)))
    return tuple(snapped)


def _is_ignorable_boundary_text(text: Any) -> bool:
    s = str(text or "")
    return not s.strip() or bool(_PUNCT_ONLY_RE.match(s))


def _union_bbox(boxes: Sequence[Tuple[int, int, int, int]]) -> Optional[Tuple[int, int, int, int]]:
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _group_candidates_by_line(
    candidates: Sequence[Dict[str, Any]],
) -> Tuple[List[str], Dict[str, List[Dict[str, Any]]], Dict[str, Optional[Tuple[int, int, int, int]]]]:
    """Group flat OCR candidates by line_id while preserving order and computing line bboxes."""
    line_order: List[str] = []
    by_line: Dict[str, List[Dict[str, Any]]] = {}
    for cand in candidates:
        lid = str(cand.get("line_id") or "")
        if lid not in by_line:
            line_order.append(lid)
            by_line[lid] = []
        by_line[lid].append(cand)
    line_bboxes: Dict[str, Optional[Tuple[int, int, int, int]]] = {}
    for lid, toks in by_line.items():
        boxes = [b for b in (_poly_bbox(t.get("polygon")) for t in toks) if b is not None]
        line_bboxes[lid] = _union_bbox(boxes)
    return line_order, by_line, line_bboxes


def _lines_vertically_adjacent(
    box_a: Tuple[int, int, int, int],
    box_b: Tuple[int, int, int, int],
    all_line_bboxes: Dict[str, Optional[Tuple[int, int, int, int]]],
    line_texts: Dict[str, str],
    excluded_lids: set[str],
) -> bool:
    """True if box_b is the next vertically wrapped line below box_a in the same column/card."""
    ax0, ay0, ax1, ay1 = box_a
    bx0, by0, bx1, by1 = box_b
    ah = max(1, ay1 - ay0)
    bh = max(1, by1 - by0)
    lh = max(ah, bh)

    # Order top-to-bottom
    if (ay0 + ay1) > (by0 + by1):
        ax0, ay0, ax1, ay1, bx0, by0, bx1, by1 = bx0, by0, bx1, by1, ax0, ay0, ax1, ay1

    dy = by0 - ay1
    if dy < -0.5 * lh or dy > max(2.4 * lh, 68.0):
        return False

    x_overlap = min(ax1, bx1) - max(ax0, bx0)
    acx, bcx = (ax0 + ax1) * 0.5, (bx0 + bx1) * 0.5
    aligned = (
        x_overlap > 0
        or abs(ax0 - bx0) <= max(2.5 * lh, 90.0)
        or abs(acx - bcx) <= max(2.5 * lh, 90.0)
    )
    if not aligned:
        return False

    # Reject if another unselected non-punctuation line sits spatially BETWEEN box_a and box_b in the same X span
    acy, bcy = (ay0 + ay1) * 0.5, (by0 + by1) * 0.5
    ux0, ux1 = min(ax0, bx0), max(ax1, bx1)
    for lid, obox in all_line_bboxes.items():
        if lid in excluded_lids or obox is None:
            continue
        if _is_ignorable_boundary_text(line_texts.get(lid, "")):
            continue
        ox0, oy0, ox1, oy1 = obox
        ocy = (oy0 + oy1) * 0.5
        if acy < ocy < bcy:
            ox_ov = min(ux1, ox1) - max(ux0, ox0)
            ow = max(1, ox1 - ox0)
            if ox_ov >= min(12.0, 0.3 * ow):
                return False
    return True


def _lines_horizontally_adjacent(
    box_a: Tuple[int, int, int, int],
    box_b: Tuple[int, int, int, int],
    all_line_bboxes: Dict[str, Optional[Tuple[int, int, int, int]]],
    line_texts: Dict[str, str],
    excluded_lids: set[str],
) -> bool:
    """True if box_a and box_b sit on the same visual row with no intervening text between them."""
    ax0, ay0, ax1, ay1 = box_a
    bx0, by0, bx1, by1 = box_b
    ah = max(1, ay1 - ay0)
    bh = max(1, by1 - by0)
    min_h = min(ah, bh)
    lh = max(ah, bh)

    y_overlap = min(ay1, by1) - max(ay0, by0)
    if y_overlap < 0.4 * min_h:
        return False

    # Order left-to-right
    if ax0 > bx0:
        ax0, ay0, ax1, ay1, bx0, by0, bx1, by1 = bx0, by0, bx1, by1, ax0, ay0, ax1, ay1

    dx = bx0 - ax1
    max_horiz_gap = min(max(3.0 * lh, 72.0), 180.0)
    if dx < -0.5 * lh or dx > max_horiz_gap:
        return False

    uy0, uy1 = min(ay0, by0), max(ay1, by1)
    for lid, obox in all_line_bboxes.items():
        if lid in excluded_lids or obox is None:
            continue
        if _is_ignorable_boundary_text(line_texts.get(lid, "")):
            continue
        ox0, oy0, ox1, oy1 = obox
        ocx = (ox0 + ox1) * 0.5
        if ax1 < ocx < bx0:
            oy_ov = min(uy1, oy1) - max(uy0, oy0)
            if oy_ov >= 0.35 * min(uy1 - uy0, max(1, oy1 - oy0)):
                return False
    return True


def compact_line_candidates(candidates: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Build compact line-grouped candidates clustered by spatial text block.

    Groups flat per-char OCR tokens into one compact dict per OCR line, assigns
    deterministic `block_id`s to vertically stacked lines in the same column/card,
    and orders lines by block reading order so multi-column cards are kept contiguous
    for the LLM without sending any raw pixel coordinates.
    """
    line_order, by_line, line_bboxes = _group_candidates_by_line(candidates)
    if not line_order:
        return []

    line_texts: Dict[str, str] = {}
    line_meta: Dict[str, Dict[str, Any]] = {}
    for lid in line_order:
        toks = by_line[lid]
        line_texts[lid] = "".join(str(t.get("text") or "") for t in toks)
        gran = "line" if any(t.get("granularity") == "line" for t in toks) else "char"
        gids = [str(t.get("group_id") or "") for t in toks if t.get("group_id")]
        roles = [str(t.get("group_role") or "") for t in toks if t.get("group_role")]
        entry: Dict[str, Any] = {
            "line_id": lid,
            "text": line_texts[lid],
            "granularity": gran,
        }
        if gids:
            # Majority group_id of tokens on this line
            entry["group_id"] = max(set(gids), key=gids.count)
        if roles:
            entry["group_role"] = max(set(roles), key=roles.count)
        line_meta[lid] = entry

    # Union-Find clustering of vertically stacked lines belonging to the same visual text block
    parent = {lid: lid for lid in line_order}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    for i, lid_a in enumerate(line_order):
        box_a = line_bboxes.get(lid_a)
        if box_a is None or _is_ignorable_boundary_text(line_texts[lid_a]):
            continue
        gid_a = line_meta[lid_a].get("group_id", "")
        for j in range(i + 1, len(line_order)):
            lid_b = line_order[j]
            box_b = line_bboxes.get(lid_b)
            if box_b is None or _is_ignorable_boundary_text(line_texts[lid_b]):
                continue
            gid_b = line_meta[lid_b].get("group_id", "")
            if gid_a and gid_b and gid_a != gid_b:
                continue
            # Tighter vertical gap for block clustering (1.8x line height)
            ah = max(1, box_a[3] - box_a[1])
            bh = max(1, box_b[3] - box_b[1])
            lh = max(ah, bh)
            top_b = box_b[1] if box_b[1] >= box_a[1] else box_a[1]
            bot_a = box_a[3] if box_b[1] >= box_a[1] else box_b[3]
            if top_b - bot_a > max(1.8 * lh, 48.0):
                continue
            if _lines_vertically_adjacent(box_a, box_b, line_bboxes, line_texts, {lid_a, lid_b}):
                _union(lid_a, lid_b)

    # Group lines by cluster root, preserving first-seen block order and top-to-bottom within block
    blocks: Dict[str, List[str]] = {}
    for lid in line_order:
        root = _find(lid)
        blocks.setdefault(root, []).append(lid)

    result: List[Dict[str, Any]] = []
    for blk_idx, (_root, lids) in enumerate(blocks.items(), start=1):
        blk_id = f"blk_{blk_idx:02d}"
        lids_sorted = sorted(
            lids,
            key=lambda x: (
                line_bboxes[x][1] if line_bboxes.get(x) else 0,
                line_bboxes[x][0] if line_bboxes.get(x) else 0,
            ),
        )
        for lid in lids_sorted:
            entry = dict(line_meta[lid])
            if len(lids_sorted) > 1:
                entry["block_id"] = blk_id
            result.append(entry)
    return result


def expand_target_lines(
    target_lines: Any,
    candidates: Sequence[Dict[str, Any]],
    *,
    spoken_prefix: str = "",
) -> Tuple[Optional[List[str]], Optional[Tuple[str, str]]]:
    """Deterministically expand LLM `target_lines` into exact real OCR `token_id`s.

    Each entry in `target_lines` is `{"line_id": str, "text": str}` (optional
    `occurrence: int` when the exact phrase appears multiple times on one line).
    Never fabricates or interpolates boxes: every returned token_id comes directly
    from `candidates`.
    """
    if not isinstance(target_lines, list) or not target_lines:
        return None, ("required", "target_lines 必须是非空数组")

    _line_order, by_line, _bboxes = _group_candidates_by_line(candidates)
    expanded: List[str] = []
    for entry in target_lines:
        if not isinstance(entry, dict):
            return None, ("bad_structure", "target_lines 每项必须是包含 line_id 和 text 的对象")
        lid = str(entry.get("line_id") or "").strip()
        sub = entry.get("text")
        if not lid or not isinstance(sub, str) or not sub.strip():
            return None, ("required", "target_lines 每项必须给出非空 line_id 与 text")
        toks = by_line.get(lid)
        if not toks:
            return None, ("unknown_token", f"文字行 {lid} 不存在")

        # A line-only OCR box cannot localize a substring. Do not put a
        # whole-row circle around an ostensibly precise single value.
        char_spans: List[Tuple[int, int, str]] = []
        cursor = 0
        pieces: List[str] = []
        for tok in toks:
            t = str(tok.get("text") or "")
            pieces.append(t)
            char_spans.append((cursor, cursor + len(t), str(tok["token_id"])))
            cursor += len(t)
        full_line = "".join(pieces)

        needle = sub.strip()
        positions = occurrences(full_line, needle)
        if not positions:
            return None, ("target_text_not_found", f"文字行 {lid} 中未找到 '{sub}'")
        if "occurrence" in entry:
            occ = entry["occurrence"]
            if isinstance(occ, bool) or not isinstance(occ, int) or not 1 <= occ <= len(positions):
                return None, ("invalid_occurrence", f"文字行 {lid} 的重复词序号无效，未自动标注")
            pos, end_pos = positions[occ - 1]
        elif len(positions) == 1:
            pos, end_pos = positions[0]
        else:
            matches = [(p, q) for p, q in positions if label_matches(spoken_prefix, full_line[:p])]
            if len(matches) != 1:
                return None, ("ambiguous_target", f"文字行 {lid} 存在重复内容，请核对标注位置")
            pos, end_pos = matches[0]
        if (len(toks) == 1 and toks[0].get("granularity") == "line"
                and (full_line[:pos].strip() or full_line[end_pos:].strip())):
            return None, ("line_target_inexact", f"文字行 {lid} 只能整行定位，请核对标注范围")

        matched_ids = [
            tid for (s, e, tid) in char_spans
            if e > pos and s < end_pos
        ]
        if not matched_ids:
            return None, ("target_text_not_found", f"文字行 {lid} 无法映射到有效字框")
        expanded.extend(matched_ids)

    return expanded, None


def selection_review_issue(
    candidates: Sequence[Dict[str, Any]],
    token_ids: Sequence[str],
    *,
    spoken: str,
    start: int,
    end: int,
    beat_group: str,
    explicit_ordinal: bool,
) -> Optional[Dict[str, str]]:
    """Check both line and direct token-ID responses against the full context.

    A model-supplied line ID alone is not evidence that a repeated value is
    the intended one. Preserve a provisional target but gate confirmation.
    """
    partial = {"code": "partial_numeric_value", "message": "数字、符号或单位未选完整，请核对讲稿与画面"}
    if cuts_measurement(spoken, start, end):
        return partial
    selected = set(token_ids)
    by_line: Dict[str, List[Dict[str, Any]]] = {}
    for token in candidates:
        by_line.setdefault(str(token.get("line_id") or ""), []).append(token)
    lines = {lid: "".join(str(t.get("text") or "") for t in row) for lid, row in by_line.items()}
    spans = {}
    for lid, row in by_line.items():
        cursor = 0
        for token in row:
            right = cursor + len(str(token.get("text") or ""))
            if str(token.get("token_id")) in selected:
                spans[lid] = (spans.get(lid, (cursor,))[0], right)
            cursor = right
    if any(cuts_measurement(lines[lid], a, b) for lid, (a, b) in spans.items()):
        return partial
    if len(spans) != 1:
        return None  # The full multi-line quote already includes adjacent context.
    target_line, (left, right) = next(iter(spans.items()))
    needle = lines[target_line][left:right]
    hits = [(lid, pos) for lid, text in lines.items() for pos, _ in occurrences(text, needle)]
    if len(hits) <= 1:
        return None
    # If the heading and the value are separate OCR rows, trust only a
    # preceding heading in the same geometry-derived text block.
    headings: Dict[str, str] = {}
    if len({lid for lid, _ in hits}) > 1 and any(not lines[lid][:pos].strip() for lid, pos in hits):
        previous: Dict[str, str] = {}
        for line in compact_line_candidates(candidates):
            block = line.get("block_id")
            if block:
                headings[line["line_id"]] = previous.get(block, "")
                previous[block] = line["text"]
    matched = []
    for lid, pos in hits:
        prefix = lines[lid][:pos].strip() or headings.get(lid, "")
        if label_matches(spoken[:start], prefix):
            matched.append((lid, pos))
    grouped = []
    if beat_group:
        grouped = [(lid, pos) for lid, pos in hits
                   if all(t.get("group_id") == beat_group for t in by_line[lid])]
    choices = matched or hits
    if grouped:
        choices = [hit for hit in choices if hit in grouped]
    chosen = (target_line, left)
    if chosen in choices and (len(choices) == 1 or
                              (explicit_ordinal and all(lid == target_line for lid, _ in choices))):
        return None
    return {"code": "ambiguous_target", "message": "画面有重复内容，请对照讲稿核对卡片或行标题"}


def check_spatial_target_continuity(
    candidates: Sequence[Dict[str, Any]],
    token_ids: Sequence[str],
) -> bool:
    """Verify spatial visual continuity of selected OCR tokens.

    1. Intra-line: selected tokens within each `line_id` must form a strictly
       contiguous slice with zero skipped non-whitespace characters.
    2. Multi-line boundary: intermediate lines must reach line end (allowing at
       most trailing punctuation), and subsequent lines must start at line start
       (allowing at most leading punctuation).
    3. Inter-line geometry: consecutive selected lines (in visual reading order)
       must be spatially adjacent (vertical wrap in the same column/card or
       same-row horizontal continuation) with no unselected non-punctuation OCR
       line sitting spatially between them.
    """
    if len(token_ids) <= 1:
        return True

    selected_set = set(str(t) for t in token_ids)
    line_order, by_line, line_bboxes = _group_candidates_by_line(candidates)
    line_texts = {
        lid: "".join(str(t.get("text") or "") for t in toks)
        for lid, toks in by_line.items()
    }

    selected_lids = [lid for lid in line_order if any(str(t.get("token_id")) in selected_set for t in by_line[lid])]
    if not selected_lids:
        return False

    # 1. Intra-line strict contiguity + horizontal cross-card jump guard
    line_sel_bounds: Dict[str, Tuple[int, int]] = {}
    for lid in selected_lids:
        toks = by_line[lid]
        idxs = [i for i, t in enumerate(toks) if str(t.get("token_id")) in selected_set]
        lo, hi = idxs[0], idxs[-1]
        for mid in range(lo, hi + 1):
            t = toks[mid]
            if str(t.get("token_id")) not in selected_set and str(t.get("text") or "").strip():
                return False
        # Guard against OCR lines that merge tokens across separate cards with a wide horizontal gap
        prev_box: Optional[Tuple[int, int, int, int]] = None
        for idx in idxs:
            box = _poly_bbox(toks[idx].get("polygon"))
            if box is not None and prev_box is not None:
                ch = max(1.0, ((prev_box[3] - prev_box[1]) + (box[3] - box[1])) * 0.5)
                gap = box[0] - prev_box[2]
                if gap > min(max(3.0 * ch, 72.0), 180.0):
                    return False
            if box is not None:
                prev_box = box
        line_sel_bounds[lid] = (lo, hi)

    if len(selected_lids) == 1:
        return True

    # If polygons are unavailable (minimal synthetic fixtures), fall back to flat array continuity
    if any(line_bboxes.get(lid) is None for lid in selected_lids):
        token_order = {str(c.get("token_id")): i for i, c in enumerate(candidates)}
        first = min(token_order[t] for t in selected_set if t in token_order)
        last = max(token_order[t] for t in selected_set if t in token_order)
        return not any(
            str(c.get("token_id")) not in selected_set and str(c.get("text") or "").strip()
            for c in candidates[first:last + 1]
        )

    # Order selected lines spatially: same-row left-to-right, else top-to-bottom
    # Check if all selected lines sit on approximately one visual row
    boxes = [line_bboxes[lid] for lid in selected_lids]
    avg_h = sum(max(1, b[3] - b[1]) for b in boxes if b) / len(boxes)
    y_centers = [(b[1] + b[3]) * 0.5 for b in boxes if b]
    same_row_all = (max(y_centers) - min(y_centers)) <= 0.6 * avg_h
    if same_row_all:
        ordered_lids = sorted(selected_lids, key=lambda lid: (line_bboxes[lid][0], line_bboxes[lid][1]))
    else:
        ordered_lids = sorted(selected_lids, key=lambda lid: (line_bboxes[lid][1], line_bboxes[lid][0]))

    # 2. Multi-line wrap boundary check (trailing/leading chars must not skip real text)
    for pos_idx, lid in enumerate(ordered_lids):
        toks = by_line[lid]
        lo, hi = line_sel_bounds[lid]
        if pos_idx < len(ordered_lids) - 1:
            # Must reach end of line (at most trailing punctuation/whitespace skipped)
            if any(not _is_ignorable_boundary_text(t.get("text")) for t in toks[hi + 1:]):
                return False
        if pos_idx > 0:
            # Must start from beginning of line (at most leading punctuation/whitespace skipped)
            if any(not _is_ignorable_boundary_text(t.get("text")) for t in toks[:lo]):
                return False

    # 3. Inter-line spatial adjacency check
    selected_lid_set = set(ordered_lids)
    for i in range(len(ordered_lids) - 1):
        lid_a, lid_b = ordered_lids[i], ordered_lids[i + 1]
        box_a, box_b = line_bboxes[lid_a], line_bboxes[lid_b]
        assert box_a is not None and box_b is not None
        ok_vert = _lines_vertically_adjacent(box_a, box_b, line_bboxes, line_texts, selected_lid_set)
        ok_horiz = _lines_horizontally_adjacent(box_a, box_b, line_bboxes, line_texts, selected_lid_set)
        if not (ok_vert or ok_horiz):
            return False

    return True
