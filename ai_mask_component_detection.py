"""Deterministic foreground component detection and exact RLE utilities."""

from __future__ import annotations

from collections import deque
import hashlib
import json
from pathlib import Path
import time
from typing import Any

import numpy as np
from PIL import Image

from ai_mask_contracts import (
    LAYOUT_STATUS_DISABLED,
    LAYOUT_STATUS_NO_BOXES,
    LAYOUT_STATUS_OK,
    elapsed_ms as _elapsed_ms,
)
from ai_mask_object_graph import bind_atoms_to_boxes


# Detection cache identity.  ``v4`` separated raw ink from the morphological
# grouping assumption; ``v5`` stopped letting one layout box fuse the ink islands
# inside it.  An older cache must never be reused for either new result.
AUTO_ELEMENTS_VERSION = "auto_elements_v5_box_label_only"


# The P1 fine-grained detector keeps every separable seed component (no
# whole-image closing), so its cache must never be reused for a closing run
# or vice versa.
FINE_GRAINED_ELEMENTS_VERSION = "auto_elements_v4_fine_grained"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"Missing JSON file: {path}")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise RuntimeError(f"JSON must be object: {path}")
    return value


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Use open() with mode="w" to reliably overwrite existing files on Windows.
    # pathlib.write_text can raise FileExistsError when the file is read-only
    # or held by another process.
    if path.exists():
        try:
            path.chmod(0o666)
        except (OSError, PermissionError):
            pass
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _estimate_background(
    image: np.ndarray,
    band: int = 4,
) -> dict[str, Any]:
    """Estimate the slide background color from the outer border band.

    Samples a thin frame just inside the image edges, takes the per-channel
    median, drops outlier samples dominated by content that touches the border,
    and reports the median absolute max-channel deviation as texture strength.
    The estimate is only used by ``background_mode="auto"``; a band whose
    median still satisfies the legacy white predicate keeps the legacy formula
    bit-for-bit.
    """
    h, w = image.shape[:2]
    frame = np.concatenate([
        image[:band, :].reshape(-1, 3),
        image[h - band:, :].reshape(-1, 3),
        image[:, :band].reshape(-1, 3),
        image[:, w - band:].reshape(-1, 3),
    ])
    if frame.shape[0] > 200_000:
        frame = frame[:: frame.shape[0] // 200_000 + 1]
    median = np.median(frame, axis=0).astype(np.int16)
    distance = np.max(np.abs(frame.astype(np.int16) - median), axis=1)
    mad = float(np.median(distance))
    keep = distance <= max(8.0, 6.0 * mad)
    if not keep.all() and keep.any():
        median = np.median(frame[keep], axis=0).astype(np.int16)
        distance = np.max(np.abs(frame.astype(np.int16) - median), axis=1)
        mad = float(np.median(distance))
    return {
        "bg_color": [int(median[0]), int(median[1]), int(median[2])],
        "band_mad": round(mad, 3),
        "band_sample_count": int(frame.shape[0]),
    }


def _neighbors(connectivity: int) -> tuple[tuple[int, int], ...]:
    base = ((1, 0), (-1, 0), (0, 1), (0, -1))
    return base if connectivity == 4 else base + ((1, 1), (1, -1), (-1, 1), (-1, -1))


def _bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _pad_box(box: dict[str, int], width: int, height: int, padding: int) -> dict[str, int]:
    x1 = max(0, box["x"] - padding)
    y1 = max(0, box["y"] - padding)
    x2 = min(width, box["x"] + box["w"] + padding)
    y2 = min(height, box["y"] + box["h"] + padding)
    return {"x": x1, "y": y1, "w": max(1, x2 - x1), "h": max(1, y2 - y1)}


def _position(cx: float, cy: float, width: int, height: int) -> str:
    xp = "left" if cx < width / 3 else "right" if cx > width * 2 / 3 else "center"
    yp = "top" if cy < height / 3 else "bottom" if cy > height * 2 / 3 else "middle"
    return f"{yp}_{xp}"


def _coords_to_row_runs(
    coords: list[tuple[int, int]],
    border: int,
    width: int,
    height: int,
) -> list[list[int]]:
    """Encode component pixels as compact [y, x_start, x_end) scanline runs."""
    rows: dict[int, list[int]] = {}
    for padded_x, padded_y in coords:
        x = padded_x - border
        y = padded_y - border
        if 0 <= x < width and 0 <= y < height:
            rows.setdefault(y, []).append(x)
    runs: list[list[int]] = []
    for y in sorted(rows):
        xs = sorted(set(rows[y]))
        if not xs:
            continue
        start = previous = xs[0]
        for x in xs[1:]:
            if x != previous + 1:
                runs.append([y, start, previous + 1])
                start = x
            previous = x
        runs.append([y, start, previous + 1])
    return runs


def _merge_row_runs(elements: list[dict[str, Any]], width: int, height: int) -> dict[str, Any]:
    """Union exact component RLE without expanding beyond source pixels."""
    rows: dict[int, list[tuple[int, int]]] = {}
    for element in elements:
        rle = element.get("mask_rle") if isinstance(element.get("mask_rle"), dict) else {}
        for run in rle.get("runs", []) or []:
            if not isinstance(run, list) or len(run) < 3:
                continue
            y, x1, x2 = (int(run[0]), int(run[1]), int(run[2]))
            if 0 <= y < height and x2 > x1:
                rows.setdefault(y, []).append((max(0, x1), min(width, x2)))
    merged: list[list[int]] = []
    for y in sorted(rows):
        intervals = sorted((x1, x2) for x1, x2 in rows[y] if x2 > x1)
        if not intervals:
            continue
        start, end = intervals[0]
        for x1, x2 in intervals[1:]:
            if x1 <= end:
                end = max(end, x2)
            else:
                merged.append([y, start, end])
                start, end = x1, x2
        merged.append([y, start, end])
    return {
        "encoding": "row_runs_v1",
        "width": width,
        "height": height,
        "runs": merged,
    }


def _rle_pixel_count(rle: dict[str, Any]) -> int:
    return sum(
        max(0, int(run[2]) - int(run[1]))
        for run in rle.get("runs", []) or []
        if isinstance(run, list) and len(run) >= 3
    )


def _solidify_planar_component(
    runs: list[list[int]],
    raw_box: dict[str, int],
    source_area: int,
) -> list[list[int]]:
    """Close background leaks inside large card/panel components by scanline.

    Generated slides often use dashed borders and near-white gradients. A
    border flood can enter those panels through a dash gap and punch thousands
    of white pinholes. Large, dense components are therefore filled only
    between their first and last source pixel on each occupied row. Rounded
    outer silhouettes remain intact and small text/illustrations are untouched.
    """
    box_area = max(1, int(raw_box.get("w", 0)) * int(raw_box.get("h", 0)))
    density = source_area / box_area
    if box_area < 40_000 or source_area < 25_000 or density < 0.35:
        return runs
    rows: dict[int, tuple[int, int]] = {}
    for y, x1, x2 in runs:
        if y not in rows:
            rows[y] = (x1, x2)
        else:
            rows[y] = (min(rows[y][0], x1), max(rows[y][1], x2))
    return [[y, x1, x2] for y, (x1, x2) in sorted(rows.items()) if x2 > x1]


def _protect_other_foreground(
    solid_runs: list[list[int]],
    source_runs: list[list[int]],
    source_foreground: np.ndarray,
) -> list[list[int]]:
    """Prevent a filled panel from claiming pixels owned by another component."""
    if solid_runs == source_runs:
        return solid_runs
    own_rows: dict[int, list[tuple[int, int]]] = {}
    for y, x1, x2 in source_runs:
        own_rows.setdefault(y, []).append((x1, x2))
    protected: list[list[int]] = []
    for y, x1, x2 in solid_runs:
        allowed = ~source_foreground[y, x1:x2].copy()
        for own_x1, own_x2 in own_rows.get(y, []):
            left, right = max(x1, own_x1), min(x2, own_x2)
            if right > left:
                allowed[left - x1:right - x1] = True
        indexes = np.flatnonzero(allowed)
        if not len(indexes):
            continue
        start = previous = int(indexes[0])
        for value in indexes[1:]:
            current = int(value)
            if current != previous + 1:
                protected.append([y, x1 + start, x1 + previous + 1])
                start = current
            previous = current
        protected.append([y, x1 + start, x1 + previous + 1])
    return protected


def _rle_bounds(rle: dict[str, Any]) -> dict[str, int] | None:
    runs = rle.get("runs", []) if isinstance(rle, dict) else []
    valid = [run for run in runs if isinstance(run, list) and len(run) >= 3 and int(run[2]) > int(run[1])]
    if not valid:
        return None
    x1 = min(int(run[1]) for run in valid)
    y1 = min(int(run[0]) for run in valid)
    x2 = max(int(run[2]) for run in valid)
    y2 = max(int(run[0]) + 1 for run in valid)
    return {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}


def _morph_dilate(mask: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """Binary dilation without scipy/skimage (O(H*W) separable prefix-sum fast path)."""
    kh, kw = kernel.shape
    ph, pw = kh // 2, kw // 2
    if (
        kernel.ndim == 2
        and mask.ndim == 2
        and bool(np.all(kernel > 0))
        and not bool(np.any((mask != 0) & (mask != 255)))
    ):
        h, w = mask.shape
        b = (mask > 0).astype(np.int32)
        pad_x = np.pad(b, ((0, 0), (pw, kw - 1 - pw)), mode="constant", constant_values=0)
        cs_x = np.empty((h, pad_x.shape[1] + 1), dtype=np.int32)
        cs_x[:, 0] = 0
        np.cumsum(pad_x, axis=1, out=cs_x[:, 1:])
        horiz = (cs_x[:, kw:] - cs_x[:, :-kw] > 0).astype(np.int32)
        pad_y = np.pad(horiz, ((ph, kh - 1 - ph), (0, 0)), mode="constant", constant_values=0)
        cs_y = np.empty((pad_y.shape[0] + 1, w), dtype=np.int32)
        cs_y[0, :] = 0
        np.cumsum(pad_y, axis=0, out=cs_y[1:, :])
        return ((cs_y[kh:, :] - cs_y[:-kh, :]) > 0).astype(np.uint8) * 255

    padded = np.pad(mask, ((ph, ph), (pw, pw)), mode="constant", constant_values=0)
    result = np.zeros_like(mask)
    for dy in range(kh):
        for dx in range(kw):
            if kernel[dy, dx]:
                result = np.maximum(result, padded[dy:dy + mask.shape[0], dx:dx + mask.shape[1]])
    return result


def _morph_erode(mask: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """Binary erosion without scipy/skimage (O(H*W) separable prefix-sum fast path)."""
    kh, kw = kernel.shape
    ph, pw = kh // 2, kw // 2
    if (
        kernel.ndim == 2
        and mask.ndim == 2
        and bool(np.all(kernel > 0))
        and not bool(np.any((mask != 0) & (mask != 255)))
    ):
        h, w = mask.shape
        b = (mask > 0).astype(np.int32)
        pad_x = np.pad(b, ((0, 0), (pw, kw - 1 - pw)), mode="constant", constant_values=0)
        cs_x = np.empty((h, pad_x.shape[1] + 1), dtype=np.int32)
        cs_x[:, 0] = 0
        np.cumsum(pad_x, axis=1, out=cs_x[:, 1:])
        horiz = (cs_x[:, kw:] - cs_x[:, :-kw] == kw).astype(np.int32)
        pad_y = np.pad(horiz, ((ph, kh - 1 - ph), (0, 0)), mode="constant", constant_values=0)
        cs_y = np.empty((pad_y.shape[0] + 1, w), dtype=np.int32)
        cs_y[0, :] = 0
        np.cumsum(pad_y, axis=0, out=cs_y[1:, :])
        return ((cs_y[kh:, :] - cs_y[:-kh, :]) == kh).astype(np.uint8) * 255

    padded = np.pad(mask, ((ph, ph), (pw, pw)), mode="constant", constant_values=0)
    result = np.full_like(mask, 255)
    for dy in range(kh):
        for dx in range(kw):
            if kernel[dy, dx]:
                result = np.minimum(result, padded[dy:dy + mask.shape[0], dx:dx + mask.shape[1]])
    return result


def _extract_scanline_runs(mask: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract all horizontal True runs (y, x0, x1) in vectorized NumPy."""
    h, w = mask.shape
    padded = np.zeros((h, w + 2), dtype=np.int8)
    padded[:, 1:-1] = mask
    diffs = np.diff(padded, axis=1)
    sy, sx = np.nonzero(diffs == 1)
    _, ex = np.nonzero(diffs == -1)
    return sy, sx, ex


def _union_scanline_runs(
    sy: np.ndarray,
    sx: np.ndarray,
    ex: np.ndarray,
    h: int,
    eight_connected: bool,
) -> list[int]:
    """Two-pointer scanline union-find across adjacent rows; returns parent array."""
    n = int(sy.size)
    if n == 0:
        return []
    parent = list(range(n))

    # Row index bounds into the sorted run arrays
    row_starts = np.searchsorted(sy, np.arange(h), side="left").tolist()
    row_ends = np.searchsorted(sy, np.arange(h), side="right").tolist()
    sx_list = sx.tolist()
    ex_list = ex.tolist()

    for y in range(1, h):
        p0, p1 = row_starts[y - 1], row_ends[y - 1]
        c0, c1 = row_starts[y], row_ends[y]
        if p0 == p1 or c0 == c1:
            continue
        i, j = p0, c0
        if eight_connected:
            while i < p1 and j < c1:
                if sx_list[i] <= ex_list[j] and sx_list[j] <= ex_list[i]:
                    ra, rb = i, j
                    while parent[ra] != ra:
                        parent[ra] = parent[parent[ra]]
                        ra = parent[ra]
                    while parent[rb] != rb:
                        parent[rb] = parent[parent[rb]]
                        rb = parent[rb]
                    if ra != rb:
                        if ra < rb:
                            parent[rb] = ra
                        else:
                            parent[ra] = rb
                if ex_list[i] < ex_list[j]:
                    i += 1
                else:
                    j += 1
        else:
            while i < p1 and j < c1:
                if sx_list[i] < ex_list[j] and sx_list[j] < ex_list[i]:
                    ra, rb = i, j
                    while parent[ra] != ra:
                        parent[ra] = parent[parent[ra]]
                        ra = parent[ra]
                    while parent[rb] != rb:
                        parent[rb] = parent[parent[rb]]
                        rb = parent[rb]
                    if ra != rb:
                        if ra < rb:
                            parent[rb] = ra
                        else:
                            parent[ra] = rb
                if ex_list[i] < ex_list[j]:
                    i += 1
                else:
                    j += 1
    return parent


def _border_flood_fill(white: np.ndarray, nbrs: tuple[tuple[int, int], ...]) -> np.ndarray:
    """Bit-identical border-connected background flood-fill via scanline union-find."""
    h, w = white.shape
    bg = np.zeros((h, w), dtype=bool)
    sy, sx, ex = _extract_scanline_runs(white)
    n = int(sy.size)
    if n == 0:
        return bg
    parent = _union_scanline_runs(sy, sx, ex, h, eight_connected=(len(nbrs) == 8))
    sy_list = sy.tolist()
    sx_list = sx.tolist()
    ex_list = ex.tolist()

    # Path-compress all roots once
    for i in range(n):
        r = i
        while parent[r] != r:
            r = parent[r]
        parent[i] = r

    border_roots: set[int] = set()
    h_last = h - 1
    for i in range(n):
        y = sy_list[i]
        if y == 0 or y == h_last or sx_list[i] == 0 or ex_list[i] == w:
            border_roots.add(parent[i])

    if not border_roots:
        return bg
    for i in range(n):
        if parent[i] in border_roots:
            bg[sy_list[i], sx_list[i]:ex_list[i]] = True
    return bg


def _label_components_runs(
    mask: np.ndarray,
    nbrs: tuple[tuple[int, int], ...],
    *,
    collect_runs: bool = True,
) -> tuple[np.ndarray, list[list[tuple[int, int, int]]]]:
    """8/4-connectivity scanline labeling returning (label_map, per_label_runs)."""
    h, w = mask.shape
    labels = np.zeros((h, w), dtype=np.int32)
    sy, sx, ex = _extract_scanline_runs(mask)
    n = int(sy.size)
    if n == 0:
        return labels, []
    parent = _union_scanline_runs(sy, sx, ex, h, eight_connected=(len(nbrs) == 8))
    sy_list = sy.tolist()
    sx_list = sx.tolist()
    ex_list = ex.tolist()

    root_to_id: dict[int, int] = {}
    comp_runs: list[list[tuple[int, int, int]]] = []
    next_id = 1
    for i in range(n):
        r = i
        while parent[r] != r:
            r = parent[r]
        parent[i] = r
        cid = root_to_id.get(r)
        if cid is None:
            cid = next_id
            next_id += 1
            root_to_id[r] = cid
            if collect_runs:
                comp_runs.append([])
        y = sy_list[i]
        x0 = sx_list[i]
        x1 = ex_list[i]
        labels[y, x0:x1] = cid
        if collect_runs:
            comp_runs[cid - 1].append((y, x0, x1))
    return labels, comp_runs


def _runs_to_coords(runs: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    return [(x, y) for y, x0, x1 in runs for x in range(x0, x1)]


def _label_components_bfs(
    mask: np.ndarray,
    nbrs: tuple[tuple[int, int], ...],
) -> tuple[np.ndarray, list[list[tuple[int, int]]]]:
    """8/4-connectivity labeling returning a label map and per-label coords."""
    labels, comp_runs = _label_components_runs(mask, nbrs, collect_runs=True)
    return labels, [_runs_to_coords(runs) for runs in comp_runs]


def _wavefront_fill_region(
    labels: np.ndarray,
    support: np.ndarray,
    nbrs: tuple[tuple[int, int], ...],
) -> tuple[int, int]:
    """Propagate component labels from seeds into one connected support region.

    Exact, bit-identical fast implementation:
      1. Find all seed pixels directly adjacent to ``support`` (the initial
         frontier). If 0 distinct seeds touch ``support``, return immediately.
      2. If exactly 1 distinct seed touches this connected ``support`` region,
         every pixel in ``support & (labels == 0)`` is mathematically guaranteed
         to receive that single label with 0 conflicts — assign in one shot.
      3. If >= 2 distinct seeds compete, run exact synchronous sparse-frontier
         wavefront expansion (O(|support|) instead of O(rounds * H * W)):
         each round expands only newly reached pixels, resolves simultaneous
         collisions deterministically by smallest label, and counts exact
         conflict pixels.
    """
    h, w = labels.shape
    unlabeled_support = support & (labels == 0)
    if not bool(unlabeled_support.any()):
        return 0, 0

    # Collect initial frontier: unlabeled support pixels adjacent to any non-zero seed.
    # Use vectorized shifted slices on the small local ROI.
    maxint = int(np.iinfo(np.int32).max)
    n_max = np.zeros((h, w), dtype=np.int32)
    n_min = np.full((h, w), maxint, dtype=np.int32)
    for dx, dy in nbrs:
        sy0, sy1 = max(0, dy), min(h, h + dy)
        sx0, sx1 = max(0, dx), min(w, w + dx)
        dy0, dx0 = max(0, -dy), max(0, -dx)
        src = labels[sy0:sy1, sx0:sx1]
        dst_max = n_max[dy0:dy0 + (sy1 - sy0), dx0:dx0 + (sx1 - sx0)]
        dst_min = n_min[dy0:dy0 + (sy1 - sy0), dx0:dx0 + (sx1 - sx0)]
        np.maximum(dst_max, src, out=dst_max)
        pos = src > 0
        if bool(pos.any()):
            dst_min[pos] = np.minimum(dst_min[pos], src[pos])

    reached = unlabeled_support & (n_max > 0)
    if not bool(reached.any()):
        return 0, 0

    # Check how many distinct seed labels touch this connected support region.
    r_max = n_max[reached]
    r_min = n_min[reached]
    first_label = int(r_min[0])
    if bool(np.all(r_min == first_label)) and bool(np.all(r_max == first_label)):
        # Single-seed fast path: every pixel in this connected support component
        # is reachable from ``first_label`` with zero possible collisions.
        labels[unlabeled_support] = first_label
        return 1, 0

    # Multi-seed competing region: exact synchronous sparse-frontier wavefront.
    conflicts = int(np.count_nonzero(r_min != r_max))
    labels[reached] = r_min
    fy, fx = np.nonzero(reached)
    f_lbl = r_min.astype(np.int32)
    rounds = 1

    # Pre-flatten views for O(frontier) neighbor lookups with 1-px border guard
    # (pad labels & support by 1px on all sides so neighbor offsets never wrap!)
    ph, pw = h + 2, w + 2
    pad_labels = np.zeros((ph, pw), dtype=np.int32)
    pad_labels[1:-1, 1:-1] = labels
    pad_support = np.zeros((ph, pw), dtype=bool)
    pad_support[1:-1, 1:-1] = support
    flat_labels = pad_labels.ravel()
    flat_support = pad_support.ravel()

    f_pad = (fy.astype(np.int64) + 1) * pw + (fx.astype(np.int64) + 1)
    offsets = [dy * pw + dx for dx, dy in nbrs]
    max_wave_rounds = 64

    while f_pad.size > 0 and rounds < max_wave_rounds:
        cand_idx_parts: list[np.ndarray] = []
        cand_lbl_parts: list[np.ndarray] = []
        for off in offsets:
            ni = f_pad + off
            valid = flat_support[ni] & (flat_labels[ni] == 0)
            if bool(valid.any()):
                cand_idx_parts.append(ni[valid])
                cand_lbl_parts.append(f_lbl[valid])
        if not cand_idx_parts:
            break
        all_idx = np.concatenate(cand_idx_parts) if len(cand_idx_parts) > 1 else cand_idx_parts[0]
        all_lbl = np.concatenate(cand_lbl_parts) if len(cand_lbl_parts) > 1 else cand_lbl_parts[0]

        # Sort by (pixel_index, label) so first occurrence is min label and
        # last occurrence is max label for every reached pixel in this round.
        order = np.lexsort((all_lbl, all_idx))
        s_idx = all_idx[order]
        s_lbl = all_lbl[order]
        # Unique pixel start/end positions
        if s_idx.size == 1:
            u_idx = s_idx
            min_lbl = s_lbl
            max_lbl = s_lbl
        else:
            diff_mask = s_idx[1:] != s_idx[:-1]
            change_pos = np.flatnonzero(diff_mask)
            starts = np.empty(change_pos.size + 1, dtype=np.intp)
            ends = np.empty(change_pos.size + 1, dtype=np.intp)
            starts[0] = 0
            starts[1:] = change_pos + 1
            ends[:-1] = change_pos
            ends[-1] = s_idx.size - 1
            u_idx = s_idx[starts]
            min_lbl = s_lbl[starts]
            max_lbl = s_lbl[ends]

        conflicts += int(np.count_nonzero(min_lbl != max_lbl))
        flat_labels[u_idx] = min_lbl
        f_pad = u_idx
        f_lbl = min_lbl
        rounds += 1

    labels[:, :] = pad_labels[1:-1, 1:-1]
    return rounds, conflicts


def _build_fine_grained_component(
    coords: list[tuple[int, int]],
    source_foreground: np.ndarray,
    border: int,
    ow: int,
    oh: int,
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    xs = [c[0] for c in coords]
    ys = [c[1] for c in coords]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    raw = {
        "x": max(0, min_x - border),
        "y": max(0, min_y - border),
        "w": min(ow, max_x + 1 - min_x),
        "h": min(oh, max_y + 1 - min_y),
    }
    if raw["w"] <= 0 or raw["h"] <= 0:
        return None
    box = _pad_box(raw, ow, oh, int(settings["component_padding_px"]))
    cx, cy = box["x"] + box["w"] / 2, box["y"] + box["h"] / 2
    source_runs = _coords_to_row_runs(coords, border, ow, oh)
    component_runs = _solidify_planar_component(source_runs, raw, len(coords))
    component_runs = _protect_other_foreground(component_runs, source_runs, source_foreground)
    return {
        "element_id": "",
        "bbox": box,
        "raw_bbox": raw,
        "center": {"x": round(cx, 2), "y": round(cy, 2)},
        "area": len(coords),
        "mask_pixel_count": sum(run[2] - run[1] for run in component_runs),
        "position": _position(cx, cy, ow, oh),
        "ocr_text": "",
        "mask_rle": {
            "encoding": "row_runs_v1",
            "width": ow,
            "height": oh,
            "runs": component_runs,
        },
    }


def _arrays_to_row_runs(
    gy: np.ndarray,
    gx: np.ndarray,
    border: int,
    ow: int,
    oh: int,
) -> list[list[int]]:
    """Convert sorted (gy, gx) pixel arrays into exact row_runs_v1 without Python tuples."""
    sy = gy - border
    sx = gx - border
    valid = (sy >= 0) & (sy < oh) & (sx >= 0) & (sx < ow)
    if not bool(valid.all()):
        sy = sy[valid]
        sx = sx[valid]
    n = int(sy.size)
    if n == 0:
        return []
    # Ensure (y, x) lex order (already sorted from np.nonzero + stable argsort)
    if n == 1:
        return [[int(sy[0]), int(sx[0]), int(sx[0]) + 1]]
    breaks = np.flatnonzero((sy[1:] != sy[:-1]) | (sx[1:] != sx[:-1] + 1))
    starts = np.empty(breaks.size + 1, dtype=np.intp)
    ends = np.empty(breaks.size + 1, dtype=np.intp)
    starts[0] = 0
    starts[1:] = breaks + 1
    ends[:-1] = breaks
    ends[-1] = n - 1
    y_vals = sy[starts].tolist()
    x0_vals = sx[starts].tolist()
    x1_vals = (sx[ends] + 1).tolist()
    return [[y, x0, x1] for y, x0, x1 in zip(y_vals, x0_vals, x1_vals)]


def _build_fine_grained_component_from_arrays(
    gy: np.ndarray,
    gx: np.ndarray,
    source_foreground: np.ndarray,
    border: int,
    ow: int,
    oh: int,
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    area = int(gy.size)
    if area == 0:
        return None
    min_x, max_x = int(gx.min()), int(gx.max())
    min_y, max_y = int(gy.min()), int(gy.max())
    raw = {
        "x": max(0, min_x - border),
        "y": max(0, min_y - border),
        "w": min(ow, max_x + 1 - min_x),
        "h": min(oh, max_y + 1 - min_y),
    }
    if raw["w"] <= 0 or raw["h"] <= 0:
        return None
    box = _pad_box(raw, ow, oh, int(settings["component_padding_px"]))
    cx, cy = box["x"] + box["w"] / 2, box["y"] + box["h"] / 2
    source_runs = _arrays_to_row_runs(gy, gx, border, ow, oh)
    component_runs = _solidify_planar_component(source_runs, raw, area)
    component_runs = _protect_other_foreground(component_runs, source_runs, source_foreground)
    return {
        "element_id": "",
        "bbox": box,
        "raw_bbox": raw,
        "center": {"x": round(cx, 2), "y": round(cy, 2)},
        "area": area,
        "mask_pixel_count": sum(run[2] - run[1] for run in component_runs),
        "position": _position(cx, cy, ow, oh),
        "ocr_text": "",
        "mask_rle": {
            "encoding": "row_runs_v1",
            "width": ow,
            "height": oh,
            "runs": component_runs,
        },
    }


def _detect_fine_grained_components(
    white: np.ndarray,
    lo: np.ndarray,
    bg: np.ndarray,
    nbrs: tuple[tuple[int, int], ...],
    border: int,
    ow: int,
    oh: int,
    settings: dict[str, Any],
    exclude_background_from_pale: bool = False,
    edge_ring_support: np.ndarray | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], np.ndarray, dict[str, Any]]:
    """P1 detection: original seed components + bounded two-threshold diffusion.

    Pixel ownership = connected components of strictly non-white content
    (no irreversible full-image closing) expanded wavefront-style into a
    support layer (pale near-white and small enclosed white). Closing at
    radii 2/6 only records merge candidates and never owns pixels.
    """
    h, w = white.shape
    timings: dict[str, float] = {}
    stage = time.perf_counter()
    pale_threshold = int(settings.get("pale_support_threshold", 254))
    enclosed_cap = int(settings.get("enclosed_support_max_area_px", 20000))
    canvas_area = ow * oh
    min_element_area = int(settings["min_element_area"])

    content = ~white
    _seed_labels, seed_runs_list = _label_components_runs(content, nbrs, collect_runs=True)
    timings["seed_labeling_sec"] = round(time.perf_counter() - stage, 3)

    stage = time.perf_counter()
    labels = np.zeros((h, w), dtype=np.int32)
    owned_sizes: list[int] = []
    for runs in seed_runs_list:
        min_x = min(r[1] for r in runs)
        max_x = max(r[2] for r in runs) - 1
        min_y = runs[0][0]
        max_y = runs[-1][0]
        bw = min(ow, max_x + 1 - min_x)
        bh = min(oh, max_y + 1 - min_y)
        bbox_area = bw * bh
        aspect = max(bw, bh) / max(1, min(bw, bh))
        if bbox_area >= canvas_area * 0.15 and aspect > 1.5 and min(bw, bh) >= 24:
            coords = _runs_to_coords(runs)
            for seg_coords, _raw in _projection_split(coords, border, ow, oh, canvas_area):
                if not seg_coords:
                    continue
                owned_sizes.append(len(seg_coords))
                comp_id = len(owned_sizes)
                for x, y in seg_coords:
                    labels[y, x] = comp_id
        else:
            area = sum(r[2] - r[1] for r in runs)
            owned_sizes.append(area)
            comp_id = len(owned_sizes)
            for y, x0, x1 in runs:
                labels[y, x0:x1] = comp_id
    timings["projection_split_sec"] = round(time.perf_counter() - stage, 3)

    stage = time.perf_counter()
    if exclude_background_from_pale:
        pale = white & ~bg & (lo < pale_threshold)
    else:
        pale = white & (lo < pale_threshold)
        # Light paper-grain guard: when outer-background grain puts >12% of the
        # canvas into pale support, restrict background-connected pale pixels to
        # a tight 4px anti-alias halo around real ink content so textured decks
        # finish fast without absorbing background noise.
        bg_pale = pale & bg
        if int(np.count_nonzero(bg_pale)) > int(0.12 * h * w):
            halo = _morph_dilate(content.astype(np.uint8) * 255, np.ones((9, 9), dtype=np.uint8)) > 0
            pale = (pale & ~bg) | (bg_pale & halo)
    enclosed = white & ~bg
    if edge_ring_support is not None:
        enclosed = enclosed | edge_ring_support
    _enclosed_labels, enclosed_runs_list = _label_components_runs(enclosed, nbrs, collect_runs=True)
    excluded = np.zeros((h, w), dtype=bool)
    review_regions: list[dict[str, Any]] = []
    for runs in enclosed_runs_list:
        area = sum(r[2] - r[1] for r in runs)
        if area <= enclosed_cap:
            continue
        min_x = min(r[1] for r in runs)
        max_x = max(r[2] for r in runs) - 1
        min_y = runs[0][0]
        max_y = runs[-1][0]
        raw = {
            "x": max(0, min_x - border),
            "y": max(0, min_y - border),
            "w": min(ow, max_x + 1 - min_x),
            "h": min(oh, max_y + 1 - min_y),
        }
        review_regions.append({"bbox": raw, "area": area})
        for y, x0, x1 in runs:
            excluded[y, x0:x1] = True
    support = pale | (enclosed & ~excluded)
    timings["support_layer_sec"] = round(time.perf_counter() - stage, 3)

    stage = time.perf_counter()
    wave_rounds = 0
    conflict_pixels = 0
    _support_labels, support_runs_list = _label_components_runs(support, nbrs, collect_runs=True)
    for runs in support_runs_list:
        min_x = min(r[1] for r in runs)
        max_x = max(r[2] for r in runs) - 1
        min_y = runs[0][0]
        max_y = runs[-1][0]
        x1 = max(0, min_x - 1)
        x2 = min(w, max_x + 2)
        y1 = max(0, min_y - 1)
        y2 = min(h, max_y + 2)
        sub_support = np.zeros((y2 - y1, x2 - x1), dtype=bool)
        for y, rx0, rx1 in runs:
            sub_support[y - y1, rx0 - x1:rx1 - x1] = True
        sub_labels = labels[y1:y2, x1:x2].astype(np.int32, copy=True)
        region_rounds, region_conflicts = _wavefront_fill_region(sub_labels, sub_support, nbrs)
        wave_rounds += region_rounds
        conflict_pixels += region_conflicts
        changed = sub_support & (sub_labels != 0)
        current = labels[y1:y2, x1:x2]
        labels[y1:y2, x1:x2] = np.where(changed, sub_labels, current)
    timings["wave_expansion_sec"] = round(time.perf_counter() - stage, 3)
    timings["wave_rounds"] = wave_rounds

    stage = time.perf_counter()
    merge_candidates: dict[str, Any] = {}
    content_u8 = content.astype(np.uint8) * 255
    owned_mask = (labels > 0) & content
    oy_owned, ox_owned = np.nonzero(owned_mask)
    owned_comp_ids = labels[oy_owned, ox_owned]
    owned_comp_ids_i64 = owned_comp_ids.astype(np.int64)
    sizes = {int(comp_id): area for comp_id, area in enumerate(owned_sizes, 1)}
    for radius in (2, 6):
        kernel = np.ones((radius * 2 + 1, radius * 2 + 1), dtype=np.uint8)
        closed = _morph_erode(_morph_dilate(content_u8, kernel), kernel) > 0
        closed_labels, _ = _label_components_runs(closed, nbrs, collect_runs=False)
        packed = (closed_labels[oy_owned, ox_owned].astype(np.int64) << 32) | owned_comp_ids_i64
        uniq = np.unique(packed)
        closed_ids = (uniq >> 32).tolist()
        comp_ids_u = (uniq & 0xFFFFFFFF).tolist()
        groups_by_closed: dict[int, list[int]] = {}
        for closed_id, comp_id in zip(closed_ids, comp_ids_u):
            groups_by_closed.setdefault(int(closed_id), []).append(int(comp_id))
        border_closed_id = 0
        for probe_y, probe_x in ((0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)):
            value = int(closed_labels[probe_y, probe_x])
            if value:
                border_closed_id = value
                break
        merge_groups = []
        for closed_id, comp_ids in groups_by_closed.items():
            if closed_id == border_closed_id or len(comp_ids) < 2:
                continue
            merge_groups.append({
                "element_ids": [],
                "component_ids": sorted(comp_ids),
                "total_area": int(sum(sizes.get(comp_id, 0) for comp_id in comp_ids)),
            })
        merge_groups.sort(key=lambda group: -group["total_area"])
        merge_candidates[f"radius_{radius}"] = merge_groups
    timings["merge_candidates_sec"] = round(time.perf_counter() - stage, 3)

    stage = time.perf_counter()
    owned_foreground = labels > 0
    source_foreground = owned_foreground[border:border + oh, border:border + ow]
    oy, ox = np.nonzero(owned_foreground)
    comp_ids = labels[oy, ox]
    order = np.argsort(comp_ids, kind="stable")
    sorted_comp = comp_ids[order]
    boundaries = np.flatnonzero(np.diff(sorted_comp)) + 1
    candidates: list[dict[str, Any]] = []
    residual: list[dict[str, Any]] = []
    id_to_element: dict[int, dict[str, Any]] = {}
    if len(sorted_comp):
        start = 0
        for stop in list(boundaries) + [len(sorted_comp)]:
            idx = order[start:stop]
            comp_id = int(sorted_comp[start])
            component = _build_fine_grained_component_from_arrays(
                oy[idx], ox[idx], source_foreground, border, ow, oh, settings
            )
            start = stop
            if component is None:
                continue
            id_to_element[comp_id] = component
            if component["area"] >= min_element_area:
                candidates.append(component)
            else:
                residual.append(component)
    candidates.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
    residual.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
    timings["component_build_sec"] = round(time.perf_counter() - stage, 3)

    unassigned_support = int(np.count_nonzero(support & (labels == 0)))
    meta = {
        "algorithm_version": "ai_mask_fine_grained_p1_v2",
        "stage_timings_sec": timings,
        "fine_grained": {
            "pale_support_threshold": pale_threshold,
            "enclosed_support_max_area_px": enclosed_cap,
            "seed_component_count": len(seed_runs_list),
            "split_component_count": len(owned_sizes),
            "conflict_pixel_count": conflict_pixels,
            "unassigned_support_pixel_count": unassigned_support,
            "excluded_enclosed_regions": review_regions,
            "merge_candidates": merge_candidates,
        },
        "_component_id_map": id_to_element,
    }
    return candidates, residual, source_foreground, meta


def _connected_sets(
    coords: list[tuple[int, int]],
    nbrs: tuple[tuple[int, int], ...],
) -> list[list[list[int]]]:
    """Split pixels into exact row-runs with scanline union-find.

    Layout binding recovers atomic ink islands from potentially huge closed
    components.  The former ``set[(x, y)]`` traversal retained several Python
    objects per pixel and was an OOM hot path.  This keeps identical 4/8-way
    connectivity while retaining only scanline boundaries.
    """
    if not coords:
        return []
    points = np.asarray(coords, dtype=np.int32)
    ordered = points[np.lexsort((points[:, 0], points[:, 1]))]
    runs: list[list[int]] = []
    start = previous_x = int(ordered[0, 0])
    current_y = int(ordered[0, 1])
    for x_value, y_value in ordered[1:]:
        x, y = int(x_value), int(y_value)
        if y == current_y and x <= previous_x + 1:
            previous_x = max(previous_x, x)
            continue
        runs.append([current_y, start, previous_x + 1])
        current_y, start, previous_x = y, x, x
    runs.append([current_y, start, previous_x + 1])

    parents = list(range(len(runs)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    previous_row: list[int] = []
    row_start = 0
    diagonal = len(nbrs) == 8
    while row_start < len(runs):
        row_y = runs[row_start][0]
        row_end = row_start + 1
        while row_end < len(runs) and runs[row_end][0] == row_y:
            row_end += 1
        if previous_row and runs[previous_row[0]][0] == row_y - 1:
            for current_index in range(row_start, row_end):
                _y, x1, x2 = runs[current_index]
                for previous_index in previous_row:
                    _previous_y, previous_x1, previous_x2 = runs[previous_index]
                    touching = (
                        previous_x2 >= x1 and x2 >= previous_x1
                        if diagonal else previous_x2 > x1 and x2 > previous_x1
                    )
                    if touching:
                        union(previous_index, current_index)
        previous_row = list(range(row_start, row_end))
        row_start = row_end

    islands: dict[int, list[list[int]]] = {}
    for index, run in enumerate(runs):
        islands.setdefault(find(index), []).append(run)
    return list(islands.values())


def _bbox_of(coords: list[tuple[int, int]], border: int, ow: int, oh: int) -> dict[str, int]:
    xs = [x for x, _ in coords]
    ys = [y for _, y in coords]
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    return {
        "x": max(0, x_min - border),
        "y": max(0, y_min - border),
        "w": min(ow, x_max + 1 - x_min),
        "h": min(oh, y_max + 1 - y_min),
    }


def _rle(runs: list[list[int]], ow: int, oh: int) -> dict[str, Any]:
    return {"encoding": "row_runs_v1", "width": ow, "height": oh, "runs": runs}


def _build_atom(
    runs: list[list[int]],
    border: int,
    ow: int,
    oh: int,
    index: int,
    padding: int,
) -> dict[str, Any]:
    """One connected ink island: the atomic unit a layout box may own.

    An atom carries exact pixels only.  Panel solidification and foreign-pixel
    protection are grouping-level decisions and belong to the element adapter.
    """
    source_runs = [
        [y - border, max(0, x1 - border), min(ow, x2 - border)]
        for y, x1, x2 in runs
        if 0 <= y - border < oh and min(ow, x2 - border) > max(0, x1 - border)
    ]
    rle = _rle(source_runs, ow, oh)
    raw = _rle_bounds(rle)
    if raw is None:
        raise ValueError("atom runs must contain pixels")
    box = _pad_box(raw, ow, oh, padding)
    cx, cy = box["x"] + box["w"] / 2, box["y"] + box["h"] / 2
    pixel_count = _rle_pixel_count(rle)
    return {
        "element_id": f"el_atom_{index:04d}",
        "bbox": box,
        "raw_bbox": raw,
        "center": {"x": round(cx, 2), "y": round(cy, 2)},
        "area": pixel_count,
        "source_ink_pixel_count": pixel_count,
        "mask_pixel_count": pixel_count,
        "position": _position(cx, cy, ow, oh),
        "ocr_text": "",
        "source_ink_rle": rle,
        "mask_rle": rle,
    }


def _build_element_from_atoms(
    members: list[dict[str, Any]],
    ow: int,
    oh: int,
    padding: int,
    source_foreground: np.ndarray,
    details: dict[str, Any],
) -> dict[str, Any]:
    """Adapter from atomic ink evidence to the saved Mask processing boundary."""
    ink_rle = _merge_row_runs(members, ow, oh)
    x1 = min(int(member["raw_bbox"]["x"]) for member in members)
    y1 = min(int(member["raw_bbox"]["y"]) for member in members)
    x2 = max(
        int(member["raw_bbox"]["x"]) + int(member["raw_bbox"]["w"]) for member in members
    )
    y2 = max(
        int(member["raw_bbox"]["y"]) + int(member["raw_bbox"]["h"]) for member in members
    )
    raw = {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}
    box = _pad_box(raw, ow, oh, padding)
    cx, cy = box["x"] + box["w"] / 2, box["y"] + box["h"] / 2
    total_ink = sum(int(member["area"]) for member in members)
    # Solidify is an interior-white repair for one dense panel, so it runs per
    # atom: filling the union's scanlines would re-bridge the white gap between
    # two bound atoms and put non-ink pixels inside the saved Mask.
    solidified = [
        {
            "mask_rle": _rle(
                _protect_other_foreground(
                    _solidify_planar_component(
                        member["mask_rle"]["runs"],
                        member["raw_bbox"],
                        int(member["area"]),
                    ),
                    member["mask_rle"]["runs"],
                    source_foreground,
                ),
                ow,
                oh,
            )
        }
        for member in members
    ]
    mask_runs = _merge_row_runs(solidified, ow, oh)["runs"]
    return {
        "element_id": "",
        "bbox": box,
        "raw_bbox": raw,
        "center": {"x": round(cx, 2), "y": round(cy, 2)},
        "area": total_ink,
        "mask_pixel_count": sum(run[2] - run[1] for run in mask_runs),
        "position": _position(cx, cy, ow, oh),
        "ocr_text": "",
        "source_ink_rle": ink_rle,
        "source_ink_pixel_count": total_ink,
        "grouping_pixel_count": total_ink,
        "bridge_pixel_count": 0,
        "mask_rle": _rle(mask_runs, ow, oh),
        **details,
    }


def _finalize_binding_v2(
    groups: list[dict[str, Any]],
    atoms: list[dict[str, Any]],
    layout_boxes: list[dict[str, Any]],
    ow: int,
    oh: int,
    settings: dict[str, Any],
    source_foreground: np.ndarray,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Attach scored layout candidates to atomic components, order-independently.

    A box is a region hypothesis, so by default it *labels* the ink islands it
    owns instead of fusing them: on the measured fixtures a document model tends
    to return one container box over the whole content area, and merging every
    island under that box destroyed grouping that the semantic stage could still
    have resolved.  ``layout_merge_bound_atoms`` restores the fusing behaviour.
    """
    binding = bind_atoms_to_boxes(atoms, layout_boxes, settings)
    by_id = {str(atom["element_id"]): atom for atom in atoms}
    # Which pixel-connected group each atom came from. Two atoms of one group are
    # connected ink; two atoms of different groups only happen to share a box.
    group_of_atom = {
        str(atom["element_id"]): group_index
        for group_index, group in enumerate(groups)
        for atom in group["atoms"]
    }
    padding = int(settings["component_padding_px"])
    min_element_area = int(settings["min_element_area"])
    merge_bound = _bool(settings.get("layout_merge_bound_atoms"), False)
    merged: list[dict[str, Any]] = []
    consumed: set[str] = set()
    for box_group in binding["groups"]:
        members = [
            by_id[element_id]
            for element_id in box_group["member_element_ids"]
            if element_id in by_id
        ]
        if not members:
            continue
        total_ink = sum(int(member["area"]) for member in members)
        if total_ink < min_element_area:
            # Too little real content to be an element: leave the fragments to
            # their detection group instead of inventing one here.
            continue
        if merge_bound:
            units: list[list[dict[str, Any]]] = [members]
        else:
            units_by_owner: dict[Any, list[dict[str, Any]]] = {}
            for member in members:
                units_by_owner.setdefault(
                    group_of_atom.get(member["element_id"]), []
                ).append(member)
            units = list(units_by_owner.values())
        for unit in units:
            merged.append(_build_element_from_atoms(
                unit,
                ow,
                oh,
                padding,
                source_foreground,
                {
                    "detection_source": "doclayout",
                    "layout_role": box_group["role"],
                    "layout_class_id": box_group["class_id"],
                    "layout_confidence": box_group["confidence"],
                    "layout_member_count": len(unit),
                    "layout_box_atom_count": len(members),
                    "atomic_component_ids": [member["element_id"] for member in unit],
                    "layout_binding": {
                        "method": binding["binding"]["method"],
                        "box": box_group["box"],
                        "merged": merge_bound,
                        "box_atom_ids": (
                            list(box_group["member_element_ids"]) if merge_bound else []
                        ),
                        "ambiguous": bool(box_group["ambiguous_element_ids"]),
                        "ambiguous_candidates": {
                            element_id: binding["candidates_by_atom"].get(element_id, [])
                            for element_id in box_group["ambiguous_element_ids"]
                        },
                    },
                },
            ))
            consumed.update(member["element_id"] for member in unit)

    candidates: list[dict[str, Any]] = []
    residual: list[dict[str, Any]] = []
    for group in groups:
        remaining = [
            atom for atom in group["atoms"] if atom["element_id"] not in consumed
        ]
        if not remaining:
            continue
        if len(remaining) == len(group["atoms"]):
            component = group["component"]
        else:
            component = _build_element_from_atoms(
                remaining,
                ow,
                oh,
                padding,
                source_foreground,
                {
                    "atomic_component_ids": [atom["element_id"] for atom in remaining],
                    "binding_note": "layout_box_partially_bound",
                },
            )
        if int(component["area"]) >= min_element_area:
            candidates.append(component)
        else:
            residual.append(component)
    candidates.extend(merged)
    report = {
        key: binding[key]
        for key in (
            "box_count",
            "unbound_element_ids",
            "ambiguous_element_ids",
            "binding",
        )
    }
    report.update({
        "atom_count": len(atoms),
        "bound_atom_count": len(consumed),
        "merged_element_count": len(merged),
        "bound_atom_merge": merge_bound,
        "boxes_bound": len([g for g in binding["groups"] if g["member_element_ids"]]),
    })
    return candidates, residual, report


def _assign_element_ids(
    candidates: list[dict[str, Any]],
    residual: list[dict[str, Any]],
) -> None:
    for i, element in enumerate(candidates, 1):
        element["element_id"] = f"el_auto_{i:03d}"
    for i, element in enumerate(residual, 1):
        element["element_id"] = f"el_residual_{i:04d}"


def _layout_detection_record(
    layout_boxes: list[dict[str, Any]] | None,
    layout_status: dict[str, Any] | None,
) -> dict[str, Any]:
    """Describe the layout stage as an explicit state instead of "no boxes".

    ``layout_boxes`` alone cannot tell a disabled run apart from a missing model
    or a swallowed inference error, so the detector status record is merged in
    and kept as the source of truth for ``box_count``.
    """
    record: dict[str, Any] = {
        "enabled": layout_boxes is not None,
        "available": layout_boxes is not None,
        "box_count": len(layout_boxes) if layout_boxes else 0,
        "status": LAYOUT_STATUS_OK if layout_boxes else LAYOUT_STATUS_DISABLED,
    }
    if isinstance(layout_status, dict):
        record.update(layout_status)
        record["box_count"] = len(layout_boxes) if layout_boxes else 0
        if not layout_boxes and record.get("status") == LAYOUT_STATUS_OK:
            record["status"] = LAYOUT_STATUS_NO_BOXES
    return record


def detect_elements(
    image_path: Path,
    slide_dir: Path,
    settings: dict[str, Any],
    layout_boxes: list[dict[str, Any]] | None = None,
    layout_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out_dir = slide_dir / "auto_mask"
    cache_path = out_dir / "auto_elements.json"
    detection_settings = {
        key: settings.get(key)
        for key in (
            "white_threshold",
            "color_tolerance",
            "background_mode",
            "closing_radius",
            "add_border",
            "connectivity",
            "min_element_area",
            "component_padding_px",
            "fine_grained_detection",
            "pale_support_threshold",
            "enclosed_support_max_area_px",
            "pixel_evidence_separation",
            "layout_binding_v2",
            "layout_merge_bound_atoms",
        )
    }
    fine_grained = str(settings.get("fine_grained_detection") or "").strip().lower() in {
        "1", "true", "yes", "on", "y"
    }
    expected_version = FINE_GRAINED_ELEMENTS_VERSION if fine_grained else AUTO_ELEMENTS_VERSION
    layout_fingerprint = _layout_fingerprint(layout_boxes)
    hash_started = time.perf_counter()
    source_sha256 = hashlib.sha256(image_path.read_bytes()).hexdigest()
    settings_fingerprint = hashlib.sha256(
        json.dumps(detection_settings, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    cache_read_ms = _elapsed_ms(hash_started)
    stage_timing_ms: dict[str, float] = {"source_hash": cache_read_ms}
    if cache_path.exists():
        try:
            cached = _read_json(cache_path)
            if (
                cached.get("version") == expected_version
                and cached.get("source_sha256") == source_sha256
                and cached.get("detection_settings_fingerprint") == settings_fingerprint
                and cached.get("layout_fingerprint") == layout_fingerprint
                and "background_guard" in cached
            ):
                # The cached payload keeps the stage timings of the run that
                # produced it; ``cache_hit`` says no pixel work happened here.
                cached["cache_hit"] = True
                cached.setdefault("stage_timing_ms", {})["source_hash"] = cache_read_ms
                return cached
        except Exception:
            pass

    foreground_started = time.perf_counter()
    image = Image.open(image_path).convert("RGB")
    ow, oh = image.size
    border = int(settings["add_border"])
    white_threshold = int(settings["white_threshold"])
    color_tolerance = int(settings["color_tolerance"])
    # ``background_mode="auto"`` estimates the slide background from the border
    # band.  A band whose median still satisfies the legacy white predicate
    # keeps the legacy formula bit-for-bit; anything else switches to a
    # distance-from-estimated-background predicate so beige/gray/tinted decks
    # stop collapsing into one giant component at the flood-fill step.
    background_mode = str(settings.get("background_mode") or "white").strip().lower()
    adaptive_background: dict[str, Any] | None = None
    pad_color = (255, 255, 255)
    if background_mode == "auto":
        estimate = _estimate_background(np.asarray(image, dtype=np.uint8))
        bg_color = estimate["bg_color"]
        band_lo = int(min(bg_color))
        band_spread = int(max(bg_color)) - band_lo
        near_white = band_lo >= white_threshold and band_spread <= color_tolerance
        if near_white:
            adaptive_background = {**estimate, "mode": "auto", "path": "legacy_white"}
        else:
            tolerance = max(color_tolerance, int(np.ceil(2.0 * estimate["band_mad"])))
            tolerance = min(tolerance, 60)
            adaptive_background = {
                **estimate,
                "mode": "auto",
                "path": "adaptive",
                "tolerance": tolerance,
            }
            pad_color = tuple(int(channel) for channel in bg_color)
    if border:
        padded = Image.new("RGB", (ow + border * 2, oh + border * 2), pad_color)
        padded.paste(image, (border, border))
    else:
        padded = image
    arr = np.asarray(padded, dtype=np.uint8)
    h, w = arr.shape[:2]
    hi = arr.max(axis=2).astype(np.int16)
    lo = arr.min(axis=2).astype(np.int16)
    if adaptive_background is not None and adaptive_background["path"] == "adaptive":
        reference = np.array(adaptive_background["bg_color"], dtype=np.int16)
        tolerance = int(adaptive_background["tolerance"])
        distance = np.max(np.abs(arr.astype(np.int16) - reference), axis=2)
        white = distance <= tolerance
        content = ~white
        edge_ring = (
            white
            & (distance > 0)
            & (_morph_dilate(content.astype(np.uint8) * 255, np.ones((3, 3), dtype=np.uint8)) > 0)
        )
    else:
        white = (lo >= white_threshold) & ((hi - lo) <= color_tolerance)
        edge_ring = None
    nbrs = _neighbors(int(settings["connectivity"]))
    bg = _border_flood_fill(white, nbrs)

    # ``ink_foreground`` is the pixel evidence: what the source bitmap actually
    # paints.  ``grouping_mask`` is the assumption layer built on top of it.
    ink_foreground = ~bg
    grouping_mask = ink_foreground
    stage_timing_ms["foreground"] = _elapsed_ms(foreground_started)

    components_started = time.perf_counter()
    candidates: list[dict[str, Any]] = []
    residual: list[dict[str, Any]] = []
    fine_grained_meta: dict[str, Any] | None = None
    binding_report: dict[str, Any] | None = None
    if fine_grained:
        # P1 detector: seed components from strictly non-white content plus a
        # bounded two-threshold diffusion.  There is no morphological closing
        # at all here, so the grouping layer stays identical to the ink
        # evidence and separable islands are never fused.
        candidates, residual, source_foreground, fine_grained_meta = _detect_fine_grained_components(
            white, lo, bg, nbrs, border, ow, oh, settings,
            exclude_background_from_pale=(
                adaptive_background is not None and adaptive_background["path"] == "adaptive"
            ),
            edge_ring_support=edge_ring,
        )
        stage_timing_ms["morphology"] = 0.0
        _assign_element_ids(candidates, residual)
        if layout_boxes is not None and fine_grained_meta is not None:
            # P1 invariant: a center-in-box merge must not undo seed-component
            # ownership. DocLayout boxes stay available as evidence (logged in
            # the payload) while the fine-grained components are preserved.
            fine_grained_meta["fine_grained"]["layout_binding_skipped"] = True
    else:
        # Morphological closing: dilate then erode to bridge small gaps (<=
        # closing_radius pixels) caused by hand-drawn stroke breaks.  This merges
        # fragmented strokes of the same element BEFORE connected-component
        # detection, drastically reducing the number of fragments.  The bridged
        # pixels are connectivity only: they are reported as ``bridge_pixel_count``
        # and never become content in a saved Mask.
        morphology_started = time.perf_counter()
        closing_radius = int(settings.get("closing_radius", 6))
        if closing_radius > 0:
            fg_uint8 = ink_foreground.astype(np.uint8) * 255
            kernel_size = closing_radius * 2 + 1
            kernel = np.ones((kernel_size, kernel_size), dtype=np.uint8)
            # dilation: bridge gaps; erosion: restore original size
            dilated = _morph_dilate(fg_uint8, kernel)
            closed = _morph_erode(dilated, kernel)
            grouping_mask = closed > 0
        if not _bool(settings.get("pixel_evidence_separation"), True):
            # Rollback switch: the v3 detector let the closing result overwrite the
            # ink evidence, so bridged gap pixels were saved as Mask content.
            ink_foreground = grouping_mask
        stage_timing_ms["morphology"] = _elapsed_ms(morphology_started)

        source_foreground = (
            ink_foreground[border:border + oh, border:border + ow] if border else ink_foreground
        )
        visited = np.zeros((h, w), dtype=bool)
        q: deque[tuple[int, int]] = deque()
        ys, xs = np.nonzero(grouping_mask)
        # Binding v2 owns ink at the atomic level, so the connected islands inside a
        # closing group are only recovered when layout boxes are actually present.
        recover_atoms = bool(
            layout_boxes
            and _bool(settings.get("pixel_evidence_separation"), True)
            and _bool(settings.get("layout_binding_v2"), True)
        )
        groups: list[dict[str, Any]] = []
        padding = int(settings["component_padding_px"])
        atom_seq = 0
        for sx, sy in zip(xs.tolist(), ys.tolist()):
            if visited[sy, sx] or not grouping_mask[sy, sx]:
                continue
            q.clear()
            q.append((sx, sy))
            visited[sy, sx] = True
            coords: list[tuple[int, int]] = []
            while q:
                x, y = q.popleft()
                coords.append((x, y))
                for dx, dy in nbrs:
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h and grouping_mask[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        q.append((nx, ny))
            # Projection splitting: if this connected component is oversized
            # (bridged by morphological closing), split it at projection valleys.
            canvas_area = ow * oh
            segments = _projection_split(coords, border, ow, oh, canvas_area)
            for seg_coords, raw in segments:
                if not seg_coords:
                    continue
                ink_coords = [(x, y) for x, y in seg_coords if ink_foreground[y, x]]
                if not ink_coords:
                    continue
                sx = [c[0] for c in seg_coords]
                sy = [c[1] for c in seg_coords]
                x1 = raw["x"]; y1 = raw["y"]
                x2 = x1 + raw["w"]; y2 = y1 + raw["h"]
                if x2 <= x1 or y2 <= y1:
                    continue
                box = _pad_box(raw, ow, oh, int(settings["component_padding_px"]))
                cx, cy = box["x"] + box["w"] / 2, box["y"] + box["h"] / 2
                source_runs = _coords_to_row_runs(ink_coords, border, ow, oh)
                component_runs = _solidify_planar_component(source_runs, raw, len(ink_coords))
                component_runs = _protect_other_foreground(component_runs, source_runs, source_foreground)
                component = {
                    "element_id": "",
                    "bbox": box,
                    "raw_bbox": raw,
                    "center": {"x": round(cx, 2), "y": round(cy, 2)},
                    "area": len(ink_coords),
                    "mask_pixel_count": sum(run[2] - run[1] for run in component_runs),
                    "position": _position(cx, cy, ow, oh),
                    "ocr_text": "",
                    # Exact ink evidence of this component, before the panel
                    # solidification and foreign-pixel protection steps.
                    "source_ink_rle": {
                        "encoding": "row_runs_v1",
                        "width": ow,
                        "height": oh,
                        "runs": source_runs,
                    },
                    "source_ink_pixel_count": len(ink_coords),
                    "grouping_pixel_count": len(seg_coords),
                    "bridge_pixel_count": len(seg_coords) - len(ink_coords),
                    "mask_rle": {
                        "encoding": "row_runs_v1",
                        "width": ow,
                        "height": oh,
                        "runs": component_runs,
                    },
                }
                atoms: list[dict[str, Any]] = []
                if recover_atoms:
                    for atom_runs in _connected_sets(ink_coords, nbrs):
                        atom_seq += 1
                        atoms.append(
                            _build_atom(atom_runs, border, ow, oh, atom_seq, padding)
                        )
                    component["atomic_component_ids"] = [atom["element_id"] for atom in atoms]
                groups.append({"component": component, "atoms": atoms})
        candidates = [
            group["component"]
            for group in groups
            if int(group["component"]["area"]) >= int(settings["min_element_area"])
        ]
        residual = [
            group["component"]
            for group in groups
            if int(group["component"]["area"]) < int(settings["min_element_area"])
        ]
        candidates.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
        residual.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
        atoms = [atom for group in groups for atom in group["atoms"]]
        if layout_boxes is not None and atoms:
            # Binding v2: a box owns atomic ink, never a traversal-order claim.
            candidates, residual, binding_report = _finalize_binding_v2(
                groups, atoms, layout_boxes, ow, oh, settings, source_foreground
            )
            candidates.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
            residual.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
            _assign_element_ids(candidates, residual)
        else:
            _assign_element_ids(candidates, residual)
            if layout_boxes is not None:
                # Rollback path: the v1 merge consumes components in box order.
                candidates, residual = _apply_layout_binding(
                    candidates, residual, layout_boxes, ow, oh, settings
                )

    all_components = candidates + residual
    exact_foreground = _merge_row_runs(all_components, ow, oh)
    stage_timing_ms["components"] = _elapsed_ms(components_started)
    grouping_region = (
        grouping_mask[border:border + oh, border:border + ow] if border else grouping_mask
    )
    payload = {
        "version": expected_version,
        "layout_fingerprint": layout_fingerprint,
        "cache_hit": False,
        "stage_timing_ms": stage_timing_ms,
        "layout_detection": _layout_detection_record(layout_boxes, layout_status),
        "layout_binding": binding_report,
        "slide_id": slide_dir.name,
        "source_sha256": source_sha256,
        "detection_settings_fingerprint": settings_fingerprint,
        "detection_settings": detection_settings,
        "canvas": {"width": ow, "height": oh},
        "elements": candidates,
        "residual_elements": residual,
        # ``source_foreground_pixel_count`` is true ink; ``grouping_pixel_count``
        # is the closing hypothesis that only decides which ink may share a Mask.
        "source_foreground_pixel_count": int(np.count_nonzero(source_foreground)),
        "grouping_pixel_count": int(np.count_nonzero(grouping_region)),
        "pixel_evidence_separation": _bool(
            settings.get("pixel_evidence_separation"), True
        ),
        "foreground_pixel_count": _rle_pixel_count(exact_foreground),
    }
    if adaptive_background is not None:
        payload["adaptive_background"] = adaptive_background
    from mask_background_guard import evaluate_background_guard

    background_guard = evaluate_background_guard(
        exact_foreground, ow, oh, payload["foreground_pixel_count"],
        adaptive_background,
    )
    payload["background_guard"] = background_guard
    if fine_grained_meta is not None:
        id_map = fine_grained_meta.pop("_component_id_map", {})
        for merge_groups in fine_grained_meta["fine_grained"]["merge_candidates"].values():
            for group in merge_groups:
                group["element_ids"] = [
                    str(id_map[comp_id]["element_id"])
                    for comp_id in group["component_ids"]
                    if comp_id in id_map
                ]
            merge_groups.sort(key=lambda group: group["element_ids"][0] if group["element_ids"] else "")
        payload.update(fine_grained_meta)
    _write_json(out_dir / "auto_elements.json", payload)
    return payload


def _projection_split(
    coords: list[tuple[int, int]],
    border: int,
    ow: int,
    oh: int,
    canvas_area: int,
) -> list[tuple[list[tuple[int, int]], dict[str, int]]]:
    """Split an oversized connected component via projection valleys.

    Returns a list of (coords, raw_bbox) pairs. If no split is needed,
    returns a single-element list with the original component.
    """
    if not coords:
        return []
    px = [c[0] for c in coords]
    py = [c[1] for c in coords]
    x_min, x_max = min(px), max(px)
    y_min, y_max = min(py), max(py)
    w = x_max - x_min + 1
    h = y_max - y_min + 1
    bbox_area = w * h

    # Only split if the component is very large (>15% of canvas) AND
    # has a wide aspect ratio (w > 2*h or h > 2*w), indicating a
    # multi-module row/column that was bridged by morphological closing.
    if bbox_area < canvas_area * 0.15:
        return [(coords, {"x": max(0, x_min - border), "y": max(0, y_min - border),
                          "w": min(ow, x_max + 1 - x_min), "h": min(oh, y_max + 1 - y_min)})]

    # Determine split direction: horizontal if wider than tall, vertical if taller
    split_horizontal = w > h * 1.5
    split_vertical = h > w * 1.5
    if not split_horizontal and not split_vertical:
        # Roughly square — try horizontal first if slightly wider
        split_horizontal = w >= h

    def find_valleys(projection: np.ndarray, length: int) -> list[int]:
        """Find valley points in a 1D projection curve.

        A valley is a local minimum where the projection drops below
        25% of the median peak height, with width >= 3 pixels.
        """
        if length < 20:
            return []
        # Smooth with a simple moving average (window=3)
        smoothed = np.convolve(projection, np.ones(3) / 3, mode="same")
        # Find peak height threshold
        peak_median = float(np.median(smoothed[smoothed > 0])) if np.any(smoothed > 0) else 0.0
        if peak_median < 1:
            return []
        threshold = peak_median * 0.25
        valleys: list[int] = []
        in_valley = False
        valley_start = 0
        for i in range(length):
            if smoothed[i] <= threshold:
                if not in_valley:
                    in_valley = True
                    valley_start = i
            else:
                if in_valley:
                    valley_end = i - 1
                    valley_width = valley_end - valley_start + 1
                    if valley_width >= 3:
                        valleys.append((valley_start + valley_end) // 2)
                    in_valley = False
        return valleys

    if split_horizontal:
        # X-axis projection: count pixels per column
        col_counts = np.zeros(w, dtype=np.int32)
        for cx in px:
            col_counts[cx - x_min] += 1
        valleys = find_valleys(col_counts, w)
        if len(valleys) < 1:
            return [(coords, {"x": max(0, x_min - border), "y": max(0, y_min - border),
                              "w": min(ow, x_max + 1 - x_min), "h": min(oh, y_max + 1 - y_min)})]
        # Split at valley points
        cut_x_positions = [x_min + v for v in valleys]
        cut_x_positions.append(x_max + 1)
        prev = x_min
        segments: list[tuple[list[tuple[int, int]], dict[str, int]]] = []
        for cut_x in cut_x_positions:
            seg_coords = [(cx, cy) for cx, cy in coords if prev <= cx < cut_x]
            if seg_coords:
                sx_min = min(c[0] for c in seg_coords)
                sy_min = min(c[1] for c in seg_coords)
                sx_max = max(c[0] for c in seg_coords)
                sy_max = max(c[1] for c in seg_coords)
                raw = {"x": max(0, sx_min - border), "y": max(0, sy_min - border),
                       "w": min(ow, sx_max + 1 - sx_min), "h": min(oh, sy_max + 1 - sy_min)}
                segments.append((seg_coords, raw))
            prev = cut_x
        if len(segments) >= 2:
            return segments
    elif split_vertical:
        # Y-axis projection: count pixels per row
        row_counts = np.zeros(h, dtype=np.int32)
        for cy in py:
            row_counts[cy - y_min] += 1
        valleys = find_valleys(row_counts, h)
        if len(valleys) < 1:
            return [(coords, {"x": max(0, x_min - border), "y": max(0, y_min - border),
                              "w": min(ow, x_max + 1 - x_min), "h": min(oh, y_max + 1 - y_min)})]
        cut_y_positions = [y_min + v for v in valleys]
        cut_y_positions.append(y_max + 1)
        prev = y_min
        segments: list[tuple[list[tuple[int, int]], dict[str, int]]] = []
        for cut_y in cut_y_positions:
            seg_coords = [(cx, cy) for cx, cy in coords if prev <= cy < cut_y]
            if seg_coords:
                sx_min = min(c[0] for c in seg_coords)
                sy_min = min(c[1] for c in seg_coords)
                sx_max = max(c[0] for c in seg_coords)
                sy_max = max(c[1] for c in seg_coords)
                raw = {"x": max(0, sx_min - border), "y": max(0, sy_min - border),
                       "w": min(ow, sx_max + 1 - sx_min), "h": min(oh, sy_max + 1 - sy_min)}
                segments.append((seg_coords, raw))
            prev = cut_y
        if len(segments) >= 2:
            return segments

    return [(coords, {"x": max(0, x_min - border), "y": max(0, y_min - border),
                      "w": min(ow, x_max + 1 - x_min), "h": min(oh, y_max + 1 - y_min)})]





def _apply_layout_binding(
    candidates: list[dict[str, Any]],
    residual: list[dict[str, Any]],
    layout_boxes: list[dict[str, Any]] | None,
    width: int,
    height: int,
    settings: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把 flood-fill 组件按 DocLayout 候选框聚合成语义元素。

    同一候选框内的组件（candidates 与 residual 均可被吸收）合并为一个
    layout 元素；聚合后面积小于 min_element_area 时保留原组件不合并。
    未命中任何候选框的组件保持独立，candidates / residual 身份不丢失。
    """
    if not layout_boxes:
        return candidates, residual

    candidate_ids = {id(comp) for comp in candidates}
    all_components = list(candidates) + list(residual)
    used: set[int] = set()
    merged: list[dict[str, Any]] = []
    min_element_area = int(settings.get("min_element_area", 120))

    for box_info in layout_boxes:
        box = box_info.get("box") if isinstance(box_info.get("box"), dict) else {}
        bx = float(box.get("x", 0))
        by = float(box.get("y", 0))
        bx2 = bx + float(box.get("w", 0))
        by2 = by + float(box.get("h", 0))
        role = str(box_info.get("role") or "text")
        confidence = float(box_info.get("confidence", 0) or 0)
        class_id = int(box_info.get("class_id", -1))

        members: list[dict[str, Any]] = []
        for comp in all_components:
            if id(comp) in used:
                continue
            center = comp.get("center") if isinstance(comp.get("center"), dict) else {}
            cx = float(center.get("x", 0))
            cy = float(center.get("y", 0))
            if bx <= cx <= bx2 and by <= cy <= by2:
                members.append(comp)

        total_area = sum(int(member.get("area", 0) or 0) for member in members)
        if not members or total_area < min_element_area:
            continue

        member_ids = {id(member) for member in members}
        x1 = min(float(member["bbox"]["x"]) for member in members)
        y1 = min(float(member["bbox"]["y"]) for member in members)
        x2 = max(float(member["bbox"]["x"]) + float(member["bbox"]["w"]) for member in members)
        y2 = max(float(member["bbox"]["y"]) + float(member["bbox"]["h"]) for member in members)
        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0
        mask_rle = _merge_row_runs(members, width, height)

        merged.append({
            "element_id": f"el_layout_{len(merged) + 1:03d}",
            "bbox": {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1},
            "raw_bbox": {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1},
            "center": {"x": round(cx, 2), "y": round(cy, 2)},
            "area": total_area,
            "mask_pixel_count": _rle_pixel_count(mask_rle),
            "position": _position(cx, cy, width, height),
            "ocr_text": "",
            "mask_rle": mask_rle,
            "detection_source": "doclayout",
            "layout_role": role,
            "layout_class_id": class_id,
            "layout_confidence": confidence,
            "layout_member_count": len(members),
        })
        used.update(member_ids)

    new_candidates = merged
    new_residual: list[dict[str, Any]] = []
    for comp in all_components:
        if id(comp) in used:
            continue
        if id(comp) in candidate_ids:
            new_candidates.append(comp)
        else:
            new_residual.append(comp)
    new_candidates.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
    new_residual.sort(key=lambda e: (e["bbox"]["y"], e["bbox"]["x"]))
    return new_candidates, new_residual

def _layout_fingerprint(layout_boxes: list[dict[str, Any]] | None) -> str:
    """生成 DocLayout 候选框的稳定指纹，用于缓存区分（无布局框返回空串）。

    行序与模型输出顺序无关：同一组版面框无论以什么顺序返回都是同一份输入，
    否则仅仅换序就会击穿缓存。
    """
    if not layout_boxes:
        return ""
    try:
        rows = []
        for box in layout_boxes:
            b = box.get("box") if isinstance(box.get("box"), dict) else {}
            rows.append(
                "{r}|{c}|{x}|{y}|{w}|{h}".format(
                    r=str(box.get("role") or ""),
                    c=round(float(box.get("confidence", 0) or 0), 4),
                    x=int(b.get("x", 0)), y=int(b.get("y", 0)),
                    w=int(b.get("w", 0)), h=int(b.get("h", 0)),
                )
            )
        return hashlib.sha256(
            json.dumps(sorted(rows), separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    except Exception:
        return ""
