"""The current delivery is not a synonym for the last run or the latest file."""

from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from checks.test_video_publication_lifecycle import _finish, _status, local_video  # noqa: F401
from checks.test_subtitle_export import _write_slide
from database import Project, SessionLocal
import one_click_orchestrator as oc
from remotion_runner import RemotionRenderResult
from scripts.media_tools import probe_media_duration_sec, resolve_media_tool
from subtitle_export_routes import router as subtitle_router
from subtitle_export_service import SubtitleExportError, parse_srt, retime_video_subtitles


@pytest.mark.parametrize("rate", [0.5, 0.8, 1, 1.25, 1.5, 2])
def test_retime_preserves_text_bounds_and_reindexes(rate):
    source = ("4\n00:00:00,200 --> 00:00:00,450\n第一句\n两行\n\n"
              "5\n00:00:04,000 --> 00:00:04,500\n在片尾之外\n\n"
              "6\n00:00:00,480 --> 00:00:03,900\n第二句\n")
    result = retime_video_subtitles(source, playback_rate=rate, duration_sec=1.2009)
    cues = parse_srt(result, slide_id="demo")
    assert [cue.text for cue in cues] == ["第一句\n两行", "第二句"]
    assert cues[0].start_ms == round(200 / rate) and cues[0].end_ms == round(450 / rate)
    assert cues[-1].end_ms == 1200
    assert result.startswith("1\n") and "\n\n2\n" in result
    with pytest.raises(SubtitleExportError):
        retime_video_subtitles(source, playback_rate=rate, duration_sec=.012)


def test_real_speed_download_uses_published_snapshot_not_edited_project(local_video, monkeypatch):
    world = local_video
    world.client.app.include_router(subtitle_router)
    ffmpeg = resolve_media_tool("ffmpeg")
    if not ffmpeg or not resolve_media_tool("ffprobe"):
        pytest.skip("requires ffmpeg/ffprobe")
    monkeypatch.setattr(world.artifacts, "dependencies", replace(
        world.artifacts.dependencies, resolve_media_tool=resolve_media_tool,
    ))
    world.voice.unlink()  # no fixture-only mock audio needs to be decoded
    for slide_id, start, text in (("s01", "00:00:00,000", "上车前先看线路"), ("s02", "00:00:01,495", "下车前听清报站")):
        _write_slide(world.run_dir, slide_id, srt=f"1\n{start} --> 00:00:03,240\n{text}\n", timeline={"duration_sec": 3.24})
    source = world.run_dir / "fixture.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=white:s=320x180:r=30:d=7.3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=7.3", "-c:v", "libx264", "-threads", "1",
        "-c:a", "aac", str(source),
    ], capture_output=True, check=True, timeout=30)

    def encode(_project, *, output_dir, set_stage):
        target = output_dir / "lesson.mp4"
        shutil.copyfile(source, target)
        return RemotionRenderResult(target, target.name, {})

    monkeypatch.setattr(world.service.runner, "run", encode)
    original = _finish(world)["video"]
    assert original["subtitle_available"]
    download = world.api + "/subtitles.srt"

    def get(item):
        return world.client.get(download, params={"artifact_id": item["artifact_id"]})

    original_srt = get(original)
    assert original_srt.status_code == 200
    assert "00:00:05,128 --> 00:00:06,873" in original_srt.text
    # Editing the source before speed conversion cannot rewrite the old project's SRT.
    _write_slide(world.run_dir, "s02", srt="1\n00:00:00,000 --> 00:00:01,000\n完全不同的新稿\n",
                 timeline={"duration_sec": 3.24})
    assert get(original).text == original_srt.text
    assert world.client.get(download, params={"artifact_id": "bogus"}).status_code == 404
    assert world.client.get(download, params={"artifact_id": ""}).status_code == 404
    response = world.client.post(original["url"] + "/speed", json={"speed": 1.5})
    assert response.status_code == 200, response.text
    speed = response.json()["video"]
    version_name = speed["download_filename"]
    assert "1.5x" in version_name and speed["subtitle_available"] and speed["artifact_state"] == "stale"
    srt = get(speed)
    assert srt.status_code == 200 and Path(version_name).stem in unquote(srt.headers["content-disposition"])
    assert "00:00:03,419 --> 00:00:04,582" in srt.text and "下车前听清报站" in srt.text
    measured = probe_media_duration_sec(world.run_dir / "videos" / speed["filename"])
    assert measured and all(0 <= c.start_ms < c.end_ms <= measured * 1000 for c in parse_srt(srt.text, slide_id="v"))
    assert world.client.delete(original["url"]).status_code == 200
    assert get(original).status_code == 404
    assert world.client.get(world.api + "/videos").json()["videos"][0]["download_filename"] == version_name
    assert get(speed).text == srt.text
    assert world.client.post(speed["url"] + "/speed", json={"speed": 1.25}).status_code == 409
    (world.run_dir / "videos" / speed["filename"]).write_bytes(b"replaced")
    assert get(speed).status_code == 409


