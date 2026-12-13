"""Remotion subprocess pipeline for producing one validated MP4 file."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tempfile
import uuid
from generation_control import GenerationStopped
from typing import Any, Callable

from database import Project
from canvas_profile_service import get_project_canvas
from runtime_support import run_subprocess_killable
from project_config_runtime import get_config_value
from scripts.build_remotion_props import read_subtitle_style
from render_frame_plan import RENDER_FPS, frame_index, frame_windows
from video_acceleration import (
    VideoEncoderSelection,
    encoder_reencode_arguments,
    parse_ffmpeg_video_encoders,
    select_video_encoder,
    available_render_cpus,
    render_budget,
)
from video_contracts import VideoRenderConfig


@dataclass(frozen=True)
class RenderProgress:
    """A checkpoint emitted by the coordinating thread, never a timer estimate."""

    phase: str
    completed: int
    total: int
    reused: int = 0
    fallback: str = ""

    @property
    def percent(self) -> int:
        if self.phase in {"concat", "retry"}:
            return 84
        return 52 + int(30 * min(self.completed, self.total) / max(1, self.total))

    @property
    def label(self) -> str:
        stage = {"concat": "合成转场与音轨", "retry": "重新合成转场", "full": "整片渲染"}.get(
            self.phase, "逐页渲染",
        )
        parts = [stage]
        if self.phase != "full":
            parts.append(f"已完成 {self.completed}/{self.total} 页")
        elif self.total:
            parts.append(f"共 {self.total} 页")
        if self.reused:
            parts.append(f"复用 {self.reused} 页")
        if self.fallback:
            parts.append(self.fallback)
        return " · ".join(parts)


RenderCallback = Callable[[str | RenderProgress], None]


def _cpu_fallback(selection: VideoEncoderSelection) -> str:
    if selection.fallback_reason == "hardware_h264_probe_failed":
        return "GPU 试编码未通过，已切换 CPU"
    if selection.fallback_reason == "hardware_h264_encoder_not_advertised":
        return "未检测到硬件编码，使用 CPU"
    return ""


@dataclass(frozen=True)
class RemotionRunnerDependencies:
    config: VideoRenderConfig
    build_reveal_assets: Callable[[Project], None]
    write_project_log: Callable[..., None]
    run_subprocess_bounded: Callable[..., subprocess.CompletedProcess]
    resolve_media_tool: Callable[[str], str | None]


@dataclass(frozen=True)
class RemotionRenderResult:
    output_path: Path
    output_filename: str
    color_validation: dict[str, Any]


def _remotion_hardware_acceleration(selection: VideoEncoderSelection) -> str:
    """Map our user-facing mode to Remotion's supported encoder policy."""
    if not selection.hardware:
        return "disable"
    return "required" if selection.mode == "gpu" else "if-possible"


