"""Deterministic background-aware defaults for newly generated AI annotations."""

from dataclasses import replace
from pathlib import Path
from statistics import median
import math

from annotation_contracts import AI_FIT_GEOMETRY


def contrast_ratio(first, second):
    def luminance(rgb):
        channels = [v / 255 for v in rgb]
        linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
        return sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))
    a, b = sorted((luminance(first), luminance(second)))
    return (b + .05) / (a + .05)


def readable_ai_style(image_path: str | Path, polygons, default):
    """Preserve defaults on neutral paper; use a contrasting underline on similar/dark fills.

    Called only when creating AI suggestions. Existing manual styles are never rewritten.
    """
    return _readable_style(_load_rgb(image_path), polygons, default)


def _load_rgb(image_path):
    from PIL import Image

    try:
        with Image.open(image_path) as image:
            return image.convert("RGB")
    except (OSError, ValueError):
        return None


_PALETTE = ("#1456B8", "#B42318", "#FDE047", "#FFFFFF", "#111827", "#767676")


def _readable_style(image, polygons, default):
    from PIL import Image, ImageDraw

    if not polygons or image is None:
        return default
    backgrounds = []
    for polygon in polygons:
        if len(polygon) < 3:
            continue
        left = max(0, math.floor(min(p[0] for p in polygon)))
        top = max(0, math.floor(min(p[1] for p in polygon)))
        right = min(image.width, math.ceil(max(p[0] for p in polygon)))
        bottom = min(image.height, math.ceil(max(p[1] for p in polygon)))
        if right <= left or bottom <= top:
            continue
        # Sample each actual target, excluding gaps between lines/cards and
        # pixels outside tilted quadrilaterals. Bound work per token.
        crop = image.crop((left, top, right, bottom)).resize((24, 12))
        mask = Image.new("L", (24, 12))
        ImageDraw.Draw(mask).polygon([
            ((p[0] - left) * 24 / (right - left), (p[1] - top) * 12 / (bottom - top))
            for p in polygon], fill=255)
        pixels = [crop.getpixel((x, y)) for y in range(12) for x in range(24) if mask.getpixel((x, y))]
        if pixels:
            backgrounds.append(tuple(median(pixel[c] for pixel in pixels) for c in range(3)))
    if not backgrounds:
        return default
    marker = tuple(int(default.color[i:i + 2], 16) for i in (1, 3, 5))
    similar = any(sum(abs(a - b) for a, b in zip(background, marker)) / 3 < 65 for background in backgrounds)
    dark = any(max(background) < 115 for background in backgrounds)
    if not similar and not dark:
        return default
    color = max(_PALETTE, key=lambda value: min(contrast_ratio(background, tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))) for background in backgrounds))
    # Translucent highlighter washes disappear on similar/dark fills, so fall back
    # to a crisp contrasting underline. Opaque strokes (ellipse / underline) keep
    # their planned shape and only adapt ink color & opacity for legibility.
    if default.type == "highlighter":
        return replace(default, type="underline", color=color, opacity=.95, width=3, padding=2)
    return replace(default, color=color, opacity=.95)


def fitted_ai_text(item):
    """Keep human paths unchanged; a colour edit must not inflate an AI circle."""
    protection = getattr(item, "protection", None)
    return bool(getattr(item, "geometry_mode", None) == AI_FIT_GEOMETRY
                and protection and protection.source == "ai" and item.target.kind == "text"
                and item.style.type in {"ellipse", "underline"}
                and "target" not in protection.modified_fields)


def _bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def fitted_ai_polygons(target, fragments):
    """Recover ink-tight boxes without trusting stale/rotated/multi-token snaps."""
    snapped = (dict(zip(target.token_ids, target.polygons))
               if len(target.token_ids) == len(target.polygons) else {})

    def valid_box(token_id, original):
        box = snapped.get(token_id)
        if not box or (original[0][1] != original[1][1] or original[0][0] != original[3][0]
                       or original[2][0] != original[1][0] or original[2][1] != original[3][1]):
            return original
        x0, y0, x1, y1 = _bounds(original)
        a, b, c, d = _bounds(box)
        return box if x0 <= a < c <= x1 and y0 <= b < d <= y1 else original

    return [[valid_box(t, poly) for t, poly in zip(f["token_ids"], f["polygons"])] for f in fragments]


