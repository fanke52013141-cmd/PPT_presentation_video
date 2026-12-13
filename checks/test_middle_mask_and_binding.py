"""Defensive local regression fixtures; no real model or synthesis calls."""

import json
import subprocess
from types import SimpleNamespace

from ai_mask_manifest_apply import _apply
from scripts import bind_reveal_timeline as binder
from scripts.build_reveal_scene import build_event


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_explicit_unlink_does_not_survive_through_legacy_fields(tmp_path):
    group = {"id": "g", "link_to_narration": False, "narration_beat_id": "b1",
             "narration_beat_ids": ["b1"], "linked_segment_id": "b1"}
    event = build_event("s1", group, "layer", 0.2)
    assert event["link_to_narration"] is False
    assert binder.event_beat_ids(event) == []
    # Remove the legacy sync marker even when the already-built artifact is
    # reused during audio binding.
    event.update(linked_segment_id="b1", narration_start_at=0.9)
    _write(tmp_path / "animation_timeline.json", {"events": [event]})
    _write(tmp_path / "audio_timeline.json", {"duration_sec": 2, "segments": [{"id": "b1", "start": 0.5, "end": 1.5}]})
    binder.bind_slide(tmp_path, 0.45, False, preserve_audio_timeline=True)
    [bound] = json.loads((tmp_path / "animation_timeline.json").read_text())["events"]
    assert "linked_segment_id" not in bound and "narration_start_at" not in bound
    assert bound["at"] == 0.2


def test_ai_preserves_human_smart_selection_and_locked_legacy_title():
    settings = {"overwrite_existing_manual_mask": False, "skip_locked_groups": True, "overwrite_existing_ai_mask": True}
    contract = {"slide_id": "s1", "visual_groups": [{"id": "title_group", "role": "title"}, {"id": "g1"}, {"id": "g2"}]}
    el = {"elements": [{"element_id": "el1", "mask_rle": {"runs": [[10, 2, 14]]}}],
          "canvas": {"width": 16, "height": 16}}
    title = {"id": "title_group", "review_status": "locked", "manual_mask": {"source": "manual_paint", "rle": {"runs": [[1, 2, 8]]}}}
    corrected = {"id": "g1", "manual_mask": {"source": "manual_smart_selection", "rle": {"runs": [[2, 2, 7]]}}}
    replaceable = {"id": "g2", "manual_mask": {"source": "ai_auto_mask_v3_exact_rle", "rle": {"runs": [[3, 2, 6]]}},
                   "narration_binding_mode": "manual", "link_to_narration": False, "narration_beat_id": ""}
    manifest = {"slides": [{"slide_id": "s1", "groups": [title, corrected, replaceable]}]}
    match = {"static_element_ids": ["el1"], "static_group_ids": ["title_group"],
             "matches": [{"group_id": gid, "element_ids": ["el1"], "confidence": 0.99, "narration_beat_id": "b1"} for gid in ("g1", "g2")]}
    _apply(manifest, contract, el, match, settings)
    assert title in manifest["slides"][0]["groups"]
    assert title["manual_mask"]["rle"]["runs"] == [[1, 2, 8]]
    assert any(x["type"] == "manual_title_preserved" for x in manifest["slides"][0]["ai_mask_status"]["review_issues"])
    assert corrected["manual_mask"]["rle"]["runs"] == [[2, 2, 7]]
    assert replaceable["manual_mask"]["rle"]["runs"] == [[10, 2, 14]]
    assert replaceable["narration_beat_id"] == ""


def test_scoped_synthesis_ignores_missing_other_page_audio(monkeypatch, tmp_path):
    import tts_service as service
    contract = {"slides": [{"slide_id": "s1"}, {"slide_id": "s2"}]}
    _write(tmp_path / "planning" / "visual_contract.json", contract)
    for slide in ("s1", "s2"):
        _write(tmp_path / "slides" / slide / "animation_timeline.json", {
            "events": [{"action": "show", "duration": 0.4, "narration_beat_id": "b1"}]})
    audio = tmp_path / "slides" / "s1" / "audio_timeline.json"
    _write(audio, {"duration_sec": 2, "segments": [{"id": "b1", "start": 0.5, "end": 1.5}]})
    text = tmp_path / "slides" / "s1" / "tts_text.txt"
    text.write_text("甲", encoding="utf-8")
    project = SimpleNamespace(id="scoped", run_dir=str(tmp_path))
    faked_profile = dict.fromkeys(("project_runtime", "snapshot_value", "tts_api_key", "tts_secret_key",
        "runtime_secrets", "endpoint", "model", "voice_id", "clone_voice_id", "region",
        "provider_extra", "speed", "volume", "pitch", "concurrency", "requests_per_minute"))
    faked_profile.update(provider="offline", cache_key={})
    for name, func in {
        "project_or_404": lambda *_: project,
        "_resolve_tts_voice_profile": lambda *_: faked_profile,
        "_load_beats_by_slide": lambda *_: {},
        "ensure_slide_tts_text_file": lambda *_: str(text),
        "slide_tts_artifact_paths": lambda *_: {"timeline": str(audio)},
        "slide_tts_artifact_status": lambda *_: {"complete": True},
        "_tts_artifact_matches_runtime": lambda *_: True,
        "rewrite_audio_timeline_by_beats": lambda *_: None,
        "provider_tts_command": lambda **_: (_ for _ in ()).throw(AssertionError("unexpected provider call")),
    }.items():
        monkeypatch.setattr(service, name, func)
    monkeypatch.setattr(service.invalidation_service, "narration_synthesis_started", lambda *_: None)
    monkeypatch.setattr(service.generation_control, "stop_requested", lambda *_: False)
    commands = []

    def run_local_binder(command, **_kwargs):
        commands.append(command)
        monkeypatch.setattr("sys.argv", command[1:])
        return subprocess.CompletedProcess(command, binder.main(), "", "")

    monkeypatch.setattr(service, "run_subprocess_bounded", run_local_binder)
    db = SimpleNamespace(commit=lambda: None)
    result = service.synthesize_tts_resumable(project.id, db, only_slide_id="s1")
    assert result["success"] is True and result["skipped"] == ["s1"]
    assert commands[0][-2:] == ["--slide-id", "s1"]
    assert not (tmp_path / "slides" / "s2" / "audio_timeline.json").exists()
    result = service.synthesize_tts_resumable(project.id, db, only_slide_id="s1", bind_timeline=False)
    assert result["success"] is True and len(commands) == 1