class RemotionRunner:
    """Runs reveal building, timeline binding, Remotion, and color QA."""

    def __init__(self, dependencies: RemotionRunnerDependencies) -> None:
        self.dependencies = dependencies

    @property
    def config(self) -> VideoRenderConfig:
        return self.dependencies.config

    def run(
        self,
        project: Project,
        *,
        output_dir: Path,
        set_stage: RenderCallback,
        slide_id: str | None = None,
    ) -> RemotionRenderResult:
        encoder_selection = self._select_video_encoder(project)
        set_stage("building_reveal")
        self.dependencies.build_reveal_assets(project)
        self._bind_timeline(project, set_stage)
        with tempfile.TemporaryDirectory(prefix="ppt-render-") as scratch:
            job = Path(scratch)
            props, public_dir = self._build_remotion_props(
                project, set_stage, slide_id=slide_id, job=job,
            )
            self._ensure_remotion_dependencies(project)
            output_path, output_filename = self._render_video(
                project, props, public_dir, output_dir, set_stage, encoder_selection,
                slide_id=slide_id,
            )
            if not slide_id:
                from pipeline_lifecycle import write_json_atomic
                write_json_atomic(Path(project.run_dir) / "remotion_props.json", props)
        try:
            color_validation = self._validate_render_color(
                project, output_path, set_stage, encoder_selection,
            )
        except GenerationStopped:
            output_path.unlink(missing_ok=True)
            raise
        return RemotionRenderResult(
            output_path=output_path,
            output_filename=output_filename,
            color_validation=color_validation,
        )

    def _select_video_encoder(self, project: Project) -> VideoEncoderSelection:
        """Test one frame with the actual binary, driver and encoding options."""
        requested_acceleration = str(
            get_config_value(
                project,
                "render.acceleration",
                self.config.render_acceleration,
            )
        )
        ffmpeg = self.dependencies.resolve_media_tool("ffmpeg")
        advertised: frozenset[str] = frozenset()
        probe_error: str | None = None
        if ffmpeg:
            try:
                result = self.dependencies.run_subprocess_bounded(
                    [ffmpeg, "-hide_banner", "-encoders"],
                    timeout_sec=30,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if result.returncode == 0:
                    advertised = parse_ffmpeg_video_encoders(
                        (result.stdout or "") + "\n" + (result.stderr or "")
                    )
                else:
                    probe_error = f"ffmpeg_encoder_probe_exit_{result.returncode}"
            except Exception as exc:
                probe_error = f"ffmpeg_encoder_probe_error:{type(exc).__name__}"
        else:
            probe_error = "ffmpeg_not_found"

        def probe(encoder: str) -> bool:
            # The codec list describes build flags, not driver/device availability.
            try:
                trial = self.dependencies.run_subprocess_bounded(
                    [ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi",
                     "-i", "color=black:size=640x360:rate=30", "-frames:v", "1",
                     "-pix_fmt", "yuv420p", "-c:v", encoder,
                     *encoder_reencode_arguments(encoder), "-f", "null", "-"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout_sec=8,
                )
                if trial.returncode == 0:
                    return True
                reason = (trial.stderr or "未能启动编码器")[-400:]
            except GenerationStopped:
                raise
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                reason = str(exc)[-400:]
            self.dependencies.write_project_log(
                project, "step8_encoder_probe_failed", encoder=encoder, reason=reason,
            )
            return False

        try:
            selection = select_video_encoder(
                requested_acceleration,
                advertised,
                probe=probe,
            )
        except RuntimeError as exc:
            self.dependencies.write_project_log(
                project,
                "step8_render_acceleration_unavailable",
                requested_mode=requested_acceleration,
                advertised_encoders=sorted(advertised),
                probe_error=probe_error,
                error=str(exc),
            )
            raise
        self.dependencies.write_project_log(
            project,
            "step8_render_acceleration_selected",
            requested_mode=requested_acceleration,
            encoder=selection.encoder,
            hardware=selection.hardware,
            fallback_reason=selection.fallback_reason,
            advertised_encoders=sorted(advertised),
            probe_error=probe_error,
            scope="render_and_normalization",
        )
        return selection

    @staticmethod
    def validate_public_assets(
        props: dict[str, Any],
        public_dir: str | Path,
    ) -> list[str]:
        missing: list[str] = []
        public_root = Path(public_dir).resolve()

        def check_asset(value: Any) -> None:
            if (
                not isinstance(value, str)
                or not value
                or re.match(r"^https?://", value)
            ):
                return
            asset_path = (
                public_root / value.replace("/", os.sep)
            ).resolve()
            try:
                asset_path.relative_to(public_root)
            except ValueError:
                missing.append(value)
                return
            if not asset_path.exists():
                missing.append(value)

        slides = (
            props.get("slides", [])
            if isinstance(props.get("slides"), list)
            else []
        )
        for slide in slides:
            scene = (
                slide.get("scene")
                if isinstance(slide, dict)
                else None
            )
            layers = (
                scene.get("layers")
                if isinstance(scene, dict)
                else None
            )
            if isinstance(layers, list):
                for layer in layers:
                    if isinstance(layer, dict):
                        check_asset(layer.get("asset"))
                        check_asset(layer.get("cutout_asset"))
            if (
                isinstance(scene, dict)
                and isinstance(scene.get("canvas"), dict)
            ):
                check_asset(scene["canvas"].get("background_asset"))
            check_asset(
                slide.get("audio_file")
                if isinstance(slide, dict)
                else None
            )
        return sorted(set(missing))

    def _bind_timeline(
        self,
        project: Project,
        set_stage: RenderCallback,
    ) -> None:
        set_stage("binding_timeline")
        script = (
            self.config.repo_root
            / "scripts"
            / "bind_reveal_timeline.py"
        )
        result = self.dependencies.run_subprocess_bounded(
            [
                sys.executable,
                str(script),
                "--run-dir",
                project.run_dir,
                "--lead-sec",
                str(self.config.reveal_visual_lead_sec),
            ],
            timeout_sec=self.config.bind_timeout_sec,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(
                "渲染前绑定语音时间轴失败："
                + str(result.stderr or "")
            )

    def _build_remotion_props(
        self,
        project: Project,
        set_stage: RenderCallback,
        *,
        slide_id: str | None = None,
        job: Path | None = None,
    ) -> tuple[dict[str, Any], Path]:
        set_stage("building_props")
        script = (
            self.config.repo_root
            / "scripts"
            / "build_remotion_props.py"
        )
        public_dir = job / "public" if job else (
            self.config.repo_root
            / "scripts"
            / "remotion"
            / "public"
        )
        started = time.time()
        canvas = get_project_canvas(project)
        cmd = [
            sys.executable,
            str(script),
            "--run-dir",
            project.run_dir,
            "--repo-root",
            str(self.config.repo_root),
            "--remotion-public-dir",
            str(public_dir),
            "--audio-mix-json",
            json.dumps(get_config_value(project, "audio_mix", None)),
            "--subtitle-style-json",
            json.dumps(read_subtitle_style(Path(project.run_dir), project)),
            "--width",
            str(canvas["width"]),
            "--height",
            str(canvas["height"]),
        ]
        props_path = (job or Path(project.run_dir)) / ("remotion_props.preview.json" if slide_id else "remotion_props.json")
        cmd.extend(["--out", str(props_path)])
        if slide_id:
            cmd.extend(["--slide-id", str(slide_id)])
        result = self.dependencies.run_subprocess_bounded(
            cmd,
            timeout_sec=self.config.build_props_timeout_sec,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            self.dependencies.write_project_log(
                project,
                "step8_build_props_error",
                returncode=result.returncode,
                stderr=result.stderr or "",
            )
            raise RuntimeError(
                "构建 Remotion 配置失败："
                + str(result.stderr or "")
            )
        self.dependencies.write_project_log(
            project,
            "step8_build_props_success",
            elapsed_sec=round(time.time() - started, 3),
            stdout=(result.stdout or "").strip(),
        )
        props = json.loads(props_path.read_text(encoding="utf-8"))
        return props, public_dir

    def _ensure_remotion_dependencies(
        self,
        project: Project,
    ) -> None:
        remotion_dir = (
            self.config.repo_root / "scripts" / "remotion"
        )
        node_modules = remotion_dir / "node_modules"
        if node_modules.exists():
            self.dependencies.write_project_log(
                project,
                "step8_npm_install_skipped",
                node_modules_dir=str(node_modules),
            )
            return
        npm_cmd = "npm.cmd" if sys.platform == "win32" else "npm"
        started = time.time()
        self.dependencies.write_project_log(
            project,
            "step8_npm_install_start",
            cwd=str(remotion_dir),
        )
        result = self.dependencies.run_subprocess_bounded(
            [npm_cmd, "install"],
            timeout_sec=self.config.npm_install_timeout_sec,
            cwd=str(remotion_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            self.dependencies.write_project_log(
                project,
                "step8_npm_install_error",
                returncode=result.returncode,
                stderr=result.stderr or "",
            )
            raise RuntimeError(
                "初始化 Remotion Node 依赖失败："
                + str(result.stderr or "")
            )
        self.dependencies.write_project_log(
            project,
            "step8_npm_install_success",
            elapsed_sec=round(time.time() - started, 3),
            stdout=(result.stdout or "").strip(),
        )

    def _source_digest(self, remotion_dir: Path) -> str:
        import hashlib
        hasher = hashlib.sha256()
        tracked: list[Path] = []
        src_dir = remotion_dir / "src"
        if src_dir.is_dir():
            tracked.extend(sorted(p for p in src_dir.rglob("*") if p.is_file()))
        for extra in (
            remotion_dir / "package.json",
            self.config.repo_root / "static" / "annotation_playback.js",
        ):
            if extra.is_file():
                tracked.append(extra)
        for p in tracked:
            hasher.update(str(p.name).encode("utf-8"))
            hasher.update(p.read_bytes())
        return hasher.hexdigest()

    def _ensure_remotion_bundle(
        self,
        project: Project,
        remotion_dir: Path,
        npx_cmd: str,
        public_dir: Path | None = None,
    ) -> str:
        """Cache the compiled Remotion bundle keyed by source file hashes.

        Eliminates 5-12s of repeated Webpack/Rspack bundling on every render.
        Falls back cleanly to 'src/index.tsx' if bundling is disabled or fails.
        """
        if os.environ.get("PPT_STUDIO_REMOTION_BUNDLE_CACHE", "1").strip() == "0":
            return "src/index.tsx"
        import hashlib

        hasher = hashlib.sha256()
        hasher.update(self._source_digest(remotion_dir).encode())
        # Remotion embeds a snapshot of public/ in each bundle.
        public_dir = public_dir or remotion_dir / "public"
        runtime = public_dir / "runtime"
        if getattr(project, "run_dir", None):
            runtime /= Path(project.run_dir).name
        for asset in sorted(runtime.rglob("*")):
            if asset.is_file():
                hasher.update(asset.relative_to(public_dir).as_posix().encode())
                with asset.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(chunk)
        bundle_hash = hasher.hexdigest()[:16]
        bundle_root = remotion_dir / ".remotion_bundle"
        bundle_dir = bundle_root / bundle_hash
        if (bundle_dir / "index.html").is_file():
            return str(bundle_dir)
        staging = bundle_root / uuid.uuid4().hex
        try:
            bundle_dir.parent.mkdir(parents=True, exist_ok=True)
            res = run_subprocess_killable(
                [
                    npx_cmd,
                    "remotion",
                    "bundle",
                    "src/index.tsx",
                    f"--out-dir={staging}",
                    f"--public-dir={public_dir}",
                ],
                cwd=str(remotion_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout_sec=180,
            )
            if res.returncode == 0 and (staging / "index.html").is_file():
                try:
                    staging.rename(bundle_dir)
                except OSError:
                    if not (bundle_dir / "index.html").is_file():
                        raise
                # Never evict a parallel render's fresh snapshot.
                for sibling in bundle_root.iterdir():
                    if (sibling != bundle_dir and re.fullmatch("[a-f0-9]{16}", sibling.name)
                            and sibling.stat().st_mtime < time.time() - 86400):
                        shutil.rmtree(sibling, ignore_errors=True)
                return str(bundle_dir)
        except Exception:
            pass
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return "src/index.tsx"

    def _slide_clip_cache_enabled(
        self,
        project: Project,
        props: dict[str, Any],
        ffmpeg: str | None,
    ) -> bool:
        """Use per-slide MP4 caching + ffmpeg concat when safe to do so.

        Falls back to monolithic Remotion render when explicitly disabled, when
        ffmpeg is unavailable, or when a global ducked BGM track spans slides.
        """
        if os.environ.get("PPT_STUDIO_REMOTION_SLIDE_CACHE", "1").strip() == "0":
            return False
        if get_config_value(project, "render.slide_clip_cache", True) is False:
            return False
        if not ffmpeg:
            return False
        slides = props.get("slides")
        if not isinstance(slides, list) or not slides:
            return False
        audio_mix = props.get("audio_mix") if isinstance(props.get("audio_mix"), dict) else {}
        if bool(audio_mix.get("bgm_enabled")):
            return False
        return True

    @staticmethod
    def _hash_public_asset(public_dir: Path, asset_rel: Any) -> str:
        if not isinstance(asset_rel, str) or not asset_rel or re.match(r"^https?://", asset_rel):
            return str(asset_rel or "")
        path = (public_dir / asset_rel.replace("/", os.sep)).resolve()
        if not path.is_file():
            return f"missing:{asset_rel}"
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def _slide_clip_fingerprint(
        self,
        props: dict[str, Any],
        slide: dict[str, Any],
        public_dir: Path,
        *,
        bundle_key: str,
        image_format: str,
        remotion_hardware_acceleration: str,
    ) -> str:
        normalized_slide = dict(slide)
        normalized_slide["start_sec"] = 0.0
        normalized_slide["start_frame"] = 0
        asset_hashes: dict[str, str] = {}
        scene = slide.get("scene") if isinstance(slide.get("scene"), dict) else {}
        canvas = scene.get("canvas") if isinstance(scene.get("canvas"), dict) else {}
        bg = canvas.get("background_asset")
        if bg:
            asset_hashes["background_asset"] = self._hash_public_asset(public_dir, bg)
        layers = scene.get("layers") if isinstance(scene.get("layers"), list) else []
        for idx, layer in enumerate(layers):
            if not isinstance(layer, dict):
                continue
            for field in ("asset", "cutout_asset"):
                val = layer.get(field)
                if val:
                    asset_hashes[f"layer_{idx}_{field}"] = self._hash_public_asset(public_dir, val)
        audio_file = slide.get("audio_file")
        if audio_file:
            asset_hashes["audio_file"] = self._hash_public_asset(public_dir, audio_file)
        dh = slide.get("digital_human") if isinstance(slide.get("digital_human"), dict) else {}
        if dh.get("video_asset"):
            asset_hashes["digital_human_video"] = self._hash_public_asset(public_dir, dh.get("video_asset"))

        audio_mix = props.get("audio_mix") if isinstance(props.get("audio_mix"), dict) else {}
        for event in (slide.get("annotation_timeline") or {}).get("events") or []:
            for stroke in event.get("strokes") or []:
                for frame in (stroke.get("ink") or {}).get("frames") or []:
                    asset_hashes[frame] = self._hash_public_asset(public_dir, frame)
        per_slide_audio_mix = {
            "sfx_enabled": bool(audio_mix.get("sfx_enabled", True)),
            "sfx_volume": audio_mix.get("sfx_volume"),
            "scratch_pen_enabled": bool(audio_mix.get("scratch_pen_enabled", False)),
            "scratch_sfx_hash": self._hash_public_asset(public_dir, audio_mix.get("scratch_sfx_asset")),
            "pen_sfx_hash": self._hash_public_asset(public_dir, audio_mix.get("pen_sfx_asset")),
        }
        payload = {
            "cache_version": "slide_clip_v3_frame_windows",
            "bundle_key": bundle_key,
            "fps": props.get("fps", 30),
            "width": props.get("width", 1920),
            "height": props.get("height", 1080),
            "image_format": image_format,
            "hardware_acceleration": remotion_hardware_acceleration,
            "subtitle_style": props.get("subtitle_style") or {},
            "audio_mix": per_slide_audio_mix,
            "slide": normalized_slide,
            "assets": asset_hashes,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _is_pure_static_slide(
        props: dict[str, Any],
        slide: dict[str, Any],
        public_dir: Path,
    ) -> tuple[Path, Path] | None:
        """Return (bg_png, audio_path) when a slide needs zero dynamic frame overlays."""
        if os.environ.get("PPT_STUDIO_STATIC_SLIDE_FFMPEG", "1").strip() == "0":
            return None
        subtitle_style = props.get("subtitle_style") if isinstance(props.get("subtitle_style"), dict) else {}
        if bool(subtitle_style.get("enabled", True)):
            return None
        scene = slide.get("scene") if isinstance(slide.get("scene"), dict) else {}
        layers = scene.get("layers") if isinstance(scene.get("layers"), list) else []
        anim_events = (slide.get("animation_timeline") or {}).get("events") or []
        ann_events = (slide.get("annotation_timeline") or {}).get("events") or []
        if anim_events or ann_events or slide.get("digital_human"):
            return None
        if float((slide.get("audio_timeline") or {}).get("audio_start_sec") or 0) != 0:
            return None
        canvas = scene.get("canvas") if isinstance(scene.get("canvas"), dict) else {}
        bg_rel = canvas.get("background_asset")
        if layers:
            if len(layers) != 1 or not isinstance(layers[0], dict):
                return None
            layer = layers[0]
            expected_box = {"x": 0, "y": 0, "w": canvas.get("width"), "h": canvas.get("height")}
            if (layer.get("role") != "full_slide" or layer.get("type") != "png"
                    or layer.get("box") != expected_box or layer.get("opacity", 1) != 1
                    or layer.get("cutout_asset")):
                return None
            bg_rel = layer.get("asset")
        audio_rel = slide.get("audio_file")
        if not isinstance(bg_rel, str) or not bg_rel or not isinstance(audio_rel, str) or not audio_rel:
            return None
        bg_path = (public_dir / bg_rel.replace("/", os.sep)).resolve()
        audio_path = (public_dir / audio_rel.replace("/", os.sep)).resolve()
        if not bg_path.is_file() or not audio_path.is_file():
            return None
        return bg_path, audio_path

    def _render_static_slide_ffmpeg(
        self,
        ffmpeg: str,
        props: dict[str, Any],
        slide: dict[str, Any],
        bg_path: Path,
        audio_path: Path,
        tmp_output: Path,
        encoder_selection: VideoEncoderSelection,
    ) -> bool:
        fps = int(props.get("fps", 30) or 30)
        width = int(props.get("width", 1920) or 1920)
        height = int(props.get("height", 1080) or 1080)
        count = int(slide["frame_count"])
        duration_sec = count / fps
        enc_args = [
            "-c:v",
            encoder_selection.encoder,
            *encoder_reencode_arguments(encoder_selection.encoder),
        ]
        cmd = [
            ffmpeg,
            "-y",
            "-loop", "1",
            "-framerate", str(fps),
            "-i", str(bg_path),
            "-i", str(audio_path),
            "-t", f"{duration_sec:.9f}", "-frames:v", str(count),
            "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
            *enc_args,
            "-r", str(fps),
            "-colorspace", "bt709",
            "-color_trc", "bt709",
            "-color_primaries", "bt709",
            "-c:a", "aac",
            "-ar", "48000",
            "-ac", "2",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(tmp_output),
        ]
        res = run_subprocess_killable(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout_sec=max(60, int(duration_sec * 4) + 30),
        )
        return res.returncode == 0 and tmp_output.is_file() and tmp_output.stat().st_size > 0

    def _concat_slide_clips_crossfade(
        self,
        ffmpeg: str,
        clip_paths: list[Path],
        slides: list[dict[str, Any]],
        props: dict[str, Any],
        output_path: Path,
        encoder_selection: VideoEncoderSelection,
    ) -> bool | None:
        """Dissolve at the original page boundaries while keeping narration in place.

        Hold the outgoing clip's last frame over the incoming clip. Trim video and
        audio to frame-aligned page lengths so the dissolve never shortens the run.
        Return None when every configured overlap rounds to a hard cut.
        """
        audio_mix = props.get("audio_mix") if isinstance(props.get("audio_mix"), dict) else {}
        if len(clip_paths) < 2 or str(audio_mix.get("transition_type") or "crossfade").lower() == "none":
            return False
        fps = int(props.get("fps", RENDER_FPS) or RENDER_FPS)
        raw_frames = max(0, frame_index(float(audio_mix.get("transition_sec", 0.35) or 0.0), fps))
        if raw_frames <= 0:
            return False
        windows = frame_windows(slides, fps, props.get("total_duration_sec"))
        frames = [end - start for start, end in windows]
        if len(frames) != len(clip_paths):
            return False
        boundary_frames: list[int] = []
        for i in range(len(frames) - 1):
            overlap = min(raw_frames, frames[i] // 3, frames[i + 1] // 3)
            boundary_frames.append(overlap if overlap > 1 else 0)
        if not any(boundary_frames):
            return None

        inputs: list[str] = []
        for p in clip_paths:
            inputs.extend(["-threads", "1", "-i", str(p)])
        parts: list[str] = []
        for i in range(len(clip_paths)):
            tail = boundary_frames[i] if i < len(boundary_frames) else 0
            parts.append(
                f"[{i}:v]format=yuv444p,"
                f"tpad=stop_mode=clone:stop={frames[i] + tail},"
                f"trim=end_frame={frames[i] + tail},setpts=PTS-STARTPTS,fps={fps},settb=1/{fps}[v{i}]"
            )
        last = "v0"
        cumulative = 0
        for i in range(len(clip_paths) - 1):
            cumulative += frames[i]
            t = boundary_frames[i]
            out = f"x{i + 1}"
            if t > 0:
                parts.append(
                    f"[{last}][v{i + 1}]xfade=transition=fade:duration={t / fps:.5f}:"
                    f"offset={cumulative / fps:.6f},fps={fps},settb=1/{fps}[{out}]"
                )
            else:
                parts.append(f"[{last}][v{i + 1}]concat=n=2:v=1:a=0,fps={fps},settb=1/{fps}[{out}]")
            last = out
        filter_complex = ";".join(parts) + ";" + self._clip_audio_graph(windows, fps)
        total_sec = sum(frames) / fps
        tmp_output = output_path.with_name(output_path.stem + ".xfade.tmp.mp4")
        cmd = [
            ffmpeg, "-y", "-filter_complex_threads", "1", *inputs,
            "-filter_complex", filter_complex,
            "-map", f"[{last}]", "-map", "[aout]",
            "-c:v", encoder_selection.encoder,
            *encoder_reencode_arguments(encoder_selection.encoder),
            "-r", str(fps),
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            "-t", f"{total_sec:.9f}", "-frames:v", str(sum(frames)),
            "-movflags", "+faststart",
            str(tmp_output),
        ]
        try:
            res = run_subprocess_killable(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout_sec=max(300, int(total_sec * 3) + 60),
            )
            ok = res.returncode == 0 and tmp_output.is_file() and tmp_output.stat().st_size > 0
            if not ok:
                raise RuntimeError(f"FFmpeg crossfade failed: {(res.stderr or '')[-1200:]}")
            os.replace(tmp_output, output_path)
            return True
        finally:
            tmp_output.unlink(missing_ok=True)

    @staticmethod
    def _clip_audio_graph(windows: list[tuple[int, int]], fps: int, *, input_offset: int = 0) -> str:
        parts = []
        labels = []
        for index, (start, end) in enumerate(windows):
            samples = round(end * 48000 / fps) - round(start * 48000 / fps)
            label = f"a{index}"
            parts.append(
                f"[{index + input_offset}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"apad,atrim=end_sample={samples},asetpts=PTS-STARTPTS[{label}]"
            )
            labels.append(f"[{label}]")
        parts.append("".join(labels) + f"concat=n={len(windows)}:v=0:a=1[aout]")
        return ";".join(parts)

    def _concat_slide_clips(
        self,
        ffmpeg: str,
        clip_paths: list[Path],
        output_path: Path,
        concat_list_path: Path,
        windows: list[tuple[int, int]],
        fps: int,
    ) -> bool:
        """Hard-cut join: remux already aligned video, concatenate exact audio samples.

        The concat demuxer normally advances by the longest muxed stream of
        each clip (including AAC priming/padding). Explicit page durations plus
        a separately trimmed audio track prevent cumulative boundary drift.
        """
        if len(windows) != len(clip_paths) or not windows:
            return False
        lines = ["ffconcat version 1.0"]
        inputs: list[str] = []
        for path, (start, end) in zip(clip_paths, windows):
            escaped = path.resolve().as_posix().replace("'", "'\\''")
            lines.extend([f"file '{escaped}'", f"duration {(end - start) / fps:.12f}"])
            inputs.extend(["-threads", "1", "-vn", "-i", str(path)])
        concat_list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        duration = windows[-1][1] / fps
        cmd = [
            ffmpeg, "-y", "-filter_complex_threads", "1",
            "-f", "concat", "-safe", "0", "-i", str(concat_list_path), *inputs,
            "-filter_complex", self._clip_audio_graph(windows, fps, input_offset=1),
            "-map", "0:v:0", "-map", "[aout]",
            "-c:v", "copy",
            # MP4 clips can have an AAC priming offset on their container
            # start. Rebase the copied video packets to their own first PTS.
            "-bsf:v", "setts=pts=PTS-STARTPTS:dts=DTS-STARTPTS",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            "-t", f"{duration:.9f}", "-movflags", "+faststart", str(output_path),
        ]
        res = run_subprocess_killable(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout_sec=max(180, int(duration * 2) + 30),
        )
        return res.returncode == 0 and output_path.is_file() and output_path.stat().st_size > 0

    def _render_video_with_slide_cache(
        self,
        *,
        project: Project,
        props: dict[str, Any],
        public_dir: Path,
        output_path: Path,
        remotion_dir: Path,
        npx_cmd: str,
        serve_entry: str,
        image_format: str,
        format_args: list[str],
        concurrency: int,
        remotion_hardware_acceleration: str,
        encoder_selection: VideoEncoderSelection,
        ffmpeg: str,
        set_stage: RenderCallback,
    ) -> Path | None:
        original_slides = props.get("slides") or []
        fps = int(props.get("fps", RENDER_FPS) or RENDER_FPS)
        windows = frame_windows(original_slides, fps, props.get("total_duration_sec"))
        slides = [
            {**slide, "start_frame": start, "frame_count": end - start}
            for slide, (start, end) in zip(original_slides, windows)
        ]
        cache_dir = Path(project.run_dir) / "output" / ".slide_clip_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        bundle_key = self._source_digest(remotion_dir)

        set_stage("rendering")
        started = time.time()
        self.dependencies.write_project_log(
            project,
            "step8_remotion_render_start",
            output=str(output_path),
            timeout_sec=self.config.render_timeout_sec,
            total_duration_sec=props.get("total_duration_sec"),
            hardware_acceleration=remotion_hardware_acceleration,
            encoder=encoder_selection.encoder,
            slide_clip_cache=True,
            total_slides=len(slides),
        )

        clip_paths: list[Path] = []
        misses: list[tuple[dict[str, Any], str, str, Path]] = []
        cache_hits = 0
        static_fastpath_count = 0
        audio_mix = dict(props.get("audio_mix") or {})
        crossfade_requested = (
            len(slides) > 1
            and str(audio_mix.get("transition_type") or "crossfade").lower() != "none"
            and float(audio_mix.get("transition_sec", 0.35) or 0.0) > 0.0
        )
        audio_mix["transition_type"] = "none"
        audio_mix["transition_sec"] = 0.0

        for slide in slides:
            sid = str(slide.get("slide_id") or "slide")
            fp = self._slide_clip_fingerprint(
                props,
                slide,
                public_dir,
                bundle_key=bundle_key,
                image_format=image_format,
                remotion_hardware_acceleration=remotion_hardware_acceleration,
            )
            clip_path = cache_dir / f"{sid}_{fp[:16]}.mp4"
            clip_paths.append(clip_path)
            if clip_path.is_file() and clip_path.stat().st_size > 0:
                cache_hits += 1
            else:
                misses.append((slide, sid, fp, clip_path))

        cache_misses = len(misses)
        try:
            configured_workers = int(
                get_config_value(
                    project,
                    "render.slide_workers",
                    os.environ.get("PPT_STUDIO_REMOTION_SLIDE_WORKERS", "2"),
                )
                or 2
            )
        except (TypeError, ValueError):
            configured_workers = 2
        slide_workers, per_worker_concurrency = render_budget(
            concurrency, configured_workers, cache_misses,
        )

        completed = cache_hits
        fallback = _cpu_fallback(encoder_selection)

        def checkpoint(phase: str) -> None:
            set_stage(RenderProgress(phase, completed, len(slides), cache_hits, fallback))

        checkpoint("pages")

        def _render_one_miss(item: tuple[dict[str, Any], str, str, Path]) -> bool:
            slide, sid, fp, clip_path = item
            tmp_clip = cache_dir / f"{sid}_{fp[:16]}.{uuid.uuid4().hex[:6]}.tmp.mp4"
            rendered_ok = False
            used_static = False
            try:
                static_inputs = self._is_pure_static_slide(props, slide, public_dir)
                if static_inputs is not None:
                    bg_path, audio_path = static_inputs
                    if self._render_static_slide_ffmpeg(
                        ffmpeg, props, slide, bg_path, audio_path, tmp_clip, encoder_selection,
                    ):
                        rendered_ok = True
                        used_static = True
                    else:
                        tmp_clip.unlink(missing_ok=True)

                if not rendered_ok:
                    single_slide = dict(slide)
                    single_slide.update(start_sec=0.0, start_frame=0)
                    single_props = {
                        "fps": props.get("fps", 30),
                        "width": props.get("width", 1920),
                        "height": props.get("height", 1080),
                        "total_duration_sec": single_slide["frame_count"] / fps,
                        "total_duration_frames": single_slide["frame_count"],
                        "subtitle_style": props.get("subtitle_style"),
                        "audio_mix": audio_mix,
                        "slides": [single_slide],
                    }
                    tmp_props = cache_dir / f"{sid}_{fp[:16]}.{uuid.uuid4().hex[:6]}.props.json"
                    try:
                        tmp_props.write_text(
                            json.dumps(single_props, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )
                        args = [
                            npx_cmd,
                            "remotion",
                            "render",
                            serve_entry,
                            "ArticleVideo",
                            str(tmp_clip),
                            f"--props={tmp_props}",
                            *([f"--public-dir={public_dir}"] if serve_entry == "src/index.tsx" else []),
                            "--codec=h264",
                            *format_args,
                            "--pixel-format=yuv420p",
                            "--color-space=bt709",
                            f"--concurrency={per_worker_concurrency}",
                            f"--hardware-acceleration={remotion_hardware_acceleration}",
                        ]
                        res = run_subprocess_killable(
                            args,
                            cwd=str(remotion_dir),
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout_sec=self.config.render_timeout_sec,
                        )
                        if res.returncode == 124:
                            self.dependencies.write_project_log(
                                project,
                                "step8_remotion_render_timeout",
                                timeout_sec=self.config.render_timeout_sec,
                                slide_id=sid,
                            )
                            raise RuntimeError("视频渲染超时")
                        if res.returncode != 0 or not tmp_clip.is_file() or tmp_clip.stat().st_size == 0:
                            self.dependencies.write_project_log(
                                project,
                                "step8_remotion_render_error",
                                returncode=res.returncode,
                                slide_id=sid,
                                stdout=(res.stdout or "")[-4000:],
                                stderr=(res.stderr or "")[-4000:],
                            )
                            raise RuntimeError("视频渲染失败：" + str(res.stderr or ""))
                    finally:
                        tmp_props.unlink(missing_ok=True)

                os.replace(tmp_clip, clip_path)
                # Prune stale cached clips for the same slide_id
                for stale in cache_dir.glob(f"{sid}_*.mp4"):
                    if stale != clip_path and re.fullmatch(r"[a-f0-9]{16}\.mp4", stale.name[len(sid) + 1:]):
                        stale.unlink(missing_ok=True)
                return used_static
            except BaseException:
                tmp_clip.unlink(missing_ok=True)
                raise

        if slide_workers <= 1:
            for item in misses:
                if _render_one_miss(item):
                    static_fastpath_count += 1
                completed += 1
                checkpoint("pages")
        else:
            with ThreadPoolExecutor(max_workers=slide_workers, thread_name_prefix="slide-render") as pool:
                futures = [pool.submit(_render_one_miss, item) for item in misses]
                try:
                    for fut in as_completed(futures):
                        if fut.result():
                            static_fastpath_count += 1
                        completed += 1
                        checkpoint("pages")
                except BaseException:
                    for pending in futures:
                        pending.cancel()
                    raise

        checkpoint("concat")
        concat_started = time.time()
        crossfade_used = False
        if len(clip_paths) == 1:
            shutil.copy2(clip_paths[0], output_path)
            concat_ok = True
        else:
            concat_ok = False
            if crossfade_requested:
                try:
                    concat_ok = self._concat_slide_clips_crossfade(
                        ffmpeg, clip_paths, slides, props, output_path, encoder_selection,
                    )
                    crossfade_used = concat_ok is True
                except GenerationStopped:
                    raise
                except Exception as exc:
                    self.dependencies.write_project_log(
                        project, "step8_crossfade_concat_error", error=str(exc)[:500],
                    )
                if concat_ok is False and encoder_selection.hardware:
                    fallback = "GPU 合成失败，改用 CPU，无需重做页面"
                    checkpoint("retry")
                    # A GPU may disappear or become busy after the probe. Reuse the
                    # verified clips and the exact same frame/audio transition graph.
                    self.dependencies.write_project_log(
                        project, "step8_crossfade_cpu_retry",
                        failed_encoder=encoder_selection.encoder, total_slides=len(slides),
                    )
                    try:
                        concat_ok = self._concat_slide_clips_crossfade(
                            ffmpeg, clip_paths, slides, props, output_path,
                            select_video_encoder("cpu", {"libx264"}),
                        )
                    except GenerationStopped:
                        raise
                    except Exception as exc:
                        self.dependencies.write_project_log(
                            project, "step8_crossfade_cpu_error", error=str(exc)[:500],
                        )
                        raise RuntimeError("转场合成失败，已保留分镜缓存。请检查剩余空间后重试。") from exc
                    if concat_ok is False:
                        raise RuntimeError("转场合成失败，已保留分镜缓存，请重试。")
                    crossfade_used = concat_ok is True
                if concat_ok is False:
                    self.dependencies.write_project_log(
                        project, "step8_crossfade_concat_fallback", total_slides=len(slides),
                    )
                    return None
            if not concat_ok:
                concat_list = cache_dir / f"concat_{uuid.uuid4().hex[:8]}.txt"
                try:
                    concat_ok = self._concat_slide_clips(ffmpeg, clip_paths, output_path, concat_list, windows, fps)
                finally:
                    concat_list.unlink(missing_ok=True)
        concat_elapsed = round(time.time() - concat_started, 3)

        if not concat_ok:
            output_path.unlink(missing_ok=True)
            self.dependencies.write_project_log(
                project,
                "step8_slide_clip_concat_fallback",
                total_slides=len(slides),
                cache_hits=cache_hits,
                cache_misses=cache_misses,
            )
            return None

        total_elapsed = round(time.time() - started, 3)
        self.dependencies.write_project_log(
            project,
            "step8_slide_clip_cache_summary",
            total_slides=len(slides),
            cache_hits=cache_hits,
            cache_misses=cache_misses,
            slide_workers=slide_workers,
            per_worker_concurrency=per_worker_concurrency,
            static_fastpath_count=static_fastpath_count,
            crossfade_used=crossfade_used,
            concat_elapsed_sec=concat_elapsed,
            total_elapsed_sec=total_elapsed,
        )
        self.dependencies.write_project_log(
            project,
            "step8_remotion_render_success",
            elapsed_sec=total_elapsed,
            stdout=f"slide_clip_cache hits={cache_hits}/{len(slides)} static_fastpath={static_fastpath_count} concat={concat_elapsed}s",
        )
        return output_path

    def _render_video(
        self,
        project: Project,
        props: dict[str, Any],
        public_dir: Path,
        output_dir: Path,
        set_stage: RenderCallback,
        encoder_selection: VideoEncoderSelection,
        *,
        slide_id: str | None = None,
    ) -> tuple[Path, str]:
        missing_assets = self.validate_public_assets(
            props,
            public_dir,
        )
        if missing_assets:
            self.dependencies.write_project_log(
                project,
                "step8_public_asset_validation_error",
                missing_assets=missing_assets[:50],
                missing_count=len(missing_assets),
                public_dir=str(public_dir),
            )
            raise RuntimeError(
                f"Remotion 渲染素材缺失：{missing_assets[:8]}"
            )
        remotion_dir = (
            self.config.repo_root / "scripts" / "remotion"
        )
        prefix = f"preview_{slide_id}_" if slide_id else "render_"
        output_filename = (
            prefix
            + datetime.now().strftime("%Y%m%d_%H%M%S")
            + f"_{uuid.uuid4().hex[:6]}.mp4"
        )
        output_path = output_dir / output_filename
        props_root = Path(project.run_dir) if public_dir == remotion_dir / "public" else public_dir.parent
        props_path = props_root / ("remotion_props.preview.json" if slide_id else "remotion_props.json")
        npx_cmd = "npx.cmd" if sys.platform == "win32" else "npx"
        remotion_hardware_acceleration = _remotion_hardware_acceleration(
            encoder_selection
        )
        image_format = str(
            get_config_value(
                project,
                "render.image_format",
                os.environ.get("PPT_STUDIO_REMOTION_IMAGE_FORMAT", "jpeg"),
            )
            or "jpeg"
        ).strip().lower()
        if image_format not in ("png", "jpeg"):
            image_format = "jpeg"
        available_cpus = available_render_cpus()
        default_conc = min(6, available_cpus, max(2, available_cpus // 2))
        try:
            concurrency = max(
                1,
                min(
                    12,
                    available_cpus,
                    int(
                        get_config_value(
                            project,
                            "render.concurrency",
                            os.environ.get("PPT_STUDIO_REMOTION_CONCURRENCY", default_conc),
                        )
                        or default_conc
                    ),
                ),
            )
        except (TypeError, ValueError):
            concurrency = default_conc
        format_args = (
            ["--image-format=png"]
            if image_format == "png"
            else ["--image-format=jpeg", "--jpeg-quality=96"]
        )
        ffmpeg = self.dependencies.resolve_media_tool("ffmpeg")
        use_cache = self._slide_clip_cache_enabled(project, props, ffmpeg)
        # Every static slide already has a full-size PNG and an audio track. Avoid
        # compiling an unused web app. Keep the source entry and --public-dir
        # available for Remotion if the native pass fails on this machine.
        if use_cache and all(
            self._is_pure_static_slide(props, slide, public_dir) for slide in props["slides"]
        ):
            serve_entry = "src/index.tsx"
            self.dependencies.write_project_log(
                project, "step8_bundle_skipped", reason="all_static_slides",
            )
        else:
            set_stage("building_bundle")
            serve_entry = self._ensure_remotion_bundle(project, remotion_dir, npx_cmd, public_dir)
        full_fallback = _cpu_fallback(encoder_selection)
        if use_cache:
            cached_out = self._render_video_with_slide_cache(
                project=project,
                props=props,
                public_dir=public_dir,
                output_path=output_path,
                remotion_dir=remotion_dir,
                npx_cmd=npx_cmd,
                serve_entry=serve_entry,
                image_format=image_format,
                format_args=format_args,
                concurrency=concurrency,
                remotion_hardware_acceleration=remotion_hardware_acceleration,
                encoder_selection=encoder_selection,
                ffmpeg=str(ffmpeg),
                set_stage=set_stage,
            )
            if cached_out is not None:
                return cached_out, output_filename
            full_fallback = "分段合成未通过，已切换整片渲染"

        args = [
            npx_cmd,
            "remotion",
            "render",
            serve_entry,
            "ArticleVideo",
            str(output_path),
            f"--props={props_path}",
            *([f"--public-dir={public_dir}"] if serve_entry == "src/index.tsx" else []),
            "--codec=h264",
            *format_args,
            "--pixel-format=yuv420p",
            "--color-space=bt709",
            f"--concurrency={concurrency}",
            f"--hardware-acceleration={remotion_hardware_acceleration}",
        ]
        set_stage(RenderProgress("full", 0, len(props.get("slides") or []), fallback=full_fallback))
        started = time.time()
        self.dependencies.write_project_log(
            project,
            "step8_remotion_render_start",
            output=str(output_path),
            timeout_sec=self.config.render_timeout_sec,
            total_duration_sec=props.get("total_duration_sec"),
            hardware_acceleration=remotion_hardware_acceleration,
            encoder=encoder_selection.encoder,
        )
        result = run_subprocess_killable(
            args,
            cwd=str(remotion_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout_sec=self.config.render_timeout_sec,
        )
        if result.returncode == 124:
            # run_subprocess_killable 已在内部真正杀死整个进程树
            # （npx -> node -> ffmpeg 孙进程），避免孤儿残留与管道阻塞。
            self.dependencies.write_project_log(
                project,
                "step8_remotion_render_timeout",
                timeout_sec=self.config.render_timeout_sec,
            )
            if output_path.exists():
                output_path.unlink()
            raise RuntimeError("视频渲染超时")
        if result.returncode != 0:
            self.dependencies.write_project_log(
                project,
                "step8_remotion_render_error",
                returncode=result.returncode,
                stdout=(result.stdout or "")[-4000:],
                stderr=(result.stderr or "")[-4000:],
            )
            if output_path.exists():
                output_path.unlink()
            raise RuntimeError(
                "视频渲染失败：" + str(result.stderr or "")
            )
        self.dependencies.write_project_log(
            project,
            "step8_remotion_render_success",
            elapsed_sec=round(time.time() - started, 3),
            stdout=(result.stdout or "")[-4000:],
        )
        return output_path, output_filename

    def _verify_color_metadata_with_ffprobe(self, video_path: Path) -> bool:
        """读回视频元数据，确认 bt709 已真正写入。

        ffmpeg 在 -c copy 模式下偶尔会"声称成功但元数据未落地"，
        我们必须在替换原文件之前用 ffprobe 验证一次。
        """
        ffprobe = self.dependencies.resolve_media_tool("ffprobe")
        if not ffprobe:
            return True
        try:
            result = self.dependencies.run_subprocess_bounded(
                [
                    ffprobe,
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=color_space,color_transfer,color_primaries",
                    "-of", "json",
                    str(video_path),
                ],
                timeout_sec=60,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode != 0:
                return False
            streams = (json.loads(result.stdout or "{}")).get("streams") or []
            if not streams:
                return False
            stream = streams[0]
            return (
                stream.get("color_space") == "bt709"
                and stream.get("color_transfer") == "bt709"
                and stream.get("color_primaries") == "bt709"
            )
        except Exception:
            return False

    def _probe_container_color_metadata(self, video_path: Path) -> dict[str, str | None]:
        """读取视频流的容器级颜色标签（不解析 VUI，直接看 ffprobe 输出的字段）。

        用于判断"源视频本身是否已经被打了 bt709 全套标签"，
        如果是则完全跳过归一化（节省 60-80 秒）。
        """
        ffprobe = self.dependencies.resolve_media_tool("ffprobe")
        if not ffprobe:
            return {"color_space": None, "color_transfer": None, "color_primaries": None}
        try:
            result = self.dependencies.run_subprocess_bounded(
                [
                    ffprobe,
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=color_space,color_transfer,color_primaries",
                    "-of", "json",
                    str(video_path),
                ],
                timeout_sec=60,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode != 0:
                return {"color_space": None, "color_transfer": None, "color_primaries": None}
            streams = (json.loads(result.stdout or "{}")).get("streams") or []
            if not streams:
                return {"color_space": None, "color_transfer": None, "color_primaries": None}
            stream = streams[0]
            return {
                "color_space": stream.get("color_space"),
                "color_transfer": stream.get("color_transfer"),
                "color_primaries": stream.get("color_primaries"),
            }
        except Exception:
            return {"color_space": None, "color_transfer": None, "color_primaries": None}

    def _container_already_bt709(self, video_path: Path) -> bool:
        """检测视频容器标签是否已经是完整的 bt709 三件套。"""
        meta = self._probe_container_color_metadata(video_path)
        return (
            meta.get("color_space") == "bt709"
            and meta.get("color_transfer") == "bt709"
            and meta.get("color_primaries") == "bt709"
        )

    def _run_ffmpeg_color_normalize(
        self,
        ffmpeg: str,
        target: Path,
        temporary: Path,
        *,
        re_encode: bool,
        encoder: str = "libx264",
    ):
        """Colour normalization: stream-copy first, then selected H.264 encoder."""
        cmd = [ffmpeg, "-y", "-i", str(target)]
        if re_encode:
            # 重编码：保证 bt709 元数据 100% 写入。
            # CRF 18 视觉无损；preset=veryfast 比 medium 快 30-50%，画质差异肉眼几乎无感。
            cmd.extend([
                "-c:v", encoder,
                *encoder_reencode_arguments(encoder),
                "-pix_fmt", "yuv420p",
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-colorspace", "bt709",
                "-color_range", "tv",
            ])
            # 音频/字幕直接 copy，不重编码
            cmd.extend(["-c:a", "copy", "-c:s", "copy"])
        else:
            # 流拷贝：只改元数据，最快。某些情况下会静默失败。
            cmd.extend([
                "-c", "copy",
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-colorspace", "bt709",
            ])
        # 仅靠 "-color_primaries/-color_trc/-colorspace" 输出选项不可靠：
        # 1) ffmpeg 7.x 重构后这些选项不再落到编码器 AVCodecContext，
        #    nvenc/libx264 重编码产物既无 MP4 colr atom 也无 H.264 SPS VUI；
        # 2) 部分发行版（如 gyan 7.1.1）的 ffprobe 读不出 MP4 colr atom 的
        #    color_transfer/color_primaries，容器级 colr 校验必失败。
        # H.264 SPS VUI 是所有 ffprobe 版本都能读到的唯一可靠载体，因此用
        # h264_metadata bitstream filter 在码流层强制写 bt709（H.264 取值 1）。
        # 本管线固定输出 h264（Remotion --codec=h264），两条路径统一生效。
        cmd.extend([
            "-bsf:v",
            "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
        ])
        cmd.extend(["-movflags", "+faststart", str(temporary)])
        return self.dependencies.run_subprocess_bounded(
            cmd,
            timeout_sec=self.config.color_process_timeout_sec,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _normalize_video_color_metadata(
        self,
        video_path: str | Path,
        project: Project,
        encoder_selection: VideoEncoderSelection | None = None,
    ) -> bool:
        ffmpeg = self.dependencies.resolve_media_tool("ffmpeg")
        if not ffmpeg:
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_normalize_skipped",
                reason="ffmpeg_not_found",
            )
            return False

        target = Path(video_path)

        # 快速短路：如果源视频容器标签已经是 bt709 全套，完全跳过归一化。
        # Remotion 输出的 mp4 通常已经带 bt709 容器标签（只是 VUI 可能 unknown），
        # 这种情况下 ffprobe 校验会通过，没必要再走 stream copy 或重编码。
        # 每次视频导出能节省 60-80 秒。
        if self._container_already_bt709(target):
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_normalize_skipped",
                reason="already_bt709_container",
                message="源视频已带 bt709 容器标签，跳过归一化。",
            )
            return True

        temporary = Path(f"{target}.bt709.tmp.mp4")
        if temporary.exists():
            temporary.unlink()

        # Stage 1: stream copy（快）——大部分情况下能成功
        result = self._run_ffmpeg_color_normalize(
            ffmpeg, target, temporary, re_encode=False,
        )

        stage1_ok = (
            result.returncode == 0
            and temporary.exists()
            and self._verify_color_metadata_with_ffprobe(temporary)
        )

        if stage1_ok:
            try:
                os.replace(temporary, target)
            except OSError as exc:
                self.dependencies.write_project_log(
                    project,
                    "step8_color_metadata_normalize_replace_failed",
                    error=str(exc),
                )
                if temporary.exists():
                    temporary.unlink()
                return False
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_normalize_success",
                mode="stream_copy",
                stdout=(result.stdout or "")[-2000:],
            )
            return True

        # Stage 1 失败或元数据未落地 → 清理临时文件，进入 Stage 2
        self.dependencies.write_project_log(
            project,
            "step8_color_metadata_normalize_stage1_failed",
            returncode=result.returncode,
            stderr=(result.stderr or "")[-3000:],
            fallback="stage2_re_encode",
        )
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass

        # Stage 2: selected encoder re-encode.  Hardware failures retry once
        # with libx264 so auto mode never loses a completed render.
        reencoded = Path(f"{target}.bt709.reenc.tmp.mp4")
        if reencoded.exists():
            reencoded.unlink()

        reenc_result = self._run_ffmpeg_color_normalize(
            ffmpeg,
            target,
            reencoded,
            re_encode=True,
            encoder=(encoder_selection.encoder if encoder_selection else "libx264"),
        )
        selected_encoder = (
            encoder_selection.encoder if encoder_selection else "libx264"
        )
        # 硬件重编码的三种失败形态都必须降级 libx264：命令失败、文件缺失，
        # 以及"rc=0 但 ffprobe 复核不到 bt709"（7.x nvenc 不落 VUI 时出现过）。
        reenc_verified = (
            reenc_result.returncode == 0
            and reencoded.exists()
            and self._verify_color_metadata_with_ffprobe(reencoded)
        )
        if not reenc_verified and selected_encoder != "libx264":
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_hardware_fallback",
                failed_encoder=selected_encoder,
                fallback_encoder="libx264",
                returncode=reenc_result.returncode,
                verify_failed=(reenc_result.returncode == 0 and reencoded.exists()),
                stderr=(reenc_result.stderr or "")[-3000:],
            )
            if reencoded.exists():
                reencoded.unlink()
            reenc_result = self._run_ffmpeg_color_normalize(
                ffmpeg, target, reencoded, re_encode=True, encoder="libx264",
            )
            selected_encoder = "libx264"
        if reenc_result.returncode != 0 or not reencoded.exists():
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_normalize_error",
                stage="stage2_re_encode",
                encoder=selected_encoder,
                returncode=reenc_result.returncode,
                stderr=(reenc_result.stderr or "")[-4000:],
            )
            if reencoded.exists():
                try:
                    reencoded.unlink()
                except OSError:
                    pass
            return False

        if not self._verify_color_metadata_with_ffprobe(reencoded):
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_normalize_error",
                stage="stage2_re_encode_verify_failed",
                encoder=selected_encoder,
                returncode=0,
                stderr="ffmpeg re-encode succeeded but ffprobe still reads unexpected color metadata",
            )
            if reencoded.exists():
                try:
                    reencoded.unlink()
                except OSError:
                    pass
            return False

        try:
            os.replace(reencoded, target)
        except OSError as exc:
            self.dependencies.write_project_log(
                project,
                "step8_color_metadata_normalize_replace_failed",
                stage="stage2_re_encode",
                error=str(exc),
            )
            if reencoded.exists():
                try:
                    reencoded.unlink()
                except OSError:
                    pass
            return False

        self.dependencies.write_project_log(
            project,
            "step8_color_metadata_normalize_success",
            mode="re_encode",
            encoder=selected_encoder,
            stdout=(reenc_result.stdout or "")[-2000:],
        )
        return True

    def _validate_render_color(
        self,
        project: Project,
        output_path: Path,
        set_stage: RenderCallback,
        encoder_selection: VideoEncoderSelection | None = None,
    ) -> dict[str, Any]:
        set_stage("validating_color")
        # 归一化失败（bt709 未通过 ffprobe 复核）时立即拦截，避免带着
        # 已知不合格的文件再走外部校验器，产生误导性的错误信息。
        if not self._normalize_video_color_metadata(
            output_path,
            project,
            encoder_selection,
        ):
            if output_path.exists():
                output_path.unlink()
            raise RuntimeError(
                "视频颜色元数据归一化失败：bt709 未通过 ffprobe 复核，已阻止输出。"
                "请查看 pipeline.log 中 step8_color_metadata_* 事件定位失败阶段。"
            )
        validator = (
            self.config.repo_root
            / "scripts"
            / "validate_render_color.py"
        )
        result = self.dependencies.run_subprocess_bounded(
            [
                sys.executable,
                str(validator),
                "--video",
                str(output_path),
                "--run-dir",
                project.run_dir,
            ],
            timeout_sec=self.config.color_process_timeout_sec,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            if output_path.exists():
                output_path.unlink()
            raise RuntimeError(
                "视频颜色校验失败，已阻止输出："
                + str(result.stderr or "")
            )
        return self._parse_json_stdout(result)

    @staticmethod
    def _parse_json_stdout(
        result: subprocess.CompletedProcess,
    ) -> dict[str, Any]:
        try:
            payload = json.loads(result.stdout or "{}")
        except (TypeError, json.JSONDecodeError):
            return {
                "parse_warning": (
                    "validator stdout was not valid JSON"
                ),
                "raw_stdout": str(result.stdout or ""),
            }
        return (
            payload
            if isinstance(payload, dict)
            else {"result": payload}
        )
