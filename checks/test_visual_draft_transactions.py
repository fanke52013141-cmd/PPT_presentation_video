"""Synthetic, offline publication and rollback checks for Step 3."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException, UploadFile
from PIL import Image
import pytest

import ai_provider_service
import project_style_reference_service as generation
import project_style_reference_store as store
import project_style_routes as routes
import storyboard_background as background


def png(color):
    output = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(output, "PNG")
    return output.getvalue()


def file(data):
    return UploadFile(filename="image.png", file=io.BytesIO(data), headers={"content-type": "image/png"})


def snapshot(project):
    root = Path(project.run_dir)
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def project(tmp_path, monkeypatch):
    obj = SimpleNamespace(run_dir=str(tmp_path), id="test", canvas_profile="landscape_16_9")
    for module in (background, routes):
        monkeypatch.setattr(module, "_project_or_404", lambda *_: obj)
        monkeypatch.setattr(module, "get_project_canvas", lambda _: {"width": 160, "height": 90})
    monkeypatch.setattr(routes, "_context", lambda: SimpleNamespace(
        process_and_save_image=ai_provider_service.process_and_save_image,
    ))
    return obj


def upload(project, revision, *images, text="original"):
    style = json.dumps({"system_content": text}) if text else None
    return asyncio.run(routes.upload_step3_reference_images(
        project.id, [file(data) for data in images], None, style, revision,
    ))


def test_reference_set_only_changes_on_successful_apply(project, monkeypatch):
    initial = store.style_revision(project)
    saved = upload(project, initial, png("blue"), png("yellow"))
    current = saved["style_revision"]
    assert current != initial
    before = snapshot(project)
    with pytest.raises(HTTPException) as error:
        upload(project, current, png("green"), b"broken", text="invalid")
    assert error.value.status_code == 400
    assert before == snapshot(project)
    with pytest.raises(HTTPException) as error:
        upload(project, initial, png("green"), text="stale")
    assert error.value.status_code == 409
    assert before == snapshot(project)

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_normalized_manifest", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            upload(project, current, png("red"), text="new style")
    assert before == snapshot(project)
    applied = upload(project, current, png("green"), text="new style")
    assert applied["style"]["system_content"] == "new style"
    assert len(applied["references"]["images"]) == 1
    assert applied["style_revision"] != current


def test_reference_only_draft_can_remove_last_picture(project):
    result = upload(project, store.style_revision(project), png("blue"), text=None)
    routes.put_step3_image_style(project.id, {
        "retain_reference_indices": [], "expected_style_revision": result["style_revision"],
    }, None)
    assert routes.list_step3_reference_images(project.id, None)["references"]["images"] == []


def test_generated_preview_does_not_publish_images(project, monkeypatch):
    upload(project, store.style_revision(project), png("blue"))
    before = snapshot(project)
    monkeypatch.setattr(generation, "_reference_prompts", lambda *_: ["scene"])
    monkeypatch.setattr(generation, "_read_reference_generation_system_content", lambda _: "style")
    client = Mock()
    deps = SimpleNamespace(
        get_setting=lambda key, default=None: {"image_api_key": "test"}.get(key, default),
        get_openai_client=lambda **_: client, generate_image_response=lambda **_: png("red"),
        extract_image_bytes_from_response=lambda value: value,
        process_and_save_image=lambda value, path, **_: Path(path).write_bytes(value),
        http_exception=HTTPException,
    )
    preview = generation._generate_reference_images(deps, project, project.id, {
        "count": 1, "preview_only": True, "style": {"system_content": "draft"},
    })
    assert base64.b64decode(preview["images"][0]["png_base64"]) == png("red")
    assert before == snapshot(project)
    client.close.assert_called_once()


def test_failed_background_cannot_publish_mode_or_partial_files(project, monkeypatch):
    root = Path(project.run_dir)
    (root / "reveal_manifest.json").write_text('{"slides": []}', encoding="utf-8")
    prompt = root / "slides/slide_001/visual_prompt.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("diagram", encoding="utf-8")

    def publish(data, mode):
        return asyncio.run(background.upload_background(project.id, file(data), None, mode))

    saved = publish(png("blue"), "contain")
    assert saved["background"]["image_fit"] == "contain"
    before = snapshot(project)
    with pytest.raises(HTTPException) as error:
        publish(b"not-a-png", "cover")
    assert error.value.status_code == 400
    assert before == snapshot(project)

    with monkeypatch.context() as patch:
        patch.setattr(background, "_patch_manifest", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            publish(png("red"), "cover")
    assert before == snapshot(project)
    assert publish(png("red"), "cover")["background"]["image_fit"] == "cover"
