from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipeline_services import (
    ImagePipelineOperations,
    MaskPipelineOperations,
    MediaPipelineOperations,
    NarrationPipelineOperations,
    PipelineOperations,
    ProjectPipelineServices,
    StoryboardPipelineOperations,
)


def _recording_operation(name: str, calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]]):
    def operation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((name, args, kwargs))
        return {"operation": name}

    return operation


def test_pipeline_facade_dispatches_through_explicit_operation_groups() -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    operation = lambda name: _recording_operation(name, calls)
    operations = PipelineOperations(
        storyboard=StoryboardPipelineOperations(
            script_plan=operation("storyboard_script"),
            visual_plan=operation("storyboard_visual"),
            compose_contract=operation("storyboard_compose"),
        ),
        images=ImagePipelineOperations(
            slide_prompts=operation("image_prompts"),
            generate_slide_image=operation("generate_image"),
            confirm_images=operation("confirm_images"),
        ),
        mask=MaskPipelineOperations(
            get_result=operation("mask_manifest"),
            repair_result=operation("repair_mask_manifest"),
            update_result=operation("build_mask_assets"),
        ),
        narration=NarrationPipelineOperations(
            get_result=operation("narration"),
            repair_result=operation("repair_narration"),
            initialize=operation("init_narration"),
            annotate=operation("annotate_narration"),
            update_result=operation("save_narration"),
        ),
        media=MediaPipelineOperations(
            synthesize_audio=operation("synthesize_audio"),
            confirm_audio=operation("confirm_audio"),
            render_video=operation("render_video"),
            render_video_status=operation("render_video_status"),
        ),
    )
    project = SimpleNamespace(id="project-1")

    class Query:
        def filter(self, *_args: Any, **_kwargs: Any) -> "Query":
            return self

        def first(self) -> Any:
            return project

    class Db:
        def query(self, *_args: Any, **_kwargs: Any) -> Query:
            return Query()

    db = Db()
    services = ProjectPipelineServices(operations, db, "project-1")

    assert services.storyboard_script()["operation"] == "storyboard_script"
    assert services.storyboard_visual()["operation"] == "storyboard_visual"
    assert services.storyboard_compose()["operation"] == "storyboard_compose"
    assert services.image_prompts()["operation"] == "image_prompts"
    assert services.generate_image("slide-1", "prompt")["operation"] == "generate_image"
    assert services.confirm_images()["operation"] == "confirm_images"
    assert services.mask_manifest()["operation"] == "mask_manifest"
    assert services.repair_mask_manifest()["operation"] == "repair_mask_manifest"
    assert services.build_mask_assets({"slides": []})["operation"] == "build_mask_assets"
    assert services.narration()["operation"] == "narration"
    assert services.repair_narration()["operation"] == "repair_narration"
    assert services.init_narration()["operation"] == "init_narration"
    assert services.annotate_narration({"slide-1": []})["operation"] == "annotate_narration"
    assert services.save_narration({"slide-1": []})["operation"] == "save_narration"
    assert services.synthesize_audio()["operation"] == "synthesize_audio"
    assert services.confirm_audio()["operation"] == "confirm_audio"
    assert services.render_video()["operation"] == "render_video"
    assert services.render_video_status()["operation"] == "render_video_status"
    assert services.render_video_status("task-1")["operation"] == "render_video_status"

    # [参数顺序修正 20260904] 期望值对齐真实调用 (project_id, db, payload)，
    # 与 storyboard_service.execute_step2_script_plan 签名一致。
    assert calls[0] == ("storyboard_script", ("project-1", db, {}), {})
    assert calls[4] == (
        "generate_image",
        ("project-1",),
        {"slide_id": "slide-1", "prompt": "prompt", "preview": False, "db": db},
    )
    from mask_manifest_service import mask_manifest_digest

    assert calls[7] == ("repair_mask_manifest", (project,), {"db": db})
    assert calls[8] == (
        "build_mask_assets",
        (project, {"slides": [], "expected_manifest_sha256": mask_manifest_digest({"slides": []})}),
        {"build_assets": True, "db": db},
    )
    # [参数顺序修正 20260904] confirm_audio 实际调用为 (project_id, db, payload)。
    assert calls[15] == (
        "confirm_audio",
        ("project-1", db, {"confirmation_mode": "automatic_technical"}),
        {},
    )
    assert not hasattr(services, "server")
    assert not hasattr(services, "server_module")


def test_pipeline_facade_source_has_no_server_module_dependency() -> None:
    source = (ROOT / "pipeline_services.py").read_text(encoding="utf-8")
    assert "ModuleType" not in source
    assert "server_module" not in source
    assert "self.server" not in source


def test_production_audio_facade_passes_current_owner_and_defers_timeline(monkeypatch) -> None:
    import generation_control
    import server
    import tts_service
    from pipeline_services import get_project_pipeline_services

    assert server.app
    project_id = "fixture-audio-owner"
    calls = []

    def synthesize(pid, _db, *, bind_timeline=True):
        calls.append(("synthesize", pid, bind_timeline, generation_control.status(pid, "tts")["active"]))
        return {"success": True}

    def confirm(pid, *, db, payload):
        calls.append(("confirm", pid, payload["confirmation_mode"], generation_control.status(pid, "tts")["active"]))
        return {"success": True}

    monkeypatch.setattr(tts_service, "synthesize_tts_resumable", synthesize)
    monkeypatch.setattr(tts_service, "confirm_tts_audio", confirm)
    facade = get_project_pipeline_services(object(), project_id)
    with generation_control.operation(project_id, "tts") as operation_id:
        assert facade.synthesize_audio(bind_timeline=False, operation_id=operation_id)["success"]
        assert facade.confirm_audio(operation_id=operation_id)["success"]
    assert calls == [
        ("synthesize", project_id, False, True),
        ("confirm", project_id, "automatic_technical", True),
    ]
    assert not generation_control.status(project_id, "tts")["active"]
