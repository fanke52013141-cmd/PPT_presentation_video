"""First-slide visual anchor and cached text-style extraction."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable, Dict, List, Optional

from artifact_fingerprint import sha256_file
from pipeline_lifecycle import write_json_atomic
from project_config_runtime import get_config_value
from runtime_support import read_json_file


logger = logging.getLogger("PPTStudio.ImageStyleAnchor")

_STYLE_FINGERPRINT_LOCK = threading.Lock()
SLIDE1_STYLE_FINGERPRINT_FILE = "slide1_style_fingerprint.json"


def _extract_dominant_accent_hexes(image_path: str, max_colors: int = 4) -> List[str]:
    """Fast (~25ms) pure-NumPy dominant non-white/non-black accent palette extraction."""
    import numpy as np
    from PIL import Image

    with Image.open(image_path) as handle:
        rgb = np.asarray(handle.convert("RGB").resize((240, 135), Image.Resampling.BILINEAR), dtype=np.uint8)
    flat = rgb.reshape(-1, 3)
    cmax = flat.max(axis=1)
    cmin = flat.min(axis=1)
    sat = cmax - cmin
    # Keep vivid/pastel chromatic pixels; drop pure white background and charcoal ink outlines.
    keep = (cmin < 242) & (cmax > 55) & (sat >= 22)
    vivid = flat[keep]
    if vivid.shape[0] < 30:
        return []
    # Quantize to 24-step buckets so subtle paper/crayon noise clusters cleanly.
    q = (vivid // 24) * 24 + 12
    q = np.clip(q, 0, 255)
    packed = (q[:, 0].astype(np.int32) << 16) | (q[:, 1].astype(np.int32) << 8) | q[:, 2].astype(np.int32)
    uniq, counts = np.unique(packed, return_counts=True)
    order = np.argsort(-counts)
    selected: List[tuple[int, int, int]] = []
    for idx in order:
        val = int(uniq[idx])
        r, g, b = (val >> 16) & 255, (val >> 8) & 255, val & 255
        if all(((r - sr) ** 2 + (g - sg) ** 2 + (b - sb) ** 2) ** 0.5 >= 58.0 for sr, sg, sb in selected):
            selected.append((r, g, b))
            if len(selected) >= max_colors:
                break
    return [f"#{r:02X}{g:02X}{b:02X}" for r, g, b in selected]


def read_or_extract_style_fingerprint(
    project: Any,
    anchor_path: str,
    *,
    get_setting: Callable[..., Any],
    get_openai_client: Callable[..., Any],
) -> Optional[Dict[str, Any]]:
    """Return a cached pure-style text anchor extracted from Slide 1 for text-only image models.

    Runs when ``auto_style_anchor`` is enabled on providers like ``gpt-image-2.6``
    that do not accept binary reference images. Combines a deterministic accent
    palette with an optional single cached VLM style-only summary.
    """
    if os.environ.get("PPT_STUDIO_STEP3_TEXT_STYLE_FINGERPRINT", "1").strip() == "0":
        return None
    anchor_sha = sha256_file(anchor_path)
    if not anchor_sha:
        return None
    cache_path = Path(project.run_dir) / "planning" / SLIDE1_STYLE_FINGERPRINT_FILE
    with _STYLE_FINGERPRINT_LOCK:
        cached = read_json_file(str(cache_path), {})
        if (
            isinstance(cached, dict)
            and cached.get("anchor_sha256") == anchor_sha
            and str(cached.get("fingerprint_text") or "").strip()
        ):
            return {**cached, "cache_hit": True}

        palette = _extract_dominant_accent_hexes(anchor_path, max_colors=4)
        palette_clause = (
            f"核心主题色板保持一致（参考主辅色：{', '.join(palette)}）"
            if palette
            else "保持与首页一致的柔和配色体系"
        )
        fingerprint_text = f"{palette_clause}；线条粗细、描边质感、留白比例与标签色带样式与首页严格统一。"
        source = "palette_only"

        llm_api_key = str(get_setting("llm_api_key") or "").strip()
        llm_base_url = str(get_setting("llm_base_url") or "").strip()
        llm_model = str(get_setting("llm_model") or "").strip()
        if llm_api_key and llm_model:
            client = None
            try:
                import base64
                from io import BytesIO
                from PIL import Image
                from llm_concurrency import governed_llm_request

                with Image.open(anchor_path) as handle:
                    im = handle.convert("RGB")
                    if im.width > 640:
                        im = im.resize((640, max(1, round(im.height * 640 / im.width))), Image.Resampling.LANCZOS)
                    buf = BytesIO()
                    im.save(buf, format="JPEG", quality=84, optimize=True)
                    b64_img = base64.b64encode(buf.getvalue()).decode("ascii")

                client = get_openai_client(
                    api_key=llm_api_key,
                    base_url=llm_base_url,
                    timeout=15.0,
                    max_retries=0,
                )
                sys_msg = (
                    "你是视觉美术总监。请用不超过 120 个汉字，仅总结这张信息图的【纯视觉风格指纹】"
                    "（描边材质与粗细、上色质感、主辅配色、标签色带样式、若有固定人物则简述其发型与服装色调）。"
                    "严禁提及图中的任何文字、主题内容、数字或版式结构，只输出一段可直接用于后续生图保持画风统一的纯中文描述。"
                )
                user_msg = [
                    {"type": "text", "text": f"已测主辅色板：{', '.join(palette) or '自动识别'}。请输出简洁视觉风格指纹。"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}},
                ]
                with governed_llm_request(llm_base_url):
                    resp = client.chat.completions.create(
                        model=llm_model,
                        temperature=0.1,
                        max_tokens=220,
                        timeout=15.0,
                        messages=[
                            {"role": "system", "content": sys_msg},
                            {"role": "user", "content": user_msg},
                        ],
                    )
                text = str(resp.choices[0].message.content or "").strip()
                text = re.sub(r"\s+", " ", text)[:220]
                if len(text) >= 18:
                    fingerprint_text = f"{palette_clause}。{text}" if palette and palette[0] not in text else text
                    source = "vlm_and_palette"
            except Exception as exc:
                logger.debug("Text style fingerprint VLM extraction fell back to palette: %s", exc)
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass

        record = {
            "version": "slide1_style_fingerprint_v1",
            "anchor_sha256": anchor_sha,
            "palette_hexes": palette,
            "fingerprint_text": fingerprint_text,
            "source": source,
        }
        try:
            write_json_atomic(str(cache_path), record)
        except Exception:
            pass
        return {**record, "cache_hit": False}


def auto_style_anchor_enabled(project: Any) -> bool:
    return (
        os.environ.get("PPT_STUDIO_STEP3_AUTO_STYLE_ANCHOR", "1").strip() != "0"
        and get_config_value(project, "image_style.auto_style_anchor", True) is not False
    )


def auto_slide1_style_anchor_path(project: Any, slide_id: str) -> Optional[str]:
    """Return the first slide's saved bitmap as a style anchor for later slides."""
    if not auto_style_anchor_enabled(project):
        return None
    contract_path = Path(project.run_dir) / "planning" / "visual_contract.json"
    if not contract_path.is_file():
        return None
    try:
        data = json.loads(contract_path.read_text(encoding="utf-8-sig"))
        slides = data.get("slides") if isinstance(data, dict) else None
        if not isinstance(slides, list) or len(slides) < 2:
            return None
        first_sid = str(slides[0].get("slide_id") or "").strip() if isinstance(slides[0], dict) else ""
        if not first_sid or first_sid == str(slide_id):
            return None
        anchor = Path(project.run_dir) / "slides" / first_sid / "visual_draft.png"
        if anchor.is_file() and anchor.stat().st_size > 1024:
            return str(anchor)
    except Exception:
        return None
    return None
