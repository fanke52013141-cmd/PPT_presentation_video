"""Step 3 image-style reference storage service.

Deleting or clearing references also synchronizes
``planning/step3_image_style.json``.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from contextlib import contextmanager
import time
from pathlib import Path
from typing import Any

from artifact_fingerprint import sha256_file, sha256_json
from config_import_transaction import FileRollback
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_storage import safe_child

REFERENCE_DIRNAME = "style_references"
REFERENCE_MANIFEST = "project_style_references.json"
STEP3_STYLE_STATE = "step3_image_style.json"
STYLE_REFERENCE_VERSION = "step3_style_references_v1"
LEGACY_STYLE_REFERENCE_VERSION = "project_style_references_v1"


def read_reference_json(path: Path, fallback: Any) -> Any:
    """Read a reference manifest/profile, preserving a valid JSON null or scalar."""
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return fallback


def _write_json(path: Path, value: Any) -> None:
    write_json_atomic(path, value)


def _run_dir(project: Any) -> Path:
    return Path(str(project.run_dir)).resolve()


def _manifest_path(project: Any) -> Path:
    return _run_dir(project) / "planning" / REFERENCE_MANIFEST


def manifest_path(project: Any) -> Path:
    """公开包装：项目参考图 manifest 路径。"""
    return _manifest_path(project)


def references_dir(project: Any) -> Path:
    """公开包装：项目参考图目录。"""
    return _references_dir(project)


def reference_path(project: Any, index: int) -> Path | None:
    """Resolve the currently published reference, including unique batch names."""
    if index < 1 or index > 3:
        return None
    manifest = _normalize_manifest(project, "")
    for item in manifest["images"]:
        if item["index"] == index:
            path = _safe_reference_path(project, item["filename"])
            return path if path is not None and path.is_file() else None
    return None


def write_normalized_manifest(project: Any, manifest: dict[str, Any]) -> None:
    """公开包装：写入归一化后的参考图 manifest。"""
    _write_normalized_manifest(project, manifest)


def _step3_style_state_path(project: Any) -> Path:
    return _run_dir(project) / "planning" / STEP3_STYLE_STATE


def _references_dir(project: Any) -> Path:
    return _run_dir(project) / "planning" / REFERENCE_DIRNAME


def _safe_text(value: Any, limit: int = 1000) -> str:
    return str(value or "").strip()[:limit]


def _safe_reference_path(project: Any, filename: Any) -> Path | None:
    refs_dir = _references_dir(project).resolve()
    name = Path(_safe_text(filename, 200)).name
    if not name:
        return None
    candidate = (refs_dir / name).resolve()
    try:
        candidate.relative_to(refs_dir)
    except ValueError:
        return None
    return candidate


def _reference_url(project_id: str, index: int) -> str:
    # Legacy route kept for compatibility. Step 3 aliases rewrite this URL for the UI.
    return f"/api/projects/{project_id}/project-profile/image-style/reference-images/{index}?t={int(time.time())}"


def _normalize_manifest(project: Any, project_id: str) -> dict[str, Any]:
    manifest = read_reference_json(_manifest_path(project), {})
    if not isinstance(manifest, dict):
        manifest = {}
    images = manifest.get("images") if isinstance(manifest.get("images"), list) else []
    normalized: list[dict[str, Any]] = []
    for item in images:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except Exception:
            continue
        path = _safe_reference_path(project, item.get("filename"))
        if path is None or not path.exists():
            continue
        normalized.append({
            **item,
            "index": index,
            "filename": path.name,
            "url": _reference_url(project_id, index),
        })
    normalized.sort(key=lambda item: int(item.get("index") or 0))
    return {
        "version": STYLE_REFERENCE_VERSION,
        "legacy_version": LEGACY_STYLE_REFERENCE_VERSION,
        "scope": "step3_image_style",
        "deprecated_route": True,
        "preferred_route": f"/api/projects/{project_id}/steps/3/image-style/reference-images",
        "updated_at": _safe_text(manifest.get("updated_at"), 80),
        "style_name": _safe_text(manifest.get("style_name"), 120),
        "images": normalized,
    }


def _sync_step3_style_references(project: Any, manifest: dict[str, Any]) -> None:
    state_path = _step3_style_state_path(project)
    state = read_reference_json(state_path, {})
    if not isinstance(state, dict):
        state = {}
    state.setdefault("version", "step3_image_style_v1")
    state.setdefault("source", "reference_images")
    state.setdefault("image_style_profile", {})
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    state["reference_images"] = manifest.get("images", []) if isinstance(manifest.get("images"), list) else []
    state["note"] = "Step 3 owns image style. Project creation does not set image style."
    _write_json(state_path, state)


def _write_normalized_manifest(project: Any, manifest: dict[str, Any]) -> None:
    cleaned = {
        "version": STYLE_REFERENCE_VERSION,
        "legacy_version": LEGACY_STYLE_REFERENCE_VERSION,
        "scope": "step3_image_style",
        "updated_at": _safe_text(manifest.get("updated_at"), 80) or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "style_name": _safe_text(manifest.get("style_name"), 120),
        "images": manifest.get("images", []),
    }
    _write_json(_manifest_path(project), cleaned)
    _sync_step3_style_references(project, cleaned)

    companion_path = _run_dir(project) / "planning" / "project_profile_prompt_companion.json"
    companion = read_reference_json(companion_path, {})
    if not isinstance(companion, dict):
        companion = {}
    companion["style_reference_images"] = cleaned["images"]
    companion["legacy_compatibility_only"] = True
    companion["preferred_state_file"] = f"planning/{STEP3_STYLE_STATE}"
    _write_json(companion_path, companion)


def style_revision(project: Any) -> str:
    """Bind an editor draft to the published style and reference manifest."""
    with project_artifact_lock(project.run_dir):
        return sha256_json({
            "state": sha256_file(_step3_style_state_path(project)),
            "references": sha256_file(_manifest_path(project)),
        })


@contextmanager
def style_publication(project: Any, expected_revision: str | None = None):
    """Serialize publishing the style + reference set; roll back even legacy filenames."""
    root = _run_dir(project)
    with project_artifact_lock(root), FileRollback() as rollback:
        if expected_revision is not None and style_revision(project) != expected_revision:
            raise StaleStyleDraft("图片风格已在其他窗口更新，请重新打开并核对。")
        for path in (
            _references_dir(project), _manifest_path(project), _step3_style_state_path(project),
            root / "planning/project_profile_prompt_companion.json",
        ):
            if safe_child(root, path) != path:
                raise ValueError("风格参考图目录异常")
            rollback.capture(path)
        rollback.begin_writes()
        yield


class StaleStyleDraft(ValueError):
    """The current published style differs from the reviewed version."""


def publish_uploaded_images(project: Any, staging: Path, images: list[dict], style: dict) -> None:
    """Publish a fully validated, uniquely named batch under style_publication."""
    old = _normalize_manifest(project, "")["images"]
    refs_dir = _references_dir(project)
    refs_dir.mkdir(parents=True, exist_ok=True)
    for item in images:
        filename = item["filename"]
        shutil.copyfile(staging / filename, refs_dir / filename)
    write_normalized_manifest(project, {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "style_name": style.get("style_name") or "手动上传参考图",
        "images": images,
    })
    for item in old:
        path = _safe_reference_path(project, item["filename"])
        if path is not None:
            path.unlink(missing_ok=True)


def retain_reference_indices(project: Any, project_id: str, indices: list[int]) -> None:
    """Keep a subset of current references without re-encoding or re-uploading."""
    manifest = _normalize_manifest(project, project_id)
    current = {image["index"]: image for image in manifest["images"]}
    if any(index not in current for index in indices):
        raise StaleStyleDraft("参考图已变更，请重新打开并核对。")
    if set(indices) == set(current):
        return
    manifest["images"] = [image for index, image in current.items() if index in indices]
    manifest["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_normalized_manifest(project, manifest)
    for index in current.keys() - set(indices):
        path = _safe_reference_path(project, current[index]["filename"])
        if path is not None:
            path.unlink(missing_ok=True)


def _delete_reference(project: Any, project_id: str, index: int) -> dict[str, Any]:
    if index < 1 or index > 3:
        raise ValueError("参考图索引必须是 1-3")
    manifest = _normalize_manifest(project, project_id)
    kept = []
    deleted = False
    for item in manifest.get("images", []):
        if int(item.get("index") or 0) == index:
            path = _safe_reference_path(project, item.get("filename"))
            if path is not None:
                try:
                    if path.exists() and path.is_file():
                        path.unlink()
                except OSError:
                    pass
            deleted = True
            continue
        kept.append(item)
    manifest["images"] = kept
    manifest["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_normalized_manifest(project, manifest)
    result = _normalize_manifest(project, project_id)
    result["deleted"] = deleted
    return result


def _delete_all_references(project: Any, project_id: str) -> dict[str, Any]:
    refs_dir = _references_dir(project).resolve()
    deleted_count = 0
    if refs_dir.exists():
        for path in refs_dir.glob("style_reference_*.png"):
            try:
                if path.resolve().is_file() and path.resolve().parent == refs_dir:
                    path.unlink()
                    deleted_count += 1
            except OSError:
                pass
    manifest = {
        "version": STYLE_REFERENCE_VERSION,
        "legacy_version": LEGACY_STYLE_REFERENCE_VERSION,
        "scope": "step3_image_style",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "images": [],
    }
    _write_normalized_manifest(project, manifest)
    result = _normalize_manifest(project, project_id)
    result["deleted_count"] = deleted_count
    return result

def delete_all_references(*args: Any, **kwargs: Any) -> Any:
    """公开包装（审查 L-06）：路由与服务经公开名调用。"""
    return _delete_all_references(*args, **kwargs)

def delete_reference(*args: Any, **kwargs: Any) -> Any:
    """公开包装（审查 L-06）：路由与服务经公开名调用。"""
    return _delete_reference(*args, **kwargs)


@contextmanager
def reference_metadata_publication(project, paths):
    """Serialize metadata publication and restore previous bytes on write failure.

    Generated assets have unique filenames, so a failed batch cannot overwrite
    assets referenced by the previous manifest. This is process-local rollback.
    """
    from pipeline_lifecycle import project_artifact_lock

    with project_artifact_lock(project.run_dir):
        before = {Path(path): Path(path).read_bytes() if Path(path).exists() else None for path in paths}
        try:
            yield
        except Exception:
            for path, content in before.items():
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    pending = path.with_name(path.name + "." + uuid.uuid4().hex + ".rollback")
                    try:
                        pending.write_bytes(content)
                        os.replace(pending, path)
                    finally:
                        pending.unlink(missing_ok=True)
            raise
