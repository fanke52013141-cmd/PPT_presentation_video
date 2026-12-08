"""Unit tests for pure-stdlib gen_image.py CLI."""

from __future__ import annotations

import base64
import http.client
import json
from pathlib import Path
import struct
import zlib

import pytest

import gen_image


def _make_minimal_png(width: int, height: int) -> bytes:
    """Create a valid minimal PNG with exact IHDR dimensions (pure stdlib)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # 1-byte filter + minimal compressed scanlines isn't needed for header parsing,
    # include a tiny valid IDAT for completeness on small sizes or dummy bytes for large dims.
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def test_allowed_models_and_default() -> None:
    assert gen_image.DEFAULT_MODEL == "gpt-image-2.6"
    assert gen_image.ALLOWED_MODELS == (
        "gpt-image-2",
        "gpt-image-2.5",
        "gpt-image-2.5-flare",
        "gpt-image-2.5-sunburst",
        "gpt-image-2.6",
    )
    for model in gen_image.ALLOWED_MODELS:
        assert gen_image.validate_model(model) == model
    with pytest.raises(ValueError, match="Unsupported model"):
        gen_image.validate_model("gpt-4o")


def test_size_validation_rejects_2048_and_normalizes() -> None:
    assert gen_image.normalize_size("1024x1024") == "1024x1024"
    assert gen_image.normalize_size("1536×1024") == "1536x1024"
    with pytest.raises(ValueError, match="content_policy_violation"):
        gen_image.normalize_size("2048x2048")
    with pytest.raises(ValueError, match="content_policy_violation"):
        gen_image.normalize_size("2048x1024")


def test_timeout_and_concurrency_guards() -> None:
    assert gen_image.validate_timeout(300) == 300.0
    assert gen_image.validate_timeout(360) == 360.0
    with pytest.raises(ValueError, match=">= 300"):
        gen_image.validate_timeout(120)
    assert gen_image.validate_concurrency(1) == 1
    assert gen_image.validate_concurrency(2) == 2
    with pytest.raises(ValueError, match="1 and 2"):
        gen_image.validate_concurrency(3)


def test_disconnect_retries_twice_and_writes_png_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake_key = "sk-testsecretkey1234567890abcdef1234567890"
    png_bytes = _make_minimal_png(1448, 1086)
    calls: list[tuple[str, dict]] = []

    def flaky_opener(url: str, payload: dict, *, api_key: str, timeout: float) -> dict:
        calls.append((url, dict(payload)))
        assert api_key == fake_key
        assert timeout >= 300.0
        assert url.endswith("/images/generations")
        assert "/chat/completions" not in url
        if len(calls) <= 2:
            raise http.client.RemoteDisconnected(f"Remote end closed connection with Bearer {fake_key}")
        return {
            "data": [
                {
                    "b64_json": base64.b64encode(png_bytes).decode("ascii"),
                    "revised_prompt": f"clean hand-drawn illustration ({fake_key} should be scrubbed)",
                }
            ],
            "usage": {"input_tokens": 20, "output_tokens": 1650, "total_tokens": 1670},
        }

    results = gen_image.generate_and_save(
        prompt="minimal hand-drawn cute coffee cup on pure white background",
        slug="coffee-cup",
        api_key=fake_key,
        output_dir=tmp_path,
        model="gpt-image-2.6",
        size="1536x1024",
        retries=2,
        backoff_base_sec=0.0,
        opener=flaky_opener,
    )

    assert len(calls) == 3
    assert calls[0][1] == {
        "model": "gpt-image-2.6",
        "prompt": "minimal hand-drawn cute coffee cup on pure white background",
        "n": 1,
        "size": "1536x1024",
    }
    assert len(results) == 1
    item = results[0]
    assert item["attempts"] == 3
    assert item["width"] == 1448 and item["height"] == 1086

    png_path = Path(item["png_path"])
    json_path = Path(item["json_path"])
    assert png_path.is_file() and json_path.is_file()
    assert png_path.read_bytes() == png_bytes
    assert png_path.stem == json_path.stem and "coffee-cup" in png_path.stem

    meta_text = json_path.read_text(encoding="utf-8")
    assert fake_key not in meta_text
    meta = json.loads(meta_text)
    assert meta["prompt"] == "minimal hand-drawn cute coffee cup on pure white background"
    assert meta["usage"]["output_tokens"] == 1650
    assert meta["actual_size"] == {"width": 1448, "height": 1086}
    assert "[REDACTED]" in str(meta["revised_prompt"])

    captured = capsys.readouterr()
    assert fake_key not in captured.out
    assert fake_key not in captured.err
    assert "[REDACTED]" in captured.err


def test_disconnect_exhausted_scrubs_key(tmp_path: Path) -> None:
    fake_key = "sk-anothersecret9876543210fedcba9876543210"
    attempts = 0

    def always_drop(url: str, payload: dict, *, api_key: str, timeout: float) -> dict:
        nonlocal attempts
        attempts += 1
        raise ConnectionResetError(f"reset for key {fake_key}")

    with pytest.raises(gen_image.ImageGenError) as exc_info:
        gen_image.generate_and_save(
            prompt="test",
            api_key=fake_key,
            output_dir=tmp_path,
            retries=2,
            backoff_base_sec=0.0,
            opener=always_drop,
        )
    assert attempts == 3
    assert fake_key not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
