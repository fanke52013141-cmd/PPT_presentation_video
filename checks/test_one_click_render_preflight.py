"""Read-only launch gates and real render routing with no provider or npm access."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from checks.test_remotion_slide_cache import _make_runner, _sample_props
import one_click_orchestrator as pipeline
import one_click_resume_policy as resume
import remotion_runner as renderer
import render_runtime
from video_acceleration import VideoEncoderSelection


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture()
def job(tmp_path):
    root = tmp_path / "project"
    (root / "inputs").mkdir(parents=True)
    (root / "inputs/article.md").write_text("已经导入的文章", encoding="utf-8")
    project = SimpleNamespace(id="test", run_dir=str(root), manual_pause_steps="[]")
    deps = SimpleNamespace(
        repo_root=tmp_path, read_project_article_source=lambda *a, **kw: None,
        resolve_media_tool=lambda name: name, get_setting={}.get,
    )
    _save(root / "visual_settings.json", {"subtitle_style": {"enabled": False}})
    return root, project, deps


def test_review_gates_then_render_only_do_not_need_unrelated_credentials(job):
    root, project, deps = job
    deps.get_setting = {"llm_api_key": "fixture"}.get
    state = {"stop_at": "storyboard_review"}
    planned = pipeline._planned_stages(project, state, 0)
    assert planned == {"preflight", "storyboard"}
    assert not pipeline._preflight_errors(deps, project, planned=planned, restart=True)

    project.manual_pause_steps = '["digital_human"]'
    assert "render" not in pipeline._planned_stages(project, {}, 0)
    assert "render" in pipeline._planned_stages(project, {"manual_pause_resumed": ["digital_human"]}, 0)
    project.manual_pause_steps = '["storyboard"]'
    deps.get_setting = lambda *_: pytest.fail("paused project must not read credentials")
    paused = pipeline._planned_stages(project, {}, 0)
    assert paused == {"preflight"}
    assert not pipeline._preflight_errors(deps, project, planned=paused)

    _save(root / "planning/project_config.json", {"payload": {
        "schema_version": "creation_config_v1",
        "model_bindings": {"image_generation": {}, "storyboard": {}, "tts": {}},
    }})
    assert not pipeline._preflight_errors(deps, project, planned={"render"})
    assert not pipeline._preflight_errors(deps, project, planned={"annotation", "render"})


@pytest.mark.parametrize(("stage", "expected"), [
    ("storyboard", "LLM API Key"), ("images", "图片生成 API Key"), ("tts", "TTS API Key"),
])
def test_missing_key_targets_only_the_requested_provider(job, stage, expected):
    _, project, deps = job
    errors = pipeline._preflight_errors(deps, project, planned={stage})
    assert len(errors) == 1 and expected in errors[0]


def test_old_preflight_failure_rechecks_the_original_target_but_never_skips_stale_inputs(job, monkeypatch):
    _, project, _ = job
    state = pipeline._initial_status(project.id, "blocked")
    state.update(status="paused", current_stage="preflight", effective_start_stage="render", previous_failed_stage="render")
    monkeypatch.setattr(resume, "inspect_stage_artifacts", lambda *_: [])
    repaired, _ = pipeline._resume_status(project, project.id, "retry", "resume", state)
    assert repaired["effective_start_stage"] == "render"
    monkeypatch.setattr(resume, "inspect_stage_artifacts", lambda _, stage: ["changed"] if stage == "tts" else [])
    rewound, _ = pipeline._resume_status(project, project.id, "edited", "resume", state)
    assert rewound["effective_start_stage"] == "tts"


@pytest.mark.parametrize(("mode", "message"), [("upload", "成品视频"), ("latentsync", "底片")])
def test_presenter_missing_media_blocks_only_the_enabled_render_leg(job, mode, message):
    root, project, deps = job
    config = root / "planning/digital_human.json"
    _save(config, {"enabled": True, "mode": mode})
    errors = pipeline._preflight_errors(deps, project, planned={"render"})
    assert len(errors) == 1 and message in errors[0] and "第 7 步" in errors[0]
    assert not pipeline._preflight_errors(deps, project, planned={"annotation"})
    _save(config, {"enabled": False, "mode": mode})
    assert not pipeline._preflight_errors(deps, project, planned={"render"})
    assert not (root / "planning/digital_human").exists()


def test_presenter_duration_revalidated_against_updated_narration(job, monkeypatch):
    root, project, deps = job
    _save(root / "planning/digital_human.json", {"enabled": True, "mode": "upload"})
    video = root / "planning/digital_human/digi_upload.mp4"
    video.parent.mkdir()
    video.write_bytes(b"local probe fixture")
    monkeypatch.setattr("digital_human_source_service._upload_metadata", lambda _: {"duration_sec": 5.0})
    monkeypatch.setattr("digital_human_source_service._estimate_lesson_duration", lambda _: 12.0)
    deps.get_setting = {"tts_api_key": "fixture"}.get
    assert not pipeline._preflight_errors(deps, project, planned={"tts", "render"})
    assert "短于课程" in pipeline._preflight_errors(deps, project, planned={"render"})[0]


@pytest.mark.parametrize("reason", ["subtitles", "delayed_audio", "layer", "ink", "reveal", "bgm", "cache", "native"])
def test_dynamic_frames_require_the_browser_even_when_most_pages_are_static(job, monkeypatch, reason):
    root, project, deps = job
    _save(root / "planning/visual_contract.json", {"slides": [{"slide_id": "one"}, {"slide_id": "two"}]})
    slide = root / "slides/two"
    monkeypatch.setenv("PATH", str(root / "no-node"))
    assert not pipeline._preflight_errors(deps, project, planned={"render"})
    if reason == "subtitles":
        _save(root / "visual_settings.json", {"subtitle_style": {"enabled": True}})
    elif reason == "delayed_audio":
        _save(slide / "audio_timeline.json", {"audio_start_sec": 0.4})
    elif reason == "layer":
        _save(slide / "scene.json", {"layers": [{"role": "element"}]})
    elif reason == "ink":
        _save(slide / "annotation_timeline.json", {"events": [{"id": "mark"}]})
        _save(root / "planning/annotation_settings.json", {"decision": "no_annotations"})
        assert not pipeline._preflight_errors(deps, project, planned={"render"})
        _save(root / "planning/annotation_settings.json", {"enabled": True})
    elif reason == "reveal":
        _save(slide / "animation_timeline.json", {"events": [{"action": "fade"}]})
    elif reason == "bgm":
        track = root / "background.mp3"
        _save(root / "visual_settings.json", {
            "subtitle_style": {"enabled": False}, "audio_mix": {"bgm_enabled": True, "bgm_path": str(track)},
        })
        assert not pipeline._preflight_errors(deps, project, planned={"render"})
        track.write_bytes(b"available track")
    elif reason == "cache":
        monkeypatch.setenv("PPT_STUDIO_REMOTION_SLIDE_CACHE", "0")
    else:
        monkeypatch.setenv("PPT_STUDIO_STATIC_SLIDE_FFMPEG", "0")

    errors = " ".join(pipeline._preflight_errors(deps, project, planned={"render"}))
    assert "node" in errors and "npx" in errors and "npm ci" in errors
    assert not (deps.repo_root / "scripts").exists()


def test_local_remotion_probe_rejects_partial_install_and_unavailable_browser(tmp_path, monkeypatch):
    remotion = tmp_path / "scripts/remotion"
    modules = remotion / "node_modules"
    for name in ("@remotion/renderer", "@remotion/bundler", "react", "react-dom", "remotion", "@remotion/cli"):
        _save(modules / name / "package.json", {"name": name})
    _save(remotion / "package.json", {"name": "test"})
    _save(remotion / "src/index.tsx", "fixture")
    monkeypatch.setattr(render_runtime.shutil, "which", lambda name: name)
    monkeypatch.setenv("PPT_STUDIO_REMOTION_BROWSER", str(tmp_path / "missing"))
    assert "npm ci" in render_runtime.remotion_runtime_errors(remotion)[0]
    cli = modules / ".bin" / ("remotion.cmd" if sys.platform == "win32" else "remotion")
    _save(cli, "fixture")
    cli.chmod(0o755)
    assert "PPT_STUDIO_REMOTION_BROWSER" in render_runtime.remotion_runtime_errors(remotion)[0]
    monkeypatch.delenv("PPT_STUDIO_REMOTION_BROWSER")
    assert "browser ensure" in render_runtime.remotion_runtime_errors(remotion)[0]
    monkeypatch.setenv("PPT_STUDIO_REMOTION_BROWSER", sys.executable)
    assert not render_runtime.remotion_runtime_errors(remotion)


@pytest.mark.parametrize("route", ["static", "mixed", "whole", "fallback"])
def test_real_runner_selects_dependencies_and_passes_preflight_browser(job, monkeypatch, route):
    root, project, _ = job
    public = root / "public"
    props = _sample_props(public, subtitles_enabled=False)
    runner = _make_runner(root, [])
    if route == "mixed":
        props["slides"][1]["animation_timeline"]["events"] = [{"action": "fade"}]
    if route == "whole":
        monkeypatch.setenv("PPT_STUDIO_REMOTION_SLIDE_CACHE", "0")
    monkeypatch.setenv("PPT_STUDIO_REMOTION_BROWSER", sys.executable)
    encoder = VideoEncoderSelection("libx264", "cpu", False)
    monkeypatch.setattr(runner, "_select_video_encoder", lambda _: encoder)
    monkeypatch.setattr(runner, "_bind_timeline", lambda *_: None)
    monkeypatch.setattr(runner, "_build_remotion_props", lambda *a, **kw: (props, public))
    monkeypatch.setattr(runner, "_validate_render_color", lambda *_: {})
    prepared, browser_calls = [], []
    monkeypatch.setattr(runner, "_ensure_remotion_dependencies", lambda *_: prepared.append("deps"))
    monkeypatch.setattr(runner, "_ensure_remotion_bundle", lambda *_: prepared.append("bundle") or "bundle")

    def write_native(*args):
        if route == "fallback":
            return False
        args[-2].write_bytes(b"native")
        return True

    def run_local(args, **kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"mixed")
        else:
            assert args[1:3] == ["remotion", "render"]
            assert f"--browser-executable={sys.executable}" in args
            Path(args[5]).write_bytes(b"render")
            browser_calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(runner, "_render_static_slide_ffmpeg", write_native)
    monkeypatch.setattr(renderer, "run_subprocess_killable", run_local)
    if route == "fallback":
        with pytest.raises(RuntimeError, match="无法切换至 Remotion"):
            runner.run(project, output_dir=root, set_stage=lambda _: None)
        assert prepared == browser_calls == []
        return
    assert runner.run(project, output_dir=root, set_stage=lambda _: None).output_path.is_file()
    assert prepared == ([] if route == "static" else ["deps", "bundle"])
    assert len(browser_calls) == (0 if route == "static" else 1)


@pytest.mark.parametrize(("start_from", "presenter"), [("", False), ("images", False), ("", True)])
def test_http_worker_blocks_before_paid_generation(tmp_path, monkeypatch, start_from, presenter):
    from dataclasses import replace
    from fastapi.testclient import TestClient
    import server
    from database import Project, SessionLocal

    marker = {"X-PPT-Studio-Request": "1"}
    client = TestClient(server.app)
    created = client.post("/api/projects", json={
        "name": "preflight-only", "production_mode": "one_click", "ai_mode": "auto",
        "review_policy": "none", "manual_pause_steps": [], "presentation_mode": "full_frame",
    }, headers=marker)
    assert created.status_code == 200, created.text
    pid = created.json()["project"]["id"]
    with SessionLocal() as db:
        root = Path(db.get(Project, pid).run_dir)
    (root / "inputs").mkdir(exist_ok=True)
    (root / "inputs/article.md").write_text("在调用上游前停止", encoding="utf-8")
    _save(root / "visual_settings.json", {"subtitle_style": {"enabled": not presenter}})
    if presenter:
        _save(root / "planning/digital_human.json", {"enabled": True, "mode": "upload"})
    calls = []

    class Forbidden:
        def __getattr__(self, name):
            calls.append(name)
            raise AssertionError("preflight must stop all production stages")

    settings = {"llm_api_key": "fixture", "image_api_key": "fixture", "tts_api_key": "fixture"}
    deps = replace(
        pipeline.get_one_click_dependencies(), repo_root=tmp_path, resolve_media_tool=lambda name: name,
        get_setting=settings.get, pipeline_service_factory=lambda *_: Forbidden(),
    )
    monkeypatch.setattr(pipeline, "_DEPENDENCIES", deps)
    url = f"/api/projects/{pid}/one-click-generate"
    start = client.post(url, json={"mode": "restart", "start_from": start_from}, headers=marker)
    assert start.status_code == 200, start.text
    worker = pipeline._registered_worker(pid)
    if worker:
        worker.join(timeout=5)
        assert not worker.is_alive()
    result = client.get(url + "/status").json()["status"]
    assert result["current_stage"] == "preflight" and result["status"] == "paused"
    assert ("成品视频" if presenter else "npm ci") in str(result)
    assert not calls and not (tmp_path / "scripts").exists()
