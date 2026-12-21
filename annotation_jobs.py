# -*- coding: utf-8 -*-
"""有界执行文字识别、AI 建议、语音定位和同步预览。

- 并发有界:进程内信号量限制同时执行的任务数;任务线程不持有 HTTP 请求
  对象或数据库会话(会话按需短开短关)。
- 取消:取消标志由执行线程在阶段间检查;取消后结果不发布。
- 输入版本：提交前保证图像、讲稿、布局与相关 Mask 和设置仍对应同一页。
- 服务端从不静默吞错:失败写入 job.error(脱敏)。
"""
from __future__ import annotations
from annotation_contracts import EMPHASIS_LEVELS, LIMITS, Issue
from annotation_auto_state import (
    current_attempt, draft_version, draft_versions, planning_inputs, planning_prompt_hash,
    record_plan_review, review_item_ids,
)

import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from account_context import (
    DEFAULT_ACCOUNT_ID,
    get_current_account_id,
    reset_current_account_id,
    set_current_account_id,
)
from annotation_contracts import AnnotationItem, AnnotationPage, next_annotation_id

logger = logging.getLogger("PPTStudio.AnnotationJobs")


def _next_id(items: List[AnnotationItem]) -> str:
    return next_annotation_id([item.annotation_id for item in items])


def _with_id(item: AnnotationItem, annotation_id: str) -> AnnotationItem:
    return replace(item, annotation_id=annotation_id)


def _page_with(*, revision: int, slide_id: str, items: List[AnnotationItem], snapshot: Optional[Dict[str, Any]], now: str) -> AnnotationPage:
    return AnnotationPage(slide_id=slide_id, revision=revision, items=tuple(items), ai_suggestion_snapshot=snapshot, updated_at=now)


def _finish_slide_results(store, job_id, results):
    """Keep the per-page reasons even when the entire job has failed."""
    if results and all(row["status"] == "failed" for row in results):
        from annotation_job_store import _sanitize_error
        items = [{"slide_id": row["slide_id"], "reason": _sanitize_error(row.get("error"))[:300]}
                 for row in results]
        store.mark_failed(job_id, items[0]["reason"], detail={"items": items}, result={"slides": results})
    else:
        store.mark_succeeded(job_id, "done", {"slides": results})


_MAX_CONCURRENT_JOBS = 2
_JOB_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_JOBS)
_OCR_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)


