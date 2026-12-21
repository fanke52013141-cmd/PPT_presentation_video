"""End-to-end real-FFmpeg & subprocess verification for digital-human P0, P1 and P2 upgrades."""
from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
import wave

from PIL import Image
import pytest

import digital_human_latentsync as latentsync
import digital_human_matting as matting
import digital_human_musetalk as musetalk
import digital_human_pipeline as pipeline
import digital_human_routes as routes
import digital_human_service as service
import digital_human_worker_pool as pool
from artifact_fingerprint import render_input_fingerprint
from scripts.media_tools import probe_media_duration_sec, resolve_media_tool


def _require_ffmpeg() -> str:
    ffmpeg = resolve_media_tool("ffmpeg")
    if not ffmpeg or not resolve_media_tool("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required")
    return ffmpeg


def _write_wav(path: Path, segments: list[tuple[float, float]], sample_rate: int = 16000) -> None:
    """Write a 16-bit mono PCM WAV composed of (duration_sec, freq_hz_or_0_for_silence)."""
    frames = bytearray()
    for dur, freq in segments:
        count = int(round(dur * sample_rate))
        if freq <= 0:
            frames.extend(b"\x00\x00" * count)
        else:
            for idx in range(count):
                val = int(18000 * math.sin(2 * math.pi * freq * idx / sample_rate))
                frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))


