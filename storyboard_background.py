"""Storyboard background settings service and explicit routes.

Background settings are stored per project and applied to prompt files and
reveal_manifest canvas metadata. The generated visual_draft remains pure white
for Mask stability; image backgrounds are stored as separate project assets.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Annotated, Any

from account_context import get_current_account_id
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageOps
from sqlalchemy.orm import Session

from ai_provider_service import open_validated_image, save_image_atomically
from canvas_profile_service import get_project_canvas
from config_import_transaction import FileRollback
from database import Project, get_db
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_storage import safe_child

router = APIRouter()
CONFIG_NAME = "storyboard_background.json"
IMAGE_NAME = "storyboard_background.png"
ORIGINAL_IMAGE_NAME = "storyboard_background_original.png"
PROMPT_START = "<!-- STORYBOARD_BACKGROUND_POLICY_START -->"
PROMPT_END = "<!-- STORYBOARD_BACKGROUND_POLICY_END -->"
DEFAULT_COLOR = "#FFFFFF"
MAX_BACKGROUND_BYTES = 12 * 1024 * 1024


def _read_json(path: Path, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return dict(fallback or {})
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return dict(fallback or {})
    return value if isinstance(value, dict) else dict(fallback or {})


def _write_json(path: Path, value: dict[str, Any]) -> None:
    write_json_atomic(path, value)


def _normalize_color(value: Any, fallback: str = DEFAULT_COLOR) -> str:
    text = str(value or "").strip().upper()
    return text if re.fullmatch(r"#[0-9A-F]{6}", text) else fallback


def _normalize_mode(value: Any) -> str:
    return "image" if str(value or "solid").strip().lower() == "image" else "solid"


def _run_dir(project: Any) -> Path:
    return Path(str(project.run_dir)).resolve()


def _config_path(run_dir: Path) -> Path:
    return run_dir / "planning" / CONFIG_NAME


def _image_path(run_dir: Path) -> Path:
    return run_dir / "planning" / IMAGE_NAME


def _original_image_path(run_dir: Path) -> Path:
    return run_dir / "planning" / ORIGINAL_IMAGE_NAME


def _image_url(project_id: Any) -> str:
    return f"/api/projects/{project_id}/storyboard-background/image?t={time.time_ns()}"


def _read_config(run_dir: Path, project_id: Any | None = None) -> dict[str, Any]:
    payload = _read_json(_config_path(run_dir), {})
    exists = _image_path(run_dir).exists() or _original_image_path(run_dir).exists()
    mode = _normalize_mode(payload.get("mode"))
    if mode == "image" and not exists:
        mode = "solid"
    return {
        "mode": mode,
        "solid_color": _normalize_color(payload.get("solid_color"), DEFAULT_COLOR),
        "image_fit": str(payload.get("image_fit") or "cover"),
        "image_exists": exists,
        "image_url": _image_url(project_id) if exists and project_id is not None else "",
        "generation_policy": "keep_visual_draft_white_for_mask",
    }


def _fit_image(data: bytes, size: tuple[int, int] = (1920, 1080), fit: str = "cover") -> Image.Image:
    import io
    source = Image.open(io.BytesIO(data)).convert("RGB")
    tw, th = size
    sw, sh = source.size
    if fit == "contain":
        scale = min(tw / sw, th / sh)
        nw, nh = max(1, int(sw * scale)), max(1, int(sh * scale))
        out = Image.new("RGB", size, (255, 255, 255))
        resized = source.resize((nw, nh), Image.Resampling.LANCZOS)
        out.paste(resized, ((tw - nw) // 2, (th - nh) // 2))
        return out
    # Crop *before* upscaling; a tall, thin PNG must not allocate a giant intermediate.
    return ImageOps.fit(source, size, method=Image.Resampling.LANCZOS)


def _render_background_image(run_dir: Path, fit: str, canvas: dict[str, Any] | None = None) -> None:
    original = _original_image_path(run_dir)
    rendered = _image_path(run_dir)
    if not original.exists():
        if rendered.exists():
            original.parent.mkdir(parents=True, exist_ok=True)
            original.write_bytes(rendered.read_bytes())
        else:
            return
    target = (int(canvas.get("width", 1920)), int(canvas.get("height", 1080))) if canvas else (1920, 1080)
    image = _fit_image(original.read_bytes(), target, fit)
    rendered.parent.mkdir(parents=True, exist_ok=True)
    save_image_atomically(image, str(rendered))


def _prompt_block(config: dict[str, Any]) -> str:
    if config.get("mode") == "image":
        body = """Storyboard background mode: image background.
