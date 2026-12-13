"""Project-private, content-addressed originals for the slide image workflow.

The sealed .raw.png is a *working* canvas for the mask engine, not the
uploaded or generated file. Never invert its transforms to guess an original.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import tempfile
from typing import Any

from PIL import Image

from artifact_fingerprint import sha256_bytes, sha256_file
from pipeline_lifecycle import read_json_file
from project_storage import safe_child


def _source_path(root: str | Path, digest: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("图片来源校验码无效")
    return safe_child(root, "recovery", "image-originals", f"{digest}.source")


def preserve_original(root: str | Path, content: bytes) -> None:
    """Publish once inside the project write lock, before promoting a draft."""
    digest = sha256_bytes(content)
    path = _source_path(root, digest)
    if path.exists():
        if sha256_file(path) != digest:
            raise ValueError("已保存的图片原件校验失败，请先检查项目文件；未覆盖原件。")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    staging = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def verified_original(root: str | Path, directory: Path) -> Path | None:
    """An old raw/archive file counts only if it matches the original byte hash."""
    record = read_json_file(directory / "visual_provenance.json")
    if not isinstance(record, dict) or record.get("regional_repair"):
        return None
    digest = str(record.get("source_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    for path in (_source_path(root, digest), safe_child(directory, "visual_draft.raw.png"),
                 safe_child(directory, "visual_draft.png")):
        if path.is_file() and sha256_file(path) == digest:
            return path
    return None


def original_metadata(root: str | Path, directory: Path) -> dict[str, Any] | None:
    source = verified_original(root, directory)
    if source is None:
        return None
    try:
        with Image.open(source) as image:
            ext = {"JPEG": "jpg", "WEBP": "webp", "PNG": "png", "BMP": "bmp",
                   "GIF": "gif", "TIFF": "tif", "AVIF": "avif"}.get(image.format, "bin")
            return {"extension": ext, "width": image.width, "height": image.height}
    except (OSError, Image.DecompressionBombError):
        return None
