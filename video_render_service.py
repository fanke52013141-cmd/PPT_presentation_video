"""Persistent video render orchestration.

The coordinator owns task state and stage transitions. Remotion subprocesses,
MP4 filesystem operations, and SQLite job persistence live in dedicated
components.
"""

from __future__ import annotations

from digital_human_contracts import DEFAULT_CIRCLE

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace as dataclass_replace
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import threading
import time
import uuid
import generation_control
from typing import Any, Callable

from sqlalchemy.orm import Session

from artifact_fingerprint import sha256_file, sha256_json
from database import LocalJob, Project, utc_now_naive
import invalidation_service
from pipeline_lifecycle import project_artifact_lock
from remotion_runner import RemotionRunner, RenderProgress
from render_frame_plan import RENDER_FPS
from scripts.media_tools import resolve_media_tool
from tts_artifacts import confirmation_status as tts_confirmation_status
from video_artifact_service import VideoArtifactService
from video_contracts import VideoRenderConfig, VideoRenderError
from video_job_store import (
    ACTIVE_JOB_STATUSES,
    VIDEO_RENDER_JOB_TYPE,
    VideoJobPersistenceError,
    VideoJobStore,
)
from visual_provenance import validate_visual_provenance_set
from account_context import get_current_account_id, reset_current_account_id, set_current_account_id


logger = logging.getLogger("PPTStudio.VideoRender")

RENDER_STAGE_LABELS = {
    "validating": "校验项目状态",
    "building_reveal": "构建 Reveal 资源",
    "binding_timeline": "绑定语音时间轴",
    "building_props": "准备画面和音频",
    "building_bundle": "准备视频渲染组件",
    "rendering": "Remotion 渲染中",
    "digital_human": "合成数字人讲解窗口",
    "validating_color": "校验视频颜色",
    "finalizing": "写入元数据",
    "interrupted": "任务已中断",
}

RENDER_STAGE_PROGRESS = {
    "validating": 5,
    "building_reveal": 15,
    "binding_timeline": 28,
    "building_props": 40,
    "building_bundle": 46,
    "rendering": 52,
    "digital_human": 92,
    "validating_color": 88,
    "finalizing": 96,
}

RENDER_HEARTBEAT_SECONDS = 10.0
RENDER_SUBMISSION_SCHEMA_VERSION = 2
RENDER_OUTPUT_FPS = RENDER_FPS
RENDER_OUTPUT_CODEC = "h264"


class DigitalHumanCompositeError(RuntimeError):
    """A presenter was requested, but the MP4 could not be composited."""


@dataclass(frozen=True)
class VideoRenderDependencies:
    session_factory: Callable[[], Session]
    artifact_service: VideoArtifactService
    remotion_runner: RemotionRunner
    config: VideoRenderConfig
    # Global cross-project render concurrency.  Extra submissions stay queued
    # as persistent "queued" jobs until a worker slot frees up.
    max_concurrent_renders: int = 1


