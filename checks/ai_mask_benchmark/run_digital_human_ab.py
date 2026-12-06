"""Real 1080P@30fps Before vs After A/B benchmark for digital_human_service.composite_circle."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import digital_human_service as dhs


def main() -> None:
    dhs._ensure_ffmpeg_in_path()
    with tempfile.TemporaryDirectory(prefix="digi_ab_") as td_str:
        td = Path(td_str)
        base = td / "base_1080p.mp4"
        digi = td / "presenter_512.mp4"
        out_old = td / "out_old.mp4"
        out_new = td / "out_new.mp4"

        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=30",
                "-f", "lavfi", "-i", "sine=f=440:r=48000:d=30",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(base),
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=s=512x512:r=30:d=30",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(digi),
            ],
            check=True,
        )

        # Exact legacy command: per-frame CPU geq + libx264 -preset medium -crf 20 + -c:a aac
        d = 476
        r = d / 2
        alpha_expr = f"if(lt((X-{r:.2f})^2+(Y-{r:.2f})^2,{r:.2f}^2),255,0)"
        fc_old = (
            f"[0:v]scale={d}:{d}:force_original_aspect_ratio=increase,"
            f"crop={d}:{d}:0:0,setsar=1,format=rgba,"
            f"geq=a='{alpha_expr}':r='r(X,Y)':g='g(X,Y)':b='b(X,Y)'[digi];"
            f"[1:v][digi]overlay=1394:626[v]"
        )
        t0 = time.monotonic()
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-ss", "0", "-i", str(digi), "-i", str(base),
                "-filter_complex", fc_old, "-map", "[v]", "-map", "1:a?", "-t", "30.0",
                "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                "-c:a", "aac", "-movflags", "+faststart", str(out_old),
            ],
            check=True,
        )
        tb = time.monotonic() - t0

        # New optimized composite_circle: static anti-aliased circle PNG + alphamerge + GPU encoder + audio copy
        os.environ["PPT_STUDIO_DIGITAL_HUMAN_FAST_MASK"] = "1"
        os.environ["PPT_STUDIO_DIGITAL_HUMAN_ACCEL"] = "auto"
        enc = dhs._select_composite_video_encoder()
        t0 = time.monotonic()
        dhs.composite_circle(
            digi_video=digi,
            base_video=base,
            output=out_new,
            circle={"cx": 0.85, "cy": 0.8, "r": 0.22},
        )
        ta = time.monotonic() - t0

        print(f"1080p 30s (900 frames, circle 476x476):")
        print(f"  Before (geq + libx264 medium + aac):       {tb:.2f}s  ({out_old.stat().st_size/1024/1024:.2f} MB)")
        print(f"  After  (alphamerge + {enc.encoder} + copy): {ta:.2f}s  ({out_new.stat().st_size/1024/1024:.2f} MB)")
        print(f"  Speedup: {tb/ta:.2f}x  (-{(1 - ta/tb)*100:.1f}%)")
        print(f"  Projected 7-min (420s) video: {tb*14:.0f}s ({tb*14/60:.1f} min) -> {ta*14:.0f}s ({ta*14/60:.1f} min)")


if __name__ == "__main__":
    main()
