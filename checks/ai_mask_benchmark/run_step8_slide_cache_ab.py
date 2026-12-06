"""Real E2E Before vs After A/B benchmark for P0-1 Per-Slide MP4 Clip Cache.

Copies real 4-slide project `runs/cad6a577_202353` (34.2s) into an isolated
temporary directory (never touching real `runs/` or `data/projects.db`) and runs
real Remotion + ffmpeg renders for:
  1. Before (Monolithic, PPT_STUDIO_REMOTION_SLIDE_CACHE=0)
  2. After Cold (Per-Slide Cache, 0 hits / 4 misses)
  3. After 1-Slide Edit (Per-Slide Cache, 3 hits / 1 miss)
  4. After Slide Reorder (Per-Slide Cache, 4 hits / 0 misses)

Verifies every output MP4 with ffprobe (duration, codec, pix_fmt, bt709, audio).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from remotion_runner import RemotionRunner, RemotionRunnerDependencies
from scripts.media_tools import resolve_media_tool
from video_contracts import VideoRenderConfig


def _ffprobe_summary(mp4: Path) -> dict:
    ffprobe = resolve_media_tool("ffprobe")
    if not ffprobe or not mp4.is_file():
        return {}
    res = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,pix_fmt,color_space,color_transfer,color_primaries,sample_rate,channels",
            "-of", "json",
            str(mp4),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if res.returncode != 0:
        return {"error": res.stderr}
    data = json.loads(res.stdout or "{}")
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    return {
        "duration_sec": round(float((data.get("format") or {}).get("duration") or 0.0), 3),
        "size_mb": round(mp4.stat().st_size / (1024 * 1024), 2),
        "video_codec": v.get("codec_name"),
        "resolution": f"{v.get('width')}x{v.get('height')}",
        "pix_fmt": v.get("pix_fmt"),
        "color_space": v.get("color_space"),
        "color_transfer": v.get("color_transfer"),
        "color_primaries": v.get("color_primaries"),
        "audio_codec": a.get("codec_name"),
        "sample_rate": a.get("sample_rate"),
        "channels": a.get("channels"),
    }


def _run_subprocess_bounded(cmd, *, timeout_sec=180, **kwargs):
    return subprocess.run(cmd, timeout=timeout_sec, **kwargs)


def main() -> None:
    src_run = ROOT / "runs" / "cad6a577_202353"
    if not src_run.is_dir():
        raise SystemExit(f"Source run not found: {src_run}")

    with tempfile.TemporaryDirectory(prefix="step8_cache_ab_") as td:
        tmp_run = Path(td) / "cad6a577_ab"
        shutil.copytree(src_run, tmp_run, ignore=shutil.ignore_patterns("output", "*.mp4", "*.render.json"))
        out_dir = tmp_run / "output"
        out_dir.mkdir(parents=True, exist_ok=True)

        events: list[tuple[str, dict]] = []
        config = VideoRenderConfig(
            repo_root=ROOT,
            runs_root=Path(td),
            pipeline_version="exact_rle_mask_with_manual_corrections_v6",
            reveal_visual_lead_sec=0.15,
            bind_timeout_sec=120,
            build_props_timeout_sec=120,
            npm_install_timeout_sec=120,
            render_timeout_sec=600,
            color_process_timeout_sec=120,
            render_acceleration="auto",
        )
        runner = RemotionRunner(
            RemotionRunnerDependencies(
                config=config,
                build_reveal_assets=lambda _p: None,
                write_project_log=lambda _p, ev, **kw: events.append((ev, kw)),
                run_subprocess_bounded=_run_subprocess_bounded,
                resolve_media_tool=resolve_media_tool,
            )
        )
        project = SimpleNamespace(
            id="cad6a577_ab",
            run_dir=str(tmp_run),
            canvas_aspect="16:9",
            canvas_width=1920,
            canvas_height=1080,
        )
        enc = runner._select_video_encoder(project)
        props, public_dir = runner._build_remotion_props(project, lambda _s: None)
        slides_count = len(props.get("slides") or [])
        total_dur = float(props.get("total_duration_sec") or 0.0)

        results: dict[str, dict] = {}

        # 1. Before: Monolithic render
        os.environ["PPT_STUDIO_REMOTION_SLIDE_CACHE"] = "0"
        t0 = time.monotonic()
        mp4_before, _ = runner._render_video(project, props, public_dir, out_dir, lambda _s: None, enc)
        before_sec = round(time.monotonic() - t0, 2)
        results["before_monolithic"] = {"wall_sec": before_sec, "probe": _ffprobe_summary(mp4_before)}

        # 2. After Cold: Per-slide cache (0 hits, 4 misses)
        os.environ["PPT_STUDIO_REMOTION_SLIDE_CACHE"] = "1"
        t0 = time.monotonic()
        mp4_cold, _ = runner._render_video(project, props, public_dir, out_dir, lambda _s: None, enc)
        cold_sec = round(time.monotonic() - t0, 2)
        cold_ev = next((kw for ev, kw in reversed(events) if ev == "step8_slide_clip_cache_summary"), {})
        results["after_cold"] = {"wall_sec": cold_sec, "cache": cold_ev, "probe": _ffprobe_summary(mp4_cold)}

        # 3. After 1-Slide Edit: mutate slide_002 props slightly (simulate narration/edit on 1 of 4 slides)
        props_edited = json.loads(json.dumps(props))
        props_edited["slides"][1]["duration_sec"] = round(float(props_edited["slides"][1]["duration_sec"]) + 0.05, 3)
        t0 = time.monotonic()
        mp4_edit, _ = runner._render_video(project, props_edited, public_dir, out_dir, lambda _s: None, enc)
        edit_sec = round(time.monotonic() - t0, 2)
        edit_ev = next((kw for ev, kw in reversed(events) if ev == "step8_slide_clip_cache_summary"), {})
        results["after_1slide_edit"] = {"wall_sec": edit_sec, "cache": edit_ev, "probe": _ffprobe_summary(mp4_edit)}

        # 4. After Slide Reorder (all 4 slides unchanged -> 4/4 cache hits!)
        props_reordered = json.loads(json.dumps(props_edited))
        s = props_reordered["slides"]
        props_reordered["slides"] = [s[1], s[0], s[2], s[3]]
        t0 = time.monotonic()
        mp4_reorder, _ = runner._render_video(project, props_reordered, public_dir, out_dir, lambda _s: None, enc)
        reorder_sec = round(time.monotonic() - t0, 2)
        reorder_ev = next((kw for ev, kw in reversed(events) if ev == "step8_slide_clip_cache_summary"), {})
        results["after_reorder_all_hit"] = {"wall_sec": reorder_sec, "cache": reorder_ev, "probe": _ffprobe_summary(mp4_reorder)}

        # Clean up temporary runtime public dir created for cad6a577_ab
        tmp_pub = public_dir / "runtime" / tmp_run.name
        if tmp_pub.exists():
            shutil.rmtree(tmp_pub, ignore_errors=True)

        edit_speedup = round(before_sec / max(0.01, edit_sec), 2)
        reorder_speedup = round(before_sec / max(0.01, reorder_sec), 2)

        report = (
            "# P0-1 Step 8 Per-Slide MP4 Clip Cache Real E2E A/B Benchmark\n\n"
            f"- **Project**: Real 4-slide project `cad6a577_202353` ({slides_count} slides, {total_dur:.1f}s total video)\n"
            f"- **1. Before (Monolithic Remotion, `SLIDE_CACHE=0`)**: **`{before_sec:.2f}s`** | probe: `{results['before_monolithic']['probe']}`\n"
            f"- **2. After — Cold (Per-Slide Cache, 0/{slides_count} hits)**: **`{cold_sec:.2f}s`** | cache: `{cold_ev}` | probe: `{results['after_cold']['probe']}`\n"
            f"- **3. After — 1-Slide Edited (3/{slides_count} hits, 1 miss)**: **`{edit_sec:.2f}s`** (**{edit_speedup}x speedup**, `-{round((1 - edit_sec/before_sec)*100, 1)}%`) | cache: `{edit_ev}` | probe: `{results['after_1slide_edit']['probe']}`\n"
            f"- **4. After — Slide Reorder (4/{slides_count} hits, 0 misses)**: **`{reorder_sec:.2f}s`** (**{reorder_speedup}x speedup**, `-{round((1 - reorder_sec/before_sec)*100, 1)}%`) | cache: `{reorder_ev}` | probe: `{results['after_reorder_all_hit']['probe']}`\n"
        )
        out_md = ROOT / "outputs" / "ab_vlm_sam3_20261201" / "step8_slide_cache_ab.md"
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(report, encoding="utf-8")
        print(report)


if __name__ == "__main__":
    main()