def _make_solid_or_ramp_video(ffmpeg: str, path: Path, duration: float = 1.0, size: str = "96x64") -> None:
    subprocess.run(
        [
            ffmpeg, "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration={duration}",
            "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
    )


# ============================================================
# P0.1: Persistent JSONL worker reuse, crash recovery & idle unload
# ============================================================


def test_persistent_worker_reuses_pid_recovers_crash_and_unloads_idle(tmp_path: Path) -> None:
    script = tmp_path / "mock_worker.py"
    script.write_text(
        """
import json, os, sys
out = sys.stdout
sys.stdout = sys.stderr
out.write(json.dumps({"event": "ready", "pid": os.getpid()}) + "\\n")
out.flush()
count = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("cmd") == "shutdown":
        out.write(json.dumps({"ok": True, "event": "shutdown"}) + "\\n")
        out.flush()
        break
    if req.get("crash"):
        sys.exit(2)
    count += 1
    out.write(json.dumps({"ok": True, "pid": os.getpid(), "count": count}) + "\\n")
    out.flush()
""".strip(),
        encoding="utf-8",
    )

    worker = pool.PersistentJsonlWorker(
        name="MockWorker",
        command=[sys.executable, str(script)],
        startup_timeout_sec=10.0,
        idle_timeout_sec=0.5,
    )
    try:
        r1 = worker.call({"cmd": "infer"}, timeout_sec=10.0)
        r2 = worker.call({"cmd": "infer"}, timeout_sec=10.0)
        assert r1["pid"] == r2["pid"]
        assert r1["count"] == 1 and r2["count"] == 2

        with pytest.raises(pool.WorkerProtocolError):
            worker.call({"cmd": "infer", "crash": True}, timeout_sec=10.0)

        # After crash, next call transparently respawns a clean worker.
        r3 = worker.call({"cmd": "infer"}, timeout_sec=10.0)
        assert r3["count"] == 1
        assert worker.pid == r3["pid"]

        # Idle timeout automatically releases the worker subprocess.
        time.sleep(0.9)
        assert worker.pid is None
    finally:
        worker.shutdown()


# ============================================================
# P0.2: Per-page incremental cache + P0.5 real progress callbacks
# ============================================================


def test_per_page_cache_recomputes_only_edited_slide_and_reports_progress(tmp_path: Path) -> None:
    ffmpeg = _require_ffmpeg()
    footage = tmp_path / "footage.mp4"
    _make_solid_or_ramp_video(ffmpeg, footage, duration=2.4)

    audio_v1 = tmp_path / "course_v1.wav"
    _write_wav(audio_v1, [(1.0, 440.0), (1.0, 880.0)])

    audio_v2 = tmp_path / "course_v2.wav"
    # Page 1 unchanged (1.0s @ 440Hz), Page 2 edited (1.0s @ 660Hz).
    _write_wav(audio_v2, [(1.0, 440.0), (1.0, 660.0)])

    cache_dir = tmp_path / "page_cache"
    scratch = tmp_path / "scratch"
    infer_calls: list[Path] = []
    progress_events: list[tuple[int, str]] = []

    def fake_infer(segment: Path, seg_audio: Path, clip_out: Path, _temp_dir: Path) -> None:
        infer_calls.append(segment)
        latentsync._default_run(
            [ffmpeg, "-nostdin", "-y", "-i", str(segment), "-i", str(seg_audio),
             "-shortest", "-c:v", "copy", "-c:a", "aac", str(clip_out)],
            "stand-in",
        )

    out1 = tmp_path / "out1.mp4"
    stats1 = pipeline.orchestrate_paged_lipsync(
        footage=footage, audio=audio_v1, output=out1, ffmpeg=ffmpeg,
        runner=latentsync._default_run, infer_clip=fake_infer,
        engine_name="latentsync", engine_revision="rev1", sync_mode="fast",
        page_windows=[1.0, 1.0], scratch_root=scratch, cache_dir=cache_dir,
        on_progress=lambda pct, detail: progress_events.append((pct, detail)),
    )
    assert stats1["total_pages"] == 2
    assert stats1["cache_hits"] == 0
    assert stats1["inferred_spans"] == 2
    assert len(infer_calls) == 2
    assert progress_events[0][0] < progress_events[-1][0] == 99

    # Identical rerun hits cache for all pages (0 GPU calls).
    out2 = tmp_path / "out2.mp4"
    stats2 = pipeline.orchestrate_paged_lipsync(
        footage=footage, audio=audio_v1, output=out2, ffmpeg=ffmpeg,
        runner=latentsync._default_run, infer_clip=fake_infer,
        engine_name="latentsync", engine_revision="rev1", sync_mode="fast",
        page_windows=[1.0, 1.0], scratch_root=scratch, cache_dir=cache_dir,
    )
    assert stats2["cache_hits"] == 2
    assert stats2["inferred_spans"] == 0
    assert len(infer_calls) == 2

    # Editing only Page 2 reuses Page 1 cache and computes only Page 2!
    out3 = tmp_path / "out3.mp4"
    stats3 = pipeline.orchestrate_paged_lipsync(
        footage=footage, audio=audio_v2, output=out3, ffmpeg=ffmpeg,
        runner=latentsync._default_run, infer_clip=fake_infer,
        engine_name="latentsync", engine_revision="rev1", sync_mode="fast",
        page_windows=[1.0, 1.0], scratch_root=scratch, cache_dir=cache_dir,
    )
    assert stats3["cache_hits"] == 1
    assert stats3["inferred_spans"] == 1
    assert len(infer_calls) == 3
    assert probe_media_duration_sec(out3) == pytest.approx(2.0, abs=0.1)


# ============================================================
# P0.3: Silence-span bypass (pure silence & leading/trailing pauses)
# ============================================================


def test_silence_bypass_skips_pure_silence_and_trims_edge_pauses(tmp_path: Path) -> None:
    ffmpeg = _require_ffmpeg()
    footage = tmp_path / "footage.mp4"
    _make_solid_or_ramp_video(ffmpeg, footage, duration=4.0)

    # Pure silence page -> 0 model calls.
    silent_wav = tmp_path / "silent.wav"
    _write_wav(silent_wav, [(2.0, 0.0)])
    assert pipeline.detect_speech_intervals(silent_wav, 50, fps=25) == []

    calls: list[float] = []

    def fake_infer(segment: Path, seg_audio: Path, clip_out: Path, _temp_dir: Path) -> None:
        calls.append(probe_media_duration_sec(seg_audio) or 0.0)
        latentsync._default_run(
            [ffmpeg, "-nostdin", "-y", "-i", str(segment), "-i", str(seg_audio),
             "-shortest", "-c:v", "copy", "-c:a", "aac", str(clip_out)],
            "stand-in",
        )

    silent_out = tmp_path / "silent_out.mp4"
    stats_silent = pipeline.orchestrate_paged_lipsync(
        footage=footage, audio=silent_wav, output=silent_out, ffmpeg=ffmpeg,
        runner=latentsync._default_run, infer_clip=fake_infer,
        engine_name="latentsync", engine_revision="rev1", sync_mode="fast",
        page_windows=[2.0], scratch_root=tmp_path / "s1", enable_silence_bypass=True,
    )
    assert stats_silent["silence_only_pages"] == 1
    assert calls == []
    assert probe_media_duration_sec(silent_out) == pytest.approx(2.0, abs=0.1)

    # Leading 1.2s silence + 1.0s speech + trailing 1.2s silence (total 3.4s).
    mixed_wav = tmp_path / "mixed.wav"
    _write_wav(mixed_wav, [(1.2, 0.0), (1.0, 700.0), (1.2, 0.0)])
    mixed_out = tmp_path / "mixed_out.mp4"
    pipeline.orchestrate_paged_lipsync(
        footage=footage, audio=mixed_wav, output=mixed_out, ffmpeg=ffmpeg,
        runner=latentsync._default_run, infer_clip=fake_infer,
        engine_name="latentsync", engine_revision="rev1", sync_mode="fast",
        page_windows=[3.4], scratch_root=tmp_path / "s2", enable_silence_bypass=True,
    )
    assert len(calls) == 1
    # Only active speech + edge pads (~1.32s) sent to model, NOT all 3.4s!
    assert 1.1 <= calls[0] <= 1.6
    assert probe_media_duration_sec(mixed_out) == pytest.approx(3.4, abs=0.12)


# ============================================================
# P0.4: Seamless Ping-Pong looping (math + real pixel continuity)
# ============================================================


def test_pingpong_segments_math_and_real_video_continuity(tmp_path: Path) -> None:
    # Math check: 5-frame source [0,1,2,3,4], cycle=8 -> [0,1,2,3,4,3,2,1,0,1]
    segs = pipeline.pingpong_segments(start_frame=2, frame_count=8, source_frames=5)
    expanded: list[int] = []
    for s, length, rev in segs:
        chunk = list(range(s, s + length))
        if rev:
            chunk.reverse()
        expanded.extend(chunk)
    assert expanded == [2, 3, 4, 3, 2, 1, 0, 1]

    # Real FFmpeg visual continuity test: 10 frames ramping brightness 0 -> 225.
    ffmpeg = _require_ffmpeg()
    frames_dir = tmp_path / "ramp"
    frames_dir.mkdir()
    for idx in range(10):
        val = idx * 25
        Image.new("RGB", (64, 64), (val, val, val)).save(frames_dir / f"{idx:03d}.png")
    source = tmp_path / "ramp.mp4"
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-framerate", "25",
         "-i", str(frames_dir / "%03d.png"),
         "-c:v", "libx264", "-crf", "10", "-pix_fmt", "yuv420p", str(source)],
        check=True,
    )
    sliced = tmp_path / "pingpong.mp4"
    pipeline.slice_footage_window(
        source, start_frame=6, frame_count=8, source_frames=10,
        destination=sliced, ffmpeg=ffmpeg, runner=latentsync._default_run,
    )
    out_frames = tmp_path / "out_frames"
    out_frames.mkdir()
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-i", str(sliced), str(out_frames / "%03d.png")],
        check=True,
    )
    lumas = [Image.open(p).convert("L").getpixel((32, 32)) for p in sorted(out_frames.glob("*.png"))]
    assert len(lumas) == 8
    # Frames map to source [6, 7, 8, 9, 8, 7, 6, 5]: peaks at index 3 then descends smoothly!
    assert lumas[0] < lumas[3]
    assert lumas[3] > lumas[4] > lumas[5] > lumas[6]
    # No abrupt jump back to frame 0 (which has luma ~0).
    assert lumas[4] > 140


