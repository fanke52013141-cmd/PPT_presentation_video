from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import remotion_runner as rr
from video_acceleration import VideoEncoderSelection
from video_contracts import VideoRenderConfig


def _make_runner(tmp_path: Path, events: list, ffmpeg: str | None = "ffmpeg") -> rr.RemotionRunner:
    config = VideoRenderConfig(
        repo_root=tmp_path,
        runs_root=tmp_path / "runs",
        pipeline_version="exact_rle_mask_with_manual_corrections_v6",
        reveal_visual_lead_sec=0.15,
        bind_timeout_sec=30,
        build_props_timeout_sec=30,
        npm_install_timeout_sec=30,
        render_timeout_sec=60,
        color_process_timeout_sec=30,
        render_acceleration="cpu",
    )
    deps = rr.RemotionRunnerDependencies(
        config=config,
        build_reveal_assets=lambda _p: None,
        write_project_log=lambda _p, ev, **kw: events.append((ev, kw)),
        run_subprocess_bounded=lambda *_a, **_k: subprocess.CompletedProcess([], 0, "", ""),
        resolve_media_tool=lambda name: ffmpeg if name == "ffmpeg" else None,
    )
    return rr.RemotionRunner(deps)


def _sample_props(public_dir: Path, *, subtitles_enabled: bool = True, bgm_enabled: bool = False) -> dict:
    slides = []
    for idx in (1, 2, 3):
        sid = f"slide_{idx:03d}"
        bg = public_dir / "runtime" / "run1" / sid / "bg.png"
        aud = public_dir / "runtime" / "run1" / sid / "voice.mp3"
        bg.parent.mkdir(parents=True, exist_ok=True)
        bg.write_bytes(f"png-{sid}".encode("utf-8"))
        aud.write_bytes(f"mp3-{sid}".encode("utf-8"))
        slides.append({
            "slide_id": sid,
            "start_sec": float((idx - 1) * 5),
            "duration_sec": 5.0,
            "audio_file": f"runtime/run1/{sid}/voice.mp3",
            "scene": {
                "canvas": {
                    "background": "#FEFDF9",
                    "background_asset": f"runtime/run1/{sid}/bg.png",
                },
                "layers": [],
            },
            "animation_timeline": {"events": []},
            "annotation_timeline": {"events": []},
        })
    return {
        "fps": 30,
        "width": 1920,
        "height": 1080,
        "total_duration_sec": 15.0,
        "subtitle_style": {"enabled": subtitles_enabled},
        "audio_mix": {
            "bgm_enabled": bgm_enabled,
            "sfx_enabled": True,
            "scratch_pen_enabled": False,
            "transition_type": "crossfade",
            "transition_sec": 0.35,
        },
        "slides": slides,
    }


def test_slide_clip_cache_gate_respects_env_bgm_and_ffmpeg(monkeypatch, tmp_path: Path) -> None:
    public_dir = tmp_path / "public"
    events: list = []
    runner = _make_runner(tmp_path, events, ffmpeg="ffmpeg")
    project = SimpleNamespace(id="p1", run_dir=str(tmp_path / "run1"))
    props = _sample_props(public_dir)

    monkeypatch.delenv("PPT_STUDIO_REMOTION_SLIDE_CACHE", raising=False)
    assert runner._slide_clip_cache_enabled(project, props, "ffmpeg") is True
    assert runner._slide_clip_cache_enabled(project, props, None) is False

    props_bgm = _sample_props(public_dir, bgm_enabled=True)
    assert runner._slide_clip_cache_enabled(project, props_bgm, "ffmpeg") is False

    monkeypatch.setenv("PPT_STUDIO_REMOTION_SLIDE_CACHE", "0")
    assert runner._slide_clip_cache_enabled(project, props, "ffmpeg") is False


