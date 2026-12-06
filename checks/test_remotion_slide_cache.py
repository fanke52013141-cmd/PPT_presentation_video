from __future__ import annotations

import subprocess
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
    import time as _time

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

    def fake_run_killable(args, **_kwargs):
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"concat-mp4")
            return subprocess.CompletedProcess(args, 0, "", "")
        for a in args:
            if a.startswith("--concurrency="):
                seen_concurrencies.append(a)
        _time.sleep(0.25)
        Path(args[5]).write_bytes(b"clip-mp4")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(rr, "run_subprocess_killable", fake_run_killable)
    monkeypatch.setenv("PPT_STUDIO_REMOTION_SLIDE_WORKERS", "2")

    t0 = _time.monotonic()
    out = runner._render_video_with_slide_cache(
        project=project, props=props, public_dir=public_dir,
        output_path=output_dir / "par.mp4", remotion_dir=tmp_path, npx_cmd="npx",
        serve_entry="bundle-par", image_format="jpeg", format_args=["--image-format=jpeg"],
        concurrency=6, remotion_hardware_acceleration="disable", encoder_selection=enc,
        ffmpeg="ffmpeg", set_stage=lambda _s: None,
    )
    elapsed = _time.monotonic() - t0
    assert out == output_dir / "par.mp4"
    # 3 slides * 0.25s = 0.75s serial; with 2 workers -> ~0.50s
    assert elapsed < 0.70, f"Expected 2-way parallel cold render (<0.70s), got {elapsed:.3f}s"
    assert seen_concurrencies == ["--concurrency=3", "--concurrency=3", "--concurrency=3"]
    summary = next(kw for ev, kw in reversed(events) if ev == "step8_slide_clip_cache_summary")
    assert summary["slide_workers"] == 2 and summary["per_worker_concurrency"] == 3

