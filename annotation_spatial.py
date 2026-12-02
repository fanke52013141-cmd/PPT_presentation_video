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
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image


__all__ = [
    "enrich_candidates_with_mask_groups",
    "snap_polygons_to_ink",
]


def _read_json_optional(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _decode_rle_mask(group: Dict[str, Any], width: int, height: int) -> Optional[np.ndarray]:
    rle = ((group.get("manual_mask") or {}).get("rle") or {})
    runs = rle.get("runs")
    if not isinstance(runs, list) or not runs:
        return None
    mask = np.zeros((height, width), dtype=bool)
    for run in runs:
        if len(run) == 3:
            y, x0, x1 = int(run[0]), int(run[1]), int(run[2])
            if 0 <= y < height:
                xa = max(0, min(width, x0))
                xb = max(0, min(width, x1 + 1))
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
    for g in groups:
        gid = str(g["id"])
        role_raw = str(g.get("role") or "").strip().lower()
        group_roles[gid] = "title" if role_raw == "title" else "body"
        mask = _decode_rle_mask(g, width, height)
        if mask is not None:
            group_masks[gid] = mask
            ys, xs = np.nonzero(mask)
            group_bboxes[gid] = (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))
        else:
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
            if not owner_gid and group_bboxes:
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