def test_slide_clip_fingerprint_ignores_start_sec_and_detects_asset_change(tmp_path: Path) -> None:
    public_dir = tmp_path / "public"
    runner = _make_runner(tmp_path, [])
    props = _sample_props(public_dir)
    s1 = dict(props["slides"][0])
    s1_reordered = dict(s1, start_sec=42.5)

    fp_a = runner._slide_clip_fingerprint(
        props, s1, public_dir, bundle_key="b1", image_format="jpeg", remotion_hardware_acceleration="disable",
    )
    fp_b = runner._slide_clip_fingerprint(
        props, s1_reordered, public_dir, bundle_key="b1", image_format="jpeg", remotion_hardware_acceleration="disable",
    )
    assert fp_a == fp_b

    # Mutating local asset bytes must invalidate fingerprint
    (public_dir / "runtime" / "run1" / "slide_001" / "bg.png").write_bytes(b"updated-png")
    fp_c = runner._slide_clip_fingerprint(
        props, s1, public_dir, bundle_key="b1", image_format="jpeg", remotion_hardware_acceleration="disable",
    )
    assert fp_c != fp_a


def test_pure_static_slide_detection(monkeypatch, tmp_path: Path) -> None:
    public_dir = tmp_path / "public"
    monkeypatch.delenv("PPT_STUDIO_STATIC_SLIDE_FFMPEG", raising=False)

    props_sub = _sample_props(public_dir, subtitles_enabled=True)
    assert rr.RemotionRunner._is_pure_static_slide(props_sub, props_sub["slides"][0], public_dir) is None

    props_nosub = _sample_props(public_dir, subtitles_enabled=False)
    res = rr.RemotionRunner._is_pure_static_slide(props_nosub, props_nosub["slides"][0], public_dir)
    assert res is not None and res[0].name == "bg.png" and res[1].name == "voice.mp3"

    # Adding an annotation event disables static fast-path
    slide_ann = dict(props_nosub["slides"][0], annotation_timeline={"events": [{"id": "a1"}]})
    assert rr.RemotionRunner._is_pure_static_slide(props_nosub, slide_ann, public_dir) is None


def test_slide_clip_cache_hits_on_edit_and_reorder(monkeypatch, tmp_path: Path) -> None:
    public_dir = tmp_path / "public"
    run_dir = tmp_path / "run1"
    output_dir = run_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    events: list = []
    runner = _make_runner(tmp_path, events, ffmpeg="ffmpeg")
    project = SimpleNamespace(id="p1", run_dir=str(run_dir))
    props = _sample_props(public_dir, subtitles_enabled=True)
    enc = VideoEncoderSelection(mode="cpu", encoder="libx264", hardware=False, fallback_reason=None)

    remotion_calls: list[str] = []

    def fake_run_killable(args, **_kwargs):
        if args[0] == "ffmpeg":
            out_file = Path(args[-1])
            out_file.write_bytes(b"concat-mp4")
            return subprocess.CompletedProcess(args, 0, "", "")
        # Remotion render call: args[5] is output clip path
        out_clip = Path(args[5])
        out_clip.write_bytes(b"clip-mp4")
        remotion_calls.append(out_clip.name)
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(rr, "run_subprocess_killable", fake_run_killable)
    monkeypatch.delenv("PPT_STUDIO_REMOTION_SLIDE_CACHE", raising=False)

    # 1. Cold render -> 3 misses, 0 hits
    out1 = runner._render_video_with_slide_cache(
        project=project, props=props, public_dir=public_dir,
        output_path=output_dir / "v1.mp4", remotion_dir=tmp_path, npx_cmd="npx",
        serve_entry="bundle-abc", image_format="jpeg", format_args=["--image-format=jpeg"],
        concurrency=2, remotion_hardware_acceleration="disable", encoder_selection=enc,
        ffmpeg="ffmpeg", set_stage=lambda _s: None,
    )
    assert out1 == output_dir / "v1.mp4"
    assert len(remotion_calls) == 3

    # 2. Edit slide_002 image only -> 2 cache hits, 1 miss!
    (public_dir / "runtime" / "run1" / "slide_002" / "bg.png").write_bytes(b"edited-slide-2")
    remotion_calls.clear()
    out2 = runner._render_video_with_slide_cache(
        project=project, props=props, public_dir=public_dir,
        output_path=output_dir / "v2.mp4", remotion_dir=tmp_path, npx_cmd="npx",
        serve_entry="bundle-abc", image_format="jpeg", format_args=["--image-format=jpeg"],
        concurrency=2, remotion_hardware_acceleration="disable", encoder_selection=enc,
        ffmpeg="ffmpeg", set_stage=lambda _s: None,
    )
    assert out2 == output_dir / "v2.mp4"
    assert len(remotion_calls) == 1
    assert remotion_calls[0].startswith("slide_002_")

    # 3. Reorder slides -> 3 cache hits, 0 misses!
    props_reordered = dict(props, slides=[
        dict(props["slides"][2], start_sec=0.0),
        dict(props["slides"][0], start_sec=5.0),
        dict(props["slides"][1], start_sec=10.0),
    ])
    remotion_calls.clear()
    out3 = runner._render_video_with_slide_cache(
        project=project, props=props_reordered, public_dir=public_dir,
        output_path=output_dir / "v3.mp4", remotion_dir=tmp_path, npx_cmd="npx",
        serve_entry="bundle-abc", image_format="jpeg", format_args=["--image-format=jpeg"],
        concurrency=2, remotion_hardware_acceleration="disable", encoder_selection=enc,
        ffmpeg="ffmpeg", set_stage=lambda _s: None,
    )
    assert out3 == output_dir / "v3.mp4"
    assert len(remotion_calls) == 0
    summaries = [kw for ev, kw in events if ev == "step8_slide_clip_cache_summary"]
    assert summaries[-1]["cache_hits"] == 3 and summaries[-1]["cache_misses"] == 0