# ============================================================
# P1: Dual-engine intelligent routing & MuseTalk 1.5 integration
# ============================================================


@pytest.mark.parametrize(
    ("requested", "mt_ok", "ls_ok", "sync_mode", "radius", "expected"),
    [
        ("auto", True, True, "fast", 0.12, "musetalk"),
        ("auto", True, True, "fast", 0.30, "latentsync"),
        ("auto", True, True, "accurate", 0.12, "latentsync"),
        ("auto", False, True, "fast", 0.12, "latentsync"),
        ("auto", True, False, "accurate", 0.30, "musetalk"),
        ("musetalk", True, True, "accurate", 0.30, "musetalk"),
        ("latentsync", True, True, "fast", 0.12, "latentsync"),
    ],
)
def test_dual_engine_routing(monkeypatch, requested, mt_ok, ls_ok, sync_mode, radius, expected) -> None:
    monkeypatch.setattr(service, "musetalk_ready", lambda: mt_ok)
    monkeypatch.setattr(service, "latentsync_ready", lambda: ls_ok)
    assert service.resolve_inference_engine(
        requested, sync_mode=sync_mode, window_radius=radius,
    ) == expected


def test_musetalk_adapter_runs_paged_synthesis_with_cache(tmp_path: Path, monkeypatch) -> None:
    ffmpeg = _require_ffmpeg()
    footage = tmp_path / "footage.mp4"
    _make_solid_or_ramp_video(ffmpeg, footage, duration=1.6)
    voice = tmp_path / "voice.wav"
    _write_wav(voice, [(1.4, 520.0)])

    repo = tmp_path / "MuseTalk"
    (repo / "scripts").mkdir(parents=True)
    (repo / "models/musetalkV15").mkdir(parents=True)
    for rel in ("scripts/realtime_inference.py", "models/musetalkV15/musetalk.json", "models/musetalkV15/unet.pth"):
        (repo / rel).write_bytes(b"stub")

    calls: list[list[str]] = []
    real_run = musetalk._default_run

    def fake_run(command, label, **kwargs):
        if "scripts.realtime_inference" not in command:
            return real_run(command, label, **kwargs)
        calls.append(command)
        cfg_path = Path(command[command.index("--inference_config") + 1])
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        avatar_id, spec = next(iter(cfg.items()))
        req_id, audio_16k = next(iter(spec["audio_clips"].items()))
        out_vid = repo / "results/v15/avatars" / avatar_id / "vid_output" / f"{req_id}.mp4"
        out_vid.parent.mkdir(parents=True, exist_ok=True)
        real_run(
            [ffmpeg, "-nostdin", "-y", "-i", spec["video_path"], "-i", audio_16k,
             "-shortest", "-c:v", "copy", "-c:a", "aac", str(out_vid)],
            "musetalk stand-in",
        )

    monkeypatch.setattr(musetalk, "_run", fake_run)
    monkeypatch.setattr(musetalk, "missing_musetalk_files", lambda: [])
    monkeypatch.setattr(
        musetalk,
        "musetalk_runtime_paths",
        lambda: (repo, Path(sys.executable), repo / "models/musetalkV15/musetalk.json", repo / "models/musetalkV15/unet.pth"),
    )

    result = tmp_path / "mt_out.mp4"
    stats = musetalk.synthesize(
        footage, voice, result, ffmpeg,
        offset_sec=0.0, sync_mode="fast", page_windows=[0.7, 0.7],
        cache_dir=tmp_path / "mt_cache",
    )
    assert len(calls) == 2
    assert all(call[call.index("--batch_size") + 1] == "8" for call in calls)
    assert stats["total_pages"] == 2
    assert probe_media_duration_sec(result) == pytest.approx(1.4, abs=0.1)


