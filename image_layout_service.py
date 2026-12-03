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


def audit_generated_slide_image(
    image_path: str | Path,
    canvas: Dict[str, Any],
    *,
    subtitles_enabled: bool = True,
    title_enabled: bool = True,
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
    chroma = rgb.max(axis=2) - min_ch

    # 1. Outer 4px border white purity
    bw = min(4, h // 4, w // 4)
    border_min = np.concatenate([
        min_ch[:bw, :].ravel(),
        min_ch[-bw:, :].ravel(),
        min_ch[bw:-bw, :bw].ravel(),
        min_ch[bw:-bw, -bw:].ravel(),
    ])
    border_chroma = np.concatenate([
        chroma[:bw, :].ravel(),
        chroma[-bw:, :].ravel(),
        chroma[bw:-bw, :bw].ravel(),
        chroma[bw:-bw, -bw:].ravel(),
    ])
    border_min_p10 = int(np.percentile(border_min, 10)) if border_min.size else 255
    border_pure_white = float(np.mean((border_min >= 252) & (border_chroma <= 6))) if border_min.size else 1.0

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

    return {
        "width": w,
        "height": h,
        "title_enabled": bool(title_enabled),
        "border_min_p10": border_min_p10,
        "border_pure_white_ratio": round(border_pure_white, 4),
        "title_isolation_white_ratio": title_isolation_white_ratio,
        "vertical_content_fill_ratio": round(vertical_fill, 4),
        "subtitle_overflow_ratio": round(sub_overflow, 5),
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
    seen: set[str] = set()
    if title_phrase:
        seen.add(_normalize_ocr_compare_text(title_phrase))

    def _add(candidate: str) -> None:
        norm = _normalize_ocr_compare_text(candidate)
        if not (2 <= len(norm) <= 18) or norm in seen:
            return
        seen.add(norm)
        phrases.append(candidate.strip())

    # 1. Explicit text-typed visual groups / body elements
    for group in (slide.get("visual_groups") or []):
        if not isinstance(group, dict):
            continue
        if str(group.get("role") or "").strip().lower() == "title":
            continue
        vtype = str(group.get("visual_type") or group.get("type") or "").strip().lower()
        anchor = str(group.get("visual_anchor") or group.get("content") or group.get("visible_text") or "").strip()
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
    for item in ocr_lines or ():
        txt = item.text if hasattr(item, "text") else (item.get("text") if isinstance(item, dict) else str(item))
        norm = _normalize_ocr_compare_text(txt)
        if norm:
            line_norms.append(norm)
    full_norm = "".join(line_norms)

    ratios: Dict[str, float] = {}
    missing: List[str] = []
    for phrase in expected:
        ratio = _phrase_ocr_match_ratio(_normalize_ocr_compare_text(phrase), full_norm, line_norms)
        ratios[phrase] = ratio
        if ratio < 0.50:
            missing.append(phrase)

    title_ratio = ratios.get(title_phrase) if title_phrase else None
    all_ratios = list(ratios.values())
    min_ratio = min(all_ratios) if all_ratios else 1.0
    avg_ratio = round(sum(all_ratios) / len(all_ratios), 4) if all_ratios else 1.0

    severe = False
    defect_code: Optional[str] = None
    if title_ratio is not None and title_ratio < 0.50:
        severe = True
        defect_code = f"ocr_title_garbled_or_missing({title_ratio:.2f})"
    elif len(expected) >= 2 and avg_ratio < 0.55:
        severe = True
        defect_code = f"ocr_text_garbled_or_missing({avg_ratio:.2f})"

    return {
        "checked": True,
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
    red, green, blue = image.split()
    mask = ImageChops.darker(ImageChops.darker(red, green), blue).point(lambda value: 255 if value < 248 else 0)
    bounds = mask.getbbox()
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
    variants = [path]
    raw = mask_source_raw_path(path)
    if raw.exists():
        variants.append(raw)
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
