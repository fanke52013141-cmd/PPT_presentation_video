"""Speed variants use the same project publication and download registry."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess

from checks.test_video_publication_lifecycle import local_video  # noqa: F401
from database import ArtifactRecord, SessionLocal


def test_speed_variant_uses_existing_ui_contract_and_registers_when_published(local_video, monkeypatch):
    world = local_video
    directory = world.run_dir / "videos"
    directory.mkdir()
    source = directory / "render_test.mp4"
    source.write_bytes(b"source-video")
    Path(str(source) + ".render.json").write_text('{"reveal_pipeline_version":"test"}')
    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"speed-video")
        assert world.client.get(world.api + "/videos").json()["videos"][0]["filename"] == source.name
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(world.artifacts, "dependencies", replace(world.artifacts.dependencies, resolve_media_tool=lambda _: "ffmpeg"))
    monkeypatch.setattr("video_artifact_service.run_subprocess_killable", fake_run)
    result = world.client.post(world.api + f"/videos/{source.name}/speed", json={"speed": 1.25})
    assert result.status_code == 200, result.text
    variant = result.json()["video"]
    assert variant["kind"] == "speed" and variant["playback_rate"] == 1.25 and variant["is_speed_variant"]
    assert variant["source_filename"] == source.name
    assert "setpts=PTS*0.8" in commands[0] and "atempo=1.25" in commands[0]
    assert ".video-staging" in commands[0][-1]
    adjusted = directory / variant["filename"]
    assert adjusted.read_bytes() == b"speed-video"
    metadata = json.loads(Path(str(adjusted) + ".render.json").read_text())
    assert metadata["output_sha256"] and metadata["source_filename"] == source.name
    assert world.client.get(world.api + "/video").status_code == 409  # unverified legacy source
    assert world.client.get(world.api + f"/videos/{source.name}").content == b"source-video"
    assert not variant["subtitle_available"]  # never borrow another publication's captions
    assert world.client.get(variant["url"]).content == b"speed-video"
    with SessionLocal() as db:
        assert db.get(ArtifactRecord, variant["artifact_id"]).filename == adjusted.name

    # Repeating the action produces a distinct selectable historical variant.
    monkeypatch.setattr("video_artifact_service.run_subprocess_killable", lambda cmd, **kw: (
        Path(cmd[-1]).write_bytes(b"new-speed-video") and subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    ))
    repeated = world.client.post(world.api + f"/videos/{source.name}/speed", json={"speed": 1.25}).json()["video"]
    assert repeated["filename"] != adjusted.name

    def edit_source(command, **_kwargs):
        source.write_bytes(b"source changed")
        Path(command[-1]).write_bytes(b"unpublished")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("video_artifact_service.run_subprocess_killable", edit_source)
    bad = world.client.post(world.api + f"/videos/{source.name}/speed", json={"speed": 1.4})
    assert bad.status_code == 409
    assert not list(directory.glob("*_speed_1_4x*.mp4"))

    assert world.client.delete(variant["url"]).status_code == 200
    assert not adjusted.exists() and not Path(str(adjusted) + ".render.json").exists()
    with SessionLocal() as db:
        assert db.get(ArtifactRecord, variant["artifact_id"]) is None

    output_js = (Path(__file__).resolve().parents[1] / "static/output_render.js").read_text()
    assert 'class="secondary compact-action-btn step8-speed-generate"' in output_js
    assert "生成调速 MP4" in output_js and "调速视频 (.MP4)" in output_js
    assert 'generateStep8SpeedVideo(button.dataset.filename' in output_js