# ============================================================
# P2: Transparent cutout compositing (chromakey + paired alpha matte)
# ============================================================


def test_cutout_chromakey_auto_detects_green_screen_and_composites_transparently(tmp_path: Path) -> None:
    ffmpeg = _require_ffmpeg()
    service._ensure_ffmpeg_in_path()

    # Solid RED PPT base video (160x90).
    base_video = tmp_path / "ppt_base.mp4"
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0xFF0000:s=160x90:r=10",
         "-t", "0.8", "-pix_fmt", "yuv420p", str(base_video)],
        check=True,
    )

    # Green-screen presenter (100x100): bright green background with a 40x40 BLUE subject center.
    img = Image.new("RGB", (100, 100), (0, 255, 0))
    for y in range(30, 70):
        for x in range(30, 70):
            img.putpixel((x, y), (0, 0, 255))
    frame_png = tmp_path / "green_presenter.png"
    img.save(frame_png)
    digi_video = tmp_path / "green_presenter.mp4"
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-loop", "1", "-i", str(frame_png),
         "-t", "0.8", "-r", "10", "-c:v", "libx264", "-crf", "10", "-pix_fmt", "yuv420p", str(digi_video)],
        check=True,
    )

    detected = matting.detect_background_color(digi_video, ffmpeg)
    assert detected["screen_type"] == "green"

    out = tmp_path / "cutout_chromakey.mp4"
    info = service.composite_circle(
        digi_video=digi_video,
        base_video=base_video,
        output=out,
        circle={"cx": 0.5, "cy": 0.5, "r": 0.45},
        shape="cutout",
        matting_mode="auto",
        matting_color="auto",
        short_video_policy="hold",
    )
    assert info["shape"] == "cutout"
    assert info["matting_backend"] == "chromakey:green"

    check_png = tmp_path / "check_ck.png"
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", str(out), "-frames:v", "1", str(check_png)], check=True)
    out_img = Image.open(check_png).convert("RGB")
    # Center of overlay (80, 45) must keep the BLUE subject.
    cr, cg, cb = out_img.getpixel((80, 45))
    assert cb > 180 and cr < 80
    # Corner inside presenter's 80x80 box (46, 12) was green screen -> RED base PPT must shine through!
    br, bg, bb = out_img.getpixel((46, 12))
    assert br > 180 and bg < 80