def _prepare_status(world, monkeypatch, *, failure=False):
    import server  # noqa: F401  # boot the normal service factory before overriding its media boundary
    monkeypatch.setattr("video_render_service._SERVICE", world.service)
    monkeypatch.setattr(oc, "_DEPENDENCIES", replace(
        oc.get_one_click_dependencies(),
        pipeline_service_factory=lambda db, pid: SimpleNamespace(
            render_video_status=lambda task_id: world.service.render_status(db, pid, task_id=task_id),
        ),
    ))
    original = None if failure else _finish(world)
    status = oc._initial_status(world.project_id, "example")
    with SessionLocal() as db:
        project = db.get(Project, world.project_id)
        if failure:
            oc._fail_stage(project, status, "render", "controlled output failure")
        else:
            status.update(status="completed", current_stage="", render_task_id=original["task_id"], video=original["video"])
            oc._stage(status, "render").update(status="done")
            oc._save_status(project, status)
    return original


def _read(world):
    with SessionLocal() as db:
        return oc.get_one_click_status(db.get(Project, world.project_id))["status"]


def test_stale_then_restore_and_independent_publication(local_video, monkeypatch):
    world = local_video
    original = _prepare_status(world, monkeypatch)
    assert _read(world)["delivery_state"] == "current"
    presenter = world.run_dir / "planning/digital_human.json"
    presenter.write_text(json.dumps({"enabled": True, "mode": "upload"}))
    stale = _read(world)
    assert stale["delivery_state"] == "stale" and stale["status"] == "paused"
    assert stale["run_status"] == "completed"
    assert not stale["video"] and not stale["current_video"]
    assert world.client.get(original["video"]["url"]).text == "full:A"
    presenter.unlink()
    assert _read(world)["video"]["artifact_id"] == original["video"]["artifact_id"]
    world.voice.write_text("B")
    _finish(world, "s01")
    assert _read(world)["delivery_state"] == "stale"  # preview is not a replacement
    fresh = _finish(world)["video"]
    recovered = _read(world)
    assert recovered["delivery_state"] == "other_current" and recovered["video"] is None
    assert recovered["run_status"] == "completed"
    assert recovered["current_video"]["artifact_id"] == fresh["artifact_id"]
    with SessionLocal() as db:
        saved = oc._read_run(db.get(Project, world.project_id), "example")
        assert saved["status"] == "completed" and saved["video"] == original["video"]
        assert not {"current_video", "delivery_state", "run_status"}.intersection(saved)


def test_independent_retry_never_rewrites_failure_or_bypasses_pause(local_video, monkeypatch):
    world = local_video
    _prepare_status(world, monkeypatch, failure=True)
    assert not _read(world).get("current_video")
    fresh = _finish(world)["video"]
    view = _read(world)
    assert view["status"] == view["run_status"] == "paused" and not view.get("video")
    assert view["delivery_state"] == "other_current" and view["current_video"] == fresh
    with SessionLocal() as db:
        project = db.get(Project, world.project_id)
        saved = oc._read_run(project, "example")
        assert "delivery_state" not in saved and oc._stage(saved, "render")["blocking_errors"]
        saved.update(status="waiting_for_review", review_checkpoint="video_review", pending_video=fresh)
        oc._save_status(project, saved)
    pending = _read(world)
    assert not pending.get("current_video") and pending["pending_video"] == fresh


def test_success_checks_inputs_once_and_does_not_substitute_reused_filename(local_video, monkeypatch):
    world = local_video
    original = _finish(world)
    service = world.service
    compute = service.artifacts.current_render_input_fingerprint
    calls = []

    def counted(project):
        calls.append(project.id)
        return compute(project)

    monkeypatch.setattr(service.artifacts, "current_render_input_fingerprint", counted)
    task_id = original["task_id"]
    view = _status(world, task_id)
    assert view["video"] == view["videos"][0] == original["video"]
    assert calls == [world.project_id]
    monkeypatch.setitem(service._tasks[task_id], "result_artifact_id", "prior-version")
    view = _status(world, task_id)
    assert view["video"] is None and view["videos"][0] == original["video"]
