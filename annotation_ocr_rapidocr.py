# -*- coding: utf-8 -*-
"""Local CPU character-level OCR adapter powered by RapidOCR (PP-OCRv6 ONNX).

Provides native single-character bounding boxes (``granularity="char"``) with
zero external API keys, zero cloud cost, and zero GPU requirement so machines
without a Baidu OCR key can auto-confirm handwritten annotations cleanly.

Module boundaries:
- Pure adapter: never imports server, FastAPI, database, or app wiring.
- Returns the canonical ``BaiduOcrResult`` / ``BaiduOcrLine`` / ``BaiduOcrChar``
  schema consumed by ``annotation_text_layout.build_layout_payload_from_ocr``.
- Lazily loads and caches one process-local ``RapidOCR`` engine behind a lock.
"""
from __future__ import annotations

import importlib.util
import io
import os
import threading
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

from annotation_ocr_baidu import BaiduOcrChar, BaiduOcrLine, BaiduOcrResult

__all__ = [
    "RAPIDOCR_ENGINE_VERSION",
    "ready",
    "cache_identity",
    "recognize_text_lines_rapidocr",
    "extract_slide_ocr_texts",
]

RAPIDOCR_ENGINE_VERSION = "rapidocr_ppocrv6_char_v1"

_ENGINE_LOCK = threading.Lock()
_ENGINE_INSTANCE: Any = None


def ready() -> bool:
    """Return True when RapidOCR is installed and not disabled by environment."""
    if str(os.environ.get("PPT_ANNOTATION_DISABLE_RAPIDOCR", "")).strip().lower() in {
        "1", "true", "yes", "on",
    }:
        return False
    return importlib.util.find_spec("rapidocr") is not None


def cache_identity() -> str:
    return RAPIDOCR_ENGINE_VERSION


def _get_engine() -> Any:
    global _ENGINE_INSTANCE
    if _ENGINE_INSTANCE is not None:
        return _ENGINE_INSTANCE
    with _ENGINE_LOCK:
        if _ENGINE_INSTANCE is not None:
            return _ENGINE_INSTANCE
        from rapidocr import RapidOCR

        _ENGINE_INSTANCE = RapidOCR(
            params={
                "Global.return_word_box": True,
                "Global.return_single_char_box": True,
            }
        )
        return _ENGINE_INSTANCE


def _quad_to_ltwh(quad: Any, img_w: int, img_h: int) -> Optional[Tuple[int, int, int, int]]:
    try:
        xs = [float(pt[0]) for pt in quad]
        ys = [float(pt[1]) for pt in quad]
    except (TypeError, ValueError, IndexError):
        return None
    if not xs or not ys:
        return None
    x1 = max(0, min(img_w - 1, int(round(min(xs)))))
    y1 = max(0, min(img_h - 1, int(round(min(ys)))))
    x2 = max(x1 + 1, min(img_w, int(round(max(xs)))))
    y2 = max(y1 + 1, min(img_h, int(round(max(ys)))))
    return x1, y1, max(1, x2 - x1), max(1, y2 - y1)


def _extract_chars_from_word_row(
    word_row: Any, img_w: int, img_h: int,
) -> List[BaiduOcrChar]:
    chars: List[BaiduOcrChar] = []
    if not word_row:
        return chars
    for entry in word_row:
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        token_text = str(entry[0] or "")
        quad = entry[2]
        if not token_text.strip():
            continue
        box = _quad_to_ltwh(quad, img_w, img_h)
        if box is None:
            continue
        left, top, width, height = box
        # RapidOCR with return_single_char_box=True emits 1-char entries; if an
        # English ligature/token still has >1 non-space char, keep it atomic as
        # returned by the engine rather than inventing fake sub-char boxes.
        chars.append(
            BaiduOcrChar(
                char=token_text.strip() if len(token_text) > 1 else token_text,
                left=left,
                top=top,
                width=width,
                height=height,
            )
        )
    return chars


def recognize_text_lines_rapidocr(
    image_bytes: bytes,
    runtime: Any = None,
) -> BaiduOcrResult:
    """Run local CPU RapidOCR and return native character-level ``BaiduOcrResult``."""
    del runtime
    if not image_bytes:
        raise ValueError("image_bytes 不能为空")
    import numpy as np
    from PIL import Image

    started = time.perf_counter()
    with Image.open(io.BytesIO(image_bytes)) as img:
        rgb = img.convert("RGB")
        img_w, img_h = rgb.size
        arr = np.asarray(rgb)

    engine = _get_engine()
    output = engine(arr, return_word_box=True, return_single_char_box=True)
    elapsed = round(time.perf_counter() - started, 4)

    txts = getattr(output, "txts", None) or ()
    scores = getattr(output, "scores", None) or ()
    boxes = getattr(output, "boxes", None)
    word_results = getattr(output, "word_results", None) or ()

    if boxes is None or len(txts) == 0:
        return BaiduOcrResult(
            lines=(),
            granularity="char",
            direction=0,
            log_id=f"rapidocr_{int(time.time() * 1000)}",
            request_elapsed_sec=elapsed,
            engine_version=RAPIDOCR_ENGINE_VERSION,
        )

    parsed_lines: List[BaiduOcrLine] = []
    for index, txt in enumerate(txts):
        clean_text = str(txt or "").strip()
        if not clean_text:
            continue
        box_quad = boxes[index] if index < len(boxes) else None
        ltwh = _quad_to_ltwh(box_quad, img_w, img_h) if box_quad is not None else None
        if ltwh is None:
            continue
        left, top, width, height = ltwh
        raw_score = float(scores[index]) if index < len(scores) else 0.9
        word_row = word_results[index] if index < len(word_results) else ()
        chars = _extract_chars_from_word_row(word_row, img_w, img_h)
        parsed_lines.append(
            BaiduOcrLine(
                text=clean_text,
                left=left,
                top=top,
                width=width,
                height=height,
                probability_average=round(max(0.0, min(1.0, raw_score)), 4),
                chars=tuple(chars),
            )
        )

    # Reading order: top-to-bottom (row band tolerance ~half line height), then left-to-right.
    parsed_lines.sort(key=lambda ln: (ln.top // max(12, ln.height // 2), ln.left))
    granularity = "char" if (not parsed_lines or any(line.chars for line in parsed_lines)) else "line"
    return BaiduOcrResult(
        lines=tuple(parsed_lines),
        granularity=granularity,
        direction=0,
        log_id=f"rapidocr_{int(time.time() * 1000)}",
        request_elapsed_sec=elapsed,
        engine_version=RAPIDOCR_ENGINE_VERSION,
    )


def extract_slide_ocr_texts(image_path: Path) -> List[dict[str, Any]]:
    """Lightweight OCR line extractor for downstream semantic cross-checks (e.g. AI Mask)."""
    if not ready() or not Path(image_path).is_file():
        return []
    result = recognize_text_lines_rapidocr(Path(image_path).read_bytes())
    return [
        {
            "text": line.text,
            "box": {"x": line.left, "y": line.top, "w": line.width, "h": line.height},
            "score": line.probability_average,
        }
        for line in result.lines
    ]