def test_cutout_paired_alpha_matte_uses_alphamerge(tmp_path: Path) -> None:
    ffmpeg = _require_ffmpeg()
    service._ensure_ffmpeg_in_path()

    base_video = tmp_path / "ppt_base.mp4"
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0xFF0000:s=160x90:r=10",
         "-t", "0.8", "-pix_fmt", "yuv420p", str(base_video)],
        check=True,
    )

    # Presenter RGB is solid YELLOW (100x100).
    digi_video = tmp_path / "presenter.mp4"
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0xFFFF00:s=100x100:r=10",
         "-t", "0.8", "-pix_fmt", "yuv420p", str(digi_video)],
        check=True,
    )
    # Paired alpha matte: WHITE (opaque) in center 40x40, BLACK (transparent) outside.
    mask_img = Image.new("L", (100, 100), 0)
    for y in range(30, 70):
        for x in range(30, 70):
            mask_img.putpixel((x, y), 255)
    mask_png = tmp_path / "mask.png"
    mask_img.save(mask_png)
    alpha_video = matting.alpha_matte_path_for(digi_video)
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-y", "-loop", "1", "-i", str(mask_png),
         "-t", "0.8", "-r", "10", "-c:v", "libx264", "-crf", "10", "-pix_fmt", "yuv420p", str(alpha_video)],
        check=True,
    )
    matting.seal_alpha_matte(digi_video, alpha_video, backend="test_ai")

    out = tmp_path / "cutout_alpha.mp4"
    info = service.composite_circle(
        digi_video=digi_video,
        base_video=base_video,
        output=out,
        circle={"cx": 0.5, "cy": 0.5, "r": 0.45},
        shape="cutout",
        matting_mode="auto",
        short_video_policy="hold",
    )
    assert info["matting_backend"] == "alpha_matte"

    check_png = tmp_path / "check_alpha.png"
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", str(out), "-frames:v", "1", str(check_png)], check=True)
    out_img = Image.open(check_png).convert("RGB")
    # Center is YELLOW (opaque).
    cr, cg, cb = out_img.getpixel((80, 45))
    assert cr > 180 and cg > 180 and cb < 80
    # Outer corner of presenter box (46, 12) is RED (transparent matte lets PPT through).
    br, bg, bb = out_img.getpixel((46, 12))
    assert br > 180 and bg < 80