def test_slide_clip_cache_parallel_cold_render_overlaps_and_splits_concurrency(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("video_acceleration.available_render_cpus", lambda: 6)
    public_dir = tmp_path / "public"
    run_dir = tmp_path / "run_par"
    output_dir = run_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    events: list = []
    runner = _make_runner(tmp_path, events, ffmpeg="ffmpeg")
    project = SimpleNamespace(id="p-par", run_dir=str(run_dir))
    props = _sample_props(public_dir, subtitles_enabled=True)
    enc = VideoEncoderSelection(mode="cpu", encoder="libx264", hardware=False, fallback_reason=None)
    seen_concurrencies: list[str] = []
    first_two_workers = threading.Barrier(2)
    starts_lock = threading.Lock()
    starts = 0

    def fake_run_killable(args, **_kwargs):
        nonlocal starts
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"concat-mp4")
            return subprocess.CompletedProcess(args, 0, "", "")
        for a in args:
            if a.startswith("--concurrency="):
                seen_concurrencies.append(a)
        with starts_lock:
            starts += 1
            wait_for_peer = starts <= 2
        if wait_for_peer:
            first_two_workers.wait(timeout=8)
        Path(args[5]).write_bytes(b"clip-mp4")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(rr, "run_subprocess_killable", fake_run_killable)
    monkeypatch.setenv("PPT_STUDIO_REMOTION_SLIDE_WORKERS", "2")

    out = runner._render_video_with_slide_cache(
        project=project, props=props, public_dir=public_dir,
        output_path=output_dir / "par.mp4", remotion_dir=tmp_path, npx_cmd="npx",
        serve_entry="bundle-par", image_format="jpeg", format_args=["--image-format=jpeg"],
        concurrency=6, remotion_hardware_acceleration="disable", encoder_selection=enc,
        ffmpeg="ffmpeg", set_stage=lambda _s: None,
    )
    assert out == output_dir / "par.mp4"
    assert starts == 3
    assert seen_concurrencies == ["--concurrency=3", "--concurrency=3", "--concurrency=3"]
    summary = next(kw for ev, kw in reversed(events) if ev == "step8_slide_clip_cache_summary")
    assert summary["slide_workers"] == 2 and summary["per_worker_concurrency"] == 3


