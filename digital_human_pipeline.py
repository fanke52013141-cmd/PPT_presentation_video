"""Engine-agnostic paged lip-sync pipeline: caching, silence bypass, ping-pong slicing, progress.

Both LatentSync 1.6 and MuseTalk 1.5 run through this shared orchestrator so every
engine automatically inherits:
- Content-addressed per-page clip caching (edit 1 slide -> recompute only that slide)
- Silence-span bypass (leading/trailing/internal pauses keep 100% crisp raw footage)
- Seamless ping-pong footage looping (no abrupt tail-to-head posture jumps on long courses)
- Synchronized alpha-matte slicing when a precomputed avatar matte is present
- Real per-page progress callbacks
"""
from __future__ import annotations

from array import array
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
import threading
import time
from typing import Callable, Optional
import wave

from artifact_fingerprint import sha256_file
from scripts.media_tools import probe_media_duration_sec, probe_video_metadata

logger = logging.getLogger("PPTStudio.DigitalHumanPipeline")

TARGET_FPS = 25
PAGE_CACHE_SCHEMA = "dh-page-clip-v2"
DEFAULT_PAGE_CACHE_MAX_FILES = 256
DEFAULT_PAGE_CACHE_MAX_MB = 4096

# Type aliases for injectable executors / progress hooks.
CommandRunner = Callable[..., None]
ClipInferFn = Callable[[Path, Path, Path, Path], None]
ProgressFn = Callable[[int, str], None]