def _crosses_border(image, box, outer):
    """Detect continuous card borders or colour bars missed by OCR."""
    import numpy as np

    left, top, right, bottom = box
    x0, y0, x1, y1 = outer
    for rect, axis in (
        ((left, y0, right, top), 0), ((left, bottom, right, y1), 0),
        ((x0, top, left, bottom), 1), ((right, top, x1, bottom), 1),
    ):
        if rect[2] - rect[0] <= 1 or rect[3] - rect[1] <= 1:
            continue
        strip = np.asarray(image.crop(rect), dtype=np.int16)
        diff = np.max(abs(np.diff(strip, axis=axis)), axis=2)
        # Ignore isolated glyphs and small anti-aliasing changes.
        if np.any((diff >= 12).mean(axis=1 - axis) >= .55):
            return True
    return False


def _legible_stroke(image, strokes, style):
    """Choose ink against the actual drawing path, not just the glyph colour."""
    if image is None:
        return style
    pixels = [image.getpixel((int(x), int(y))) for stroke in strokes
              for x, y in stroke["points"][::max(1, len(stroke["points"]) // 32)]]

    def score(color):
        rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
        alpha = style.opacity if color == style.color else .95
        ratios = sorted(contrast_ratio(bg, tuple(round(a * alpha + b * (1 - alpha)) for a, b in zip(rgb, bg)))
                        for bg in pixels)
        return ratios[len(ratios) // 10]

    if score(style.color) >= 3.0:
        return style
    color = max(_PALETTE, key=score)
    return replace(style, color=color, opacity=.95)


def fit_ai_annotation(image_path, item, candidates):
    """Resolve competing marks once, at planning, so UI and export agree."""
    from annotation_geometry import FragmentInput, GeometryInputV2, build_strokes_v2

    if item.protection.source != "ai" or item.protection.modified_fields or item.protection.locked:
        return item
    image = _load_rgb(image_path)
    style = _readable_style(image, item.target.polygons, item.style)
    item = replace(item, style=style)
    if item.target.kind != "text" or style.type not in {"ellipse", "underline"}:
        return item
    item = replace(item, geometry_mode=AI_FIT_GEOMETRY)
    selected = set(item.target.token_ids)
    lines, neighbors = {}, []
    for candidate in candidates:
        polygon = candidate.get("polygon")
        if not polygon or len(polygon) != 4:
            continue
        identifier = candidate["token_id"]
        if identifier not in selected:
            neighbors.append(_bounds(polygon))
            continue
        line = lines.setdefault(candidate.get("line_id"), {"token_ids": [], "polygons": []})
        line["token_ids"].append(identifier)
        line["polygons"].append(polygon)
    groups = fitted_ai_polygons(item.target, lines.values())
    if not groups:
        return item
    boxes = [_bounds(p for poly in group for p in poly) for group in groups]

    def fitted_strokes(candidate_style):
        fragments = tuple(FragmentInput(
            polygons=group, style_type=candidate_style.type, width=candidate_style.width,
            padding=candidate_style.padding, seed=candidate_style.seed, fit_ai_text=True,
        ) for group in groups)
        strokes = build_strokes_v2(GeometryInputV2(fragments))
        if len(strokes) != len(groups):
            return ()
        occupied = []
        for index, stroke in enumerate(strokes):
            # Account for peak pressure and ink bleed, not just centerline.
            radius = .6 * candidate_style.width + 2.5
            a, b, c, d = _bounds(stroke["points"])
            outer = (math.floor(a - radius), math.floor(b - radius),
                     math.ceil(c + radius), math.ceil(d + radius))
            left, top, right, bottom = outer
            if any(left < x1 and top < y1 and right > x0 and bottom > y0
                   for x0, y0, x1, y1 in neighbors + occupied + boxes[:index] + boxes[index + 1:]):
                return ()
            if image is not None and (
                left < 0 or top < 0 or right > image.width or bottom > image.height
                or _crosses_border(image, boxes[index], outer)
            ):
                return ()
            occupied.append(outer)
        return strokes

    options = [style]
    if style.type == "ellipse":
        options.extend([replace(style, padding=2), replace(style, type="underline", width=3, padding=2)])
    options.append(replace(style, type="underline", width=2, padding=1))
    for option in options:
        strokes = fitted_strokes(option)
        if strokes:
            return replace(item, style=_legible_stroke(image, strokes, option))
    return replace(item, style=options[-1], status=replace(item.status, spatial="needs_review"),
                   review_issues=(*item.review_issues, {"code": "insufficient_ink_space",
                                  "message": "文字周围空间不足，请核对批注范围或手动画线。"}))