def test_ffmpeg_crossfade_mixes_pixels_and_preserves_frame_count(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg unavailable")
    runner = _make_runner(tmp_path, [], ffmpeg)
    clips = []
    for i, color in enumerate(("red", "blue", "green")):
        clip = tmp_path / f"slide{i}.mp4"
        subprocess.run([
            ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=64x64:r=30:d=1",
            "-f", "lavfi", "-i", f"sine=frequency={440 + i * 220}:sample_rate=48000:duration=1",
            "-c:v", "libx264", "-c:a", "aac", "-shortest", str(clip),
        ], check=True)
        clips.append(clip)

    output = tmp_path / "output.mp4"
    assert runner._concat_slide_clips_crossfade(
        ffmpeg, clips, [{"start_sec": i, "duration_sec": 1} for i in range(3)],
        {"fps": 30, "audio_mix": {"transition_type": "crossfade", "transition_sec": 0.35}},
        output, VideoEncoderSelection("libx264", "cpu", False),
    )
    frames = subprocess.check_output([
        ffmpeg, "-v", "error", "-i", str(output), "-vf", "scale=1:1",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
    ])
    assert len(frames) == 90 * 3
    mid_fade_red, _, mid_fade_blue = frames[35 * 3:36 * 3]
    assert mid_fade_red > 60 and mid_fade_blue > 60
    end_samples = subprocess.check_output([
        ffmpeg, "-v", "error", "-i", str(output), "-map", "0:a:0",
        "-ac", "1", "-ar", "48000", "-f", "s16le", "-",
    ])
    assert abs(len(end_samples) // 2 - 3 * 48000) <= 1024


def test_concurrent_snapshots_preserve_previous_assets(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    runner = _make_runner(tmp_path, [])
    project = SimpleNamespace(run_dir=tmp_path / "run1")
    remotion = tmp_path / "remotion"
    monkeypatch.setenv("PPT_STUDIO_REMOTION_BUNDLE_CACHE", "1")
    barrier = threading.Barrier(3)

    def bundle(args, **kwargs):
        def option(key):
            return Path(next(a.split("=", 1)[1] for a in args if a.startswith(key + "=")))
        output = option("--out-dir")
        shutil.copytree(option("--public-dir"), output / "public")
        (output / "index.html").touch()
        barrier.wait(timeout=5)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(rr, "run_subprocess_killable", bundle)
    asset = Path("runtime/run1/slide_001/voice.mp3")

    def build(index):
        public = tmp_path / str(index) / "public"
        (public / asset).parent.mkdir(parents=True)
        (public / asset).write_bytes(bytes([index % 2]))
        return Path(runner._ensure_remotion_bundle(project, remotion, "npx", public))

    with ThreadPoolExecutor(max_workers=3) as pool:
        a, b, c = pool.map(build, range(3))
    assert a == c and a != b
    assert (a / "public" / asset).read_bytes() == bytes([0])
    assert (b / "public" / asset).read_bytes() == bytes([1])


def test_hard_cut_cache_mux_matches_cumulative_fractional_frame_plan(tmp_path: Path):
    """Use real H.264/AAC clips with longer audio tails, fully offline."""
    from render_frame_plan import frame_windows

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "native FFmpeg is required for this offline regression"
    slides = [
        {"slide_id": f"slide_{index:03}", "start_sec": round(index * 5.01, 3), "duration_sec": 5.01}
        for index in range(20)
    ]
    windows = frame_windows(slides, 30, 100.2)
    assert windows[-1][1] == 3006
    assert sum(end - start for start, end in windows) == 3006
    templates = {}
    for index, (start, end) in enumerate(windows):
        color = "red" if index % 2 == 0 else "blue"
        count = end - start
        identity = (color, count)
        if identity in templates:
            continue
        video = tmp_path / f"{color}-{count}.mp4"
        subprocess.run([
            ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color={color}:s=32x32:r=30",
            "-f", "lavfi", "-i", "sine=frequency=450:sample_rate=48000:d=5.2",
            "-frames:v", str(count), "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(video),
        ], check=True, timeout=30, capture_output=True)
        templates[identity] = video

    clips = [templates[("red" if index % 2 == 0 else "blue", end - start)]
             for index, (start, end) in enumerate(windows)]
    runner = _make_runner(tmp_path, [], ffmpeg)
    output = tmp_path / "hard-cut.mp4"
    assert runner._concat_slide_clips(ffmpeg, clips, output, tmp_path / "list.txt", windows, 30)
    frame_bytes = subprocess.check_output([
        ffmpeg, "-v", "error", "-i", str(output), "-vf", "scale=1:1",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
    ], timeout=30)
    assert len(frame_bytes) // 3 == 3006
    for index, (start, end) in enumerate(windows):
        for position in (start, end - 1):
            red, _, blue = frame_bytes[position * 3:(position + 1) * 3]
            assert (red > blue) == (index % 2 == 0), (index, position, red, blue)
    pcm = subprocess.check_output([
        ffmpeg, "-v", "error", "-i", str(output), "-map", "0:a:0", "-ac", "1", "-ar", "48000", "-f", "s16le", "-",
    ], timeout=30)
    assert abs(len(pcm) // 2 - 100.2 * 48000) <= 1024


def test_static_reveal_cache_and_ffmpeg_fastpath_use_real_built_scene(tmp_path: Path, monkeypatch):
    import json
    from PIL import Image

    from scripts.build_remotion_props import RuntimeAssetStore, convert_scene_assets
    from scripts.build_reveal_scene import _slide_reveal_cache_valid, compose_slide

    run = tmp_path / "test"
    production = run / "slides/s01"
    production.mkdir(parents=True)
    master = production / "visual_draft.png"
    Image.new("RGB", (64, 36), "blue").save(master)
    canvas = {"width": 64, "height": 36, "background": "#FEFDF9"}
    definition = {"slide_id": "s01", "slide_dir": "slides/s01", "master": "visual_draft.png", "groups": []}
    compose_slide(definition, run, tmp_path, canvas)
    report = json.loads((production / "reveal_report.json").read_text())
    assert report["fallback_full_slide"] and report["build_fingerprint"]
    assert _slide_reveal_cache_valid(production, report["build_fingerprint"])

    from scripts import build_reveal_scene
    real_writer = build_reveal_scene.static_slide_outputs
    def do_not_rebuild(*_args, **_kw):
        pytest.fail("unchanged static slide was rebuilt")
    monkeypatch.setattr(build_reveal_scene, "static_slide_outputs", do_not_rebuild)
    compose_slide(definition, run, tmp_path, canvas)
    assert not list(production.glob(".reveal-build-*"))
    monkeypatch.setattr(build_reveal_scene, "static_slide_outputs", real_writer)
    Image.new("RGB", (64, 36), "red").save(master)
    compose_slide(definition, run, tmp_path, canvas)
    assert not _slide_reveal_cache_valid(production, report["build_fingerprint"])

    public = tmp_path / "public"
    store = RuntimeAssetStore(public, "test")
    scene = convert_scene_assets(json.loads((production / "scene.json").read_text()), production, tmp_path, store)
    assert [layer["role"] for layer in scene["layers"]] == ["full_slide"]
    voice = public / "voice.mp3"
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "native FFmpeg is required for this offline regression"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(voice)],
        check=True, capture_output=True, timeout=15,
    )
    slide = {"scene": scene, "audio_file": "voice.mp3", "audio_timeline": {"audio_start_sec": 0}, "frame_count": 31}
    props = {"subtitle_style": {"enabled": False}, "width": 64, "height": 36, "fps": 30}
    result = rr.RemotionRunner._is_pure_static_slide(props, slide, public)
    assert result is not None and result[0].name == "full_slide.png"
    output = tmp_path / "static.mp4"
    runner = _make_runner(tmp_path, [], ffmpeg)
    assert runner._render_static_slide_ffmpeg(
        ffmpeg, props, slide, *result, output, VideoEncoderSelection("libx264", "cpu", False),
    )
    frames = subprocess.check_output([
        ffmpeg, "-v", "error", "-i", str(output), "-vf", "scale=1:1",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
    ], timeout=15)
    assert len(frames) // 3 == 31 and frames[0] > frames[2]
    assert rr.RemotionRunner._is_pure_static_slide(props, {**slide, "audio_timeline": {"audio_start_sec": 0.1}}, public) is None


def test_real_two_page_retry_reuses_clips_and_preserves_fade_and_audio(tmp_path, monkeypatch):
    """A lost GPU during mux must not launch another browser or hard cut."""
    import array
    from PIL import Image

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("native ffmpeg required")
    recorder = []
    runner = _make_runner(tmp_path, recorder, ffmpeg)
    project = SimpleNamespace(id="p", run_dir=str(tmp_path / "runs" / "p"))
    props = _sample_props(tmp_path / "public", subtitles_enabled=False)
    props.update(width=96, height=64, total_duration_sec=2.0, slides=props["slides"][:2])
    for i, slide in enumerate(props["slides"]):
        slide.update(start_sec=float(i), duration_sec=1.0)
        bg = tmp_path / "public" / slide["scene"]["canvas"]["background_asset"]
        Image.new("RGB", (96, 64), ("red", "blue")[i]).save(bg)
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"sine=frequency={440 + 440*i}:duration=1:sample_rate=48000",
                        str(tmp_path / "public" / slide["audio_file"])],
                       check=True, timeout=20)
    prod_run = rr.run_subprocess_killable
    gpu = VideoEncoderSelection("h264_nvenc", "auto", True)
    failed, static_calls = [], []

    def lose_device(args, **kwargs):
        assert args[0] == ffmpeg, "must never re-render in Remotion"
        if "-filter_complex" in args and "h264_nvenc" in args:
            failed.append(args)
            return subprocess.CompletedProcess(args, 1, "", "Cannot load libcuda.so.1")
        if "-loop" in args:
            static_calls.append(args)
            # This simulated device remains available until concatenation.
            args = list(args)
            args[args.index("-c:v") + 1:args.index("-r")] = ["libx264", "-preset", "veryfast"]
        return prod_run(args, **kwargs)

    monkeypatch.setattr(rr, "run_subprocess_killable", lose_device)
    for index in (1, 2):
        out = tmp_path / f"pass-{index}.mp4"
        result = runner._render_video_with_slide_cache(
            project=project, props=props, public_dir=tmp_path / "public",
            output_path=out, remotion_dir=tmp_path, npx_cmd="npx", serve_entry="bundle",
            image_format="jpeg", format_args=[], concurrency=1,
            remotion_hardware_acceleration="if-possible", encoder_selection=gpu,
            ffmpeg=ffmpeg, set_stage=lambda _: None,
        )
        assert result == out and out.stat().st_size > 0
        assert len(static_calls) == 2
        frames = subprocess.check_output([
            ffmpeg, "-v", "error", "-i", str(out), "-vf", "scale=1:1",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
        ], timeout=20)
        assert len(frames) == 60 * 3
        assert min(frames[35 * 3], frames[35 * 3 + 2]) > 65
        audio = array.array("h", subprocess.check_output([
            ffmpeg, "-v", "error", "-i", str(out), "-vn", "-ac", "1", "-ar", "48000",
            "-f", "s16le", "-",
        ], timeout=20))
        assert abs(len(audio) - 96_000) <= 1024
        for start, hz in ((4800, 440), (52800, 880)):
            chunk = audio[start:start+24000]
            assert abs(sum(a <= 0 < b for a, b in zip(chunk, chunk[1:])) * 2 - hz) < 6
    assert len(failed) == 2
    summaries = [d for e, d in recorder if e == "step8_slide_clip_cache_summary"]
    assert [d["cache_hits"] for d in summaries] == [0, 2]
    assert all(d["crossfade_used"] for d in summaries)


def test_static_cache_avoids_bundle_but_dynamic_slides_still_prepare_it(tmp_path, monkeypatch):
    events = []
    runner = _make_runner(tmp_path, events)
    public = tmp_path / "public"
    props = _sample_props(public, subtitles_enabled=False)
    packed = []
    monkeypatch.setattr(runner, "_ensure_remotion_bundle", lambda *args: "bundle")
    monkeypatch.setattr(runner, "_render_video_with_slide_cache", lambda **kw: (
        packed.append((kw["serve_entry"], kw["concurrency"])) or kw["output_path"]
    ))
    monkeypatch.setattr(rr, "available_render_cpus", lambda: 1)
    monkeypatch.setenv("PPT_STUDIO_REMOTION_CONCURRENCY", "30")
    project = SimpleNamespace(id="p", run_dir=str(tmp_path / "runs" / "p"))
    stages = []
    for enabled in (False, True):
        props["subtitle_style"]["enabled"] = enabled
        runner._render_video(project, props, public, tmp_path, stages.append,
                             VideoEncoderSelection("libx264", "cpu", False))
    assert packed == [("src/index.tsx", 1), ("bundle", 1)]
    assert stages == ["building_bundle"]
