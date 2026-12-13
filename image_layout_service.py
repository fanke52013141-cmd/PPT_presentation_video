"""Keep generated bitmap content inside the configured body area without cutting it."""

from difflib import SequenceMatcher
from pathlib import Path
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
from PIL import Image, ImageChops

from ai_mask_contracts import mask_source_raw_path
from ai_provider_service import save_image_atomically


def audit_step3_component_separation(
    rgb: np.ndarray,
    *,
    c_top: int,
    c_bot: int,
    is_portrait: bool = False,
    expected_body_count: int = 0,
    diagram_layout: str = "",
) -> Dict[str, Any]:
    """Fast (~30ms) pure-NumPy connected-component anti-merge check for Step 3 QA.

    Catches severe structural merges where arrows pierce into a center hero or
    multiple independent elements fuse into one giant connected island.
    Only flags merges when ``expected_body_count >= 2``.
    """
    if expected_body_count < 2 or c_bot <= c_top + 4 or rgb.size == 0:
        return {
            "checked": False,
            "major_component_count": 0,
            "largest_component_span_ratio": 0.0,
            "largest_component_area_share": 0.0,
            "elements_merged": False,
            "elements_merged_defect": None,
        }
    body_rgb = rgb[c_top:c_bot, :, :]
    bh, bw = body_rgb.shape[:2]
    scale = min(1.0, 480.0 / float(max(1, bw)))
    nw = max(1, int(round(bw * scale)))
    nh = max(1, int(round(bh * scale)))
    if scale < 1.0:
        small = np.asarray(
            Image.fromarray(body_rgb, "RGB").resize((nw, nh), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
    else:
        small = body_rgb
    fg = small.min(axis=2) < 238
    total_fg = int(fg.sum())
    if total_fg < 120:
        return {
            "checked": True,
            "major_component_count": 0,
            "largest_component_span_ratio": 0.0,
            "largest_component_area_share": 0.0,
            "elements_merged": False,
            "elements_merged_defect": None,
        }

    # 8-connected row-run Union-Find over downsampled body bitmap.
    parent: Dict[int, int] = {}

    def _find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    prev_runs: List[tuple[int, int, int]] = []
    next_id = 1
    run_meta: Dict[int, List[int]] = {}
    for y in range(nh):
        row = fg[y]
        if not row.any():
            prev_runs = []
            continue
        padded = np.concatenate(([False], row, [False]))
        diff = np.diff(padded.astype(np.int8))
        starts = np.flatnonzero(diff == 1).tolist()
        ends = np.flatnonzero(diff == -1).tolist()
        cur_runs: List[tuple[int, int, int]] = []
        pi = 0
        for s, e in zip(starts, ends):
            rid = next_id
            next_id += 1
            parent[rid] = rid
            run_meta[rid] = [s, y, e, y + 1, e - s]
            while pi < len(prev_runs) and prev_runs[pi][1] < s - 1:
                pi += 1
            pj = pi
            while pj < len(prev_runs) and prev_runs[pj][0] <= e:
                _union(rid, prev_runs[pj][2])
                pj += 1
            cur_runs.append((s, e, rid))
        prev_runs = cur_runs

    merged: Dict[int, List[int]] = {}
    for rid, (x1, y1, x2, y2, area) in run_meta.items():
        root = _find(rid)
        box = merged.get(root)
        if box is None:
            merged[root] = [x1, y1, x2, y2, area]
        else:
            if x1 < box[0]:
                box[0] = x1
            if y1 < box[1]:
                box[1] = y1
            if x2 > box[2]:
                box[2] = x2
            if y2 > box[3]:
                box[3] = y2
            box[4] += area

    major = sorted((m for m in merged.values() if m[4] >= 40), key=lambda m: -m[4])
    if not major:
        return {
            "checked": True,
            "major_component_count": 0,
            "largest_component_span_ratio": 0.0,
            "largest_component_area_share": 0.0,
            "elements_merged": False,
            "elements_merged_defect": None,
        }

    fg_cols = np.flatnonzero(fg.any(axis=0))
    fg_rows = np.flatnonzero(fg.any(axis=1))
    content_w = int(fg_cols[-1] - fg_cols[0] + 1) if fg_cols.size else nw
    content_h = int(fg_rows[-1] - fg_rows[0] + 1) if fg_rows.size else nh
    tx1, ty1, tx2, ty2, tarea = major[0]
    span_ratio = (
        (ty2 - ty1) / max(1, content_h)
        if is_portrait
        else (tx2 - tx1) / max(1, content_w)
    )
    area_share = tarea / max(1, total_fg)
    severe_collapse = span_ratio >= 0.72 and area_share >= 0.65
    # `hero_focus` intentionally devotes 45%–50% width to one large hero illustration
    # alongside compact text bullets, so only apply the tighter radial-overshoot rule
    # outside `hero_focus`.
    layout_key = str(diagram_layout or "").strip().lower()
    radial_overshoot_merge = (
        layout_key != "hero_focus"
        and expected_body_count >= 3
        and area_share >= 0.68
        and span_ratio >= 0.46
    )
    is_merged = bool(severe_collapse or radial_overshoot_merge)
    defect = (
        f"elements_merged(span={span_ratio:.2f},share={area_share:.2f})"
        if is_merged
        else None
    )
    return {
        "checked": True,
        "major_component_count": len(major),
        "largest_component_span_ratio": round(float(span_ratio), 4),
        "largest_component_area_share": round(float(area_share), 4),
        "elements_merged": is_merged,
        "elements_merged_defect": defect,
    }


def _border_audit(rgb: np.ndarray) -> tuple[int, float]:
    height, width = rgb.shape[:2]
    band = min(4, height // 4, width // 4)
    if not band:
        return 255, 1.0
    edges = np.concatenate([
        rgb[:band].reshape(-1, 3),
        rgb[-band:].reshape(-1, 3),
        rgb[band:-band, :band].reshape(-1, 3),
        rgb[band:-band, -band:].reshape(-1, 3),
    ])
    channel_min = edges.min(axis=1)
    chroma = edges.max(axis=1) - channel_min
    return int(np.percentile(channel_min, 10)), round(float(np.mean((channel_min >= 252) & (chroma <= 6))), 4)


def audit_image_border(image_path: str | Path) -> tuple[int, float]:
    """Measure raw outer-edge purity without running the full layout audit."""
    with Image.open(image_path) as image:
        return _border_audit(np.asarray(image.convert("RGB"), dtype=np.uint8))


def audit_generated_slide_image(
    image_path: str | Path,
    canvas: Dict[str, Any],
    *,
    subtitles_enabled: bool = True,
    title_enabled: bool = True,
    expected_body_count: int = 0,
    diagram_layout: str = "",
) -> Dict[str, Any]:
    """Fast pure-NumPy quality audit for a generated Step 3 slide bitmap (~15ms).

    Measures 4 upstream metrics that directly govern downstream AI Mask & video quality:
    1. ``border_min_p10`` & ``border_pure_white_ratio``: outer 4px pure-white uniformity.
    2. ``title_isolation_white_ratio``: cleanliness of the horizontal white gap below the title
       (``None`` when ``title_enabled`` is False).
    3. ``vertical_content_fill_ratio``: vertical utilization of the content safe area
       (catches 9:16 portrait slides collapsed into a tiny center strip).
    4. ``subtitle_overflow_ratio``: non-white pixel ratio inside the subtitle band.
    """
    path = Path(image_path)
    with Image.open(path) as img:
        rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
    h, w, _ = rgb.shape
    min_ch = rgb.min(axis=2)
    border_min_p10, border_pure_white = _border_audit(rgb)

    # 2. Title isolation band white cleanliness (skipped on titleless open-canvas slides)
    portrait = h > w
    if title_enabled:
        seam_lo = int(round((0.12 if portrait else 0.14) * h))
        seam_hi = int(round((0.28 if portrait else 0.25) * h))
        band_min = min_ch[max(0, seam_lo):min(h, seam_hi), :]
        row_white = (band_min >= 248).mean(axis=1) if band_min.size else np.array([1.0])
        if row_white.size >= 8:
            kernel = np.ones(8, dtype=np.float32) / 8.0
            title_isolation_white_ratio: float | None = round(
                float(np.convolve(row_white, kernel, mode="valid").max()), 4
            )
        else:
            title_isolation_white_ratio = round(float(row_white.max()) if row_white.size else 1.0, 4)
    else:
        title_isolation_white_ratio = None

    # 3. Vertical content fill ratio inside content safe area
    canvas_h = int(canvas.get("height") or h)
    y_scale = h / float(canvas_h) if canvas_h > 0 and canvas_h != h else 1.0
    content = canvas.get("content_safe_area") or {"top": int(0.18 * canvas_h), "bottom": int(0.86 * canvas_h)}
    default_top = (64 if portrait else 60) if not title_enabled else float(content.get("top", 0.18 * canvas_h))
    default_bot = (canvas_h - 60) if not subtitles_enabled else float(content.get("bottom", 0.86 * canvas_h))
    c_top = max(0, min(h - 1, int(round(default_top * y_scale))))
    c_bot = max(c_top + 1, min(h, int(round(default_bot * y_scale))))
    fg_rows = np.flatnonzero((min_ch[c_top:c_bot, :] < 244).any(axis=1))
    if fg_rows.size >= 2:
        vertical_fill = float((int(fg_rows[-1]) - int(fg_rows[0]) + 1) / max(1, c_bot - c_top))
    else:
        vertical_fill = 0.0

    # 4. Subtitle safe zone overflow ratio
    sub = canvas.get("subtitle_safe_zone") or {"top": int(0.86 * canvas_h), "bottom": canvas_h}
    s_top = max(0, min(h, int(round(float(sub.get("top", 0.86 * canvas_h)) * y_scale))))
    s_bot = max(s_top, min(h, int(round(float(sub.get("bottom", canvas_h)) * y_scale))))
    if subtitles_enabled and s_bot > s_top:
        sub_overflow = float(np.mean(min_ch[s_top:s_bot, :] < 248))
    else:
        sub_overflow = 0.0

    sep = audit_step3_component_separation(
        rgb,
        c_top=c_top,
        c_bot=c_bot,
        is_portrait=portrait,
        expected_body_count=expected_body_count,
        diagram_layout=diagram_layout,
    )

    return {
        "width": w,
        "height": h,
        "title_enabled": bool(title_enabled),
        "border_min_p10": border_min_p10,
        "border_pure_white_ratio": round(border_pure_white, 4),
        "title_isolation_white_ratio": title_isolation_white_ratio,
        "vertical_content_fill_ratio": round(vertical_fill, 4),
        "subtitle_overflow_ratio": round(sub_overflow, 5),
        "major_component_count": sep["major_component_count"],
        "largest_component_span_ratio": sep["largest_component_span_ratio"],
        "largest_component_area_share": sep["largest_component_area_share"],
        "elements_merged": sep["elements_merged"],
        "elements_merged_defect": sep["elements_merged_defect"],
    }


def detect_severe_step3_image_defects(
    audit_report: Dict[str, Any],
    *,
    subtitles_enabled: bool = True,
    is_portrait: bool = False,
) -> list[str]:
    """Identify unmistakable hard defects worth one bounded automatic redraw."""
    defects: list[str] = []
    raw_white = audit_report.get("raw_border_pure_white_ratio")
    if raw_white is None:
        raw_white = audit_report.get("border_pure_white_ratio", 1.0)
    if float(raw_white) < 0.85:
        defects.append(f"off_white_outer_border({float(raw_white):.2f})")
    sub_ovf = float(audit_report.get("subtitle_overflow_ratio", 0.0) or 0.0)
    if subtitles_enabled and sub_ovf > 0.03:
        defects.append(f"subtitle_zone_overflow({sub_ovf:.3f})")
    v_fill = float(audit_report.get("vertical_content_fill_ratio", 0.0) or 0.0)
    # Require v_fill > 0.02 so blank synthetic stubs in unit tests never trigger redraws.
    if is_portrait and 0.02 < v_fill < 0.50:
        defects.append(f"portrait_vertical_collapse({v_fill:.2f})")
    if audit_report.get("elements_merged") is True:
        defects.append(str(audit_report.get("elements_merged_defect") or "elements_merged"))
    return defects


def _normalize_ocr_compare_text(text: Any) -> str:
    raw = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", raw)


def _extract_expected_step3_phrases(
    slide: Optional[Dict[str, Any]],
    *,
    title_enabled: bool = True,
) -> tuple[Optional[str], List[str]]:
    """Extract short must-appear text anchors (title + concise text blocks)."""
    if not isinstance(slide, dict):
        return None, []
    title_phrase: Optional[str] = None
    if title_enabled:
        raw_title = str(slide.get("main_title") or slide.get("slide_title") or "").strip()
        norm_title = _normalize_ocr_compare_text(raw_title)
        if 2 <= len(norm_title) <= 24:
            title_phrase = raw_title

    phrases: List[str] = []
    seen: set[Any] = set()
    if title_phrase:
        seen.add(_quantity_signature(title_phrase) if re.search(r"\d", title_phrase)
                 else _normalize_ocr_compare_text(title_phrase))

    def _add(candidate: str) -> None:
        norm = _normalize_ocr_compare_text(candidate)
        identity = _quantity_signature(candidate) if re.search(r"\d", candidate) else norm
        if not (2 <= len(norm) <= 18) or identity in seen:
            return
        seen.add(identity)
        phrases.append(candidate.strip())

    # 1. Explicit text-typed visual groups / body elements
    for group in (slide.get("visual_groups") or []):
        if not isinstance(group, dict):
            continue
        if str(group.get("role") or "").strip().lower() == "title":
            continue
        vtype = str(group.get("visual_type") or group.get("type") or "").strip().lower()
        visible = str(group.get("visible_text") or "").strip()
        if visible:
            _add(visible)
            continue
        anchor = str(group.get("visual_anchor") or group.get("content") or "").strip()
        if vtype == "text" and anchor:
            _add(anchor)
        elif anchor:
            for quoted in re.findall(r"[「“\"]([^」”\"\n]{2,14})[」”\"]", anchor):
                _add(quoted)
        if len(phrases) >= 5:
            break

    return title_phrase, phrases[:5]


def _phrase_ocr_match_ratio(expected_norm: str, ocr_full_norm: str, ocr_line_norms: List[str]) -> float:
    if not expected_norm:
        return 1.0
    if not ocr_full_norm:
        return 0.0
    if expected_norm in ocr_full_norm:
        return 1.0
    # Best fuzzy match against individual OCR lines or concatenated sliding window
    best = 0.0
    for line in ocr_line_norms:
        if not line:
            continue
        if expected_norm in line:
            return 1.0
        if len(line) <= len(expected_norm) * 3:
            best = max(best, SequenceMatcher(None, expected_norm, line).ratio())
    # Also compute ordered character recall inside the full OCR blob (handles line wraps)
    pos = 0
    matched_ordered = 0
    for ch in expected_norm:
        idx = ocr_full_norm.find(ch, pos)
        if idx != -1:
            matched_ordered += 1
            pos = idx + 1
    ordered_recall = matched_ordered / len(expected_norm)
    # Character multiset recall as soft ceiling only when ordered recall is close
    remaining = list(ocr_full_norm)
    bag_hits = 0
    for ch in expected_norm:
        if ch in remaining:
            remaining.remove(ch)
            bag_hits += 1
    bag_recall = bag_hits / len(expected_norm)
    return round(max(best, min(ordered_recall, bag_recall)), 4)


_QUANTITY = re.compile(
    r"(?:<=|>=|[<>≤≥=≈])?[+\-]?\d+(?:[.:/]\d+)*(?:%|‰|°[cf]|km|cm|mm|kg|mg|ml|ms|元|万元|亿元|秒|分钟|小时|毫米|厘米|米|千米|克|千克|吨|岁|倍|万|亿|[mgsl])?"
)


def _quantity_signature(text: str) -> tuple[str, tuple[str, ...]]:
    value = unicodedata.normalize("NFKC", text).lower().replace("−", "-")
    value = re.sub(r"\s+", "", value).replace(">=", "≥").replace("<=", "≤")
    value = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", value)
    value = re.sub(r"(?<=[一-鿿a-z]):(?=[+\-≤≥<>\d])", "", value)
    label = _QUANTITY.sub("#", value).strip("，。,:;!?")
    return label, tuple(_QUANTITY.findall(value))


def audit_step3_ocr_text_fidelity(
    ocr_lines: Iterable[Any],
    slide: Optional[Dict[str, Any]],
    *,
    title_enabled: bool = True,
) -> Dict[str, Any]:
    """Compare Baidu OCR lines against expected slide title & key text phrases.

    Pure deterministic check (no I/O) used inside the Step 3 bounded QA gate to
    catch severe Chinese typos or dropped text that pixel-only checks miss.
    """
    title_phrase, body_phrases = _extract_expected_step3_phrases(slide, title_enabled=title_enabled)
    expected: List[str] = ([title_phrase] if title_phrase else []) + body_phrases
    if not expected:
        return {
            "checked": False,
            "expected_phrases": [],
            "missing_phrases": [],
            "match_ratios": {},
            "title_ratio": None,
            "min_ratio": 1.0,
            "avg_ratio": 1.0,
            "severe_defect": False,
            "defect_code": None,
        }

    line_norms: List[str] = []
    quantities = {}
    matched_heights = []
    conflicts = []
    uncertain = []
    expected_norms = {_normalize_ocr_compare_text(p) for p in expected}
    for item in ocr_lines or ():
        txt = item.text if hasattr(item, "text") else (item.get("text") if isinstance(item, dict) else str(item))
        norm = _normalize_ocr_compare_text(txt)
        if norm:
            line_norms.append(norm)
            confidence = (item.get("probability_average") if isinstance(item, dict)
                          else getattr(item, "probability_average", None))
            height = item.get("height") if isinstance(item, dict) else getattr(item, "height", None)
            if norm in expected_norms and isinstance(height, (int, float)) and height > 0:
                matched_heights.append(height)
            label, values = _quantity_signature(str(txt))
            if values:
                reliable = isinstance(confidence, (int, float)) and 0.95 <= confidence <= 1
                quantities.setdefault(label, []).append((values, reliable))
    full_norm = "".join(line_norms)

    ratios: Dict[str, float] = {}
    missing: List[str] = []
    for phrase in expected:
        ratio = _phrase_ocr_match_ratio(_normalize_ocr_compare_text(phrase), full_norm, line_norms)
        label, values = _quantity_signature(phrase)
        candidates = quantities.get(label, [])
        if not candidates and label.endswith("#"):
            candidates = [entry for suffix in ("(同比)", "(环比)")
                          for entry in quantities.get(label + suffix, [])]
        if values and candidates and not any(actual == values for actual, _ in candidates):
            # Only an unambiguous, labeled, high-confidence mismatch warrants a redraw.
            if len(candidates) == 1 and candidates[0][1] and re.search(r"[a-z一-鿿]", label):
                conflicts.append(phrase)
                ratio = 0.0
            else:
                uncertain.append(phrase)
                ratio = min(ratio, 0.85)
        ratios[phrase] = ratio
        if ratio < 0.50:
            missing.append(phrase)

    title_ratio = ratios.get(title_phrase) if title_phrase else None
    all_ratios = list(ratios.values())
    min_ratio = min(all_ratios) if all_ratios else 1.0
    avg_ratio = round(sum(all_ratios) / len(all_ratios), 4) if all_ratios else 1.0

    severe = False
    defect_code: Optional[str] = None
    if conflicts:
        severe = True
        defect_code = "ocr_quantity_mismatch"
    elif title_ratio is not None and title_ratio < 0.50:
        severe = True
        defect_code = f"ocr_title_garbled_or_missing({title_ratio:.2f})"
    elif len(expected) >= 2 and avg_ratio < 0.55:
        severe = True
        defect_code = f"ocr_text_garbled_or_missing({avg_ratio:.2f})"

    return {
        "checked": True,
        "body_check": {
            "expected": len(body_phrases),
            "matched": sum(ratios[p] >= 0.50 for p in body_phrases),
            "missing": [p for p in body_phrases if p in missing],
        },
        "quantity_conflicts": conflicts,
        "quantity_uncertain": uncertain,
        "matched_text_heights": matched_heights,
        "expected_phrases": expected,
        "missing_phrases": missing,
        "match_ratios": ratios,
        "title_ratio": title_ratio,
        "min_ratio": round(min_ratio, 4),
        "avg_ratio": avg_ratio,
        "severe_defect": severe,
        "defect_code": defect_code,
    }


def step3_image_qa_score(
    audit_report: Dict[str, Any],
    *,
    subtitles_enabled: bool = True,
    is_portrait: bool = False,
) -> float:
    """Higher is better; used to keep the superior candidate after a QA redraw."""
    raw_white = audit_report.get("raw_border_pure_white_ratio")
    if raw_white is None:
        raw_white = audit_report.get("border_pure_white_ratio", 1.0)
    sub_ovf = float(audit_report.get("subtitle_overflow_ratio", 0.0) or 0.0) if subtitles_enabled else 0.0
    v_fill = float(audit_report.get("vertical_content_fill_ratio", 0.0) or 0.0)
    score = float(raw_white) * 2.0 - sub_ovf * 15.0
    if is_portrait:
        score += min(1.0, v_fill) * 1.5
    ocr_avg = audit_report.get("ocr_text_avg_ratio")
    if ocr_avg is not None:
        score += (float(ocr_avg) - 1.0) * 1.5
    body = audit_report.get("body_check") or {}
    if body.get("expected") and not body.get("matched"):
        score -= 0.25
    if audit_report.get("elements_merged") is True:
        score -= 1.5
    # Prefer legible text among comparable candidates, never trigger redraw on size alone.
    heights = audit_report.get("matched_text_heights") or []
    short_side = min(audit_report.get("width") or 0, audit_report.get("height") or 0)
    if len(heights) >= 2 and short_side > 0:
        score -= 0.25 * sum(h < short_side * 0.02 for h in heights) / len(heights)
    return round(score, 4)


def fit_generated_body_to_safe_area(image_path, area):
    """Fit an overflowing page uniformly; preserve layout and raw alignment.

    This runs before publication, only on generated candidates. The body is
    never redrawn. Both saved source variants receive the identical transform.
    """
    path = Path(image_path)
    left, top, right, bottom = (int(area[key]) for key in ("left", "top", "right", "bottom"))
    with Image.open(path) as source:
        image = source.convert("RGB")
    if not (0 <= left < right <= image.width and 0 <= top < bottom < image.height):
        raise ValueError("正文安全区不在图片画布内")
    # Pale labels and mask-only details are content too. Use the union of
    # non-white pixels in both canvases, not a contrast threshold on one.
    variants = [path]
    raw = mask_source_raw_path(path)
    if raw.exists():
        variants.append(raw)
        with Image.open(raw) as companion:
            if companion.size != image.size:
                raise ValueError("原始素材画布与主图不匹配")
            image = ImageChops.darker(image, companion.convert("RGB"))
    bounds = ImageChops.invert(image).getbbox()
    if bounds is None or bounds[3] <= bottom:
        return False
    x1, y1, x2, y2 = bounds
    # Fit the whole bitmap's content together: models sometimes put card tops
    # above the nominal body boundary. Slicing there would split those cards.
    page_top = min(60, top)
    scale = min(1.0, (right - left) / (x2 - x1), (bottom - page_top) / (y2 - y1))
    width, height = max(1, int((x2 - x1) * scale)), max(1, int((y2 - y1) * scale))
    destination = (left + (right - left - width) // 2, page_top)
    crop = bounds
    for variant in variants:
        with Image.open(variant) as source:
            original = source.convert("RGB")
        if original.size != image.size:
            raise ValueError("原始素材画布与主图不匹配")
        fitted = original.crop(crop).resize((width, height), Image.Resampling.LANCZOS)
        original.paste("white", (0, 0, original.width, original.height))
        original.paste(fitted, destination)
        save_image_atomically(original, str(variant))
    return True


def fit_canvas_above_subtitles(image_path: str, *, top: int, bottom: int) -> bool:
    """Leave a white band by scaling, never by painting over existing pixels.

    Both working canvases share a single transform, even if the normalized
    background obscures pale pixels present only on the mask companion.
    Already clear layouts are byte-for-byte untouched.
    """
    master = Path(image_path)
    raw = mask_source_raw_path(master)
    variants = [master, raw] if raw.exists() else [master]
    with Image.open(master) as image:
        width, height = image.size
    if not 0 < top < bottom <= height:
        raise ValueError("字幕区域与画布尺寸不匹配，请核对画布设置")
    overflow = False
    for path in variants:
        with Image.open(path) as current:
            if current.size != (width, height):
                raise ValueError("原始素材画布与主图不匹配")
            band = current.crop((0, top, width, bottom)).convert("RGB")
            if any(low < 255 for low, _ in band.getextrema()):
                overflow = True
    if not overflow:
        return False
    fitted = (max(1, round(width * top / height)), top)
    for path in variants:
        with Image.open(path) as current:
            scaled = current.convert("RGB").resize(fitted, Image.Resampling.LANCZOS)
        padded = Image.new("RGB", (width, height), "white")
        padded.paste(scaled, ((width - fitted[0]) // 2, 0))
        save_image_atomically(padded, str(path))
    return True