class VideoRenderService:
    """Coordinates validation, jobs, rendering, and artifact publication."""

    def __init__(self, dependencies: VideoRenderDependencies) -> None:
        self.dependencies = dependencies
        self.artifacts = dependencies.artifact_service
        self.runner = dependencies.remotion_runner
        self.job_store = VideoJobStore(dependencies.session_factory)
        self._tasks: dict[str, dict[str, Any]] = {}
        self._tasks_lock = threading.Lock()
        self._terminal_backlog: dict[str, tuple[str, str, dict[str, Any]]] = {}
        self._project_locks: dict[str, threading.Lock] = {}
        self._project_locks_guard = threading.Lock()
        # Bounded global worker pool: the project lock keeps one task per
        # project, while this pool caps how many projects render at once.
        self._render_executor = ThreadPoolExecutor(
            max_workers=max(1, int(dependencies.max_concurrent_renders)),
            thread_name_prefix="video-render",
        )

    @property
    def config(self) -> VideoRenderConfig:
        return self.dependencies.config

    def recover_jobs(self) -> int:
        return self.job_store.interrupt_orphaned(
            "应用上次运行时退出，视频渲染已中断；请重新生成。",
            queued_message="应用在任务开始前退出，排队中的渲染任务已取消；请重新提交渲染。",
        )

    def get_project(self, db: Session, project_id: str) -> Project:
        return self.artifacts.get_project(db, project_id)

    # Compatibility facade: callers and routes keep one stable service surface.
    def validated_run_dir(self, project: Project) -> Path:
        return self.artifacts.validated_run_dir(project)

    def project_video_dir(self, project: Project) -> Path:
        return self.artifacts.project_video_dir(project)

    def project_video_file(
        self,
        project: Project,
        filename: str,
    ) -> Path:
        return self.artifacts.project_video_file(project, filename)

    def project_legacy_video_file(self, project: Project) -> Path:
        return self.artifacts.project_legacy_video_file(project)

    @staticmethod
    def video_metadata_path(path: str | Path) -> Path:
        return VideoArtifactService.video_metadata_path(path)

    def read_video_metadata(
        self,
        path: str | Path,
    ) -> dict[str, Any]:
        return self.artifacts.read_video_metadata(path)

    def current_render_input_fingerprint(
        self,
        project: Project,
    ) -> dict[str, Any]:
        return self.artifacts.current_render_input_fingerprint(project)

    def video_item(
        self,
        project: Project,
        path: str | Path,
        label: str | None = None,
        current_fingerprint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.artifacts.video_item(
            project,
            path,
            label,
            current_fingerprint,
        )

    def list_video_items(self, project: Project, db: Session | None = None) -> list[dict[str, Any]]:
        return self.artifacts.list_video_items(project, db)

    def validate_submission(self, project: Project, *, preview: bool = False) -> None:
        """Read-only preconditions shared by submission and workflow inspection."""
        slide_ids = self._read_contract_slide_ids(project.run_dir)
        provenance_errors = validate_visual_provenance_set(
            project.run_dir,
            slide_ids,
        )
        if provenance_errors:
            details = ", ".join(
                f"{item['slide_id']}({item['reason']})"
                for item in provenance_errors
            )
            raise VideoRenderError(
                409,
                "图片来源校验未通过，请返回图片步骤处理：" + details,
            )
        audio_confirmation = tts_confirmation_status(
            project.run_dir,
            slide_ids,
        )
        if not audio_confirmation.get("confirmed"):
            if audio_confirmation.get("reason") == "legacy_confirmation":
                raise VideoRenderError(
                    400,
                    "音频文件仍在，但旧版确认记录已失效。请回到“旁白与音频”试听并重新确认；无需重新合成音频。",
                )
            if audio_confirmation.get("reason") == "config_changed":
                raise VideoRenderError(
                    400,
                    "语音合成配置已在确认音频后发生变更，请回到“旁白与音频”重新生成并确认音频后再渲染。",
                )
            raise VideoRenderError(
                400,
                "请先在“旁白与音频”步骤试听并确认音频，再开始视频渲染。",
            )
        if not preview:
            self._validate_annotation_readiness(project, slide_ids)
            self._validate_presenter_readiness(project)

    @staticmethod
    def _validate_annotation_readiness(project: Project, slide_ids: list[str]) -> None:
        """Shared, read-only gate before enqueue, reuse and worker startup."""
        from annotation_readiness import project_annotation_readiness
        from annotation_store import AnnotationStoreError
        from project_storage import UnsafeProjectPath

        try:
            result = project_annotation_readiness(project, slide_ids)
        except (AnnotationStoreError, UnsafeProjectPath) as exc:
            raise VideoRenderError(409, "批注数据不可用，请返回勾画标注检查。",
                                   repair_actions=[{"action": "inspect_annotations",
                                                    "capability_id": "annotation.summary.get"}]) from exc
        if result["can_render"]:
            return
        first = result["blocking"][0]
        sid, reason = first["slide_id"], first["reason"]
        advice = {
            "anchor_quote_mismatch": "与当前讲稿不符，请重新选择触发词或手动指定起笔时间",
            "unconfirmed": "尚未确认，请打开本页核对并应用",
            "missing_inputs": "缺少讲稿或图像，请补齐后继续",
            "no_text_layout": "缺少文字布局，请重新识别",
            "auto_pending": "自动勾画尚未完成，请等待或重新继续",
            "auto_not_applied": "尚未应用，请重新确认视频中的勾画",
        }.get(reason, "未完成，请检查或重试这一页")
        actions = [{"action": "review_annotation_anchor" if reason == "anchor_quote_mismatch" else "review_annotation",
                    "capability_id": "annotation.slide.get", "slide_id": sid, "reason": reason},
                   {"action": "inspect_annotations", "capability_id": "annotation.summary.get"}]
        raise VideoRenderError(409, f"页面 {sid} 的批注{advice}。也可选择不使用勾画再导出。", repair_actions=actions)

    def _validate_presenter_readiness(self, project: Project) -> None:
        """Reject an enabled-but-stale presenter before Remotion runs.

        Digital human stays optional: a disabled presenter never blocks render.
        When it is enabled, the same source/audio freshness rules that the
        composition stage enforces are checked here first, so both the Web UI
        and Agent submission paths fail early with a recoverable message instead
        of losing the rendered base video afterwards.
        """
        from digital_human_source_service import presenter_blocking_message, presenter_readiness

        readiness = presenter_readiness(project.run_dir)
        if readiness.get("enabled") and not readiness.get("ready"):
            raise VideoRenderError(
                409,
                presenter_blocking_message(readiness),
                repair_actions=[
                    {"action": "inspect_presenter_readiness", "capability_id": "digital_human.config.get"},
                    {"action": "regenerate_presenter", "capability_id": "digital_human.generate"},
                ],
            )

    def inspect_submission(self, project: Project) -> dict[str, Any]:
        try:
            self.validate_submission(project)
        except VideoRenderError as exc:
            return {"can_submit": False, "blocking": [{"status_code": exc.status_code, "message": str(exc.detail),
                                                       **({"repair_actions": exc.repair_actions} if exc.repair_actions else {})}]}
        return {"can_submit": True, "blocking": []}

    def start_render(
        self,
        db: Session,
        project_id: str,
        *,
        slide_id: str | None = None,
    ) -> dict[str, Any]:
        project = self.get_project(db, project_id)
        normalized_slide_id = str(slide_id or "").strip() or None
        with project_artifact_lock(project.run_dir):
            if normalized_slide_id and normalized_slide_id not in self._read_contract_slide_ids(project.run_dir):
                raise VideoRenderError(404, f"找不到要预览的页面：{normalized_slide_id}")
            if normalized_slide_id:
                self.validate_submission(project, preview=True)
                self._validate_annotation_readiness(project, [normalized_slide_id])
            else:
                self.validate_submission(project)
            submission_key = self._submission_key(project, slide_id=normalized_slide_id)
        kind = "preview" if normalized_slide_id else "full"

        project_lock = self._project_lock(project_id)
        if not project_lock.acquire(blocking=False):
            return self._reuse_active_or_busy(self._active_task(project_id), submission_key)

        handed_to_worker = False
        task_id: str | None = None
        try:
            self._reconcile_terminal_write(project_id)
            prior_submission = self._latest_submission(project_id, submission_key)
            if prior_submission and self._can_reuse_submission(db, project, prior_submission, submission_key):
                return self._submission_reuse_response(prior_submission)

            active = self._active_task(project_id)
            if active:
                return self._reuse_active_or_busy(active, submission_key)

            self._complete_caller_transaction_before_job_create(db, project_id)
            task_id = uuid.uuid4().hex
            submission_attempt = self._next_submission_attempt(prior_submission)
            account_id = getattr(project, "account_id", None) or get_current_account_id()
            payload = {
                "requested_at": datetime.now().isoformat(timespec="seconds"),
                "submission_key": submission_key,
                "submission_attempt": submission_attempt,
                "account_id": account_id,
                "kind": kind,
                "preview_slide_id": normalized_slide_id,
            }
            if prior_submission:
                payload["prior_job_id"] = prior_submission.id
            try:
                self._persist_render_job(project_id, task_id, payload)
            except VideoRenderError:
                # A driver can report an error after the INSERT committed
                # (e.g. refreshing the row). Retire only this exact task id.
                self._write_terminal_safely(project_id, task_id, "interrupted", error="无法启动持久化视频任务")
                raise

            with self._tasks_lock:
                self._tasks[task_id] = {
                    "task_id": task_id,
                    "project_id": project_id,
                    "status": "queued",
                    "stage": "validating",
                    "stage_label": RENDER_STAGE_LABELS["validating"],
                    "started_at": time.time(),
                    "finished_at": None,
                    "elapsed_sec": 0.0,
                    "error": None,
                    "output_filename": None,
                    "submission_key": submission_key,
                    "kind": kind,
                    "preview_slide_id": normalized_slide_id,
                }

            try:
                generation_control.reserve(project_id, 'video', task_id)
                future = self._render_executor.submit(
                    self.run_render_job, project_id, task_id, project_lock,
                    account_id, normalized_slide_id, submission_key,
                )
            except Exception as exc:
                self._write_terminal_safely(
                    project_id, task_id, "interrupted", error="视频任务启动失败，请重试",
                )
                logger.exception("Failed to enqueue video render task for %s", project_id)
                raise VideoRenderError(500, "视频任务启动失败，请重试") from exc

            handed_to_worker = True
            if future is not None:
                # A future cancelled before it starts never enters the worker,
                # so only its cancellation callback can release this lease.
                def finish_cancelled(completed):
                    if completed.cancelled():
                        try:
                            self._write_terminal_safely(project_id, task_id, "cancelled")
                        finally:
                            self._release_render_lease(project_id, task_id, project_lock)

                future.add_done_callback(finish_cancelled)
                try:
                    generation_control.bind_stop_handler(project_id, 'video', task_id, future.cancel)
                except Exception:
                    # The worker already owns the lease. Do not release it or
                    # turn a known successful submission into a failed client request.
                    logger.exception("Could not bind render stop handler for %s", task_id)
        finally:
            if not handed_to_worker:
                if task_id is None:
                    project_lock.release()
                else:
                    self._release_render_lease(project_id, task_id, project_lock)
        return {
            "success": True,
            "task_id": task_id,
            "status": "queued",
            "stage": "validating",
            "stage_label": RENDER_STAGE_LABELS["validating"],
            "elapsed_sec": 0.0,
            "kind": kind,
            "preview_slide_id": normalized_slide_id,
            "message": "渲染已启动，请轮询 render-status 接口",
        }

    def _reuse_active_or_busy(self, active: dict[str, Any] | None, submission_key: str) -> dict[str, Any]:
        if active and active.get("submission_key") == submission_key:
            return self._active_task_response(active)
        raise VideoRenderError(409, "该项目已有不同范围或不同输入的渲染任务，请等当前任务结束后再提交。")

    def _persist_render_job(self, project_id: str, task_id: str, payload: dict[str, Any]) -> None:
        try:
            self.job_store.create(
                project_id, job_id=task_id, stage="validating", payload=payload,
                submission_key=payload["submission_key"],
                submission_attempt=payload["submission_attempt"],
            )
        except VideoJobPersistenceError as exc:
            logger.error(
                "Video render job persistence failed project_id=%s "
                "category=%s exception_type=%s attempts=%s retryable=%s",
                project_id, exc.category, exc.exception_type, exc.attempt_count, exc.retryable,
            )
            raise VideoRenderError(500, exc.public_message) from exc
        except Exception as exc:
            logger.error(
                "Video render job persistence failed project_id=%s "
                "category=unclassified_persistence_failure exception_type=%s attempts=1 retryable=False",
                project_id, type(exc).__name__,
            )
            raise VideoRenderError(500, "无法创建持久化视频任务，请重试。") from exc

    @staticmethod
    def _release_render_lease(project_id: str, task_id: str, lock: threading.Lock | None) -> None:
        try:
            generation_control.finish(project_id, 'video', task_id)
        except Exception:
            logger.exception("Render generation-control cleanup failed for %s", task_id)
        finally:
            if lock is not None:
                lock.release()

    def _write_terminal_safely(self, project_id: str, task_id: str, status: str, **fields: Any) -> None:
        try:
            self._set_task_status(task_id, status, **fields)
        except Exception:
            # The in-memory task is terminal already. Keep the exact deferred
            # write so a later submit will not reuse an orphaned durable row.
            logger.exception("Could not store terminal render status for %s", task_id)
            with self._tasks_lock:
                self._terminal_backlog[project_id] = (task_id, status, fields)

    def _reconcile_terminal_write(self, project_id: str) -> None:
        with self._tasks_lock:
            pending = self._terminal_backlog.get(project_id)
        if pending is None:
            return
        task_id, status, fields = pending
        try:
            self._set_task_status(task_id, status, **fields)
        except Exception as exc:
            raise VideoRenderError(503, "上一任务的结束状态尚未写入本地数据库，请稍后重试。") from exc
        with self._tasks_lock:
            self._terminal_backlog.pop(project_id, None)

    def _submission_key(self, project: Project, *, slide_id: str | None = None) -> str:
        """Hash the complete render input without persisting sensitive data.

        The artifact fingerprint already covers the ordered Slide assets,
        confirmed audio, visual settings, effective masks, and pipeline version.
        Only its digest is used here.  The small explicit render config section
        covers service-level output-affecting values that are not files.
        """
        fingerprint = self.current_render_input_fingerprint(project)
        # ``scene.json``, ``animation_timeline.json``, and
        # ``remotion_props.json`` are generated during a render.  Including
        # them would make the exact same submission appear new immediately
        # after its first successful render.  Keep only the source artifacts
        # that are already confirmed before a worker begins.
        components = fingerprint.get("components")
        if isinstance(components, dict):
            stable_components = {
                str(path): value
                for path, value in components.items()
                if str(path) != "remotion_props.json"
                and not str(path).endswith("/scene.json")
                and not str(path).endswith("/animation_timeline.json")
            }
            fingerprint_digest = sha256_json(
                {
                    "schema_version": fingerprint.get("schema_version"),
                    "pipeline_version": fingerprint.get("pipeline_version"),
                    "slide_ids": fingerprint.get("slide_ids"),
                    "visual_settings": fingerprint.get("visual_settings"),
                    "components": stable_components,
                }
            )
        else:
            # Test and extension callers that only provide a digest retain a
            # stable key without exposing the full input payload.
            fingerprint_digest = str(fingerprint.get("digest") or "")
            if not fingerprint_digest:
                fingerprint_digest = sha256_json(fingerprint)
        return sha256_json(
            {
                "schema_version": RENDER_SUBMISSION_SCHEMA_VERSION,
                "project_id": project.id,
                "render_input_digest": fingerprint_digest,
                "render_config": {
                    "pipeline_version": self.config.pipeline_version,
                    "reveal_visual_lead_sec": (
                        self.config.reveal_visual_lead_sec
                    ),
                    "canvas_profile": str(
                        getattr(project, "canvas_profile", "landscape_16_9")
                        or "landscape_16_9"
                    ),
                    "fps": RENDER_OUTPUT_FPS,
                    "codec": RENDER_OUTPUT_CODEC,
                    **({"slide_id": slide_id} if slide_id else {}),
                },
            }
        )

    def _latest_submission(
        self,
        project_id: str,
        submission_key: str,
    ) -> LocalJob | None:
        lookup = getattr(self.job_store, "latest_for_submission", None)
        return lookup(project_id, submission_key) if callable(lookup) else None

    def _can_reuse_submission(
        self, db: Session, project: Project, job: LocalJob, submission_key: str,
    ) -> bool:
        payload = job.get_payload()
        if payload.get("submission_key") != submission_key:
            return False
        if job.status in ACTIVE_JOB_STATUSES:
            return True
        if job.status != "succeeded" or not job.result_artifact_id:
            return False
        filename = str(payload.get("output_filename") or "").strip()
        if not filename:
            return False
        try:
            candidate = self.artifacts.published_video(db, project, filename, artifact_id=job.result_artifact_id)
            if candidate is None:
                return False
            metadata = candidate.metadata
            record_metadata = candidate.record.get_metadata()
            expected_hash = record_metadata.get("output_sha256") if isinstance(record_metadata, dict) else None
            return bool(
                metadata.get("submission_key") == submission_key
                and metadata.get("kind") == payload.get("kind")
                and metadata.get("preview_slide_id") == payload.get("preview_slide_id")
                and expected_hash and expected_hash == metadata.get("output_sha256")
                and sha256_file(candidate.path) == expected_hash
            )
        except (OSError, VideoRenderError):
            return False

    @staticmethod
    def _next_submission_attempt(job: LocalJob | None) -> int:
        if job is None:
            return 0
        payload = job.get_payload()
        try:
            prior_attempt = int(payload.get("submission_attempt", 0))
        except (TypeError, ValueError):
            prior_attempt = 0
        return max(0, prior_attempt) + 1

    def _submission_reuse_response(
        self,
        job: LocalJob,
    ) -> dict[str, Any]:
        task = self._attach_queue_ahead(
            job,
            self._persistent_job_to_task(job),
        )
        if job.status in ACTIVE_JOB_STATUSES:
            return self._active_task_response(task)
        return {
            "success": True,
            "task_id": task["task_id"],
            "status": task["status"],
            "stage": task["stage"],
            "stage_label": RENDER_STAGE_LABELS.get(
                task.get("stage") or "",
                "",
            ),
            "elapsed_sec": task["elapsed_sec"],
            "kind": task["kind"],
            "preview_slide_id": task["preview_slide_id"],
            "message": "当前输入已有可用视频，无需重复渲染。",
        }

    @staticmethod
    def _complete_caller_transaction_before_job_create(
        db: Session,
        project_id: str,
    ) -> None:
        """End a caller-owned transaction before the job store opens its own.

        One-click passes a long-lived session through all earlier stages.  The
        persistent render-job insertion deliberately uses a separate session,
        so leaving an earlier write transaction open can deadlock SQLite's
        single writer.  Commit even read-only sessions to close their current
        transaction boundary; on failure immediately roll it back.
        """
        try:
            db.commit()
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                # The original transaction-finalization failure is the useful
                # diagnostic; never replace it with a rollback failure.
                pass
            logger.error(
                "Video render caller transaction finalization failed "
                "project_id=%s category=%s exception_type=%s "
                "attempts=%s retryable=%s",
                project_id,
                "caller_transaction_finalize_failed",
                type(exc).__name__,
                1,
                False,
            )
            raise VideoRenderError(
                500,
                "无法准备持久化视频任务，请重试。",
            ) from exc

    def render_status(
        self,
        db: Session,
        project_id: str,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        project = self.get_project(db, project_id)
        task: dict[str, Any] | None = None
        with self._tasks_lock:
            if task_id:
                task = self._tasks.get(task_id)
                if (
                    task is not None
                    and task["project_id"] != project_id
                ):
                    task = None
            else:
                candidates = [
                    value
                    for value in self._tasks.values()
                    if value["project_id"] == project_id
                ]
                if candidates:
                    task = max(
                        candidates,
                        key=lambda value: value["started_at"],
                    )
            if task is not None:
                task = dict(task)
        if task is not None and task.get("status") in {"queued", "rendering"}:
            # 持久任务是最终状态来源：worker 崩溃、启动恢复或任何路径写
            # 出终态后，内存里的活跃快照（queued/rendering）不得盖过
            # 数据库的终态；反之持久 running 只补充细节，不回盖内存。
            persistent_active = self.job_store.get(
                task["task_id"],
                project_id=project_id,
            )
            if (
                persistent_active is not None
                and persistent_active.status in {"succeeded", "failed", "interrupted", "cancelled"}
            ):
                task = self._persistent_job_to_task(persistent_active)
            elif persistent_active is not None and task["status"] == "queued":
                task = self._attach_queue_ahead(persistent_active, task)
        if task is None:
            persistent = (
                self.job_store.get(
                    task_id,
                    project_id=project_id,
                )
                if task_id
                else self.job_store.latest(project_id)
            )
            if persistent:
                task = self._attach_queue_ahead(persistent, self._persistent_job_to_task(persistent))
        if task is None:
            return {
                "success": True,
                "status": "idle",
                "task_id": None,
                "stage": None,
                "stage_label": "",
                "elapsed_sec": 0.0,
                "error": None,
                "video": None,
                "videos": self.list_video_items(project, db),
                "kind": None,
                "preview_slide_id": None,
                "result_artifact_id": None,
            }

        elapsed = (
            round(time.time() - task["started_at"], 1)
            if task["status"] == "rendering"
            else task.get("elapsed_sec", 0.0)
        )
        # Resolve the exact publication from the same snapshot as the history.
        # This avoids scanning and hashing every slide twice for a successful job.
        videos = self.list_video_items(project, db)
        video = None
        artifact_id = task.get("result_artifact_id")
        output_filename = task.get("output_filename")
        if task["status"] == "success" and output_filename:
            video = next((item for item in videos if (
                item["filename"] == output_filename
                and (not artifact_id or item.get("artifact_id") == artifact_id)
            )), None)
        return {
            "success": True,
            "task_id": task["task_id"],
            "status": task["status"],
            "stage": task.get("stage"),
            **self._progress_fields(task),
            "started_at": task["started_at"],
            "finished_at": task.get("finished_at"),
            "elapsed_sec": elapsed,
            "queue_ahead": task.get("queue_ahead"),
            "error": task.get("error"),
            "video": video,
            "videos": videos,
            "kind": task.get("kind") or "full",
            "preview_slide_id": task.get("preview_slide_id"),
            "result_artifact_id": artifact_id,
        }

    def run_render_job(
        self,
        project_id: str,
        task_id: str,
        render_lock: threading.Lock | None = None,
        account_id: str = "default",
        slide_id: str | None = None,
        submission_key: str | None = None,
    ) -> None:
        """Run one task; initialization and cleanup share the same lease."""
        account_context_token = None
        db = None
        try:
            account_context_token = set_current_account_id(account_id)
            self._set_task_status(task_id, "rendering")
            db = self.dependencies.session_factory()
            project = (
                db.query(Project)
                .filter(Project.id == project_id, Project.account_id == get_current_account_id())
                .first()
            )
            if not project:
                raise VideoRenderError(404, "项目不存在")
            with self._render_heartbeat(task_id):
                self._render_and_publish(db, project, task_id, slide_id, submission_key)
        except generation_control.GenerationStopped:
            self._rollback_failed_render(db, task_id)
            self._write_terminal_safely(project_id, task_id, "cancelled")
        except Exception as exc:
            self._rollback_failed_render(db, task_id)
            logger.exception("Async render failed for project %s", project_id)
            self._write_terminal_safely(project_id, task_id, "error", error=str(exc))
        finally:
            try:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        logger.exception("Render session cleanup failed for %s", task_id)
            finally:
                try:
                    if account_context_token is not None:
                        reset_current_account_id(account_context_token)
                finally:
                    self._release_render_lease(project_id, task_id, render_lock)

    @staticmethod
    def _rollback_failed_render(db: Session | None, task_id: str) -> None:
        if db is not None:
            try:
                db.rollback()
            except Exception:
                logger.exception("Render transaction rollback failed for %s", task_id)

    def _render_and_publish(
        self, db: Session, project: Project, task_id: str,
        slide_id: str | None, submission_key: str | None,
    ) -> None:
        from project_impact_service import resolve_impacts, snapshot_impacts

        project_id = project.id
        with project_artifact_lock(project.run_dir):
            generation_control.checkpoint(project_id, "video")
            submission_at_start = self._submission_key(project, slide_id=slide_id)
            if submission_key and submission_key != submission_at_start:
                raise VideoRenderError(409, "渲染排队期间项目输入已变化，请检查并重新提交。")
            if submission_key:
                # Validate again: approvals can be withdrawn without changing
                # a source file, while the worker waits for its global slot.
                if slide_id:
                    self.validate_submission(project, preview=True)
                    self._validate_annotation_readiness(project, [slide_id])
                else:
                    self.validate_submission(project)
            output_impacts = snapshot_impacts(project.run_dir, affected=("output",))
            original_changes = {(item["id"], item["generation"]) for item in output_impacts}

        with self.artifacts.staging_directory(project) as staging:
            render_started = time.time()
            run_kwargs = {
                "output_dir": staging,
                "set_stage": lambda stage: self._controlled_stage(project_id, task_id, stage),
            }
            if slide_id:
                run_kwargs["slide_id"] = slide_id
            result = self.runner.run(project, **run_kwargs)
            render_elapsed = round(time.time() - render_started, 1)
            composite_started = time.time()
            if slide_id:
                dh_composited = False
            else:
                result, dh_composited = self._apply_digital_human_composite(project, result, task_id)
            composite_elapsed = round(time.time() - composite_started, 1)
            cover = None if slide_id else self._export_video_cover_png(project, result.output_path)
            self._controlled_stage(project_id, task_id, "finalizing")
            run_dir = project.run_dir
            with project_artifact_lock(run_dir):
                if submission_key:
                    db.rollback()  # End the render-start read transaction before checking current inputs.
                    db.refresh(project)
                pending = snapshot_impacts(project.run_dir, affected=("output",))
                new_changes = any((item["id"], item["generation"]) not in original_changes for item in pending)
                if new_changes or self._submission_key(project, slide_id=slide_id) != submission_at_start:
                    raise VideoRenderError(409, "渲染期间项目输入已变化；旧成品保留，请检查修改后重新生成。")
                if submission_key:
                    self._validate_annotation_readiness(
                        project, [slide_id] if slide_id else self._read_contract_slide_ids(project.run_dir))
                generation_control.checkpoint(project_id, "video")
                render_fingerprint = self.current_render_input_fingerprint(project)
                visual_settings = self.artifacts.visual_settings(project)
                render_completed_at = utc_now_naive()
                project_created_at = getattr(project, "created_at", None)
                elapsed = None
                if isinstance(project_created_at, datetime):
                    elapsed = max(0, round((render_completed_at - project_created_at).total_seconds()))
                metadata = {
                    "rendered_at": render_completed_at.isoformat(timespec="seconds"),
                    "project_total_elapsed_sec": elapsed,
                    "reveal_pipeline_version": self.config.pipeline_version,
                    "video_background": visual_settings["video_background"],
                    "subtitle_style": visual_settings["subtitle_style"],
                    "manifest": "reveal_manifest.json",
                    "input_fingerprint": render_fingerprint,
                    "submission_key": submission_at_start,
                    "kind": "preview" if slide_id else "full",
                    "preview_slide_id": slide_id,
                    "color_standard": "bt709_tv_yuv420p",
                    "color_validation": result.color_validation,
                    "digital_human_composite": dh_composited,
                    "cover_filename": cover,
                    "timing_sec": {
                        "remotion_render": render_elapsed,
                        "digital_human_composite": composite_elapsed,
                    },
                }
                with self.artifacts.record_rendered_video(
                    db, project, result.output_path, result.output_filename,
                    render_metadata=metadata, render_fingerprint=render_fingerprint,
                ) as (artifact, target):
                    if not slide_id:
                        invalidation_service.complete_stage(project, 8)
                    artifact_id = artifact.id
                    self.job_store.mark_published(
                        db, project_id, task_id, artifact_id=artifact_id, filename=target.name,
                    )
                    db.commit()

                # Job success and the artifact are now committed together.
                # Never make success depend on listing unrelated historical files.
                self._cache_task_status(
                    task_id, "success", output_filename=target.name, result_artifact_id=artifact_id,
                )
                if not slide_id:
                    try:
                        resolve_impacts(project.run_dir, affected=("output",), snapshot=output_impacts)
                    except Exception:
                        logger.exception("Video was published but review reminders could not be cleared")
            logger.info(
                "[render-time] project=%s scope=%s remotion=%ss presenter=%ss",
                project_id, slide_id or "all", render_elapsed, composite_elapsed,
            )

    def _export_video_cover_png(
        self,
        project: Project,
        video_path: Path,
    ) -> str | None:
        """Export a crisp cover PNG (<video_stem>.cover.png) alongside the rendered MP4.

        Prefers the first slide's crisp visual_draft.png; falls back to extracting a
        frame from the rendered MP4 via FFmpeg. Best-effort, never fails a render.
        """
        import shutil

        cover_path = video_path.with_suffix(".cover.png")
        try:
            slide_ids = self._read_contract_slide_ids(project.run_dir)
            if slide_ids:
                first_draft = Path(project.run_dir) / "slides" / slide_ids[0] / "visual_draft.png"
                if first_draft.is_file() and first_draft.stat().st_size > 1024:
                    shutil.copy2(first_draft, cover_path)
                    return cover_path.name
            ffmpeg = resolve_media_tool("ffmpeg", self.config.repo_root)
            if ffmpeg and video_path.is_file():
                res = self.runner.dependencies.run_subprocess_bounded(
                    [
                        ffmpeg,
                        "-y",
                        "-ss",
                        "1.0",
                        "-i",
                        str(video_path),
                        "-frames:v",
                        "1",
                        str(cover_path),
                    ],
                    timeout_sec=30,
                    capture_output=True,
                )
                if res.returncode == 0 and cover_path.is_file() and cover_path.stat().st_size > 1024:
                    return cover_path.name
        except Exception:
            logger.debug("Auto cover export skipped for %s", video_path.name, exc_info=True)
        return None

    def _apply_digital_human_composite(
        self,
        project: Project,
        result: Any,
        task_id: str,
    ) -> tuple[Any, bool]:
        """Remotion 渲染完成后，若启用了数字人讲解，
        把数字人视频窗口合成到渲染出的整段视频上。

        支持两种数字人源视频：
          - 上传模式（mode=upload）：使用已上传的整段讲解视频 digi_upload.mp4；
          - 实拍对口型（mode=latentsync）：使用已经发布的整段讲师视频 digi_full.mp4。

        上传模式直接调用本机 FFmpeg 合成，不依赖 9001 推理服务。只要数字人
        已启用，源视频、FFmpeg 或合成结果任一不可用都必须使任务失败；绝不能把
        未合成的普通 MP4 伪装成数字人成片。

        返回 (result, composited)：composited=True 时 result.color_validation
        已经是合成后成片的重新校验结果（审查 M-07）。
        """
        from digital_human_contracts import InvalidPresenterConfig, load_config

        composite_out = result.output_path.with_name(result.output_path.stem + "_dh.mp4")
        try:
            cfg = load_config(project.run_dir, strict=True)
        except InvalidPresenterConfig as exc:
            self._discard_unpublished_digital_human_outputs(result.output_path, composite_out)
            raise DigitalHumanCompositeError(str(exc)) from exc
        if not cfg.get("enabled"):
            return result, False
        mode = cfg["mode"]
        digi_dir = Path(project.run_dir) / "planning" / "digital_human"
        upload_video = digi_dir / "digi_upload.mp4"
        full_video = digi_dir / "digi_full.mp4"
        digi = upload_video if mode == "upload" else full_video
        if mode == "latentsync":
            from digital_human_source_service import presenter_source_stale, presenter_audio_stale
            entry = (cfg.get("slides") or {}).get("full") or {}
            if (presenter_source_stale(project.run_dir, cfg, entry)
                    or presenter_audio_stale(project.run_dir, entry, "full")):
                self._discard_unpublished_digital_human_outputs(result.output_path, composite_out)
                raise DigitalHumanCompositeError("实拍讲师底片、口型档位或旁白已变化，请返回第 7 步重新生成讲师视频")
        if not digi.is_file() or digi.stat().st_size <= 0:
            if mode == "upload":
                message = (
                    "已启用数字人讲解，但未找到上传的视频；"
                    "请返回“数字人讲解”重新上传后再生成。"
                )
            else:
                message = (
                    "已启用数字人讲解，但生成的数字人视频尚未就绪；"
                    "请先完成生成，并确认数字人服务（9001）可用后再生成 MP4。"
                )
            self._discard_unpublished_digital_human_outputs(
                result.output_path,
                composite_out,
            )
            raise DigitalHumanCompositeError(message)

        self._set_task_stage(task_id, "digital_human")
        circle = (
            cfg.get("circle")
            if isinstance(cfg.get("circle"), dict)
            else dict(DEFAULT_CIRCLE)
        )
        video = (
            cfg.get("video")
            if isinstance(cfg.get("video"), dict)
            else {"ox": 0.5, "oy": 0.5, "zoom": 1.0}
        )
        shape = str(cfg.get("shape") or "circle")
        border = (
            cfg.get("border")
            if isinstance(cfg.get("border"), dict)
            else None
        )
        position = (
            cfg.get("position")
            if isinstance(cfg.get("position"), dict)
            else None
        )

        if composite_out.exists():
            try:
                composite_out.unlink()
            except OSError as exc:
                self._discard_unpublished_digital_human_outputs(
                    result.output_path,
                    composite_out,
                )
                raise DigitalHumanCompositeError(
                    "无法准备数字人讲解合成文件，请关闭占用该视频的程序后重试。"
                ) from exc
        try:
            self._ensure_local_digital_human_ffmpeg()
            # digital_human_service 的合成函数本身不启动 9001，也不会加载推理
            # 模型；它只复用成熟的 FFmpeg 合成实现。
            from digital_human_service import composite_circle

            composite_circle(
                digi_video=digi,
                base_video=result.output_path,
                output=composite_out,
                circle=circle,
                video=video,
                shape=shape,
                border=border,
                position=position,
                start_sec=cfg.get("upload_start_sec", 0) if mode == "upload" else 0,
                short_video_policy=cfg.get("upload_short_video_policy", "reject") if mode == "upload" else "hold",
                matting_mode=cfg.get("matting_mode", "auto"),
                matting_color=cfg.get("matting_color", "auto"),
                matting_similarity=cfg.get("matting_similarity", 0.15),
                matting_blend=cfg.get("matting_blend", 0.08),
            )
        except Exception as exc:
            logger.exception(
                "[digital-human] composite failed for %s",
                project.id,
            )
            self._discard_unpublished_digital_human_outputs(
                result.output_path,
                composite_out,
            )
            from digital_human_service import PresenterTimingError
            if isinstance(exc, PresenterTimingError):
                raise DigitalHumanCompositeError(str(exc)) from exc
            raise DigitalHumanCompositeError(
                "数字人讲解合成失败，请检查上传视频格式和 FFmpeg 组件后重试。"
            ) from exc

        if not composite_out.is_file() or composite_out.stat().st_size <= 0:
            self._discard_unpublished_digital_human_outputs(
                result.output_path,
                composite_out,
            )
            raise DigitalHumanCompositeError(
                "数字人讲解合成未生成有效视频，请检查上传视频后重试。"
            )
        # 用合成视频替换原渲染视频，保持文件名不变（下游产物逻辑无需改动）
        try:
            os.replace(composite_out, result.output_path)
        except OSError as exc:
            logger.warning(
                "[digital-human] composite file replace failed for %s: %s",
                project.id,
                exc,
            )
            self._discard_unpublished_digital_human_outputs(
                result.output_path,
                composite_out,
            )
            raise DigitalHumanCompositeError(
                "数字人讲解合成文件无法写入，请关闭占用该视频的程序后重试。"
            ) from exc
        # 合成后的成片必须重新过 bt709 颜色门禁（审查 M-07）：
        # sidecar 的颜色声明必须描述最终交付文件，而非被替换前的渲染产物。
        # 校验失败会删除成片并抛错 → 整个渲染任务按失败处理，绝不输出颜色失实文件。
        fresh_validation = self.runner._validate_render_color(
            project,
            result.output_path,
            set_stage=lambda stage: self._set_task_stage(task_id, stage),
        )
        logger.info(
            "[digital-human] composite success for %s: %s",
            project.id,
            result.output_path,
        )
        return dataclass_replace(result, color_validation=fresh_validation), True

    def _ensure_local_digital_human_ffmpeg(self) -> None:
        """Expose the application's resolved FFmpeg binary to the local compositor."""
        ffmpeg = resolve_media_tool(
            "ffmpeg",
            repo_root=self.config.repo_root,
        )
        ffprobe = resolve_media_tool(
            "ffprobe",
            repo_root=self.config.repo_root,
        )
        if not ffmpeg or not ffprobe:
            raise RuntimeError("FFmpeg 或 FFprobe 不可用")
        current_path = os.environ.get("PATH", "")
        existing_dirs = current_path.split(os.pathsep)
        required_dirs = [
            str(Path(ffmpeg).parent),
            str(Path(ffprobe).parent),
        ]
        new_dirs = [
            directory
            for directory in required_dirs
            if directory not in existing_dirs
        ]
        if new_dirs:
            os.environ["PATH"] = os.pathsep.join(new_dirs + existing_dirs)

    @staticmethod
    def _discard_unpublished_digital_human_outputs(
        base_output: Path,
        composite_output: Path,
    ) -> None:
        """Remove a failed render before it can appear as a normal MP4 artifact."""
        for path in (composite_output, base_output):
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                logger.warning(
                    "Could not remove failed digital-human render output %s",
                    path,
                    exc_info=True,
                )

    def list_videos(
        self,
        db: Session,
        project_id: str,
    ) -> dict[str, Any]:
        return self.artifacts.list_videos(db, project_id)

    def video_download(
        self,
        db: Session,
        project_id: str,
        filename: str,
    ) -> Path:
        return self.artifacts.video_download(
            db,
            project_id,
            filename,
        )

    def video_download_filename(
        self,
        db: Session,
        project_id: str,
        filename: str,
    ) -> str:
        return self.artifacts.video_download_filename(
            db,
            project_id,
            filename,
        )

    def create_speed_adjusted_video(
        self,
        db: Session,
        project_id: str,
        filename: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self.artifacts.create_speed_adjusted_video(
            db,
            project_id,
            filename,
            payload,
        )

    def delete_video(
        self,
        db: Session,
        project_id: str,
        filename: str,
    ) -> dict[str, Any]:
        return self.artifacts.delete_video(
            db,
            project_id,
            filename,
        )

    def final_video_status(
        self,
        db: Session,
        project_id: str,
    ) -> dict[str, Any]:
        return self.artifacts.final_video_status(db, project_id)

    def final_video_download(
        self,
        db: Session,
        project_id: str,
    ) -> Path:
        return self.artifacts.final_video_download(db, project_id)

    def _attach_queue_ahead(
        self,
        job: LocalJob,
        task: dict[str, Any],
    ) -> dict[str, Any]:
        """Attach the cross-project queue position for a queued job.

        The count is advisory: zero means the job is next in line.  A lookup
        failure degrades to ``None`` instead of failing the status response.
        """
        if job.status != "queued":
            return task
        try:
            task["queue_ahead"] = self.job_store.count_queued_ahead(
                VIDEO_RENDER_JOB_TYPE,
                before_created_at=job.created_at,
            )
        except Exception:
            logger.warning(
                "Queue position lookup failed for job %s",
                job.id,
                exc_info=True,
            )
            task["queue_ahead"] = None
        return task

    def _project_lock(self, project_id: str) -> threading.Lock:
        with self._project_locks_guard:
            lock = self._project_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._project_locks[project_id] = lock
            return lock

    def _active_task(
        self,
        project_id: str,
    ) -> dict[str, Any] | None:
        with self._tasks_lock:
            for task in self._tasks.values():
                if (
                    task["project_id"] == project_id
                    and task.get("status") in ("rendering", "queued")
                ):
                    return task
        persistent = self.job_store.active(project_id)
        if not persistent:
            return None
        task = self._persistent_job_to_task(persistent)
        return self._attach_queue_ahead(persistent, task)

    @staticmethod
    def _active_task_response(
        active: dict[str, Any],
    ) -> dict[str, Any]:
        status = active.get("status") or "rendering"
        queued = status == "queued"
        return {
            "success": True,
            "task_id": active["task_id"],
            "status": status,
            "stage": active.get("stage", "rendering"),
            **VideoRenderService._progress_fields(active),
            "elapsed_sec": (
                0.0
                if queued
                else round(
                    time.time() - active["started_at"],
                    1,
                )
            ),
            "queue_ahead": active.get("queue_ahead"),
            "kind": active.get("kind") or "full",
            "preview_slide_id": active.get("preview_slide_id"),
            "message": (
                "已加入渲染队列，等待前面的任务完成"
                if queued
                else "已有渲染任务进行中"
            ),
        }

    @contextmanager
    def _render_heartbeat(self, task_id: str):
        """Expose service liveness during long subprocesses, not invented frame counts.

        Only real milestones are persisted. A heartbeat is live process state:
        a recovered or interrupted job must not inherit one after restart.
        """
        done = threading.Event()

        def beat() -> None:
            while not done.is_set():
                with self._tasks_lock:
                    task = self._tasks.get(task_id)
                    if task is None or task.get("status") != "rendering":
                        return
                    task["heartbeat_at"] = time.time()
                done.wait(RENDER_HEARTBEAT_SECONDS)

        monitor = threading.Thread(target=beat, name="video-heartbeat", daemon=True)
        monitor.start()
        try:
            yield
        finally:
            done.set()
            monitor.join()

    @staticmethod
    def _progress_fields(task: dict[str, Any]) -> dict[str, Any]:
        active = task.get("status") == "rendering"
        stage = task.get("stage") or ""
        beat = task.get("heartbeat_at") if active else None
        progress = 100 if task.get("status") == "success" else task.get(
            "progress", RENDER_STAGE_PROGRESS.get(stage, 0),
        )
        return {
            "progress": progress,
            "stage_label": (
                task.get("progress_label") if active else None
            ) or RENDER_STAGE_LABELS.get(stage, ""),
            "render_progress": task.get("render_progress") if active else None,
            "heartbeat_at": beat,
            "heartbeat_age_sec": max(0, round(time.time() - beat, 1)) if beat else None,
        }

    def _controlled_stage(
        self, project_id: str, task_id: str, stage: str | RenderProgress,
    ) -> None:
        generation_control.checkpoint(project_id, 'video')
        self._set_task_stage(task_id, stage)

    def _set_task_stage(self, task_id: str, stage: str | RenderProgress) -> None:
        event = stage if isinstance(stage, RenderProgress) else None
        stage_id = "rendering" if event else stage
        progress = event.percent if event else RENDER_STAGE_PROGRESS.get(stage_id, 0)
        detail = {
            "render_progress": asdict(event) if event else None,
            "progress_label": event.label if event else None,
        }
        with self._tasks_lock:
            task = self._tasks.get(task_id)
            if task is not None:
                # A fallback may revisit an earlier stage; progress never moves backwards.
                progress = max(int(task.get("progress") or 0), progress)
                task.update(stage=stage_id, progress=progress, **detail)
                task["elapsed_sec"] = round(time.time() - task["started_at"], 1)
        self.job_store.update(
            task_id, status="running", stage=stage_id, progress=progress,
            payload_updates=detail,
        )

    def _prune_tasks_locked(self) -> None:
        """Bound the in-memory ``_tasks`` dict.

        Task entries are kept so the frontend can show recent render history,
        but success/error entries are never removed today, so long-running
        sessions leak memory. Cap the dict to the newest MAX_TASKS entries,
        always preserving any still-running task.
        """
        max_tasks = 50
        if len(self._tasks) <= max_tasks:
            return
        active_ids = {
            task_id
            for task_id, task in self._tasks.items()
            if task.get("status") in {"queued", "rendering"}
        }
        finished = [
            (task_id, task)
            for task_id, task in self._tasks.items()
            if task_id not in active_ids
        ]
        finished.sort(
            key=lambda item: item[1].get("finished_at") or 0.0,
            reverse=True,
        )
        for task_id, _task in finished[max_tasks - len(active_ids):]:
            self._tasks.pop(task_id, None)

    def _cache_task_status(
        self,
        task_id: str,
        status: str,
        **fields: Any,
    ) -> None:
        with self._tasks_lock:
            task = self._tasks.get(task_id)
            if task is not None:
                task["status"] = status
                task["elapsed_sec"] = round(
                    time.time() - task["started_at"],
                    1,
                )
                if status in {
                    "success",
                    "error",
                    "interrupted",
                    "cancelled",
                }:
                    task["finished_at"] = time.time()
                task.update(fields)
            self._prune_tasks_locked()
    def _set_task_status(self, task_id: str, status: str, **fields: Any) -> None:
        self._cache_task_status(task_id, status, **fields)
        persistent_status = {
            "rendering": "running",
            "success": "succeeded",
            "error": "failed",
            "interrupted": "interrupted",
        }.get(status, status)
        self.job_store.update(
            task_id,
            status=persistent_status,
            stage=(
                "completed"
                if status == "success"
                else "failed"
                if status == "error"
                else None
            ),
            progress=100 if status == "success" else None,
            error=(
                fields.get("error")
                if status in {"error", "interrupted"}
                else None
            ),
            result_artifact_id=fields.get(
                "result_artifact_id"
            ),
            payload_updates=(
                {
                    "output_filename": fields[
                        "output_filename"
                    ]
                }
                if fields.get("output_filename")
                else None
            ),
        )

    @staticmethod
    def _persistent_job_to_task(
        job: LocalJob,
    ) -> dict[str, Any]:
        public_status = {
            "queued": "queued",
            "running": "rendering",
            "succeeded": "success",
            "failed": "error",
            "interrupted": "interrupted",
            "cancelled": "cancelled",
        }.get(job.status, job.status)
        started_at = (
            job.started_at or job.created_at
        ).timestamp()
        finished_at = (
            job.finished_at.timestamp()
            if job.finished_at
            else None
        )
        payload = job.get_payload()
        elapsed = (
            max(
                0.0,
                (
                    job.finished_at
                    - (job.started_at or job.created_at)
                ).total_seconds(),
            )
            if job.finished_at
            else max(0.0, time.time() - started_at)
        )
        return {
            "task_id": job.id,
            "project_id": job.project_id,
            "status": public_status,
            "stage": job.stage,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_sec": round(elapsed, 1),
            "error": job.error,
            "submission_key": payload.get("submission_key"),
            "kind": payload.get("kind") or ("preview" if str(payload.get("output_filename") or "").startswith("preview_") else "full"),
            "preview_slide_id": payload.get("preview_slide_id"),
            "output_filename": (
                str(payload.get("output_filename") or "")
                or None
            ),
            "result_artifact_id": job.result_artifact_id,
            "progress": int(job.progress or 0),
            "render_progress": payload.get("render_progress"),
            "progress_label": payload.get("progress_label"),
        }

    @staticmethod
    def _read_contract_slide_ids(
        run_dir: str | Path,
    ) -> list[str]:
        path = Path(run_dir) / "planning" / "visual_contract.json"
        try:
            payload = json.loads(
                path.read_text(encoding="utf-8-sig")
            )
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(payload, dict):
            return []
        return [
            str(slide.get("slide_id") or "").strip()
            for slide in payload.get("slides", [])
            if (
                isinstance(slide, dict)
                and str(slide.get("slide_id") or "").strip()
            )
        ]


_SERVICE_LOCK = threading.Lock()
_SERVICE: VideoRenderService | None = None


def configure_video_render_service(
    dependencies: VideoRenderDependencies,
    *,
    recover_jobs: bool = True,
) -> VideoRenderService:
    global _SERVICE
    service = VideoRenderService(dependencies)
    with _SERVICE_LOCK:
        _SERVICE = service
    if recover_jobs:
        changed = service.recover_jobs()
        if changed:
            logger.info(
                "Marked %s orphaned video render job(s) as interrupted",
                changed,
            )
    return service


def get_video_render_service() -> VideoRenderService:
    if _SERVICE is None:
        raise RuntimeError(
            "Video render service has not been configured"
        )
    return _SERVICE
