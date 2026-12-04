"""Remotion subprocess pipeline for producing one validated MP4 file."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from generation_control import GenerationStopped
from typing import Any, Callable

from database import Project
from canvas_profile_service import get_project_canvas
from runtime_support import run_subprocess_killable
from project_config_runtime import get_config_value
from scripts.build_remotion_props import read_subtitle_style
from video_acceleration import (
    VideoEncoderSelection,
    encoder_reencode_arguments,
    parse_ffmpeg_video_encoders,
    select_video_encoder,
)
from video_contracts import VideoRenderConfig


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
        set_stage: Callable[[str], None],
        slide_id: str | None = None,
    ) -> RemotionRenderResult:
        encoder_selection = self._select_video_encoder(project)
        set_stage("building_reveal")
        self.dependencies.build_reveal_assets(project)
        self._bind_timeline(project, set_stage)
        props, public_dir = self._build_remotion_props(
            project,
            set_stage,
            slide_id=slide_id,
        )
        self._ensure_remotion_dependencies(project)
        output_path, output_filename = self._render_video(
            project,
            props,
            public_dir,
            output_dir,
            set_stage,
            encoder_selection,
            slide_id=slide_id,
        )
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
        """Probe the bundled ffmpeg before starting an expensive render.

        Remotion's Chromium composition is still CPU-oriented.  The selected
        encoder is used by the ffmpeg colour-normalisation re-encode fallback;
        keeping this probe here makes the selected capability explicit in
        project logs and fails strict GPU mode early.
        """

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

        try:
            selection = select_video_encoder(
                requested_acceleration,
                advertised,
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
            scope="ffmpeg_color_normalization",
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
        set_stage: Callable[[str], None],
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
        set_stage: Callable[[str], None],
        *,
        slide_id: str | None = None,
    ) -> tuple[dict[str, Any], Path]:
        set_stage("building_props")
        script = (
            self.config.repo_root
            / "scripts"
            / "build_remotion_props.py"
        )
        public_dir = (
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
            "--subtitle-style-json",
            json.dumps(read_subtitle_style(Path(project.run_dir), project)),
            "--width",
            str(canvas["width"]),
            "--height",
            str(canvas["height"]),
        ]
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
        props_path = Path(project.run_dir) / "remotion_props.json"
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

    def _ensure_remotion_bundle(
        self,
        project: Project,
        remotion_dir: Path,
        npx_cmd: str,
    ) -> str:
        """Cache the compiled Remotion bundle keyed by source file hashes.

        Eliminates 5-12s of repeated Webpack/Rspack bundling on every render.
        Falls back cleanly to 'src/index.tsx' if bundling is disabled or fails.
        """
        if os.environ.get("PPT_STUDIO_REMOTION_BUNDLE_CACHE", "1").strip() == "0":
            return "src/index.tsx"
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
        bundle_hash = hasher.hexdigest()[:16]
        bundle_root = remotion_dir / ".remotion_bundle"
        bundle_dir = bundle_root / bundle_hash
        if (bundle_dir / "index.html").is_file():
            return str(bundle_dir)
        try:
            bundle_dir.parent.mkdir(parents=True, exist_ok=True)
            res = run_subprocess_killable(
                [
                    npx_cmd,
                    "remotion",
                    "bundle",
                    "src/index.tsx",
                    f"--out-dir={bundle_dir}",
                ],
                cwd=str(remotion_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout_sec=180,
            )
            if res.returncode == 0 and (bundle_dir / "index.html").is_file():
                # Prune stale older bundles
                for sibling in bundle_root.iterdir():
                    if sibling.is_dir() and sibling.name != bundle_hash:
                        import shutil

                        shutil.rmtree(sibling, ignore_errors=True)
                return str(bundle_dir)
        except Exception:
            pass
        return "src/index.tsx"

    def _render_video(
        self,
        project: Project,
        props: dict[str, Any],
        public_dir: Path,
        output_dir: Path,
        set_stage: Callable[[str], None],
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
        props_path = Path(project.run_dir) / "remotion_props.json"
        npx_cmd = "npx.cmd" if sys.platform == "win32" else "npx"
        remotion_hardware_acceleration = _remotion_hardware_acceleration(
            encoder_selection
        )
        serve_entry = self._ensure_remotion_bundle(project, remotion_dir, npx_cmd)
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
        default_conc = min(6, max(2, (os.cpu_count() or 4) // 2))
        try:
            concurrency = max(
                1,
                min(
                    12,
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
        args = [
            npx_cmd,
            "remotion",
            "render",
            serve_entry,
            "ArticleVideo",
            str(output_path),
            f"--props={props_path}",
            "--codec=h264",
            *format_args,
            "--pixel-format=yuv420p",
            "--color-space=bt709",
            f"--concurrency={concurrency}",
            f"--hardware-acceleration={remotion_hardware_acceleration}",
        ]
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
        result = self.dependencies.run_subprocess_bounded(
            [
                ffmpeg, "-y", "-i", str(target),
                "-c", "copy",
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-colorspace", "bt709",
                "-movflags", "+faststart",
                str(temporary),
            ],
            timeout_sec=self.config.color_process_timeout_sec,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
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
        set_stage: Callable[[str], None],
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
