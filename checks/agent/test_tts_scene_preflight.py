"""No private recovery calls: repair a missing full-frame scene using public Agent actions."""

from pathlib import Path
import json
import time
import uuid

import pytest

from checks.agent.test_full_workflow_mocked import api, invoke, workflow  # noqa: F401


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_bad_timeline_is_repairable_before_provider_or_job(api, workflow, monkeypatch, damage):
    from database import LocalJob, Project, SessionLocal
    import tts_service

    pid = workflow["project_id"]
    with SessionLocal() as db:
        root = Path(db.get(Project, pid).run_dir)
        jobs = db.query(LocalJob).filter_by(project_id=pid, job_type="tts_synthesis").count()

    pages = [root / "slides" / sid for sid in ("slide_001", "slide_002")]
    assert all(json.loads((d / "scene.json").read_text(encoding="utf-8"))["composition"]["method"]
               == "full_slide_static" for d in pages)
    assert all((d / "narration_beats.json").is_file() for d in pages)
    audio = [d / "voice.mp3" for d in pages]
    original = [(path.read_bytes(), path.stat().st_mtime_ns) for path in audio]
    calls = []

    def no_synthesis(*args, **kwargs):
        calls.append("called")
        raise AssertionError("existing voice must only be rebound")

    monkeypatch.setattr(tts_service, "run_tts_command_with_retries", no_synthesis)
    timeline = pages[1] / "animation_timeline.json"
    if damage == "missing":
        timeline.unlink()
    else:
        timeline.write_text('{"events":null}', encoding="utf-8")
    args = {"project_id": pid}
    state = invoke(api, "project.state", args).json()
    assert "image.confirm" in [item["capability_id"] for item in state["allowed_actions"]]
    for name in ("tts.synthesize", "tts.sync_synthesize", "tts.audio.confirm"):
        payload = {**args, "idempotency_key": uuid.uuid4().hex, "force": True} if name == "tts.synthesize" else args
        rejected = invoke(api, name, payload)
        assert rejected.status_code == 409 and str(root) not in rejected.text, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "SCENE_TIMELINE_UNAVAILABLE" and error["details"]["slide_ids"] == ["slide_002"]
        action = error["repair_actions"][0]
        assert action["capability_id"] == "image.confirm" and action["arguments"] == args
    with SessionLocal() as db:
        assert db.query(LocalJob).filter_by(project_id=pid, job_type="tts_synthesis").count() == jobs
    assert not calls
    fixed = invoke(api, "image.confirm", args)
    assert fixed.status_code == 200, fixed.text
    assert json.loads(timeline.read_text(encoding="utf-8"))["events"] == []
    assert invoke(api, "tts.audio.confirm", args).status_code == 200
    state = invoke(api, "project.state", args).json()
    assert state["stages"][2]["checks"]["confirm_images"] == []
    assert not state["stages"][4]["checks"]["tts"]
    assert not state["stages"][4]["checks"]["narration"]
    no_change = timeline.stat().st_mtime_ns
    assert invoke(api, "image.confirm", args).status_code == 200
    assert timeline.stat().st_mtime_ns == no_change
    # Ordinary incremental retries are also free for fresh, compatible audio.
    resumed = invoke(api, "tts.synthesize", {**args, "idempotency_key": uuid.uuid4().hex})
    assert resumed.status_code == 200, resumed.text
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        result = invoke(api, "operation.get", {**args, "operation_id": resumed.json()["operation_id"]}).json()
        if result.get("status") not in {"queued", "running"}:
            break
        time.sleep(0.08)
    assert result.get("status") == "succeeded", result
    assert not calls and original == [(path.read_bytes(), path.stat().st_mtime_ns) for path in audio]
    assert invoke(api, "tts.audio.confirm", args).status_code == 200


def test_scoped_tts_checks_only_the_requested_slide_and_guides_mask_repair(tmp_path):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from checks.tts_scene_fixture import seed_scene_timelines
    from tts_scene_preflight import tts_targets

    project = SimpleNamespace(run_dir=str(tmp_path), id="test", presentation_mode="reveal")
    seed_scene_timelines(tmp_path, "slide_001", "slide_002")
    (tmp_path / "reveal_manifest.json").write_text("{}", encoding="utf-8")
    bad = tmp_path / "slides/slide_002/animation_timeline.json"
    for payload in ({"events": [{"duration": "broken"}]}, {"events": [], "slide_id": "slide_001"}):
        bad.write_text(json.dumps(payload), encoding="utf-8")
        assert tts_targets(project, "slide_001")[1] == ["slide_001"]
        with pytest.raises(HTTPException) as blocked:
            tts_targets(project, None)
        assert blocked.value.status_code == 409
        assert blocked.value.detail["slide_ids"] == ["slide_002"]
        actions = blocked.value.detail["repair_actions"]
        assert [step["capability_id"] for step in actions] == ["mask.result.get", "mask.result.update"]
        assert actions[1]["requires_input"] and actions[1]["arguments"]["build_assets"]


@pytest.mark.parametrize("preserve", ["voice.mp3", "narration_beats.json", "narration.txt", "tts_text.txt"])
def test_direct_tts_does_not_reinitialize_partial_legacy_projects(tmp_path, monkeypatch, preserve):
    from types import SimpleNamespace
    from tts_scene_preflight import initialize_fresh_narration

    local = tmp_path / "slides/slide_001" / preserve
    local.parent.mkdir(parents=True)
    local.write_bytes(b"existing user work")
    monkeypatch.setattr("narration_service.init_step6_narration", lambda *a: pytest.fail("would overwrite user edits"))
    initialize_fresh_narration(SimpleNamespace(run_dir=str(tmp_path), id="test"),
                               {"slides": [{"slide_id": "slide_001", "narration_beats": [{}]}]}, None)
    assert local.read_bytes() == b"existing user work"


@pytest.mark.parametrize("status, fresh, expected", [
    ("pending", True, "completed"),
    ("pending", False, "pending"),
    ("pending_reconfirmation", True, "pending_reconfirmation"),
    ("in_progress", True, "in_progress"),
])
def test_confirmed_audio_reconciles_only_a_fresh_pending_init(tmp_path, status, fresh, expected):
    from database import Project
    from tts_scene_preflight import complete_initialized_narration

    project = Project(id="pending-script", name="narration", run_dir=str(tmp_path), current_step=7)
    project.set_step_status({"6": status})
    folder = tmp_path / "planning"
    folder.mkdir()
    contract = {"slides": [{"slide_id": "slide_001"}]}
    (folder / "visual_contract.json").write_text(json.dumps(contract), encoding="utf-8")
    narration = contract if fresh else {"slides": [{"slide_id": "another_slide"}]}
    (folder / "narration_beats.json").write_text(json.dumps(narration), encoding="utf-8")
    complete_initialized_narration(project)
    assert project.get_step_status().get("6") == expected
