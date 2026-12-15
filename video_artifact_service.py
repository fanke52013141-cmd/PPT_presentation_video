"""MP4 paths, freshness metadata, variants, and artifact lifecycle."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import stat as stat_mode
import subprocess
import tempfile
import uuid
from typing import Any, Callable

from sqlalchemy.orm import Session, object_session

from runtime_support import run_subprocess_killable

from account_context import get_current_account_id
from artifact_fingerprint import render_input_fingerprint, sha256_bytes, sha256_file
from artifact_registry import record_artifact, remove_artifact_record
from database import Account, ArtifactRecord, Project
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_storage import (
    UnsafeProjectPath,
    legacy_video_file,
    project_run_dir,
    safe_child,
    video_file,
    video_sidecar,
    videos_dir,
)
from scripts.media_tools import probe_media_duration_sec
from subtitle_export_service import build_subtitle_export, retime_video_subtitles
from video_contracts import VideoErrorDiagnostics, VideoRenderError


logger = logging.getLogger("PPTStudio.VideoArtifacts")

# Windows 禁止字符与控制字符都不允许出现在下载文件名中。
_DOWNLOAD_NAME_UNSAFE = re.compile(r'[\\/:*?"<>|\r\n\t]+')

def _sanitize_download_name_part(value: Any, fallback: str) -> str:
    """把账号名/项目名清理成可安全用作下载文件名片段的文本。"""
    cleaned = _DOWNLOAD_NAME_UNSAFE.sub("", str(value or "")).strip().strip(".")
    return cleaned or fallback


def _safe_unlink(path: Path, retries: int = 3, delay: float = 0.5) -> None:
    """安全删除文件，处理 Windows 下浏览器占用导致的 PermissionError。

    先尝试直接删除，失败后重试几次（等待浏览器释放句柄）。
    若仍失败，则将文件重命名为 .deleted 后缀，使其从列表中消失，
    并标记为待清理（下次删除其他视频时顺带清理）。
    """
    import time
    for attempt in range(retries):
        try:
            path.unlink()
            return
        except PermissionError:
            if attempt < retries - 1:
                time.sleep(delay)
    # 最终重试仍失败：重命名为 .deleted 后缀使其不再出现在列表中
    try:
        dest = path.with_suffix(path.suffix + ".deleted")
        path.rename(dest)
        logger.warning("文件被占用，已重命名为待清理: %s", dest)
        # 尝试删除 .deleted 文件（可能仍被占用，忽略失败）
        try:
            dest.unlink()
        except OSError:
            pass
    except OSError as exc:
        raise VideoRenderError(409, f"视频文件被占用，请关闭预览后重试: {exc}")


VIDEO_PUBLICATION_VERSION = 2


@dataclass(frozen=True)
class _Candidate:
    path: Path
    stat: os.stat_result
    metadata: dict[str, Any]
    metadata_exists: bool
    record: ArtifactRecord | None = None


@dataclass(frozen=True)
class VideoArtifactDependencies:
    runs_root: Path
    pipeline_version: str
    render_timeout_sec: float
    read_visual_settings: Callable[[Project], dict[str, Any]]
    normalize_color: Callable[..., str]
    normalize_subtitle_style: Callable[[Any], dict[str, Any]]
    resolve_media_tool: Callable[[str], str | None]


class VideoArtifactService:
    """Owns every filesystem and registry operation for rendered MP4 files."""

    def __init__(self, dependencies: VideoArtifactDependencies) -> None:
        self.dependencies = dependencies

    def get_project(self, db: Session, project_id: str) -> Project:
        # 账号边界必须与项目服务一致：只允许读取当前创作账号名下的项目，
        # 防止视频/PPTX/删除等接口通过 project_id 越权访问其他账号的数据。
        account_id = get_current_account_id()
        project = (
            db.query(Project)
            .filter(
                Project.id == project_id,
                Project.account_id == account_id,
            )
            .first()
        )
        if not project:
            raise VideoRenderError(404, "项目不存在")
        return project

    def validated_run_dir(self, project: Project) -> Path:
        try:
            return project_run_dir(
                self.dependencies.runs_root,
                project.run_dir,
                project.id,
            )
        except UnsafeProjectPath as exc:
            logger.error(
                "Unsafe project run directory for %s: %s",
                project.id,
                exc,
            )
            raise VideoRenderError(
                500,
                "项目运行目录安全校验失败",
            ) from exc

    def project_video_dir(self, project: Project) -> Path:
        target = videos_dir(self.validated_run_dir(project))
        target.mkdir(parents=True, exist_ok=True)
        return target

    def project_video_file(
        self,
        project: Project,
        filename: str,
    ) -> Path:
        try:
            return video_file(
                self.validated_run_dir(project),
                filename,
            )
        except UnsafeProjectPath as exc:
            raise VideoRenderError(400, "视频文件名无效") from exc

    def project_legacy_video_file(self, project: Project) -> Path:
        return legacy_video_file(self.validated_run_dir(project))

    @staticmethod
    def video_metadata_path(path: str | Path) -> Path:
        return video_sidecar(path)

    def read_video_metadata(
        self,
        path: str | Path,
    ) -> dict[str, Any]:
        metadata_path = self.video_metadata_path(path)
        if not metadata_path.exists():
            return {}
        try:
            value = json.loads(metadata_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception as exc:
            logger.warning(
                "Failed to read video metadata %s: %s",
                metadata_path,
                exc,
            )
            return {}

    def current_render_input_fingerprint(
        self,
        project: Project,
    ) -> dict[str, Any]:
        from project_config_runtime import get_config_value
        return render_input_fingerprint(
            project.run_dir,
            audio_mix=get_config_value(project, "audio_mix", None),
            visual_settings={
                **self.visual_settings(project),
                "canvas_profile": getattr(project, "canvas_profile", None) or "landscape_16_9",
            },
            pipeline_version=self.dependencies.pipeline_version,
        )

    def visual_settings(self, project: Project) -> dict[str, Any]:
        return self.dependencies.read_visual_settings(project)

    def _account_display_name(self, project: Project) -> str:
        """解析项目归属账号的展示名，用于下载文件名前缀。"""
        account_id = str(
            getattr(project, "account_id", "") or ""
        ).strip()
        if not account_id:
            account_id = get_current_account_id()
        # project 可能是测试夹具的 SimpleNamespace（未映射），object_session
        # 对未映射实例会抛异常，因此统一按"拿不到会话"兜底。
        try:
            session = object_session(project)
        except Exception:
            session = None
        if session is not None:
            account = (
                session.query(Account)
                .filter(Account.id == account_id)
                .first()
            )
            if account and str(account.name or "").strip():
                return str(account.name)
        return account_id or "default"

    def _records(self, db: Session | None, project: Project) -> dict[str, ArtifactRecord]:
        if db is None:
            try:
                db = object_session(project)
            except Exception:
                return {}
        if db is None:
            return {}
        rows = db.query(ArtifactRecord).filter_by(project_id=project.id, artifact_type="video").all()
        return {row.filename: row for row in rows if row.relative_path == f"videos/{row.filename}"}

    def _candidate(self, path: Path, record: ArtifactRecord | None = None, *, legacy: bool = False) -> _Candidate | None:
        if path.name.startswith(".") or path.name.lower().endswith((".tmp.mp4", "_dh.mp4")):
            return None
        try:
            stat = path.lstat()
            if not stat_mode.S_ISREG(stat.st_mode):
                return None
            metadata_exists = self.video_metadata_path(path).is_file()
            if stat.st_size == 0 or (record is None and not metadata_exists and not legacy):
                return None
            metadata = self.read_video_metadata(path)
        except (OSError, UnsafeProjectPath):
            return None
        # Pre-registry sidecars are a supported historic format. New publication
        # envelopes are never visible until their exact registry row commits.
        if record is None and metadata.get("publication_version") == VIDEO_PUBLICATION_VERSION:
            return None
        return _Candidate(path, stat, metadata, metadata_exists, record)

    @staticmethod
    def _kind(candidate: _Candidate) -> tuple[str, str | None]:
        saved = candidate.record.get_metadata() if candidate.record is not None else {}
        metadata = saved if isinstance(saved, dict) and saved.get("kind") else candidate.metadata
        slide_id = metadata.get("preview_slide_id")
        filename = candidate.path.name
        speed = metadata.get("playback_rate")
        if metadata.get("kind") == "speed" or metadata.get("source_filename") or "_speed_" in filename or (
            type(speed) in (float, int) and abs(speed - 1.0) > 0.001
        ):
            return "speed", slide_id if isinstance(slide_id, str) else None
        if metadata.get("kind") == "preview" or slide_id or filename.startswith("preview_"):
            return "preview", slide_id if isinstance(slide_id, str) else None
        return "full", None

    def _published(self, project: Project, db: Session | None = None) -> list[_Candidate]:
        run_dir = self.validated_run_dir(project)
        directory = videos_dir(run_dir)
        items: list[_Candidate] = []
        if directory.is_dir():
            records = self._records(db, project)
            for path in directory.iterdir():
                if path.suffix.lower() != ".mp4":
                    continue
                candidate = self._candidate(path, records.get(path.name))
                if candidate is not None:
                    items.append(candidate)
        alias = self._candidate(legacy_video_file(run_dir), legacy=True)
        if alias is not None and not any(self._kind(item)[0] == "full" for item in items):
            # Older releases overwrote out.mp4 with a preview or speed variant.
            # Exclude that alias without deleting the owner's historical file.
            possible_aliases = [item for item in items if item.stat.st_size == alias.stat.st_size]
            alias_digest = sha256_file(alias.path) if possible_aliases else None
            is_linked = alias_digest and any(sha256_file(item.path) == alias_digest for item in possible_aliases)
            if not is_linked:
                items.append(alias)
        return sorted(items, key=lambda item: (item.stat.st_mtime, item.path.name), reverse=True)

    def published_video(
        self, db: Session, project: Project, filename: str, *, artifact_id: str | None = None,
    ) -> _Candidate | None:
        if filename == "out.mp4":
            if artifact_id:
                return None
            return next((item for item in self._published(project, db) if item.path.name == filename), None)
        path = self.project_video_file(project, filename)
        query = db.query(ArtifactRecord).filter_by(
            project_id=project.id, artifact_type="video", relative_path=f"videos/{filename}",
        )
        if artifact_id:
            query = query.filter_by(id=artifact_id)
        record = query.first()
        if not isinstance(record, ArtifactRecord):
            record = None
        if artifact_id and record is None:
            return None
        return self._candidate(path, record)

    def _download_names(self, project: Project, items: list[_Candidate]) -> dict[Path, str]:
        account = _sanitize_download_name_part(self._account_display_name(project), "账号")
        project_name = _sanitize_download_name_part(getattr(project, "name", ""), "项目")
        result = {}
        for item in items:
            day = datetime.fromtimestamp(item.stat.st_mtime).strftime("%Y%m%d")
            # A version is not a rank: deleting an older file must never rename this one.
            key = item.record.id if item.record is not None else item.path.name
            version = sha256_bytes(str(key).encode("utf-8"))[:12]
            rate = item.metadata.get("playback_rate")
            speed = f"_{rate:g}x" if type(rate) in (float, int) and 0.5 <= rate <= 2 and rate != 1 else ""
            result[item.path] = f"{account}_{project_name}_{day}_{version}{speed}.mp4"
        return result

    def build_download_filename(self, project: Project, path: str | Path, *, db: Session | None = None) -> str:
        target = Path(path)
        items = self._published(project, db)
        if not any(item.path == target for item in items):
            candidate = self._candidate(target, legacy=True)
            if candidate is not None:
                items.append(candidate)
        names = self._download_names(project, items)
        return names.get(target, target.name)

    def video_item(
        self,
        project: Project,
        path: str | Path,
        label: str | None = None,
        current_fingerprint: dict[str, Any] | None = None,
        *,
        candidate: _Candidate | None = None,
        download_filename: str | None = None,
        visual_settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        target = Path(path)
        if candidate is None:
            try:
                stat = target.stat()
            except OSError as exc:
                raise FileNotFoundError(f"视频产物不存在: {target}") from exc
            candidate = _Candidate(
                target, stat, self.read_video_metadata(target), self.video_metadata_path(target).is_file(),
            )
        metadata = candidate.metadata
        pipeline_version = str(metadata.get("reveal_pipeline_version") or "")
        video_background = self.dependencies.normalize_color(metadata.get("video_background"), fallback="")
        settings = visual_settings or self.visual_settings(project)
        current_background = settings["video_background"]
        has_subtitle_style = isinstance(metadata.get("subtitle_style"), dict)
        recorded = candidate.record.get_metadata() if candidate.record is not None else {}
        invalid = (candidate.metadata_exists and not metadata) or (
            isinstance(recorded, dict) and recorded.get("publication_version") == VIDEO_PUBLICATION_VERSION
            and not candidate.metadata_exists
        )
        try:
            subtitle_style = self.dependencies.normalize_subtitle_style(metadata.get("subtitle_style"))
            playback_rate = float(metadata.get("playback_rate", 1.0))
            if not math.isfinite(playback_rate) or not 0.5 <= playback_rate <= 2.0:
                raise ValueError("invalid playback rate")
        except (TypeError, ValueError, OverflowError):
            invalid = True
            subtitle_style = settings["subtitle_style"]
            playback_rate = 1.0
        try:
            project_total_elapsed_sec = max(0, round(float(metadata.get("project_total_elapsed_sec"))))
        except (TypeError, ValueError, OverflowError):
            project_total_elapsed_sec = None
        stored_fingerprint = metadata.get("input_fingerprint")
        current_fingerprint = current_fingerprint or self.current_render_input_fingerprint(project)
        if invalid:
            artifact_state = "invalid"
        elif not candidate.metadata_exists or pipeline_version != self.dependencies.pipeline_version or not isinstance(stored_fingerprint, dict):
            artifact_state = "legacy"
        elif (stored_fingerprint.get("digest") != current_fingerprint.get("digest")
              or video_background != current_background or not has_subtitle_style
              or subtitle_style != settings["subtitle_style"]):
            artifact_state = "stale"
        else:
            artifact_state = "current"
        filename = target.name
        kind, slide_id = self._kind(candidate)
        return {
            "filename": filename,
            "artifact_id": candidate.record.id if candidate.record is not None else None,
            "download_filename": download_filename or self.build_download_filename(project, target),
            "label": label or filename,
            "size": candidate.stat.st_size,
            "created_at": datetime.fromtimestamp(candidate.stat.st_mtime).isoformat(timespec="seconds"),
            "url": f"/api/projects/{project.id}/videos/{filename}",
            "subtitle_available": bool(self._subtitle_snapshot(candidate, recorded)) and not invalid,
            "reveal_pipeline_version": pipeline_version or None,
            "video_background": video_background or None,
            "subtitle_style": subtitle_style,
            "playback_rate": playback_rate,
            "project_total_elapsed_sec": project_total_elapsed_sec,
            "source_filename": str(metadata.get("source_filename") or "") or None,
            "is_speed_variant": kind == "speed",
            "kind": kind,
            "preview_slide_id": slide_id,
            "artifact_state": artifact_state,
            "is_current": artifact_state == "current",
            "is_stale": artifact_state == "stale",
            "is_legacy": artifact_state == "legacy",
            "is_invalid": artifact_state == "invalid",
        }

    def list_video_items(self, project: Project, db: Session | None = None) -> list[dict[str, Any]]:
        published = self._published(project, db)
        if not published:
            return []
        current = self.current_render_input_fingerprint(project)
        names = self._download_names(project, published)
        settings = self.visual_settings(project)
        return [
            self.video_item(project, item.path, current_fingerprint=current,
                            candidate=item, download_filename=names[item.path], visual_settings=settings)
            for item in published
        ]

    @staticmethod
    def _subtitle_snapshot(candidate: _Candidate, recorded: dict[str, Any]) -> str | None:
        # Text lives in the publication transaction, never in list/status responses.
        # A pre-snapshot or damaged file must not borrow today's project captions.
        content = recorded.get("subtitle_srt")
        if (not isinstance(content, str) or not content or not candidate.record
                or not recorded.get("output_sha256")
                or candidate.record.size_bytes != candidate.stat.st_size
                or candidate.metadata.get("output_sha256") != recorded["output_sha256"]
                or candidate.metadata.get("playback_rate") != recorded.get("playback_rate")):
            return None
        return content

    def video_subtitles(self, db: Session, project_id: str, artifact_id: str) -> tuple[str, str]:
        """Resolve an exact registered version, independent of today's slide files."""
        project = self.get_project(db, project_id)
        record = db.query(ArtifactRecord).filter_by(
            project_id=project.id, artifact_type="video", id=artifact_id,
        ).first()
        if not record or record.relative_path != f"videos/{record.filename}":
            raise VideoRenderError(404, "未找到该版本的视频")
        item = self.published_video(db, project, record.filename, artifact_id=artifact_id)
        if item is None:
            raise VideoRenderError(404, "该版本的视频已移走或删除")
        metadata = record.get_metadata()
        content = self._subtitle_snapshot(item, metadata)
        if not content or sha256_file(item.path) != metadata["output_sha256"]:
            raise VideoRenderError(409, "此版本没有可核实的匹配字幕，请重新生成视频。")
        name = self._download_names(project, [item])[item.path]
        return content, Path(name).with_suffix(".srt").name

    def _publication_subtitles(
        self, project: Project, output_path: Path, metadata: dict[str, Any], *,
        speed_source: _Candidate | None = None,
    ) -> str | None:
        """Capture immutable, duration-bounded SRT while the publication lock is held."""
        try:
            if speed_source is not None:
                saved = speed_source.record.get_metadata() if speed_source.record else {}
                text = self._subtitle_snapshot(speed_source, saved)
                if not text:
                    return None
            else:
                slide = metadata.get("preview_slide_id")
                ids = [slide] if slide else (metadata.get("input_fingerprint") or {}).get("slide_ids")
                if not ids:
                    return None
                text = build_subtitle_export(self.validated_run_dir(project), ids).content
            duration = probe_media_duration_sec(output_path, ffprobe_binary=self.dependencies.resolve_media_tool("ffprobe"))
            if not duration:
                return None
            return retime_video_subtitles(
                text, playback_rate=float(metadata.get("playback_rate", 1)), duration_sec=duration,
            )
        except (ValueError, TypeError, KeyError, OSError, OverflowError):
            # Captions are optional: never reject a valid MP4 solely because a page
            # has no usable SRT, and never pretend another version's SRT matches.
            logger.info("No matching subtitle snapshot for %s", output_path.name, exc_info=True)
            return None

    def write_render_metadata(
        self,
        output_path: str | Path,
        metadata: dict[str, Any],
    ) -> None:
        write_json_atomic(
            self.video_metadata_path(output_path),
            metadata,
        )

    @contextmanager
    def staging_directory(self, project: Project):
        staging_root = safe_child(self.validated_run_dir(project), "output", ".video-staging")
        staging_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="video-", dir=staging_root, ignore_cleanup_errors=True) as temporary:
            yield Path(temporary)

    @contextmanager
    def record_rendered_video(
        self, db: Session, project: Project, output_path: Path, output_filename: str, *,
        render_metadata: dict[str, Any], render_fingerprint: dict[str, Any],
        speed_source: _Candidate | None = None,
    ):
        """Install generated files; caller commits the registry and job together.

        The new sidecar is installed first so an interrupted publication cannot
        be mistaken for an unregistered legacy file. The API reads only
        committed records for the new format.
        """
        if not output_path.is_file() or output_path.stat().st_size <= 0:
            raise VideoRenderError(500, "未生成有效的 MP4 文件")
        self.project_video_dir(project)
        destination = self.project_video_file(project, output_filename)
        sidecar = self.video_metadata_path(destination)
        cover_name = render_metadata.get("cover_filename")
        destination_cover = destination.with_suffix(".cover.png")
        if destination.exists() or sidecar.exists() or (cover_name and destination_cover.exists()):
            raise VideoRenderError(409, "导出文件名已存在，请重新提交")
        current_metadata = {
            **render_metadata,
            "publication_version": VIDEO_PUBLICATION_VERSION,
            "output_sha256": sha256_file(output_path),
        }
        snapshot = self._publication_subtitles(project, output_path, current_metadata, speed_source=speed_source)
        self.write_render_metadata(output_path, current_metadata)
        installed = []
        try:
            os.replace(self.video_metadata_path(output_path), sidecar)
            installed.append(sidecar)
            if cover_name:
                os.replace(output_path.with_suffix(".cover.png"), destination_cover)
                installed.append(destination_cover)
            os.replace(output_path, destination)
            installed.append(destination)
            artifact = record_artifact(
                db, project_id=project.id, artifact_type="video", path=destination,
                relative_path=f"videos/{output_filename}", mime_type="video/mp4",
                source_fingerprint=render_fingerprint,
                metadata={**current_metadata, "subtitle_srt": snapshot} if snapshot else current_metadata,
            )
            yield artifact, destination
        except BaseException:
            for path in reversed(installed):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not clean unpublished file %s", path, exc_info=True)
                    if path == destination:
                        # Keep the unpublished marker until the MP4 is gone.
                        break
            raise

    def list_videos(self, db: Session, project_id: str) -> dict[str, Any]:
        project = self.get_project(db, project_id)
        return {"success": True, "videos": self.list_video_items(project, db)}

    def video_download(self, db: Session, project_id: str, filename: str) -> Path:
        project = self.get_project(db, project_id)
        published = self.published_video(db, project, filename)
        if not published:
            raise VideoRenderError(404, "视频文件不存在或尚未发布")
        return published.path

    def video_download_filename(self, db: Session, project_id: str, filename: str) -> str:
        project = self.get_project(db, project_id)
        published = self.published_video(db, project, filename)
        if not published:
            raise VideoRenderError(404, "视频文件不存在或尚未发布")
        return self.build_download_filename(project, published.path, db=db)

    def create_speed_adjusted_video(
        self,
        db: Session,
        project_id: str,
        filename: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        # R2-012: 同倍率并发调速的"检查-生成-校验-发布"必须落在同一互斥范围,
        # 否则两个请求都可能通过 exists() 检查并注册指向同一路径的两条记录。
        with project_artifact_lock(self.get_project(db, project_id).run_dir):
            return self._create_speed_adjusted_video_locked(db, project_id, filename, payload)

    def _create_speed_adjusted_video_locked(
        self,
        db: Session,
        project_id: str,
        filename: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        project = self.get_project(db, project_id)
        requested = self.published_video(db, project, filename)
        if not requested:
            raise VideoRenderError(404, "视频文件不存在或尚未发布")
        try:
            speed = round(float(payload.get("speed", 1.0)), 2)
        except (TypeError, ValueError) as exc:
            raise VideoRenderError(400, "视频语速必须是数字") from exc
        if not math.isfinite(speed) or speed < 0.5 or speed > 2.0:
            raise VideoRenderError(400, "视频语速范围为 0.5× 到 2.0×")
        source_name = Path(str(requested.metadata.get("source_filename") or filename)).name
        try:
            source = requested if source_name == filename else self.published_video(db, project, source_name)
        except VideoRenderError:
            source = None
        if source is None or self._kind(source)[0] == "speed":
            raise VideoRenderError(409, "原速视频已不可用，无法再次调速。已有调速版仍可下载。")
        source_path = source.path
        source_name = source_path.name
        source_hash = sha256_file(source_path)
        recorded_hash = source.record.get_metadata().get("output_sha256") if source.record else None
        if not source_hash or (recorded_hash and source_hash != recorded_hash):
            raise VideoRenderError(409, "原视频文件已变化，请重新生成后再调速。")
        if abs(speed - 1.0) <= 0.001:
            return {
                "success": True,
                "video": self.video_item(project, source_path, candidate=source),
                "videos": self.list_video_items(project, db),
            }

        ffmpeg = self.dependencies.resolve_media_tool("ffmpeg")
        if not ffmpeg:
            raise VideoRenderError(
                500,
                "未找到 FFmpeg，无法生成调速视频",
            )
        speed_tag = (
            f"{speed:.2f}".rstrip("0").rstrip(".").replace(".", "_")
        )
        output_name = f"{source_path.stem}_speed_{speed_tag}x.mp4"
        output_path = self.project_video_file(project, output_name)
        if output_path.exists():
            output_name = f"{source_path.stem}_speed_{speed_tag}x_{uuid.uuid4().hex[:8]}.mp4"
        with self.staging_directory(project) as staging:
            return self._run_speed_variant(db, project, source, source_hash, speed, ffmpeg, staging / output_name)

    def _run_speed_variant(
        self, db: Session, project: Project, source: _Candidate, source_hash: str | None,
        speed: float, ffmpeg: str, temporary: Path,
    ) -> dict[str, Any]:
        source_path = source.path
        source_name = source_path.name
        # Use multiplication instead of division to avoid Windows path
        # conversion issues where FFmpeg's MSYS2 layer interprets the '/'
        # in "PTS/1.25" as a path separator (e.g. "setpts=PTS*0.8" == "PTS/1.25").
        pts_factor = round(1.0 / speed, 6)
        command = [
            ffmpeg,
            "-y",
            "-i",
            str(source_path),
            "-filter:v",
            f"setpts=PTS*{pts_factor}",
            "-filter:a",
            f"atempo={speed}",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-pix_fmt",
            "yuv420p",
            # 与渲染归一化保持一致：重编码后必须保留 bt709。ffmpeg 7.x
            # 不会把颜色选项落到编码器 VUI，需要 h264_metadata bsf 补写。
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-colorspace", "bt709",
            "-color_range", "tv",
            "-bsf:v",
            "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
            "-movflags",
            "+faststart",
            str(temporary),
        ]
        try:
            result = run_subprocess_killable(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout_sec=self.dependencies.render_timeout_sec,
            )
            if result.returncode == 124:
                raise subprocess.TimeoutExpired(command, self.dependencies.render_timeout_sec)
        except subprocess.TimeoutExpired as exc:
            if temporary.exists():
                temporary.unlink()
            raise VideoRenderError(
                504, "生成调速视频超时",
                diagnostics=VideoErrorDiagnostics(
                    "TimeoutExpired", getattr(project, "name", ""),
                    {"source_file": source_name, "speed": speed,
                     "timeout_sec": self.dependencies.render_timeout_sec},
                ),
            ) from exc
        if result.returncode != 0 or not temporary.exists():
            if temporary.exists():
                temporary.unlink()
            error_text = str(result.stderr or "")[-800:]
            raise VideoRenderError(
                500, "生成调速视频失败：" + error_text,
                diagnostics=VideoErrorDiagnostics(
                    "VideoRenderError", getattr(project, "name", ""),
                    {"source_file": source_name, "speed": speed,
                     "ffmpeg_returncode": result.returncode,
                     "ffmpeg_stderr": str(result.stderr or "")[-2000:]},
                ),
            )
        if sha256_file(source_path) != source_hash:
            temporary.unlink(missing_ok=True)
            raise VideoRenderError(409, "源视频在调速期间已变化，请重试")
        if temporary.stat().st_size == 0:
            raise VideoRenderError(500, "调速未生成有效的 MP4 文件")
        source_metadata = {
            **source.metadata,
            "rendered_at": datetime.now().isoformat(timespec="seconds"),
            "playback_rate": speed,
            "source_filename": source_name,
            "speed_adjustment": "ffmpeg_setpts_atempo",
            "kind": "speed",
            "preview_slide_id": self._kind(source)[1],
            "cover_filename": None,
        }
        fingerprint = source_metadata.get("input_fingerprint")
        with self.record_rendered_video(
            db, project, temporary, temporary.name, render_metadata=source_metadata,
            render_fingerprint=fingerprint if isinstance(fingerprint, dict) else {}, speed_source=source,
        ) as (_artifact, path):
            db.commit()
        videos = self.list_video_items(project, db)
        return {
            "success": True,
            "video": next(item for item in videos if item["filename"] == path.name),
            "videos": videos,
        }

    def delete_video(self, db: Session, project_id: str, filename: str) -> dict[str, Any]:
        project = self.get_project(db, project_id)
        with project_artifact_lock(self.validated_run_dir(project)):
            published = self.published_video(db, project, filename)
            if not published:
                raise VideoRenderError(404, "视频文件不存在或尚未发布")
            path = published.path
            alias = self.project_legacy_video_file(project)
            alias_copy = (path != alias and alias.is_file() and alias.stat().st_size == published.stat.st_size
                          and sha256_file(alias) == sha256_file(path))
            _safe_unlink(path)
            for sidecar in (self.video_metadata_path(path), path.with_suffix(".cover.png")):
                if sidecar.exists():
                    _safe_unlink(sidecar)
            if alias_copy:
                _safe_unlink(alias)
            remove_artifact_record(
                db, project_id=project.id, artifact_type="video", filename=path.name,
                relative_path=f"videos/{path.name}",
            )
            db.commit()
        return {"success": True, "videos": self.list_video_items(project, db)}

    def _final_video(self, db: Session, project: Project) -> tuple[Path | None, dict[str, Any] | None]:
        items = self._published(project, db)
        full = [item for item in items if self._kind(item)[0] == "full"]
        if not full:
            return None, None
        current = self.current_render_input_fingerprint(project)
        names = self._download_names(project, items)
        settings = self.visual_settings(project)
        fallback = (None, None)
        for item in full:
            view = self.video_item(
                project, item.path, current_fingerprint=current,
                candidate=item, download_filename=names[item.path], visual_settings=settings,
            )
            if view["is_current"]:
                return item.path, view
            if not view["is_invalid"] and fallback[0] is None:
                fallback = (item.path, view)
        return fallback

    def final_video_status(self, db: Session, project_id: str) -> dict[str, Any]:
        project = self.get_project(db, project_id)
        _, item = self._final_video(db, project)
        return {
            "success": True,
            "exists": item is not None,
            "video_url": f"/api/projects/{project_id}/video" if item and item["is_current"] else None,
            "size": item["size"] if item else 0,
            "updated_at": item["created_at"] if item else None,
            "stale": item["is_stale"] if item else False,
            "status": item["artifact_state"] if item else "missing",
            "video": item,
            # Legacy response fields are no longer used to guess provenance.
            "latest_input_updated_at": None,
            "latest_input_path": None,
        }

    def final_video_download(self, db: Session, project_id: str) -> Path:
        project = self.get_project(db, project_id)
        path, item = self._final_video(db, project)
        if not path or not item:
            raise VideoRenderError(404, "最终视频尚未渲染生成")
        if not item["is_current"]:
            raise VideoRenderError(409, "没有与当前项目匹配的成片，请重新渲染或按文件名下载历史版本。")
        return path