- Keep visual_draft.png generation on a clean pure-white #FFFFFF outer canvas so AI Mask and manual Mask cutout remain reliable.
- Do not bake the uploaded background image into the generated visual elements.
- The project stores planning/storyboard_background.png as the final background asset for downstream composition.
- Keep all icons, text, arrows, labels, and cards visually separated; do not let elements stick together."""
    else:
        color = _normalize_color(config.get("solid_color"), DEFAULT_COLOR)
        body = f"""Storyboard background mode: solid color {color}.
- Keep visual_draft.png generation on a clean pure-white #FFFFFF outer canvas so AI Mask and manual Mask cutout remain reliable.
- Downstream Reveal/video composition should replace the connected white outer background with solid color {color}.
- Do not draw texture, gradient, shadow, or off-white noise in the outer canvas.
- Keep all icons, text, arrows, labels, and cards visually separated; do not let elements stick together."""
    return f"\n{PROMPT_START}\n{body}\n{PROMPT_END}\n"


def _patch_prompts(run_dir: Path, config: dict[str, Any]) -> int:
    pattern = re.compile(re.escape(PROMPT_START) + r".*?" + re.escape(PROMPT_END), re.S)
    block = _prompt_block(config).strip()
    count = 0
    for path in sorted((run_dir / "slides").glob("*/visual_prompt.md")):
        try:
            text = path.read_text(encoding="utf-8-sig")
            patched = pattern.sub(block, text) if pattern.search(text) else text.rstrip() + "\n\n" + block + "\n"
            if patched != text:
                path.write_text(patched, encoding="utf-8")
                count += 1
        except (OSError, UnicodeError) as exc:
            raise OSError("无法保存分镜背景约束") from exc
    return count


def _relative(path: Path, run_dir: Path) -> str:
    try:
        return str(path.relative_to(run_dir)).replace("\\", "/")
    except Exception:
        return str(path)


def _patch_manifest(run_dir: Path, config: dict[str, Any]) -> bool:
    path = run_dir / "reveal_manifest.json"
    if not path.exists():
        return False
    # The manifest is shared with Mask editing and reveal building. Keep the
    # complete read-modify-write operation under the shared project lock.
    with project_artifact_lock(run_dir):
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(manifest, dict):
            raise ValueError("Mask 清单格式异常")
        before = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
        canvas = manifest.setdefault("canvas", {})
        if config.get("mode") == "image":
            canvas["background_mode"] = "image"
            canvas["background"] = _normalize_color(config.get("solid_color"), DEFAULT_COLOR)
            canvas["background_image"] = _relative(_image_path(run_dir), run_dir)
            canvas["background_image_fit"] = str(config.get("image_fit") or "cover")
        else:
            canvas["background_mode"] = "solid"
            canvas["background"] = _normalize_color(config.get("solid_color"), DEFAULT_COLOR)
            canvas.pop("background_image", None)
            canvas.pop("background_image_fit", None)
        for slide in manifest.get("slides", []) or []:
            if isinstance(slide, dict):
                slide_canvas = slide.setdefault("canvas", {})
                if config.get("mode") != "image":
                    slide_canvas.pop("background_image", None)
                    slide_canvas.pop("background_image_fit", None)
                slide_canvas.update(canvas)
        if json.dumps(manifest, ensure_ascii=False, sort_keys=True) == before:
            return False
        _write_json(path, manifest)
        return True


def _apply(project: Any, payload: dict[str, Any], original: Image.Image | None = None) -> dict[str, Any]:
    """Publish image, fit, prompts and Mask canvas as one recoverable save."""
    run_dir = _run_dir(project)
    if payload.get("image_fit") is not None and payload["image_fit"] not in ("cover", "contain"):
        raise HTTPException(422, "背景显示方式应为铺满画面或完整显示")
    if payload.get("solid_color") is not None and not _normalize_color(payload["solid_color"], ""):
        raise HTTPException(422, "请填写完整的 6 位背景颜色值")
    with project_artifact_lock(run_dir), FileRollback() as rollback:
        paths = [
            _config_path(run_dir), _original_image_path(run_dir), _image_path(run_dir),
            run_dir / "reveal_manifest.json", *(run_dir / "slides").glob("*/visual_prompt.md"),
        ]
        for path in paths:
            rollback.capture(safe_child(run_dir, path))
        rollback.begin_writes()
        if original is not None:
            save_image_atomically(original, str(_original_image_path(run_dir)))
        return _publish_background(project, payload)


def _publish_background(project: Any, payload: dict[str, Any]) -> dict[str, Any]:
    run_dir = _run_dir(project)
    current = _read_config(run_dir, getattr(project, "id", None))
    mode = _normalize_mode(payload.get("mode", current.get("mode")))
    if mode == "image" and not (_image_path(run_dir).exists() or _original_image_path(run_dir).exists()):
        mode = "solid"
    config = {
        "mode": mode,
        "solid_color": _normalize_color(payload.get("solid_color", current.get("solid_color", DEFAULT_COLOR))),
        "image_fit": str(payload.get("image_fit") or current.get("image_fit") or "cover"),
        "generation_policy": "keep_visual_draft_white_for_mask",
    }
    if mode == "image":
        _render_background_image(run_dir, config["image_fit"], get_project_canvas(project))
    _write_json(_config_path(run_dir), config)
    config = _read_config(run_dir, getattr(project, "id", None))
    config["patched_prompt_count"] = _patch_prompts(run_dir, config)
    config["manifest_updated"] = _patch_manifest(run_dir, config)
    return config


def _project_or_404(db: Session, project_id: str) -> Project:
    """按 id + 当前账号读取项目(R5-001 闭环)。"""
    project = (
        db.query(Project)
        .filter(
            Project.id == project_id,
            Project.account_id == get_current_account_id(),
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


@router.get("/api/projects/{project_id}/storyboard-background")
def get_background(
    project_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    project = _project_or_404(db, project_id)
    with project_artifact_lock(project.run_dir):
        return {
            "success": True,
            "background": _read_config(_run_dir(project), project.id),
        }


@router.put("/api/projects/{project_id}/storyboard-background")
def put_background(
    project_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    project = _project_or_404(db, project_id)
    return {
        "success": True,
        "background": _apply(
            project,
            payload if isinstance(payload, dict) else {},
        ),
    }


@router.post("/api/projects/{project_id}/storyboard-background/image")
async def upload_background(
    project_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    image_fit: Annotated[str | None, Form()] = None,
    solid_color: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    project = _project_or_404(db, project_id)
    content_type = str(file.content_type or "").lower()
    if content_type and not content_type.startswith("image/"):
        raise HTTPException(status_code=415, detail="背景文件必须是图片")
    data = await file.read(MAX_BACKGROUND_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="背景图片为空")
    if len(data) > MAX_BACKGROUND_BYTES:
        raise HTTPException(
            status_code=413,
            detail="背景图片超过 12MB，请压缩后再上传",
        )
    try:
        with open_validated_image(data) as image:
            original = image.convert("RGB")
    except (ValueError, OSError, SyntaxError) as exc:
        raise HTTPException(400, "无法读取背景图片，请选择有效的 JPG、PNG 或 WEBP 文件。") from exc
    settings = {"mode": "image"}
    if image_fit is not None:
        settings["image_fit"] = image_fit
    if solid_color is not None:
        settings["solid_color"] = solid_color
    return {"success": True, "background": _apply(project, settings, original)}


@router.get("/api/projects/{project_id}/storyboard-background/image")
def get_background_image(
    project_id: str,
    db: Session = Depends(get_db),
) -> FileResponse:
    project = _project_or_404(db, project_id)
    path = _image_path(_run_dir(project))
    if not path.exists():
        raise HTTPException(status_code=404, detail="背景图片不存在")
    return FileResponse(str(path), media_type="image/png")