def test_ai_mask_effective_write_invalidates_output_not_audio(tmp_path, monkeypatch):
    from dataclasses import replace
    from logging import getLogger
    from ai_mask_service import AiMaskDependencies, AiMaskTaskService
    import ai_mask_service
    import ai_mask_engine
    from artifact_fingerprint import render_input_fingerprint
    from pipeline_lifecycle import project_artifact_lock

    manifest_path = tmp_path / "reveal_manifest.json"
    existing = {"version": "reveal_v1", "slides": [{"slide_id": "s1", "groups": []}]}
    _write(manifest_path, existing)
    _write(tmp_path / "planning" / "visual_contract.json", {"slides": [{"slide_id": "s1"}]})
    _write(tmp_path / "planning" / "audio_confirmed.json", {"fixture": "keep"})
    _write(tmp_path / "remotion_props.json", {"fixture": "keep until pixels change"})
    statuses = {"5": "completed", "7": "completed", "8": "completed"}
    project = SimpleNamespace(id="mask-effective", run_dir=str(tmp_path), get_step_status=lambda: statuses.copy(),
                              set_step_status=lambda updated: statuses.update(updated))
    commits = []
    db = SimpleNamespace(commit=lambda: commits.append("commit"))
    def noop(*args, **kwargs):
        return {}
    deps = AiMaskDependencies(get_setting=noop, get_openai_client=noop,
        reveal_lock_for=lambda p: project_artifact_lock(p.run_dir), write_project_log=noop,
        read_style_tokens_data=noop, step2_llm_vendor_options=noop, clean_json_markdown=noop,
        is_timeout_exception=noop, vision_matcher=noop, logger=getLogger("offline-mask"))
    deps = replace(deps, get_openai_client=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("real provider called")))
    monkeypatch.setattr(ai_mask_service, "get_ai_mask_settings", lambda: {})
    monkeypatch.setattr(ai_mask_service, "read_ai_mask_prompts", lambda: ("", ""))
    engine_runs = []

    def fake_offline_engine(*_args):
        online = json.loads(manifest_path.read_text())
        engine_runs.append(len(engine_runs))
        online["ai_mask_annotation"] = {"timing_ms": {"elapsed": len(engine_runs)}}
        if len(engine_runs) == 2:
            online["slides"][0]["groups"].append({"id": "g", "manual_mask": {"rle": {"runs": [[1, 2, 3]]}}})
        _write(manifest_path, online)
        return {"success": True}

    monkeypatch.setattr(ai_mask_engine, "_annotate_project", fake_offline_engine)
    service = AiMaskTaskService(deps)
    before = render_input_fingerprint(tmp_path, visual_settings={}, pipeline_version="fixture")
    first = service.annotate_project(project, db=db)
    assert first["manifest_sha256"]
    assert render_input_fingerprint(tmp_path, visual_settings={}, pipeline_version="fixture") == before
    assert commits == [] and statuses["8"] == "completed"
    second = service.annotate_project(project, db=db)
    assert second["manifest_sha256"] != first["manifest_sha256"]
    assert statuses["8"] == "pending_reconfirmation" and statuses["7"] == "completed"
    assert commits == ["commit"]
    assert (tmp_path / "planning" / "audio_confirmed.json").exists()
    assert not (tmp_path / "remotion_props.json").exists()
    from mask_manifest_service import MaskManifestError
    import pytest
    with pytest.raises(MaskManifestError) as failure:
        service.annotate_project(project, revision_payload={"expected_manifest_sha256": first["manifest_sha256"]}, db=db)
    assert failure.value.status_code == 409
    assert len(engine_runs) == 2
