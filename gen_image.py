#!/usr/bin/env python3
"""Pure-stdlib text-to-image CLI for https://api.999555999.com/v1.

Key facts encoded directly (zero external dependencies):
- Auth: Bearer token read strictly from environment variable ``OPENAI_API_KEY``.
- Models: gpt-image-2, gpt-image-2.5, gpt-image-2.5-flare,
  gpt-image-2.5-sunburst, gpt-image-2.6 (default: gpt-image-2.6).
- Endpoint: POST {base_url}/images/generations with body {model, prompt, n, size}.
  Response uses data[].b64_json (PNG base64; no URL). Never calls chat/completions.
- Sizes: 1024x1024 (actual ~1254x1254) and 1536x1024 (actual ~1448x1086).
  2048 is rejected upfront (upstream rejects it with a misleading content_policy_violation).
- Reliability: HTTP timeout >= 300s (default 360s), 2 disconnect retries (3 attempts),
  batch concurrency capped at <= 2.
- Outputs: outputs/<YYYYMMDD-HHMMSS>-<slug>.png + matching .json (prompt / revised_prompt / usage).
- Security: OPENAI_API_KEY is scrubbed from all logs, errors, and output artifacts.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import sys
import time
from typing import Any, Sequence
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.999555999.com/v1"
ALLOWED_MODELS = (
    "gpt-image-2",
    "gpt-image-2.5",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.6",
)
DEFAULT_MODEL = "gpt-image-2.6"
SUPPORTED_SIZES = ("1024x1024", "1536x1024")
DEFAULT_SIZE = "1536x1024"
MIN_TIMEOUT_SEC = 300.0
DEFAULT_TIMEOUT_SEC = 360.0
DEFAULT_RETRIES = 2
MAX_CONCURRENCY = 2
DEFAULT_OUTPUT_DIR = Path("outputs")

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]{12,}\b")


class ImageGenError(RuntimeError):
    """Sanitized runtime error that never leaks credentials."""


def redact_secrets(text: str, api_key: str = "") -> str:
    """Scrub exact API key and Bearer/sk- patterns from any log or error text."""
    result = str(text or "")
    if api_key:
        result = result.replace(api_key, "[REDACTED]")
    result = _BEARER_RE.sub(r"\1[REDACTED]", result)
    result = _SK_KEY_RE.sub("[REDACTED]", result)
    return result


def normalize_size(size: str) -> str:
    raw = (
        str(size or DEFAULT_SIZE)
        .strip()
        .replace("\u00d7", "x")
        .replace("\uff38", "x")
        .replace("X", "x")
        .replace("*", "x")
        .replace(" ", "")
    )
    if "2048" in raw:
        raise ValueError(
            f"Unsupported size '{raw}': 2048 is rejected by this endpoint "
            "(upstream returns a misleading content_policy_violation). "
            f"Use one of: {', '.join(SUPPORTED_SIZES)}."
        )
    if raw not in SUPPORTED_SIZES:
        raise ValueError(
            f"Unsupported size '{raw}'. Supported sizes: {', '.join(SUPPORTED_SIZES)}."
        )
    return raw


def validate_model(model: str) -> str:
    value = str(model or DEFAULT_MODEL).strip()
    if value not in ALLOWED_MODELS:
        raise ValueError(
            f"Unsupported model '{value}'. Allowed models: {', '.join(ALLOWED_MODELS)}."
        )
    return value


def validate_timeout(timeout: float) -> float:
    value = float(timeout)
    if value < MIN_TIMEOUT_SEC:
        raise ValueError(
            f"HTTP timeout must be >= {int(MIN_TIMEOUT_SEC)}s (single image takes 60-120s); got {value}s."
        )
    return value


def validate_concurrency(concurrency: int) -> int:
    value = int(concurrency)
    if value < 1 or value > MAX_CONCURRENCY:
        raise ValueError(
            f"Concurrency must be between 1 and {MAX_CONCURRENCY}; got {value}."
        )
    return value


def slugify(text: str, fallback: str = "image", max_len: int = 40) -> str:
    ascii_part = re.sub(r"[^a-zA-Z0-9]+", "-", str(text or "")).strip("-").lower()
    if ascii_part:
        return ascii_part[:max_len].strip("-") or fallback
    # Keep short safe CJK/alnum slug if prompt is Chinese-only and --slug wasn't given
    safe = re.sub(r"[^\w\u4e00-\u9fff]+", "-", str(text or "")).strip("-")
    return (safe[:20].strip("-") or fallback)


def read_png_dimensions(png_bytes: bytes) -> tuple[int, int] | None:
    if len(png_bytes) < 24 or png_bytes[:8] != _PNG_SIGNATURE:
        return None
    if png_bytes[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", png_bytes[16:24])
    return int(width), int(height)


def _is_disconnect_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
            http.client.BadStatusLine,
            http.client.HTTPException,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
            ssl.SSLError,
            OSError,
        ),
    ):
        return True
    if isinstance(exc, urllib.error.URLError):
        return True
    return False


def _format_http_error(
    status: int,
    body_text: str,
    *,
    requested_size: str,
    api_key: str,
) -> str:
    safe_body = redact_secrets(body_text[:600], api_key)
    hint = ""
    if "content_policy_violation" in safe_body and "2048" in requested_size:
        hint = " (Note: this endpoint rejects 2048 sizes with an unrelated content_policy_violation message.)"
    return f"HTTP {status}: {safe_body}{hint}"


def _build_url_opener(*, use_env_proxy: bool = False) -> urllib.request.OpenerDirector:
    if use_env_proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _download_bytes(url: str, *, timeout: float, use_env_proxy: bool = False) -> bytes:
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        },
    )
    url_opener = _build_url_opener(use_env_proxy=use_env_proxy)
    with url_opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    api_key: str,
    timeout: float,
    use_env_proxy: bool = False,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        },
    )
    url_opener = _build_url_opener(use_env_proxy=use_env_proxy)
    with url_opener.open(req, timeout=timeout) as resp:
        raw_bytes = resp.read()
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImageGenError(
            redact_secrets(f"Invalid JSON response from image endpoint: {exc}", api_key)
        ) from exc
    if not isinstance(parsed, dict):
        raise ImageGenError("Image endpoint returned non-object JSON payload.")
    return parsed


def request_image_generation(
    *,
    prompt: str,
    api_key: str,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    size: str = DEFAULT_SIZE,
    n: int = 1,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    retries: int = DEFAULT_RETRIES,
    backoff_base_sec: float = 3.0,
    opener: Any = None,
) -> tuple[dict[str, Any], int, float]:
    """POST /v1/images/generations with bounded disconnect retries."""
    if not str(prompt or "").strip():
        raise ValueError("Prompt must not be empty.")
    if not str(api_key or "").strip():
        raise ValueError("Missing OPENAI_API_KEY environment variable.")
    clean_model = validate_model(model)
    clean_size = normalize_size(size)
    clean_timeout = validate_timeout(timeout)
    clean_n = max(1, int(n))
    max_attempts = max(1, int(retries) + 1)
    endpoint = f"{str(base_url or DEFAULT_BASE_URL).rstrip('/')}/images/generations"
    payload = {
        "model": clean_model,
        "prompt": str(prompt).strip(),
        "n": clean_n,
        "size": clean_size,
    }

    post_fn = opener if callable(opener) else _post_json
    started = time.monotonic()
    last_error: str = ""

    for attempt in range(1, max_attempts + 1):
        try:
            response = post_fn(endpoint, payload, api_key=api_key, timeout=clean_timeout)
            elapsed = round(time.monotonic() - started, 2)
            return response, attempt, elapsed
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = str(exc)
            last_error = _format_http_error(
                exc.code, err_body, requested_size=clean_size, api_key=api_key
            )
            if exc.code in _RETRYABLE_HTTP_CODES and attempt < max_attempts:
                delay = backoff_base_sec * attempt
                print(
                    f"[retry {attempt}/{retries}] {last_error}; retrying in {delay:.1f}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
                continue
            raise ImageGenError(last_error) from None
        except Exception as exc:
            if isinstance(exc, ImageGenError):
                raise
            last_error = redact_secrets(f"{type(exc).__name__}: {exc}", api_key)
            if _is_disconnect_error(exc) and attempt < max_attempts:
                delay = backoff_base_sec * attempt
                print(
                    f"[retry {attempt}/{retries}] connection error ({last_error}); retrying in {delay:.1f}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
                continue
            raise ImageGenError(f"Request failed after {attempt} attempt(s): {last_error}") from None

    raise ImageGenError(f"Request failed: {last_error}")


def generate_and_save(
    *,
    prompt: str,
    api_key: str,
    slug: str | None = None,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    size: str = DEFAULT_SIZE,
    n: int = 1,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    retries: int = DEFAULT_RETRIES,
    backoff_base_sec: float = 3.0,
    opener: Any = None,
) -> list[dict[str, Any]]:
    """Generate image(s) and save outputs/<timestamp>-<slug>.png + .json."""
    clean_model = validate_model(model)
    clean_size = normalize_size(size)
    response, attempts, elapsed_sec = request_image_generation(
        prompt=prompt,
        api_key=api_key,
        base_url=base_url,
        model=clean_model,
        size=clean_size,
        n=n,
        timeout=timeout,
        retries=retries,
        backoff_base_sec=backoff_base_sec,
        opener=opener,
    )

    items = response.get("data")
    if not isinstance(items, list) or not items:
        raise ImageGenError("Image response missing non-empty data[] list.")

    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    clean_slug = slugify(slug or prompt)
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else None
    results: list[dict[str, Any]] = []

    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ImageGenError(f"Invalid item at data[{idx}].")
        b64_payload = entry.get("b64_json")
        url_payload = entry.get("url")
        if isinstance(b64_payload, str) and b64_payload.strip():
            raw_b64 = b64_payload.strip()
            if raw_b64.startswith("data:") and "," in raw_b64:
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                png_bytes = base64.b64decode(raw_b64)
            except Exception as exc:
                raise ImageGenError(f"Failed to decode base64 PNG at data[{idx}]: {exc}") from exc
        elif isinstance(url_payload, str) and url_payload.strip().startswith(("http://", "https://")):
            try:
                png_bytes = _download_bytes(url_payload.strip(), timeout=timeout)
            except Exception as exc:
                raise ImageGenError(
                    redact_secrets(f"Failed to download image URL at data[{idx}]: {exc}", api_key)
                ) from exc
        else:
            keys_str = ", ".join(sorted(str(k) for k in entry.keys()))
            snippet = redact_secrets(json.dumps(entry, ensure_ascii=False)[:240], api_key)
            raise ImageGenError(
                f"data[{idx}] missing b64_json (keys=[{keys_str}], preview={snippet})."
            )

        dims = read_png_dimensions(png_bytes)
        suffix = "" if len(items) == 1 else f"-{idx + 1}"
        stem = f"{ts}-{clean_slug}{suffix}"
        png_path = out_root / f"{stem}.png"
        json_path = out_root / f"{stem}.json"
        # Avoid collision if called twice within the same second
        dedupe = 1
        while png_path.exists() or json_path.exists():
            dedupe += 1
            stem = f"{ts}-{clean_slug}{suffix}-{dedupe}"
            png_path = out_root / f"{stem}.png"
            json_path = out_root / f"{stem}.json"

        png_path.write_bytes(png_bytes)

        meta: dict[str, Any] = {
            "prompt": str(prompt).strip(),
            "revised_prompt": entry.get("revised_prompt"),
            "usage": usage,
            "model": clean_model,
            "requested_size": clean_size,
            "actual_size": {"width": dims[0], "height": dims[1]} if dims else None,
            "bytes": len(png_bytes),
            "attempts": attempts,
            "elapsed_sec": elapsed_sec,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "image_file": png_path.name,
        }
        # Belt-and-suspenders scrub so credentials can never enter metadata JSON
        meta_text = redact_secrets(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", api_key
        )
        json_path.write_text(meta_text, encoding="utf-8")

        results.append(
            {
                "png_path": str(png_path),
                "json_path": str(json_path),
                "width": dims[0] if dims else None,
                "height": dims[1] if dims else None,
                "bytes": len(png_bytes),
                "attempts": attempts,
                "elapsed_sec": elapsed_sec,
                "usage": usage,
            }
        )

    return results


def generate_batch(
    jobs: Sequence[dict[str, Any]],
    *,
    api_key: str,
    concurrency: int = MAX_CONCURRENCY,
    **shared_kwargs: Any,
) -> list[dict[str, Any]]:
    """Run multiple prompt jobs with strict concurrency <= 2."""
    workers = validate_concurrency(concurrency)
    if len(jobs) <= 1 or workers == 1:
        out: list[dict[str, Any]] = []
        for job in jobs:
            out.extend(
                generate_and_save(
                    prompt=job["prompt"],
                    slug=job.get("slug"),
                    api_key=api_key,
                    **{**shared_kwargs, **{k: v for k, v in job.items() if k not in ("prompt", "slug")}},
                )
            )
        return out

    ordered: dict[int, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(
                generate_and_save,
                prompt=job["prompt"],
                slug=job.get("slug"),
                api_key=api_key,
                **{**shared_kwargs, **{k: v for k, v in job.items() if k not in ("prompt", "slug")}},
            ): idx
            for idx, job in enumerate(jobs)
        }
        for fut in as_completed(future_map):
            ordered[future_map[fut]] = fut.result()

    merged: list[dict[str, Any]] = []
    for idx in range(len(jobs)):
        merged.extend(ordered.get(idx, []))
    return merged


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate PNG images via POST /v1/images/generations (pure stdlib)."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("prompt", nargs="?", help="Image generation prompt.")
    group.add_argument(
        "--prompts-file",
        type=Path,
        help="JSON file containing a list of {prompt, slug?, size?, model?} jobs.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        choices=ALLOWED_MODELS,
        help=f"Image model (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--size",
        default=DEFAULT_SIZE,
        help=f"Requested size: {', '.join(SUPPORTED_SIZES)} (default: {DEFAULT_SIZE}; 2048 rejected).",
    )
    parser.add_argument("--n", type=int, default=1, help="Number of images per prompt (default: 1).")
    parser.add_argument("--slug", default="", help="Optional output filename slug.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Output directory (default: outputs).",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("OPENAI_BASE_URL", DEFAULT_BASE_URL),
        help=f"API base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"HTTP timeout in seconds, must be >= {int(MIN_TIMEOUT_SEC)} (default: {int(DEFAULT_TIMEOUT_SEC)}).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"Disconnect/transient retry count (default: {DEFAULT_RETRIES}).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=MAX_CONCURRENCY,
        help=f"Batch concurrency, 1..{MAX_CONCURRENCY} (default: {MAX_CONCURRENCY}).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        print("Error: OPENAI_API_KEY environment variable is required.", file=sys.stderr)
        return 2

    try:
        validate_model(args.model)
        normalize_size(args.size)
        validate_timeout(args.timeout)
        validate_concurrency(args.concurrency)

        if args.prompts_file:
            raw_jobs = json.loads(args.prompts_file.read_text(encoding="utf-8-sig"))
            if not isinstance(raw_jobs, list) or not raw_jobs:
                raise ValueError("--prompts-file must contain a non-empty JSON array.")
            results = generate_batch(
                raw_jobs,
                api_key=api_key,
                concurrency=args.concurrency,
                output_dir=args.output_dir,
                base_url=args.base_url,
                model=args.model,
                size=args.size,
                n=args.n,
                timeout=args.timeout,
                retries=args.retries,
            )
        else:
            results = generate_and_save(
                prompt=args.prompt,
                slug=args.slug or None,
                api_key=api_key,
                output_dir=args.output_dir,
                base_url=args.base_url,
                model=args.model,
                size=args.size,
                n=args.n,
                timeout=args.timeout,
                retries=args.retries,
            )
    except Exception as exc:
        print(f"Error: {redact_secrets(str(exc), api_key)}", file=sys.stderr)
        return 1

    for item in results:
        dim_str = (
            f"{item['width']}x{item['height']}"
            if item.get("width") and item.get("height")
            else "unknown"
        )
        print(
            json.dumps(
                {
                    "png": item["png_path"],
                    "json": item["json_path"],
                    "size": dim_str,
                    "bytes": item["bytes"],
                    "attempts": item["attempts"],
                    "elapsed_sec": item["elapsed_sec"],
                    "usage": item["usage"],
                },
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