# ============================================================
# Config fingerprint, impact, one-click sync_mode bugfix & Agent contract
# ============================================================


def test_cutout_render_fingerprint_and_engine_source_invalidation(tmp_path: Path) -> None:
    from checks.test_digital_human_impact import FakeProject, FakeSession
    from digital_human_source_service import generation_source_fingerprint

    project = FakeProject(tmp_path)
    db = FakeSession()

    # Changing matting_color while in circle mode is a render no-op.
    routes.update_digital_human_config(project, {"enabled": True, "mode": "upload", "shape": "circle"})
    (tmp_path / "planning/digital_human").mkdir(parents=True, exist_ok=True)
    (tmp_path / "planning/digital_human/digi_upload.mp4").write_bytes(b"video")
    fp_circle = render_input_fingerprint(tmp_path, visual_settings={}, pipeline_version="v")["digest"]
    routes.update_digital_human_config(project, {"matting_color": "#00FF00"})
    assert render_input_fingerprint(tmp_path, visual_settings={}, pipeline_version="v")["digest"] == fp_circle

    # Switching to cutout and changing matting_color updates render fingerprint.
    routes.update_digital_human_config(project, {"shape": "cutout"})
    fp_cutout_green = render_input_fingerprint(tmp_path, visual_settings={}, pipeline_version="v")["digest"]
    assert fp_cutout_green != fp_circle
    routes.update_digital_human_config(project, {"matting_color": "#0000FF"})
    assert render_input_fingerprint(tmp_path, visual_settings={}, pipeline_version="v")["digest"] != fp_cutout_green

    # Switching engine in live-footage mode changes generation_source_fingerprint.
    routes.update_digital_human_config(project, {"mode": "latentsync", "engine": "auto"})
    before = routes._load_config(project)
    after = routes.update_digital_human_config_with_impact(project, {"engine": "musetalk"}, db)
    assert generation_source_fingerprint(tmp_path, before) != generation_source_fingerprint(tmp_path, after)
    assert db.commits == 1


def test_one_click_digital_human_accepts_all_sync_modes_and_engine(tmp_path: Path, monkeypatch) -> None:
    import one_click_digital_human_stage as ocdh

    for raw_sync, expected_sync in (("accurate", "accurate"), ("detailed", "detailed"),
                                    ("standard", "accurate"), ("high", "detailed")):
        run_dir = tmp_path / f"proj_{raw_sync}"
        (run_dir / "planning").mkdir(parents=True)
        project = SimpleNamespace(id="p1", run_dir=str(run_dir))
        monkeypatch.setattr(
            ocdh, "get_config_value",
            lambda _p, key, default=None, _rs=raw_sync: {
                "mode": "latentsync", "engine": "musetalk",
                "sync_mode": _rs, "shape": "cutout", "matting_mode": "chromakey",
            } if key == "digital_human" else default,
        )
        cfg = ocdh._maybe_init_digital_human_config(project)
        assert cfg["sync_mode"] == expected_sync
        assert cfg["engine"] == "musetalk"
        assert cfg["shape"] == "cutout"
        assert cfg["matting_mode"] == "chromakey"