class _BaiduOcrRateGate:
    """Process-wide QPS pacing + concurrency cap for Baidu OCR (standard tier = 2 QPS)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_allowed_at = 0.0
        self._sem = threading.BoundedSemaphore(2)

    @staticmethod
    def _min_interval_sec() -> float:
        import os

        raw = os.environ.get("PPT_STUDIO_BAIDU_OCR_QPS", "").strip()
        try:
            qps = float(raw) if raw else 2.0
        except ValueError:
            qps = 2.0
        qps = max(0.5, min(20.0, qps))
        return 1.0 / qps

    def wait_and_enter(self, cancel_event: threading.Event) -> bool:
        while not self._sem.acquire(timeout=0.2):
            if cancel_event.is_set():
                return False
        interval = self._min_interval_sec()
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._next_allowed_at)
            self._next_allowed_at = scheduled + interval
            delay = scheduled - now
        if delay > 0 and cancel_event.wait(delay):
            self._sem.release()
            return False
        return True

    def exit(self) -> None:
        self._sem.release()


_BAIDU_OCR_GATE = _BaiduOcrRateGate()


@dataclass(frozen=True)
class AnnotationJobDependencies:
    job_store: Any  # AnnotationJobStore
    session_factory: Callable[[], Any]
    text_layout_builder: Any  # TextLayoutBuilder
    recognize: Callable[[bytes, Any], Any]  # (image_bytes, config) -> BaiduOcrResult
    now_iso: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # plan 任务依赖:annotation store(页面读写)、planner、项目锁工厂、画布
    annotation_store: Any = None
    planner: Any = None
    align_audio: Any = None
    lock_for: Callable[[Any], Any] = lambda project: _null_lock()
    canvas: Tuple[int, int] = (1920, 1080)
    recognize_fallback: Callable[[bytes], Any] | None = None
    ocr_fallback_ready: Callable[[], bool] = lambda: False
    project_vision: Callable[[Any], Any] | None = None


class _null_lock:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class AnnotationJobManager:
    """annotation_* 任务的提交、执行与查询编排。"""

    def __init__(self, dependencies: AnnotationJobDependencies):
        self._deps = dependencies
        self._executor = ThreadPoolExecutor(max_workers=_MAX_CONCURRENT_JOBS, thread_name_prefix="annotation-job")
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def _canvas_for(self, project: Any) -> Tuple[int, int]:
        profile_id = getattr(project, "canvas_profile", None)
        if not profile_id:
            return tuple(self._deps.canvas)
        from canvas_profile_service import get_project_canvas

        canvas = get_project_canvas(project)
        return int(canvas["width"]), int(canvas["height"])

    # ------------------------------------------------------------ 提交

    def submit_preview(self, project_id, slide_id, payload, prepare, *, request_key=None, request_signature=None):
        account_id = get_current_account_id()
        with self._lock:
            job = self._deps.job_store.create(project_id, job_type="annotation_preview",
                payload={"account_id": account_id, "slide_id": slide_id,
                         "expected_revision": payload.get("expected_revision"),
                         "request_signature": request_signature}, request_key=request_key)
            created = job.status == "queued" and not getattr(job, "_annotation_replayed", False) and job.id not in self._cancel_flags
            if created:
                event = threading.Event()
                self._cancel_flags[job.id] = event
        if created:
            def run():
                with _JOB_SEMAPHORE:
                    token = set_current_account_id(account_id)
                    try:
                        if event.is_set():
                            self._deps.job_store.mark_cancelled(job.id)
                            return
                        self._deps.job_store.mark_running(job.id, "prepare")
                        with self._deps.session_factory() as db:
                            result = prepare(db, project_id, slide_id, payload, cancel_event=event,
                                progress=lambda value, stage: self._deps.job_store.update_progress(job.id, value, stage=stage))
                        if event.is_set():
                            self._deps.job_store.mark_cancelled(job.id)
                        else:
                            self._deps.job_store.mark_succeeded(job.id, "done", result)
                    except Exception as exc:
                        if event.is_set():
                            self._deps.job_store.mark_cancelled(job.id)
                        else:
                            detail = getattr(exc, "detail", None)
                            self._deps.job_store.mark_failed(job.id, str(detail or exc), detail=detail)
                    finally:
                        reset_current_account_id(token)
                        with self._lock:
                            self._cancel_flags.pop(job.id, None)
            self._executor.submit(run)
        return job, created

    def submit_detect(
        self,
        project_id: str,
        slide_targets: List[Tuple[str, str, Tuple[int, int], bytes]],
        *,
        request_key: Optional[str] = None,
        request_signature: Optional[str] = None,
        auto_guard=None,
    ) -> Tuple[Any, bool]:
        """提交 detect_text 任务;slide_targets = [(slide_id, image_hash, size, bytes)]。

        返回 (job, created);同一 request_key 重放同一请求；重试失败页使用新键。
        """
        account_id = get_current_account_id()
        with self._lock:
            job = self._deps.job_store.create(
                project_id, job_type="annotation_detect",
                payload={"account_id": account_id, "request_signature": request_signature,
                         "slides": [{"slide_id": sid, "image_hash": h} for sid, h, _, _ in slide_targets]},
                request_key=request_key)
            created = job.status == "queued" and not getattr(job, "_annotation_replayed", False) and job.id not in self._cancel_flags
            if created:
                self._cancel_flags[job.id] = threading.Event()
        if created:
            self._spawn(job.id, project_id, slide_targets, account_id, auto_guard)
        return job, created

    def _resolve_worker_account(self, project_id: str, account_id: Optional[str]) -> str:
        """历史任务 payload 缺账号时回退项目行归属,绝不无条件默认 default。"""
        if account_id:
            return account_id
        try:
            project = self._project(project_id)
            return str(getattr(project, "account_id", "") or DEFAULT_ACCOUNT_ID)
        except Exception:
            return DEFAULT_ACCOUNT_ID

    def _spawn(
        self,
        job_id: str,
        project_id: str,
        slide_targets: List[Tuple[str, str, Tuple[int, int], bytes]],
        account_id: Optional[str] = None,
        auto_guard=None,
    ) -> None:
        with self._lock:
            cancel_event = self._cancel_flags.setdefault(job_id, threading.Event())

        def run() -> None:
            _JOB_SEMAPHORE.acquire()
            token = set_current_account_id(self._resolve_worker_account(project_id, account_id))
            try:
                self._run_detect(job_id, project_id, slide_targets, cancel_event, auto_guard)
            except Exception as exc:  # 兜底:任何未捕获错误都必须落到持久状态
                logger.exception("annotation job %s crashed", job_id)
                try:
                    self._deps.job_store.mark_failed(job_id, f"{type(exc).__name__}: {exc}")
                except Exception:
                    logger.exception("failed to persist crash state for %s", job_id)
            finally:
                reset_current_account_id(token)
                _JOB_SEMAPHORE.release()
                with self._lock:
                    self._cancel_flags.pop(job_id, None)

        self._executor.submit(run)

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            event = self._cancel_flags.get(job_id)
        if event is not None:
            event.set()
            return True
        # 任务不在执行中:若尚未完成,直接标取消(幂等)
        job = self._deps.job_store.get(job_id)
        if job is not None and job.status in ("queued",):
            self._deps.job_store.mark_cancelled(job_id)
            return True
        return False

    def get_job(self, job_id: str):
        return self._deps.job_store.get(job_id)

    # ------------------------------------------------------------ detect_text

    def _recognize_with_retry(self, job_id, cancel_event, image_bytes, config, *, vision=None):
        from annotation_ocr_baidu import BaiduOcrError

        fallback = self._deps.recognize_fallback
        use_project = self._deps.project_vision is not None
        fallback_ready = bool(self._deps.ocr_fallback_ready())
        available = fallback is not None and (
            (vision is not None or fallback_ready) if use_project else fallback_ready
        )

        def recognize_fallback():
            if cancel_event.is_set():
                raise ValueError("cancelled")
            self._deps.job_store.update_progress(job_id, 5, stage="ocr_fallback")
            return fallback(image_bytes, runtime=vision) if use_project else fallback(image_bytes)

        if available and getattr(config, "api_key", None) == "":
            return recognize_fallback()
        use_baidu_gate = (
            getattr(self._deps.recognize, "__module__", "") == "annotation_ocr_baidu"
            and bool(getattr(config, "api_key", ""))
        )
        for attempt in range(len(_OCR_RETRY_DELAYS) + 1):
            if cancel_event.is_set():
                raise ValueError("cancelled")
            try:
                if use_baidu_gate:
                    if not _BAIDU_OCR_GATE.wait_and_enter(cancel_event):
                        raise ValueError("cancelled")
                    try:
                        return self._deps.recognize(image_bytes, config)
                    finally:
                        _BAIDU_OCR_GATE.exit()
                return self._deps.recognize(image_bytes, config)
            except BaiduOcrError as exc:
                if not exc.retryable or attempt == len(_OCR_RETRY_DELAYS):
                    if (
                        exc.category in {"auth", "quota", "rate_limit", "network", "engine"}
                        and available
                    ):
                        return recognize_fallback()
                    raise
                self._deps.job_store.update_progress(job_id, 5, stage="ocr_retry")
                if cancel_event.wait(_OCR_RETRY_DELAYS[attempt]):
                    raise ValueError("cancelled") from exc

    def _run_detect(
        self,
        job_id: str,
        project_id: str,
        slide_targets: List[Tuple[str, str, Tuple[int, int], bytes]],
        cancel_event: threading.Event,
        auto_guard=None,
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from account_context import get_current_account_id, reset_current_account_id, set_current_account_id

        store = self._deps.job_store
        store.mark_running(job_id, "detect")
        total = len(slide_targets)
        account_id = get_current_account_id()
        run_dir = self._run_dir(project_id)

        # Resolve once inside the worker's account, never in global state or in
        # persistent job metadata. Per-page OCR and the cache use this same value.
        vision = None
        fallback_identity = None
        if self._deps.project_vision is not None and self._deps.recognize_fallback is not None:
            from annotation_ocr_rapidocr import cache_identity as rapidocr_cache_identity, ready as rapidocr_ready
            from annotation_ocr_vision import cache_identity

            vision = self._deps.project_vision(self._project(project_id))
            if rapidocr_ready():
                fallback_identity = rapidocr_cache_identity()
            else:
                fallback_identity = cache_identity(vision) if vision else ""

        def _detect_one(target: Tuple[str, str, Tuple[int, int], bytes]) -> Dict[str, Any]:
            slide_id, expected_hash, image_size, image_bytes = target
            tok = set_current_account_id(account_id)
            try:
                if cancel_event.is_set():
                    return {"slide_id": slide_id, "status": "cancelled"}
                if not current_attempt(run_dir, auto_guard, slide_id):
                    return {"slide_id": slide_id, "status": "stale_input"}
                if not image_bytes:
                    return {"slide_id": slide_id, "status": "failed", "error": "缺少图片，请先生成本页画面",
                            "missing": ["image"]}
                actual_hash = hashlib.sha256(image_bytes).hexdigest()
                if actual_hash != expected_hash:
                    return {"slide_id": slide_id, "status": "stale_input"}
                try:
                    def publish_layout(payload, previous):
                        with self._deps.lock_for(self._project(project_id)):
                            if cancel_event.is_set():
                                raise ValueError("cancelled")
                            if not current_attempt(run_dir, auto_guard, slide_id):
                                raise ValueError("stale_input")
                            current = self._read_image(run_dir, slide_id)
                            if current is None or hashlib.sha256(current).hexdigest() != expected_hash:
                                raise ValueError("stale_input")
                            try:
                                latest = self._deps.text_layout_builder.load(run_dir, slide_id)
                            except ValueError:
                                latest = None
                            if latest != previous:
                                raise ValueError("layout_changed")
                            self._deps.text_layout_builder.save(run_dir, slide_id, payload)
                    layout, detected = self._deps.text_layout_builder.get_or_detect(
                        run_dir,
                        slide_id,
                        image_bytes,
                        actual_hash,
                        image_size,
                        recognize=lambda image, config: self._recognize_with_retry(
                            job_id, cancel_event, image, config, vision=vision,
                        ),
                        fallback_cache_identity=fallback_identity,
                        publish=publish_layout,
                    )
                    with self._deps.lock_for(self._project(project_id)):
                        current = self._read_image(run_dir, slide_id)
                        if (not current or hashlib.sha256(current).hexdigest() != expected_hash
                                or self._deps.text_layout_builder.load(run_dir, slide_id) != layout):
                            raise ValueError("stale_input")
                    return {
                        "slide_id": slide_id,
                        "status": "detected" if detected else "cached",
                        "layout_revision": layout.get("layout_revision"),
                        "granularity": layout.get("engine", {}).get("granularity"),
                    }
                except Exception as exc:
                    from annotation_job_store import _sanitize_error

                    status = "stale_input" if str(exc) in ("stale_input", "layout_changed") else "failed"
                    return {"slide_id": slide_id, "status": status, "error": _sanitize_error(str(exc))[:300]}
            finally:
                reset_current_account_id(tok)

        results_by_index: Dict[int, Dict[str, Any]] = {}
        completed = 0
        workers = min(4, max(1, total))
        if workers <= 1:
            for index, target in enumerate(slide_targets):
                if cancel_event.is_set():
                    store.mark_cancelled(job_id)
                    return
                results_by_index[index] = _detect_one(target)
                completed += 1
                store.update_progress(job_id, 10 + int(80 * completed / max(1, total)), stage="detect")
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ann-detect") as pool:
                future_map = {pool.submit(_detect_one, target): idx for idx, target in enumerate(slide_targets)}
                for fut in as_completed(future_map):
                    idx = future_map[fut]
                    results_by_index[idx] = fut.result()
                    completed += 1
                    store.update_progress(job_id, 10 + int(80 * completed / max(1, total)), stage="detect")

        if cancel_event.is_set():
            store.mark_cancelled(job_id)
            return
        results = [results_by_index[i] for i in range(total) if i in results_by_index]
        if results and all(result.get("status") == "stale_input" for result in results):
            store.mark_failed(job_id, "图片或文字布局已更新，请重新识别。", retryable=True,
                detail={"items": [{"slide_id": item["slide_id"], "reason": "stale_input"} for item in results]},
                result={"slides": results})
            return
        _finish_slide_results(store, job_id, results)

    # ------------------------------------------------------------ plan

    def submit_plan(self, project_id: str, slide_ids: List[str], *, request_key: Optional[str] = None,
                    operation="plan", request_signature: Optional[str] = None, auto_guard=None) -> Tuple[Any, bool]:
        account_id = get_current_account_id()
        with self._lock:
            job = self._deps.job_store.create(
                project_id, job_type="annotation_" + operation,
                payload={"account_id": account_id, "request_signature": request_signature,
                         "slides": [{"slide_id": sid} for sid in slide_ids]},
                request_key=request_key)
            created = job.status == "queued" and not getattr(job, "_annotation_replayed", False) and job.id not in self._cancel_flags
            if created:
                cancel_event = threading.Event()
                self._cancel_flags[job.id] = cancel_event
        if created:
            def run() -> None:
                _JOB_SEMAPHORE.acquire()
                token = set_current_account_id(self._resolve_worker_account(project_id, account_id))
                try:
                    (self._run_alignment if operation == "align" else self._run_plan)(
                        job.id, project_id, slide_ids, cancel_event, auto_guard=auto_guard)
                except Exception as exc:
                    logger.exception("annotation plan job %s crashed", job.id)
                    try:
                        self._deps.job_store.mark_failed(job.id, f"{type(exc).__name__}: {exc}")
                    except Exception:
                        logger.exception("failed to persist crash state for %s", job.id)
                finally:
                    reset_current_account_id(token)
                    _JOB_SEMAPHORE.release()
                    with self._lock:
                        self._cancel_flags.pop(job.id, None)

            self._executor.submit(run)
        return job, created

    def _run_alignment(self, job_id, project_id, slide_ids, cancel_event, *, auto_guard=None):
        from annotation_alignment_worker import run_alignment, run_alignment_batch
        from annotation_build import file_hash, read_json
        from annotation_job_store import _sanitize_error
        from pipeline_lifecycle import write_json_atomic
        from project_storage import slide_dir
        store = self._deps.job_store
        store.mark_running(job_id, "align")
        if self._deps.align_audio is None:
            raise RuntimeError("音频定位引擎未配置")
        run_dir = self._run_dir(project_id)
        results = []
        changed_slides = []

        def publish_result(slide_id, project, directory, hashes, result):
            with self._deps.lock_for(project):
                if cancel_event.is_set():
                    return None
                if not current_attempt(run_dir, auto_guard, slide_id):
                    return {"slide_id": slide_id, "status": "stale_input"}
                if any(file_hash(directory / name) != value for name, value in hashes.items()):
                    raise RuntimeError("stale_input: 音频或讲稿已修改，请重新定位")
                previous = read_json(directory / "word_alignment.json", optional=True)
                if previous != result:
                    write_json_atomic(directory / "word_alignment.json", result)
                    changed_slides.append(slide_id)
                # Feed verified word-level speech onsets back into animation_timeline.json
                # without mutating audio_timeline.json (preserving audio confirmation hashes).
                if (directory / "animation_timeline.json").is_file() and (directory / "audio_timeline.json").is_file():
                    try:
                        from scripts.bind_reveal_timeline import bind_slide as bind_reveal_slide

                        bind_reveal_slide(
                            directory,
                            lead_sec=0.45,
                            preserve_existing_at=False,
                            preserve_audio_timeline=True,
                        )
                    except Exception:
                        pass
            return {"slide_id": slide_id, "status": "aligned", "tokens": len(result.get("tokens", []))}

        def align_one(slide_id):
            project = self._project(project_id)
            directory = Path(slide_dir(run_dir, slide_id))
            with self._deps.lock_for(project):
                if not current_attempt(run_dir, auto_guard, slide_id):
                    return {"slide_id": slide_id, "status": "stale_input"}
                hashes = {name: file_hash(directory / name) for name in ("voice.mp3", "narration_beats.json")}
                beats = self._read_beats(run_dir, slide_id)
            result = self._deps.align_audio(directory, beats, cancel_event)
            if cancel_event.is_set() or result is None:
                cancel_event.set()
                return None
            return publish_result(slide_id, project, directory, hashes, result)

        if self._deps.align_audio is run_alignment and len(slide_ids) > 1:
            project = self._project(project_id)
            by_slide: Dict[str, Dict[str, Any]] = {}
            snapshots: Dict[str, Tuple[Path, Dict[str, Any]]] = {}
            batch_entries: List[Tuple[str, Path, Any]] = []
            completed = 0

            def record(slide_id: str, row: Dict[str, Any]) -> None:
                nonlocal completed
                by_slide[slide_id] = row
                completed += 1
                store.update_progress(job_id, int(95 * completed / len(slide_ids)), stage="align")

            for slide_id in slide_ids:
                if cancel_event.is_set():
                    break
                directory = Path(slide_dir(run_dir, slide_id))
                try:
                    with self._deps.lock_for(project):
                        if not current_attempt(run_dir, auto_guard, slide_id):
                            record(slide_id, {"slide_id": slide_id, "status": "stale_input"})
                            continue
                        hashes = {name: file_hash(directory / name) for name in ("voice.mp3", "narration_beats.json")}
                        beats = self._read_beats(run_dir, slide_id)
                    snapshots[slide_id] = (directory, hashes)
                    batch_entries.append((slide_id, directory, beats))
                except Exception as exc:
                    record(slide_id, {"slide_id": slide_id, "status": "failed", "error": _sanitize_error(exc)[:300]})

            def on_batch_slide(slide_id: str, payload, error):
                if cancel_event.is_set():
                    return
                if error is not None or payload is None:
                    record(slide_id, {"slide_id": slide_id, "status": "failed", "error": _sanitize_error(error or "音频定位失败")[:300]})
                    return
                directory, hashes = snapshots[slide_id]
                try:
                    row = publish_result(slide_id, project, directory, hashes, payload)
                except Exception as exc:
                    row = {"slide_id": slide_id, "status": "failed", "error": _sanitize_error(exc)[:300]}
                if row is not None:
                    record(slide_id, row)

            if batch_entries and not cancel_event.is_set():
                run_alignment_batch(batch_entries, cancel_event, on_result=on_batch_slide)
            results = [by_slide[sid] for sid in slide_ids if sid in by_slide]
        else:
            for index, slide_id in enumerate(slide_ids):
                if cancel_event.is_set():
                    break
                try:
                    row = align_one(slide_id)
                except Exception as exc:
                    row = {"slide_id": slide_id, "status": "failed", "error": _sanitize_error(exc)[:300]}
                if row is None or cancel_event.is_set():
                    break
                results.append(row)
                store.update_progress(job_id, int(95 * (index + 1) / len(slide_ids)), stage="align")
        if changed_slides:
            from database import Project
            from invalidation_service import annotation_content_changed
            db = self._deps.session_factory()
            try:
                project = db.query(Project).filter(Project.id == project_id).first()
                annotation_content_changed(project, changed_slides)
                db.commit()
            finally:
                db.close()
        if cancel_event.is_set():
            store.mark_cancelled(job_id)
            return
        _finish_slide_results(store, job_id, results)

    def _run_plan(self, job_id: str, project_id: str, slide_ids: List[str], cancel_event: threading.Event, *, auto_guard=None) -> None:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from account_context import get_current_account_id, reset_current_account_id, set_current_account_id

        store = self._deps.job_store
        annotation_store = self._deps.annotation_store
        planner = self._deps.planner
        if annotation_store is None or planner is None:
            store.mark_failed(job_id, "planner dependencies not configured")
            return
        store.mark_running(job_id, "plan")
        run_dir = self._run_dir(project_id)
        account_id = get_current_account_id()
        total = len(slide_ids)

        # The entire batch uses a single effective prompt, including package fallback.
        prompt_hash = planning_prompt_hash(run_dir)

        def _plan_one(slide_id: str) -> Dict[str, Any]:
            tok = set_current_account_id(account_id)
            try:
                if cancel_event.is_set():
                    return {"slide_id": slide_id, "status": "cancelled"}
                project = self._project(project_id)
                canvas = self._canvas_for(project)
                from annotation_spatial import annotation_planning_context_digest, enrich_candidates_with_mask_groups
                from annotation_text_layout import candidate_tokens

                def current_emphasis():
                    settings = annotation_store.read_settings(run_dir)
                    configured = settings.defaults.get("emphasis") if settings else None
                    return configured if configured in EMPHASIS_LEVELS else "moderate"

                with self._deps.lock_for(project):
                    if (not current_attempt(run_dir, auto_guard, slide_id)
                            or planning_prompt_hash(run_dir) != prompt_hash):
                        return {"slide_id": slide_id, "status": "stale_input"}
                    settings = annotation_store.read_settings(run_dir)
                    page = annotation_store.read_page(run_dir, slide_id, canvas=canvas)
                    page_revision = page.revision if page else 0
                    image_bytes = self._read_image(run_dir, slide_id)
                    image_hash = hashlib.sha256(image_bytes).hexdigest() if image_bytes else None
                    narration_hash = self._file_hash(run_dir, slide_id, "narration_beats.json")
                    try:
                        layout = self._deps.text_layout_builder.load(run_dir, slide_id)
                    except ValueError:
                        return {"slide_id": slide_id, "status": "failed", "error": "文字布局已损坏，请重新识别"}
                    if image_hash is None or narration_hash is None:
                        return {"slide_id": slide_id, "status": "skipped", "reason": "missing_inputs",
                                "missing": [name for name, digest in (("image", image_hash),
                                            ("narration_beats", narration_hash)) if not digest]}
                    if layout is None:
                        return {"slide_id": slide_id, "status": "skipped", "reason": "no_text_layout",
                                "missing": ["text_layout"]}
                    if layout.get("image_hash") not in (None, image_hash):
                        return {"slide_id": slide_id, "status": "stale_input"}
                    beats = [
                        {
                            "beat_id": str(b.get("id")),
                            "spoken_text": str(b.get("spoken_text") or ""),
                            **({"group_id": str(b.get("group_id"))} if b.get("group_id") else {}),
                        }
                        for b in self._read_beats(run_dir, slide_id)
                    ]
                    if not any(beat["spoken_text"].strip() for beat in beats):
                        return {"slide_id": slide_id, "status": "skipped", "reason": "missing_inputs",
                                "missing": ["narration_beats"]}
                    enriched_beats, enriched_candidates = enrich_candidates_with_mask_groups(
                        run_dir, slide_id, candidate_tokens(layout), beats,
                    )
                    context_digest = annotation_planning_context_digest(run_dir, slide_id)
                    input_digest = planning_inputs(run_dir, slide_id) if auto_guard else None
                    emphasis = current_emphasis()
                try:
                    items, snapshot, issues = planner.plan_slide(
                        run_dir,
                        slide_id,
                        enriched_beats,
                        enriched_candidates,
                        page,
                        emphasis=emphasis,
                        image_hash=image_hash,
                        narration_hash=narration_hash,
                        now_iso=self._deps.now_iso(),
                    )
                except Exception as exc:
                    from annotation_job_store import _sanitize_error

                    return {"slide_id": slide_id, "status": "failed", "error": _sanitize_error(str(exc))[:300]}

                with self._deps.lock_for(project):
                    if cancel_event.is_set():
                        return {"slide_id": slide_id, "status": "cancelled"}
                    current_page = annotation_store.read_page(run_dir, slide_id, canvas=canvas)
                    current_revision = current_page.revision if current_page else 0
                    current_image = self._read_image(run_dir, slide_id)
                    current_image_hash = hashlib.sha256(current_image).hexdigest() if current_image else None
                    try:
                        latest_layout = self._deps.text_layout_builder.load(run_dir, slide_id)
                    except ValueError:
                        latest_layout = None
                    if (
                        not current_attempt(run_dir, auto_guard, slide_id)
                        or planning_prompt_hash(run_dir) != prompt_hash
                        or (snapshot or {}).get("prompt_hash", prompt_hash) != prompt_hash
                        or annotation_store.read_settings(run_dir) != settings
                        or current_revision != page_revision
                        or (auto_guard and planning_inputs(run_dir, slide_id) != input_digest)
                        or current_image_hash != image_hash
                        or self._file_hash(run_dir, slide_id, "narration_beats.json") != narration_hash
                        or latest_layout != layout
                        or annotation_planning_context_digest(run_dir, slide_id) != context_digest
                        or current_emphasis() != emphasis
                    ):
                        return {"slide_id": slide_id, "status": "stale_input"}
                    merged = list(current_page.items) if current_page else []
                    assigned = []
                    for index, item in enumerate(items):
                        if len(merged) >= LIMITS["max_items_per_slide"]:
                            issues.append(Issue("items", "page_item_limit", "本页勾画已达到条目上限"))
                            break
                        candidate = _with_id(item, _next_id(merged))
                        validation_issues: List[Issue] = []
                        validated = AnnotationItem.from_payload(
                            candidate.to_dict(), validation_issues, canvas=canvas, path=f"suggestions[{index}]",
                        )
                        if validated is None or validation_issues:
                            issues.extend(validation_issues)
                            continue
                        assigned.append(validated)
                        merged.append(validated)
                    updated_page = current_page
                    if assigned:
                        previous = draft_versions(current_page)
                        versions = {i.annotation_id: previous[i.annotation_id] for i in merged
                                    if i.protection.source == "ai" and i.annotation_id in previous}
                        version = draft_version(run_dir, slide_id, prompt_hash=prompt_hash)
                        versions.update({i.annotation_id: version for i in assigned})
                        updated_page = _page_with(
                            revision=page_revision + 1,
                            slide_id=slide_id,
                            items=merged,
                            snapshot={**(snapshot or {}), "draft_versions": versions},
                            now=self._deps.now_iso(),
                        )
                    # Compute before writing: a failed review must never look like
                    # a failed publication after the new page has already landed.
                    needs_review = bool(review_item_ids(run_dir, updated_page, image_hash))
                    # Persist any rejection before publishing a usable subset.
                    # A failed write must never permit auto-approval of that subset.
                    if issues or not assigned:
                        record_plan_review(run_dir, slide_id, page_revision + int(bool(assigned)), issues)
                    if assigned:
                        annotation_store.write_page(run_dir, slide_id, updated_page, canvas=canvas)
                return {
                    "slide_id": slide_id,
                    "status": "planned",
                    "added": len(assigned),
                    "page_revision": page_revision + int(bool(assigned)),
                    **({"inputs": input_digest} if auto_guard else {}),
                    "needs_review": needs_review or bool(issues),
                    "review_issues": [issue.code for issue in issues],
                }
            except Exception as exc:
                # Isolate corrupt pages and publication failures; retry only failed siblings.
                logger.warning("Annotation page %s failed: %s", slide_id, type(exc).__name__)
                return {"slide_id": slide_id, "status": "failed", "error": "本页勾画读取或写入失败，请检查后重试"}
            finally:
                reset_current_account_id(tok)

        results_by_index: Dict[int, Dict[str, Any]] = {}
        completed = 0
        workers = min(4, max(1, total))
        if workers <= 1:
            for index, slide_id in enumerate(slide_ids):
                if cancel_event.is_set():
                    store.mark_cancelled(job_id)
                    return
                results_by_index[index] = _plan_one(slide_id)
                completed += 1
                store.update_progress(job_id, 10 + int(80 * completed / max(1, total)), stage="plan")
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ann-plan") as pool:
                future_map = {pool.submit(_plan_one, sid): idx for idx, sid in enumerate(slide_ids)}
                for fut in as_completed(future_map):
                    idx = future_map[fut]
                    results_by_index[idx] = fut.result()
                    completed += 1
                    store.update_progress(job_id, 10 + int(80 * completed / max(1, total)), stage="plan")

        if cancel_event.is_set():
            store.mark_cancelled(job_id)
            return
        results = [results_by_index[i] for i in range(total) if i in results_by_index]
        _finish_slide_results(store, job_id, results)

    def _project(self, project_id: str):
        from database import Project

        db = self._deps.session_factory()
        try:
            project = db.query(Project).filter(Project.id == project_id).first()
            if project is None:
                raise ValueError(f"project {project_id} not found")
            return project
        finally:
            db.close()

    def _read_image(self, run_dir: str, slide_id: str) -> Optional[bytes]:
        from project_storage import slide_file

        try:
            return Path(slide_file(run_dir, slide_id, "visual_draft.png")).read_bytes()
        except OSError:
            return None

    def _file_hash(self, run_dir: str, slide_id: str, filename: str) -> Optional[str]:
        from project_storage import slide_file

        try:
            return hashlib.sha256(Path(slide_file(run_dir, slide_id, filename)).read_bytes()).hexdigest()
        except OSError:
            return None

    def _read_beats(self, run_dir: str, slide_id: str) -> List[Dict[str, Any]]:
        import json

        from project_storage import slide_file

        try:
            payload = json.loads(Path(slide_file(run_dir, slide_id, "narration_beats.json")).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        beats = payload.get("beats") if isinstance(payload, dict) else None
        return [b for b in beats if isinstance(b, dict) and b.get("id")] if isinstance(beats, list) else []

    def _run_dir(self, project_id: str) -> str:
        return str(self._project(project_id).run_dir)
