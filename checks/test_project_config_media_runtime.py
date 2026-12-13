"""Project creation-config runtime coverage for image and TTS providers."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import image_workflow_service as images  # noqa: E402
import tts_service as tts  # noqa: E402


def _project(tmp_path: Path, payload: dict) -> SimpleNamespace:
    run_dir = tmp_path / "runs" / "project-media"
    planning = run_dir / "planning"
    planning.mkdir(parents=True)
    (planning / "project_config.json").write_text(
        json.dumps(
            {
                "package_id": "account-a",
                "version": 1,
                "content_hash": "test-hash",
                "payload": {"schema_version": "creation_config_v1", **payload},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return SimpleNamespace(id="project-media", name="Test", run_dir=str(run_dir))


def _image_connection(_connection_id: str, _revision: int) -> dict:
    return {
        "kind": "image",
        "provider": "openai_compatible",
        "model": "snapshot-image-model",
        "endpoint": "https://image.snapshot.test/v1",
        "credential_ref": "credential://image",
        "public_config": {"image_size": "1536x1024"},
    }


def _tts_connection(_connection_id: str, _revision: int) -> dict:
    return {
        "kind": "tts",
        "provider": "minimax",
        "model": "snapshot-voice-model",
        "endpoint": "https://tts.snapshot.test/v1",
        "credential_ref": "credential://tts",
        "public_config": {"region": "cn"},
    }


@pytest.mark.parametrize("canvas_size", [(1920, 1080), (1080, 1920)])
def test_image_generation_uses_project_connection_and_redacts_credential_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    canvas_size: tuple[int, int],
) -> None:
    project = _project(
        tmp_path,
        {"model_bindings": {"image_generation": {"connection_id": "image-a", "revision": 2}}},
    )
    captured: dict[str, object] = {}
    output_path = tmp_path / "visual_draft.png"

    monkeypatch.setattr(images, "project_or_404", lambda _db, _id: project)
    monkeypatch.setattr(images, "resolve_model_connection", _image_connection)
    monkeypatch.setattr(images, "get_credential", lambda _ref: {"api_key": "image-secret"})
    monkeypatch.setattr(images, "get_setting", lambda key, default=None: {
        "image_api_key": "global-secret",
        "image_base_url": "https://global.invalid/v1",
        "image_model": "global-image-model",
        "image_size": "1024x1024",
    }.get(key, default))
    monkeypatch.setattr(images, "current_slide_file_or_404", lambda *_args: str(output_path))
    monkeypatch.setattr(
        images,
        "get_openai_client",
        lambda **kwargs: captured.setdefault("client", kwargs) or SimpleNamespace(),
    )
    monkeypatch.setattr(images, "generate_image_response", lambda **kwargs: captured.setdefault("request", kwargs) or object())
    monkeypatch.setattr(images, "extract_image_bytes_from_response", lambda _response: b"image")
    monkeypatch.setattr(images, "process_and_save_image", lambda _data, path, **_kwargs: Path(path).write_bytes(b"image"))
    monkeypatch.setattr(
        images,
        "enforce_white_image_region",
        lambda *_args, **_kwargs: {"nonwhite_ratio": 0.0, "cleared": False},
    )
    from canvas_profile_service import get_canvas_profile
    import image_layout_service
    from contextlib import nullcontext
    monkeypatch.setattr(images, "reveal_lock_for", lambda *_: nullcontext())
    monkeypatch.setattr(images, "archive_current_slide_image", lambda *_args, **_kwargs: None)
    profile = "landscape_16_9" if canvas_size[0] > canvas_size[1] else "portrait_9_16"
    monkeypatch.setattr(image_layout_service, "fit_generated_body_to_safe_area", lambda *_: False)
    monkeypatch.setattr(images, "get_project_canvas", lambda _project: get_canvas_profile(profile))
    monkeypatch.setattr(images, "project_reference_paths", lambda _project: [])
    monkeypatch.setattr(images, "active_style_reference_paths", lambda: [])
    monkeypatch.setattr(images, "ip_character_reference_paths", lambda *_args: [])
    monkeypatch.setattr(images, "render_ip_character_prompt", lambda *_args: "")
    monkeypatch.setattr(images, "read_style_tokens_data", lambda: {})
    monkeypatch.setattr(images, "write_visual_provenance", lambda *_args, **kwargs: captured.setdefault("provenance", kwargs))
    monkeypatch.setattr(images, "mark_slide_image_changed", lambda *_args: None)

    result = images.generate_slide_image("project-media", "slide_001", "draw", False, object())

    assert result["success"] is True
    assert captured["client"] == {
        "api_key": "image-secret",
        "base_url": "https://image.snapshot.test/v1",
        "timeout": 180.0,
    }
    assert captured["provenance"]["model"] == "snapshot-image-model"
    assert captured["request"]["size"] == f"{canvas_size[0]}x{canvas_size[1]}"

    monkeypatch.setattr(
        images,
        "generate_image_response",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("provider exposed image-secret")),
    )
    with caplog.at_level(logging.ERROR), pytest.raises(images.HTTPException) as exc_info:
        images.generate_slide_image("project-media", "slide_001", "draw", False, object())
    assert "image-secret" not in exc_info.value.detail
    assert "image-secret" not in caplog.text


def test_image_runtime_without_snapshot_binding_keeps_global_fallback(tmp_path: Path) -> None:
    project = SimpleNamespace(run_dir=str(tmp_path / "legacy"))
    assert images._project_image_runtime(project) is None


def test_required_style_references_block_an_unsupported_image_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(
        tmp_path,
        {
            "model_bindings": {
                "image_generation": {"connection_id": "image-a", "revision": 1}
            },
            "image_style": {
                "template_id": "handdrawn",
                "version": 1,
                "reference_policy": "required",
                "minimum_reference_images": 1,
            },
        },
    )
    reference = tmp_path / "reference.png"
    reference.write_bytes(b"reference")
    monkeypatch.setattr(images, "project_or_404", lambda _db, _id: project)
    monkeypatch.setattr(
        images,
        "resolve_model_connection",
        lambda *_args: {
            **_image_connection("", 1),
            "public_config": {
                "image_size": "1024x1024",
                "supports_reference_images": False,
            },
        },
    )
    monkeypatch.setattr(images, "get_credential", lambda _ref: {"api_key": "secret"})
    monkeypatch.setattr(images, "current_slide_file_or_404", lambda *_args: str(tmp_path / "out.png"))
    monkeypatch.setattr(images, "get_openai_client", lambda **_kwargs: SimpleNamespace())
    monkeypatch.setattr(images, "project_reference_paths", lambda _project: [str(reference)])
    monkeypatch.setattr(images, "ip_character_reference_paths", lambda *_args: [])
    monkeypatch.setattr(images, "render_ip_character_prompt", lambda *_args: "")

    with pytest.raises(images.HTTPException) as exc_info:
        images.generate_slide_image("project-media", "slide_001", "draw", False, object())

    assert exc_info.value.status_code == 409
    assert "未启用参考图能力" in exc_info.value.detail


def test_tts_generation_uses_project_voice_settings_and_redacts_failed_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(
        tmp_path,
        {
            "model_bindings": {"tts": {"connection_id": "voice-a", "revision": 3}},
            "tts": {
                "voice_id": "snapshot-voice-id",
                "speed": 1.15,
                "volume": 0.9,
                "pitch": 2,
                "region": "shanghai",
                "provider_extra": "snapshot-extra",
            },
        },
    )
    contract_path = Path(project.run_dir) / "planning" / "visual_contract.json"
    contract_path.write_text(json.dumps({"slides": [{"slide_id": "slide_001"}]}), encoding="utf-8")
    captured: dict[str, object] = {}
    logs: list[dict] = []
    status_calls = 0

    monkeypatch.setattr(tts, "project_or_404", lambda _db, _id: project)
    monkeypatch.setattr(tts, "resolve_model_connection", _tts_connection)
    monkeypatch.setattr(tts, "get_credential", lambda _ref: {"api_key": "tts-secret"})
    monkeypatch.setattr(tts, "normalize_tts_provider", lambda value: value)
    monkeypatch.setattr(tts, "tts_provider_defaults", lambda _provider: {"endpoint": "default", "model": "default", "voice_id": "default"})
    monkeypatch.setattr(tts, "TTS_PROVIDER_DEFAULTS", {"minimax": {}})
    monkeypatch.setattr(
        tts,
        "first_non_empty",
        lambda *values: next((str(value).strip() for value in values if str(value or "").strip()), ""),
    )
    monkeypatch.setattr(tts, "get_setting", lambda _key, default=None: "global-value" if default is None else default)
    monkeypatch.setattr(tts, "sync_narration_beats_to_contract", lambda *_args: None)
    monkeypatch.setattr(tts.invalidation_service, "narration_synthesis_started", lambda _project: None)
    slide_dir = Path(project.run_dir) / "slides" / "slide_001"
    slide_dir.mkdir(parents=True, exist_ok=True)
    text_path = slide_dir / "tts_text.txt"
    text_path.write_text("test narration", encoding="utf-8")
    monkeypatch.setattr(tts, "slide_tts_artifact_paths", lambda *_args: {
        "text": str(text_path),
        "audio": str(slide_dir / "voice.mp3"),
        "metadata": str(slide_dir / "tts_metadata.json"),
        "srt": str(slide_dir / "subtitles.srt"),
        "timeline": str(slide_dir / "audio_timeline.json"),
    })
    monkeypatch.setattr(tts, "ensure_slide_tts_text_file", lambda *_args: str(text_path))

    def artifact_status(*_args):
        nonlocal status_calls
        status_calls += 1
        return {"complete": status_calls > 1, "audio_exists": False, "missing_artifacts": [], "stale": False, "slide_id": "slide_001"}

    monkeypatch.setattr(tts, "slide_tts_artifact_status", artifact_status)
    monkeypatch.setattr(tts, "remove_tts_artifacts", lambda _paths: None)
    monkeypatch.setattr(tts, "rewrite_audio_timeline_by_beats", lambda *_args: None)
    monkeypatch.setattr(tts, "provider_tts_command", lambda **kwargs: captured.setdefault("command", kwargs) or [])
    monkeypatch.setattr(tts, "provider_tts_environment", lambda api, secret: captured.setdefault("environment", {"api": api, "secret": secret}))
    monkeypatch.setattr(tts, "run_tts_command_with_retries", lambda *_args, **_kwargs: {"ok": False, "stderr": "provider tts-secret failed", "stdout": "", "attempts": 1, "returncode": 1})
    monkeypatch.setattr(tts, "write_project_log", lambda *_args, **kwargs: logs.append(kwargs))
    monkeypatch.setattr(tts, "mark_step_retry_needed", lambda *_args: None)

    from checks.tts_scene_fixture import seed_scene_timelines
    seed_scene_timelines(project.run_dir, "slide_001")
    result = tts.synthesize_tts_resumable("project-media", SimpleNamespace(commit=lambda: None))

    command = captured["command"]
    assert command["endpoint"] == "https://tts.snapshot.test/v1"
    assert command["model"] == "snapshot-voice-model"
    assert command["voice_id"] == "snapshot-voice-id"
    assert command["speed"] == "1.15"
    assert command["volume"] == "0.9"
    assert command["pitch"] == "2"
    assert command["region"] == "shanghai"
    assert command["provider_extra"] == "snapshot-extra"
    assert captured["environment"]["api"] == "tts-secret"
    assert captured["environment"]["secret"] == ""
    # One MiniMax job at the free-tier 10 RPM budget polls no faster than the
    # calculated 10 seconds, rather than the historical two-second loop.
    assert captured["environment"]["MINIMAX_TTS_POLL_INTERVAL_SEC"] == "10.0"
    # MiniMax 语音必须受**网关全局**额度治理，而不是只靠项目级线程数：
    # 额度是 10 请求/分钟，单页异步合成要 4-7 次请求，线程数再多也不会更快。
    start_log = next(item for item in logs if "concurrency" in item)
    assert start_log["governed_by_gateway"] is True
    assert start_log["reserved_cost_per_page"] is not None
    assert "tts-secret" not in result["failed"][0]["error"]
    assert all("tts-secret" not in repr(item) for item in logs)


def test_tts_runtime_without_snapshot_binding_keeps_global_fallback(tmp_path: Path) -> None:
    project = SimpleNamespace(run_dir=str(tmp_path / "legacy"))
    assert tts._project_tts_runtime(project) is None


def test_tts_audio_cache_is_invalidated_when_voice_changes(tmp_path: Path) -> None:
    metadata = tmp_path / "tts_metadata.json"
    metadata.write_text(
        json.dumps({
            "request": {
                "endpoint": "https://tts.example/v1",
                "model": "speech-2.8-hd",
                "voice_id": "old-voice",
                "clone_voice_id": "",
                "speed": 1,
                "volume": 1,
                "pitch": 0,
            }
        }),
        encoding="utf-8",
    )
    base = {
        "endpoint": "https://tts.example/v1",
        "model": "speech-2.8-hd",
        "voice_id": "old-voice",
        "clone_voice_id": "",
        "speed": 1,
        "volume": 1,
        "pitch": 0,
    }
    assert tts._tts_artifact_matches_runtime({"metadata": str(metadata)}, base)
    assert not tts._tts_artifact_matches_runtime(
        {"metadata": str(metadata)}, {**base, "voice_id": "new-voice"}
    )


def test_tts_parallelism_is_bounded_and_keeps_local_gpu_serial() -> None:
    assert tts._bounded_tts_concurrency("minimax") == 10
    assert tts._bounded_tts_concurrency("minimax", "99") == 10
    assert tts._bounded_tts_concurrency("minimax", "invalid") == 10
    assert tts._bounded_tts_concurrency("comfyui_tts", "4") == 1
    assert tts._bounded_tts_concurrency("volcengine_seed_audio") == 5
    assert tts._bounded_tts_concurrency("volcengine_seed_audio", "99") == 5
    assert tts._bounded_tts_concurrency("volcengine_seed_audio", "0") == 1
    assert tts._bounded_requests_per_minute() == 10
    assert tts._bounded_requests_per_minute("999") == 600
    assert tts._minimax_poll_interval_seconds(1, 10) == 10.0
    # Ten active jobs on a 10 RPM connection reserve 40% for uploads,
    # downloads and retries, so polling cannot burst at 2-second intervals.
    assert tts._minimax_poll_interval_seconds(10, 10) == 100.0
    assert tts._minimax_poll_interval_seconds(10, 10, "120") == 120.0


def test_seed_audio_uses_its_own_project_concurrency_setting() -> None:
    requested: list[str] = []

    def snapshot_value(path: str, _fallback: object) -> object:
        requested.append(path)
        return {"tts.concurrency": 10, "tts.seed_audio_concurrency": 4}[path]

    assert tts._project_tts_concurrency("volcengine_seed_audio", snapshot_value) == 4
    assert requested == ["tts.seed_audio_concurrency"]

    requested.clear()
    assert tts._project_tts_concurrency("minimax", snapshot_value) == 10
    assert requested == ["tts.concurrency"]


def test_project_bound_comfyui_tts_needs_no_cloud_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(
        tmp_path,
        {"tts": {"connection": {"connection_id": "local-voice", "revision": 1}}},
    )
    monkeypatch.setattr(
        tts,
        "resolve_model_connection",
        lambda *_args: {
            "kind": "tts",
            "provider": "comfyui_tts",
            "model": "IndexTTS-2",
            "endpoint": "",
            "credential_ref": None,
            "public_config": {"workflow_mode": "legacy_import"},
        },
    )
    monkeypatch.setattr(tts, "normalize_tts_provider", lambda provider: provider)
    runtime = tts._project_tts_runtime(project)
    assert runtime is not None
    assert runtime["provider"] == "comfyui_tts"
    assert runtime["api_key"] == ""
    assert runtime["public_config"]["workflow_mode"] == "legacy_import"