def silence_bypass_enabled(override: Optional[bool] = None) -> bool:
    """Return whether leading/trailing/full silence spans bypass diffusion lip-sync."""
    if override is not None:
        return bool(override)
    raw = os.environ.get("PPT_DIGITAL_HUMAN_SILENCE_BYPASS", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def probe_video_frame_count(video_path: Path, fps: int = TARGET_FPS) -> int:
    """Best-effort exact decoded frame count, falling back cleanly to duration * fps."""
    meta = probe_video_metadata(video_path)
    duration = (meta or {}).get("duration_sec") or probe_media_duration_sec(video_path) or 0.0
    if not duration or duration <= 0:
        return 0
    return max(1, int(round(float(duration) * fps)))


# ============================================================
# Seamless Ping-Pong Footage Indexing & Slicing (P0.4)
# ============================================================


def pingpong_segments(
    start_frame: int,
    frame_count: int,
    source_frames: int,
) -> list[tuple[int, int, bool]]:
    """Decompose a continuous window into forward/reverse slices over ``[0, source_frames)``.

    Returns a list of ``(seg_start, seg_len, is_reversed)`` tuples whose frames
    concatenate to exactly ``frame_count`` frames with zero jump cuts and zero
    duplicate peak/trough frames:

    - Forward phase:  ``0, 1, ..., N-2, N-1``
    - Reverse phase:  ``N-2, N-3, ..., 1``
    - Next cycle:     ``0, 1, ...``
    """
    if frame_count <= 0 or source_frames <= 0:
        return []
    if source_frames == 1:
        return [(0, frame_count, False)]

    cycle = 2 * source_frames - 2
    pos = start_frame % cycle
    remaining = frame_count
    pieces: list[tuple[int, int, bool]] = []

    while remaining > 0:
        if pos < source_frames:
            avail = source_frames - pos
            take = min(remaining, avail)
            pieces.append((pos, take, False))
            pos = (pos + take) % cycle
        else:
            avail = cycle - pos
            take = min(remaining, avail)
            # Positions pos .. pos+take-1 map to source frames hi .. lo descending.
            hi = cycle - pos
            lo = hi - take + 1
            pieces.append((lo, take, True))
            pos = (pos + take) % cycle
        remaining -= take
    return pieces


def slice_footage_window(
    footage: Path,
    start_frame: int,
    frame_count: int,
    source_frames: int,
    destination: Path,
    ffmpeg: str,
    runner: CommandRunner,
    *,
    extra_tail_frames: int = 0,
    fps: int = TARGET_FPS,
    label: str = "裁切实拍底片",
) -> None:
    """Slice ``frame_count + extra_tail_frames`` continuous ping-pong frames from 25fps footage."""
    wanted = max(1, int(frame_count) + max(0, int(extra_tail_frames)))
    pieces = pingpong_segments(start_frame, wanted, source_frames)
    if not pieces:
        raise ValueError("实拍底片裁切帧数无效")

    # Fast path: single forward slice within the source footage duration.
    if len(pieces) == 1 and not pieces[0][2]:
        seg_start, seg_len, _ = pieces[0]
        offset_sec = seg_start / fps
        duration_sec = seg_len / fps
        runner(
            [
                ffmpeg, "-nostdin", "-y",
                "-ss", f"{offset_sec:.4f}",
                "-i", str(footage),
                "-t", f"{duration_sec + 0.08:.4f}",
                "-an",
                "-vf", f"fps={fps},tpad=stop_mode=clone:stop_duration=0.25",
                "-frames:v", str(seg_len),
                "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
                str(destination),
            ],
            label,
        )
        return

    # Seamless ping-pong path: trim forward/reverse segments and concat in one FFmpeg graph.
    filters: list[str] = []
    inputs_labels: list[str] = []
    for idx, (seg_start, seg_len, is_rev) in enumerate(pieces):
        seg_end = min(source_frames, seg_start + seg_len)
        seg_start = max(0, min(seg_start, max(0, seg_end - 1)))
        rev_filter = ",reverse,setpts=PTS-STARTPTS" if is_rev else ""
        filters.append(
            f"[0:v]trim=start_frame={seg_start}:end_frame={seg_end},"
            f"setpts=PTS-STARTPTS{rev_filter}[p{idx}]"
        )
        inputs_labels.append(f"[p{idx}]")
    concat_filter = (
        f"{''.join(inputs_labels)}concat=n={len(pieces)}:v=1:a=0,"
        f"fps={fps},tpad=stop_mode=clone:stop_duration=0.25[v]"
    )
    filters.append(concat_filter)
    runner(
        [
            ffmpeg, "-nostdin", "-y",
            "-i", str(footage),
            "-filter_complex", ";".join(filters),
            "-map", "[v]", "-an",
            "-frames:v", str(wanted),
            "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
            str(destination),
        ],
        label,
    )


# ============================================================
# WAV RMS Silence Analyzer (P0.3)
# ============================================================


def detect_speech_intervals(
    wav_path: Path,
    total_frames: int,
    *,
    fps: int = TARGET_FPS,
    min_silence_sec: float = 0.60,
    internal_silence_sec: float = 1.20,
    pad_sec: float = 0.16,
    db_threshold: float = -40.0,
) -> list[tuple[int, int]]:
    """Return active speech frame spans ``[(start_frame, end_frame), ...]`` in ``[0, total_frames]``.

    - Pure silence returns ``[]`` so the caller can bypass lip-sync completely.
    - Clips with no long silence return ``[(0, total_frames)]`` (single contiguous call).
    - Leading/trailing pauses >= ``min_silence_sec`` and internal pauses >= ``internal_silence_sec``
      are excluded with ``pad_sec`` safety margin around every speech edge.
    """
    if total_frames <= 0:
        return []
    try:
        with wave.open(str(wav_path), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
    except (OSError, wave.Error):
        return [(0, total_frames)]

    if sampwidth != 2 or channels < 1 or framerate <= 0 or not raw:
        return [(0, total_frames)]

    samples = array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if channels > 1:
        samples = samples[::channels]

    total_samples = len(samples)
    if total_samples == 0:
        return []

    amp_threshold = 32768.0 * (10.0 ** (db_threshold / 20.0))
    threshold_sq = amp_threshold * amp_threshold
    samples_per_frame = framerate / float(fps)

    active = [False] * total_frames
    for frame_idx in range(total_frames):
        s0 = int(frame_idx * samples_per_frame)
        s1 = int((frame_idx + 1) * samples_per_frame)
        if s0 >= total_samples:
            break
        s1 = min(total_samples, max(s0 + 1, s1))
        chunk = samples[s0:s1]
        mean_sq = sum(v * v for v in chunk) / len(chunk)
        if mean_sq >= threshold_sq:
            active[frame_idx] = True

    if not any(active):
        return []

    # Build raw contiguous active runs.
    runs: list[list[int]] = []
    idx = 0
    while idx < total_frames:
        if not active[idx]:
            idx += 1
            continue
        end = idx + 1
        while end < total_frames and active[end]:
            end += 1
        runs.append([idx, end])
        idx = end

    # Merge runs separated by gaps shorter than internal_silence_sec.
    min_internal_gap = max(1, int(round(internal_silence_sec * fps)))
    merged: list[list[int]] = [runs[0]]
    for start, end in runs[1:]:
        if start - merged[-1][1] < min_internal_gap:
            merged[-1][1] = end
        else:
            merged.append([start, end])

    # Apply speech-edge padding and re-merge any close/overlapping spans.
    pad_frames = max(0, int(round(pad_sec * fps)))
    min_edge_silence = max(1, int(round(min_silence_sec * fps)))
    padded: list[list[int]] = []
    for start, end in merged:
        ps = max(0, start - pad_frames)
        pe = min(total_frames, end + pad_frames)
        if padded and ps - padded[-1][1] < min_edge_silence:
            padded[-1][1] = max(padded[-1][1], pe)
        else:
            padded.append([ps, pe])

    # Avoid tiny leading/trailing raw slivers that would fragment short clips.
    if padded[0][0] < min_edge_silence:
        padded[0][0] = 0
    if total_frames - padded[-1][1] < min_edge_silence:
        padded[-1][1] = total_frames

    return [(s, e) for s, e in padded if e > s]


# ============================================================
# Content-Addressed Per-Page Incremental Cache (P0.2)
# ============================================================


class PageClipCache:
    """Thread-safe, content-addressed cache of exact-frame per-page presenter clips."""

    _lock = threading.Lock()

    def __init__(
        self,
        cache_dir: Path,
        *,
        max_files: int = DEFAULT_PAGE_CACHE_MAX_FILES,
        max_bytes: Optional[int] = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_files = max(8, int(max_files))
        if max_bytes is None:
            env_mb = int(os.environ.get("PPT_DIGITAL_HUMAN_PAGE_CACHE_MAX_MB", str(DEFAULT_PAGE_CACHE_MAX_MB)))
            max_bytes = max(64, env_mb) * 1024 * 1024
        self.max_bytes = max_bytes

    @staticmethod
    def build_key(
        *,
        engine: str,
        engine_revision: str,
        footage_sha256: str,
        sync_mode: str,
        start_frame: int,
        frame_count: int,
        audio_sha256: str,
        silence_bypass: bool,
    ) -> str:
        payload = [
            PAGE_CACHE_SCHEMA,
            engine,
            engine_revision,
            footage_sha256,
            sync_mode,
            int(start_frame),
            int(frame_count),
            audio_sha256,
            bool(silence_bypass),
        ]
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()

    def _entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.mp4"

    def lookup(self, key: str, destination: Path) -> bool:
        path = self._entry_path(key)
        if not path.is_file():
            return False
        try:
            if path.stat().st_size <= 0 or probe_video_metadata(path) is None:
                path.unlink(missing_ok=True)
                return False
            shutil.copyfile(path, destination)
            now = time.time()
            os.utime(path, (now, now))
            return True
        except OSError:
            return False

    def store(self, key: str, source: Path) -> None:
        if not source.is_file() or source.stat().st_size <= 0:
            return
        with self._lock:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                target = self._entry_path(key)
                with NamedTemporaryFile(prefix=".cache-", suffix=".mp4", dir=self.cache_dir, delete=False) as tmp:
                    staged = Path(tmp.name)
                try:
                    shutil.copyfile(source, staged)
                    staged.replace(target)
                finally:
                    staged.unlink(missing_ok=True)
                self._prune_locked()
            except OSError as exc:
                logger.warning("page cache store skipped: %s", exc)

    def _prune_locked(self) -> None:
        entries = []
        total_size = 0
        for item in self.cache_dir.glob("*.mp4"):
            if item.name.startswith("."):
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, item))
            total_size += st.st_size
        if len(entries) <= self.max_files and total_size <= self.max_bytes:
            return
        entries.sort(key=lambda row: row[0])
        while entries and (len(entries) > self.max_files or total_size > self.max_bytes):
            _, size, path = entries.pop(0)
            try:
                path.unlink(missing_ok=True)
                total_size -= size
            except OSError:
                continue


# ============================================================
# Shared Paged Orchestrator (P0.2 + P0.3 + P0.4 + P0.5)
# ============================================================


def _concat_clips(
    clips: list[Path],
    destination: Path,
    ffmpeg: str,
    runner: CommandRunner,
    work_dir: Path,
    *,
    tag: str,
    label: str,
) -> None:
    if len(clips) == 1:
        shutil.copyfile(clips[0], destination)
        return
    listing = work_dir / f"concat_{tag}.txt"
    listing.write_text(
        "".join(f"file {clip.name}\n" for clip in clips),
        encoding="ascii",
    )
    runner(
        [
            ffmpeg, "-nostdin", "-y",
            "-f", "concat", "-safe", "1",
            "-i", str(listing),
            "-an", "-c:v", "copy",
            str(destination),
        ],
        label,
    )


def _calibrate_clip_frames(
    source: Path,
    destination: Path,
    frame_count: int,
    ffmpeg: str,
    runner: CommandRunner,
    *,
    fps: int = TARGET_FPS,
    label: str = "校准页面视频时长",
) -> None:
    runner(
        [
            ffmpeg, "-nostdin", "-y",
            "-i", str(source),
            "-an",
            "-vf", f"fps={fps},tpad=stop_mode=clone:stop_duration=0.25",
            "-frames:v", str(frame_count),
            "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
            str(destination),
        ],
        label,
    )


def orchestrate_paged_lipsync(
    *,
    footage: Path,
    audio: Path,
    output: Path,
    ffmpeg: str,
    runner: CommandRunner,
    infer_clip: ClipInferFn,
    engine_name: str,
    engine_revision: str,
    sync_mode: str,
    offset_sec: float = 0.0,
    page_windows=(),
    page_audio_hashes=(),
    scratch_root: Path,
    cache_dir: Optional[Path] = None,
    on_progress: Optional[ProgressFn] = None,
    enable_silence_bypass: Optional[bool] = None,
    alpha_footage: Optional[Path] = None,
    alpha_output: Optional[Path] = None,
) -> dict[str, int]:
    """Run paged lip-sync synthesis with caching, silence bypass, ping-pong slicing & alpha sync."""
    scratch_root.mkdir(parents=True, exist_ok=True)
    use_silence_bypass = silence_bypass_enabled(enable_silence_bypass)
    footage_hash = sha256_file(footage) or ""
    page_cache = PageClipCache(cache_dir) if cache_dir is not None else None

    stats = {
        "total_pages": 0,
        "cache_hits": 0,
        "silence_only_pages": 0,
        "inferred_spans": 0,
    }

    def emit_progress(pct: int, detail: str) -> None:
        if on_progress is not None:
            try:
                on_progress(max(0, min(100, int(pct))), detail)
            except Exception:
                logger.debug("progress callback ignored", exc_info=True)

    with TemporaryDirectory(prefix=f"{engine_name}-", dir=scratch_root) as directory:
        work = Path(directory).resolve()
        wav = work / "voice.wav"
        inferred = work / "inferred.mp4"
        muxed = work / "result.mp4"

        runner(
            [
                ffmpeg, "-nostdin", "-y",
                "-i", str(audio),
                "-vn", "-ac", "1", "-ar", "44100",
                "-c:a", "pcm_s16le",
                str(wav),
            ],
            "旁白转换",
        )
        duration = probe_media_duration_sec(wav)
        source_duration = probe_media_duration_sec(footage)
        if not duration or not source_duration:
            raise ValueError("底片或旁白时长无效")

        total_frames = max(1, round(duration * TARGET_FPS))
        source_frames = max(1, round(source_duration * TARGET_FPS))
        frame_offset = round(offset_sec * TARGET_FPS)
        alpha_source_frames = (
            max(1, round((probe_media_duration_sec(alpha_footage) or source_duration) * TARGET_FPS))
            if alpha_footage is not None and alpha_footage.is_file()
            else 0
        )

        page_starts = [0]
        accumulated = 0.0
        for window in page_windows[:-1]:
            accumulated += window
            boundary = round(accumulated * TARGET_FPS)
            if page_starts[-1] < boundary < total_frames:
                page_starts.append(boundary)
        boundaries = [*page_starts, total_frames]
        total_pages = len(boundaries) - 1
        stats["total_pages"] = total_pages
        emit_progress(6, f"已切分 {total_pages} 页时间窗（引擎：{engine_name}）")

        page_clips: list[Path] = []
        alpha_clips: list[Path] = []

        for index, (start, end) in enumerate(zip(boundaries, boundaries[1:])):
            frame_count = end - start
            page_length = frame_count / TARGET_FPS
            page_start_footage = frame_offset + start
            exact_clip = work / f"page_{index}.mp4"

            window_audio = work / f"window_{index}.wav"
            seg_start_sec = start / TARGET_FPS
            seg_end_sec = end / TARGET_FPS
            # Trim at exact page boundaries BEFORE resampling to 44.1 kHz so FIR
            # filter taps never bleed across pages and invalidate neighbor page cache keys.
            runner(
                [
                    ffmpeg, "-nostdin", "-y",
                    "-i", str(audio),
                    "-vn",
                    "-af", f"atrim=start={seg_start_sec:.6f}:end={seg_end_sec:.6f},asetpts=PTS-STARTPTS,aresample=44100",
                    "-ac", "1", "-c:a", "pcm_s16le",
                    str(window_audio),
                ],
                "裁切页面旁白",
            )
            explicit_hash = (
                str(page_audio_hashes[index])
                if index < len(page_audio_hashes) and page_audio_hashes[index]
                else ""
            )
            window_audio_hash = explicit_hash or sha256_file(window_audio) or ""

            cycle = max(1, 2 * source_frames - 2) if source_frames > 1 else 1
            canonical_start = page_start_footage % cycle
            cache_key = (
                PageClipCache.build_key(
                    engine=engine_name,
                    engine_revision=engine_revision,
                    footage_sha256=footage_hash,
                    sync_mode=sync_mode,
                    start_frame=canonical_start,
                    frame_count=frame_count,
                    audio_sha256=window_audio_hash,
                    silence_bypass=use_silence_bypass,
                )
                if page_cache is not None and footage_hash and window_audio_hash
                else ""
            )

            if cache_key and page_cache is not None and page_cache.lookup(cache_key, exact_clip):
                stats["cache_hits"] += 1
            else:
                speech_spans = (
                    detect_speech_intervals(window_audio, frame_count, fps=TARGET_FPS)
                    if use_silence_bypass
                    else [(0, frame_count)]
                )
                if not speech_spans:
                    # Pure silence slide: reuse crisp closed-mouth real footage directly.
                    stats["silence_only_pages"] += 1
                    slice_footage_window(
                        footage,
                        page_start_footage,
                        frame_count,
                        source_frames,
                        exact_clip,
                        ffmpeg,
                        runner,
                        label="直通静音页面底片",
                    )
                elif len(speech_spans) == 1 and speech_spans[0] == (0, frame_count):
                    # Full-page speech: single lip-sync pass.
                    segment = work / f"segment_{index}.mp4"
                    slice_footage_window(
                        footage,
                        page_start_footage,
                        frame_count,
                        source_frames,
                        segment,
                        ffmpeg,
                        runner,
                        extra_tail_frames=3,
                    )
                    clip = work / f"clip_{index}.mp4"
                    infer_clip(segment, window_audio, clip, work / f"inference-{index}")
                    stats["inferred_spans"] += 1
                    clip_duration = probe_media_duration_sec(clip)
                    if not clip_duration or abs(clip_duration - page_length) > 0.25:
                        raise ValueError("数字人页面输出与旁白的时长差超过 0.25 秒")
                    _calibrate_clip_frames(clip, exact_clip, frame_count, ffmpeg, runner)
                else:
                    # Mixed silence + speech: run lip-sync ONLY on active speech spans.
                    sub_clips: list[Path] = []
                    cursor = 0
                    part_idx = 0
                    for sp_start, sp_end in speech_spans:
                        if sp_start > cursor:
                            raw_len = sp_start - cursor
                            raw_part = work / f"page_{index}_part_{part_idx}.mp4"
                            slice_footage_window(
                                footage,
                                page_start_footage + cursor,
                                raw_len,
                                source_frames,
                                raw_part,
                                ffmpeg,
                                runner,
                                label="直通页内静音片段",
                            )
                            sub_clips.append(raw_part)
                            part_idx += 1
                        sp_len = sp_end - sp_start
                        sp_sec = sp_len / TARGET_FPS
                        sp_video = work / f"seg_{index}_{part_idx}.mp4"
                        slice_footage_window(
                            footage,
                            page_start_footage + sp_start,
                            sp_len,
                            source_frames,
                            sp_video,
                            ffmpeg,
                            runner,
                            extra_tail_frames=3,
                        )
                        sp_audio = work / f"aud_{index}_{part_idx}.wav"
                        runner(
                            [
                                ffmpeg, "-nostdin", "-y",
                                "-ss", f"{sp_start / TARGET_FPS:.4f}",
                                "-i", str(window_audio),
                                "-t", f"{sp_sec:.4f}",
                                "-c:a", "pcm_s16le",
                                str(sp_audio),
                            ],
                            "裁切有声片段旁白",
                        )
                        sp_out = work / f"inf_{index}_{part_idx}.mp4"
                        infer_clip(sp_video, sp_audio, sp_out, work / f"inference-{index}-{part_idx}")
                        stats["inferred_spans"] += 1
                        sp_dur = probe_media_duration_sec(sp_out)
                        if not sp_dur or abs(sp_dur - sp_sec) > 0.25:
                            raise ValueError("数字人有声片段输出与旁白的时长差超过 0.25 秒")
                        sp_exact = work / f"page_{index}_part_{part_idx}.mp4"
                        _calibrate_clip_frames(sp_out, sp_exact, sp_len, ffmpeg, runner)
                        sub_clips.append(sp_exact)
                        part_idx += 1
                        cursor = sp_end
                    if cursor < frame_count:
                        tail_len = frame_count - cursor
                        tail_part = work / f"page_{index}_part_{part_idx}.mp4"
                        slice_footage_window(
                            footage,
                            page_start_footage + cursor,
                            tail_len,
                            source_frames,
                            tail_part,
                            ffmpeg,
                            runner,
                            label="直通页尾静音片段",
                        )
                        sub_clips.append(tail_part)
                    _concat_clips(
                        sub_clips, exact_clip, ffmpeg, runner, work,
                        tag=f"page_{index}", label="拼接页面有声与静音片段",
                    )

                if cache_key and page_cache is not None:
                    page_cache.store(cache_key, exact_clip)

            page_clips.append(exact_clip)

            if alpha_footage is not None and alpha_source_frames > 0 and alpha_output is not None:
                alpha_page = work / f"alpha_page_{index}.mp4"
                slice_footage_window(
                    alpha_footage,
                    page_start_footage,
                    frame_count,
                    alpha_source_frames,
                    alpha_page,
                    ffmpeg,
                    runner,
                    label="同步裁切透明通道底片",
                )
                alpha_clips.append(alpha_page)

            done_pages = index + 1
            pct = 8 + int(round(82 * (done_pages / max(1, total_pages))))
            cache_note = f"（命中缓存 {stats['cache_hits']} 页）" if stats["cache_hits"] else ""
            emit_progress(pct, f"已完成 {done_pages}/{total_pages} 页{cache_note}")

        emit_progress(92, "正在拼接整段讲师视频并回填原旁白")
        _concat_clips(page_clips, inferred, ffmpeg, runner, work, tag="all", label="拼接页面视频")

        inferred_duration = probe_media_duration_sec(inferred)
        if not inferred_duration or abs(inferred_duration - duration) > 0.25:
            raise ValueError("数字人输出与原旁白的时长差超过 0.25 秒")

        runner(
            [
                ffmpeg, "-nostdin", "-y",
                "-i", str(inferred),
                "-i", str(audio),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", "-shortest",
                str(muxed),
            ],
            "回填原旁白",
        )
        result_duration = probe_media_duration_sec(muxed)
        if not result_duration or abs(result_duration - duration) > 0.25:
            raise ValueError("回填后的成品与原旁白的时长差超过 0.25 秒")

        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(prefix=".presenter-", suffix=".mp4", dir=output.parent, delete=False) as stream:
            staged = Path(stream.name)
        try:
            shutil.copyfile(muxed, staged)
            staged.replace(output)
        finally:
            staged.unlink(missing_ok=True)

        if alpha_clips and alpha_output is not None:
            alpha_inferred = work / "alpha_inferred.mp4"
            _concat_clips(
                alpha_clips, alpha_inferred, ffmpeg, runner, work,
                tag="alpha_all", label="拼接整段透明通道",
            )
            alpha_output.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(prefix=".alpha-", suffix=".mp4", dir=alpha_output.parent, delete=False) as astream:
                alpha_staged = Path(astream.name)
            try:
                shutil.copyfile(alpha_inferred, alpha_staged)
                alpha_staged.replace(alpha_output)
            finally:
                alpha_staged.unlink(missing_ok=True)

        emit_progress(99, "数字人视频发布完成")

    return stats
