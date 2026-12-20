"""Line-level OCR fallback for the configured multimodal model."""

from __future__ import annotations

import base64
from io import BytesIO
import json
import math
import time

from PIL import Image

from ai_provider_service import get_openai_client, resolve_vision_model
from annotation_ocr_baidu import BaiduOcrError, BaiduOcrLine, BaiduOcrResult
from config_store import get_setting
from llm_concurrency import governed_llm_request
from runtime_support import clean_json_markdown
from project_annotation_models import VisionRuntime


ENGINE_VERSION = "vision_ocr_line_v1"
_PROMPT = (
    '读取图片中实际可见的文字。每条记录对应一行连续文字，保留原文、标点和阅读顺序。'
    '为每一行输出紧贴文字的矩形 bbox [left,top,right,bottom]，四个坐标均为相对全图的 0 至 1000 整数。'
    '不要推测模糊或不可见的文字，也不要标注图形。只输出 JSON 对象 '
    '{"lines":[{"text":"可见文字","bbox":[10,20,100,45]}]}。无文字时返回 {"lines":[]}。'
)


def _model() -> str:
    model, _ = resolve_vision_model(get_setting)
    return model


def ready() -> bool:
    return bool(get_setting("llm_api_key") and _model())


def cache_identity(runtime: VisionRuntime | None = None) -> str:
    if runtime is not None:
        prefix = f"{runtime.connection_id}:{runtime.revision}:" if runtime.connection_id else ""
        return f"{ENGINE_VERSION}:{prefix}{runtime.endpoint or ''}:{runtime.model}"
    if not ready():
        return ""
    return f"{ENGINE_VERSION}:{get_setting('llm_base_url') or ''}:{_model()}"


def parse_lines(payload, width: int, height: int) -> tuple[BaiduOcrLine, ...]:
    rows = payload.get("lines") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > 300:
        raise ValueError("invalid OCR lines")
    lines = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid OCR line")
        text, box = row.get("text"), row.get("bbox")
        if (
            not isinstance(text, str) or not text.strip() or len(text) > 500
            or not isinstance(box, list) or len(box) != 4
            or any(type(value) is not int or not 0 <= value <= 1000 for value in box)
        ):
            raise ValueError("invalid OCR line content")
        x1, y1, x2, y2 = box
        if x1 >= x2 or y1 >= y2:
            raise ValueError("invalid OCR rectangle")
        left, top = x1 * width // 1000, y1 * height // 1000
        right, bottom = math.ceil(x2 * width / 1000), math.ceil(y2 * height / 1000)
        key = (text.strip(), left, top, right - left, bottom - top)
        if key not in seen:
            lines.append(BaiduOcrLine(*key))
            seen.add(key)
    return tuple(lines)


def recognize_text_lines(image_bytes: bytes, *, runtime: VisionRuntime | None = None) -> BaiduOcrResult:
    api_key = runtime.api_key if runtime else get_setting("llm_api_key")
    model = runtime.model if runtime else _model()
    if not api_key or not model:
        raise BaiduOcrError("ocr_unavailable", "未配置可用的视觉模型", "auth", False)
    base_url = runtime.endpoint if runtime else get_setting("llm_base_url")
    started = time.monotonic()
    try:
        with Image.open(BytesIO(image_bytes)) as source:
            width, height = source.size
            image = source.convert("RGB")
            image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
            buffer = BytesIO()
            image.save(buffer, format="JPEG", quality=94)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        with get_openai_client(api_key=api_key, base_url=base_url, timeout=55) as client:
            with governed_llm_request(base_url):
                response = client.chat.completions.create(
                    model=model, max_tokens=4096, timeout=55,
                    messages=[{"role": "user", "content": [
                        {"type": "text", "text": _PROMPT},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}},
                    ]}],
                )
        if response.choices[0].finish_reason == "length":
            raise ValueError("truncated OCR result")
        content = response.choices[0].message.content or ""
        lines = parse_lines(json.loads(clean_json_markdown(content)), width, height)
    except Exception as exc:
        import generation_governor

        if isinstance(exc, (generation_governor.GovernorTimeout, generation_governor.GovernorCancelled)):
            raise BaiduOcrError(
                "vision_ocr_timeout",
                f"视觉模型文字定位排队超时 ({type(exc).__name__})",
                "rate_limit",
                True,
            ) from exc
        raise BaiduOcrError(
            "vision_ocr_failed", f"视觉模型文字定位失败 ({type(exc).__name__})", "engine", False,
        ) from exc
    return BaiduOcrResult(
        lines=lines, direction=None, log_id=None, granularity="line",
        engine_version=ENGINE_VERSION, request_elapsed_sec=round(time.monotonic() - started, 3),
    )
