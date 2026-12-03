"""Keep generated bitmap content inside the configured body area without cutting it."""

from pathlib import Path
from typing import Any, Dict

import numpy as np
from PIL import Image, ImageChops

from ai_mask_contracts import mask_source_raw_path
from ai_provider_service import save_image_atomically


def audit_generated_slide_image(
    image_path: str | Path,
    canvas: Dict[str, Any],
    *,
    subtitles_enabled: bool = True,
) -> Dict[str, Any]:
    """Fast pure-NumPy quality audit for a generated Step 3 slide bitmap (~15ms).

    Measures 4 upstream metrics that directly govern downstream AI Mask & video quality:
    1. ``border_min_p10`` & ``border_pure_white_ratio``: outer 4px pure-white uniformity.
    2. ``title_isolation_white_ratio``: cleanliness of the horizontal white gap below the title.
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

    # 2. Title isolation band white cleanliness (best 12px horizontal white strip around title/body seam)
    portrait = h > w
    seam_lo = int(round((0.12 if portrait else 0.14) * h))
    seam_hi = int(round((0.28 if portrait else 0.25) * h))
    band_min = min_ch[max(0, seam_lo):min(h, seam_hi), :]
    row_white = (band_min >= 248).mean(axis=1) if band_min.size else np.array([1.0])
    if row_white.size >= 8:
        kernel = np.ones(8, dtype=np.float32) / 8.0
        title_isolation_white_ratio = float(np.convolve(row_white, kernel, mode="valid").max())
    else:
        title_isolation_white_ratio = float(row_white.max()) if row_white.size else 1.0

    # 3. Vertical content fill ratio inside content safe area
    canvas_h = int(canvas.get("height") or h)
    y_scale = h / float(canvas_h) if canvas_h > 0 and canvas_h != h else 1.0
    content = canvas.get("content_safe_area") or {"top": int(0.18 * canvas_h), "bottom": int(0.86 * canvas_h)}
    c_top = max(0, min(h - 1, int(round(float(content.get("top", 0.18 * canvas_h)) * y_scale))))
    c_bot = max(c_top + 1, min(h, int(round(float(content.get("bottom", 0.86 * canvas_h)) * y_scale))))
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
        "border_min_p10": border_min_p10,
        "border_pure_white_ratio": round(border_pure_white, 4),
        "title_isolation_white_ratio": round(title_isolation_white_ratio, 4),
        "vertical_content_fill_ratio": round(vertical_fill, 4),
        "subtitle_overflow_ratio": round(sub_overflow, 5),
    }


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
