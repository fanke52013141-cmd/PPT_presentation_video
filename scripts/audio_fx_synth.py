#!/usr/bin/env python3
"""Pure-CPU procedural WAV synthesis for subtle pen-on-paper SFX.

Zero external dependencies (stdlib only: math, random, struct, wave).
Used by scripts/build_remotion_props.py to supply lightweight paper-stroke
sound effects when hand-drawn annotations or scratch-pen reveals are active:
- scratch_sfx.wav: soft paper-marker / pencil scratch synced to scratch_reveal
- pen_stroke_sfx.wav: crisp marker stroke synced to hand-drawn annotations
"""

from __future__ import annotations

import math
from pathlib import Path
import random
import struct
import wave


DEFAULT_SAMPLE_RATE = 22050


def _write_mono_wav(path: Path, samples: list[float], sample_rate: int = DEFAULT_SAMPLE_RATE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = bytearray()
    for s in samples:
        clamped = max(-0.98, min(0.98, s))
        pcm.extend(struct.pack("<h", int(clamped * 32767)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))
    return path


def synthesize_scratch_sfx_wav(
    out_path: Path,
    *,
    duration_sec: float = 1.8,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 42,
) -> Path:
    """Synthesize a soft paper-marker scratching sound for scratch_reveal."""
    rng = random.Random(seed)
    n_samples = max(1, int(round(duration_sec * sample_rate)))
    samples: list[float] = []
    # Two-pole gentle low-pass + high-pass (band-pass around 1.2–3.5 kHz) for paper grain
    lp = 0.0
    hp_prev_in = 0.0
    hp_prev_out = 0.0
    alpha_lp = 0.38
    alpha_hp = 0.72
    fade_in_n = max(1, int(0.05 * sample_rate))
    fade_out_n = max(1, int(0.10 * sample_rate))

    for i in range(n_samples):
        t = i / sample_rate
        white = rng.uniform(-1.0, 1.0)
        lp = lp + alpha_lp * (white - lp)
        hp = alpha_hp * (hp_prev_out + lp - hp_prev_in)
        hp_prev_in = lp
        hp_prev_out = hp
        # Hand zig-zag stroke cadence (~7.5 Hz + subtle harmonic)
        rhythm = 0.55 + 0.45 * math.sin(2.0 * math.pi * 7.5 * t) ** 2
        env = 1.0
        if i < fade_in_n:
            env = i / fade_in_n
        elif i > n_samples - fade_out_n:
            env = max(0.0, (n_samples - i) / fade_out_n)
        # Keep peak gentle (~0.24) so it sits comfortably beneath narration
        samples.append(hp * rhythm * env * 0.24)
    return _write_mono_wav(Path(out_path), samples, sample_rate)


def synthesize_pen_stroke_sfx_wav(
    out_path: Path,
    *,
    duration_sec: float = 0.55,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    seed: int = 108,
) -> Path:
    """Synthesize a crisp, light marker swoosh for hand-drawn annotations."""
    rng = random.Random(seed)
    n_samples = max(1, int(round(duration_sec * sample_rate)))
    samples: list[float] = []
    lp = 0.0
    hp_prev_in = 0.0
    hp_prev_out = 0.0
    alpha_lp = 0.45
    alpha_hp = 0.78

    for i in range(n_samples):
        u = i / max(1, n_samples - 1)
        white = rng.uniform(-1.0, 1.0)
        lp = lp + alpha_lp * (white - lp)
        hp = alpha_hp * (hp_prev_out + lp - hp_prev_in)
        hp_prev_in = lp
        hp_prev_out = hp
        # Smooth bell arc mimicking a single confident marker underline/circle
        env = math.sin(math.pi * u) ** 0.75
        samples.append(hp * env * 0.20)
    return _write_mono_wav(Path(out_path), samples, sample_rate)
