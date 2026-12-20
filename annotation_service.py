# -*- coding: utf-8 -*-
"""勾画标注模块的请求编排服务(W1:设置、页面读取、条目编辑)。

职责边界(交接文档第 4/5/8/9 节):

- 只做编排:账号/项目/slide 校验、revision CAS、操作合并、服务端输入
  哈希、原子发布。纯校验在 ``annotation_contracts``,文件读写与损坏诊断
  在 ``annotation_store``。
- 依赖显式注入(frozen record),不导入 server,不声明 APIRouter。
- 所有页面修改在项目级锁内完成"读取 → 校验 → 合并 → 原子写入 →
  revision+1";冲突返回 409 + 最新 revision,由路由层翻译。
- 输入哈希(image/narration/audio)一律服务端从真实文件计算,客户端
  不可伪造;W1 尚无音频接入,audio_hash 恒为 null。
"""
from __future__ import annotations
from annotation_contracts import EMPHASIS_LEVELS

import hashlib
import json
import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from sqlalchemy.orm import Session

from account_context import get_current_account_id
from annotation_contracts import (
    DEFAULT_CANVAS,
    LIMITS,
    AnnotationItem,
    AnnotationPage,
    AnnotationSettings,
    AnnotationStatus,
    Issue,
    anchor_quote_matches,
    collect_issues,
    default_annotation_settings,
    next_annotation_id,
    page_item_counts,
)
from annotation_store import AnnotationStore, AnnotationStoreError
from annotation_job_store import AnnotationRequestConflict
from annotation_job_outcome import annotation_job_outcome
from annotation_auto_state import (
    draft_eligibility_counts,
    plan_review_codes,
    planning_prompt_hash,
    review_item_ids,
    stale_plan_ids,
)
from annotation_prompt_templates import BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT
from database import Project
from project_storage import project_run_dir as validated_project_run_dir, slide_file
from repository_paths import RUNS_DIR
from visual_contract_service import read_contract_slide_ids

logger = logging.getLogger("PPTStudio.AnnotationService")

VISUAL_DRAFT_FILE = "visual_draft.png"
NARRATION_BEATS_FILE = "narration_beats.json"


def _default_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class AnnotationServiceDependencies:
    store: AnnotationStore
    lock_for: Callable[[Any], AbstractContextManager]
    now_iso: Callable[[], str] = _default_now_iso
    canvas: Tuple[int, int] = DEFAULT_CANVAS
    # W3:文字布局构建器与任务管理器;未配置时对应能力报 503。
    text_layout_builder: Any = None
    job_manager: Any = None
    ocr_ready: Callable[[], bool] = lambda: False
    # W3:规划 Prompt 存储(AnnotationPromptStore);未配置时 Prompt 端点报 503。
    prompt_store: Any = None
    prepare_playback: Any = None
    project_ocr_error: Callable[[Any], str] | None = None


class AnnotationService:
    def __init__(self, dependencies: AnnotationServiceDependencies):
        self._store = dependencies.store
        self._lock_for = dependencies.lock_for
        self._now_iso = dependencies.now_iso
        self._canvas = dependencies.canvas
        self._layout_builder = dependencies.text_layout_builder
        self._job_manager = dependencies.job_manager
        self._ocr_ready = dependencies.ocr_ready
        self._project_ocr_error = dependencies.project_ocr_error
        self._prompt_store = dependencies.prompt_store
        self._prepare_playback = dependencies.prepare_playback

    def _annotation_content_changed(self, project: Project, slide_ids: Sequence[str]) -> None:
        """Register the output-only consequence of a persisted annotation edit.

        The invalidation service owns the status transition and impact ledger.
        Keeping this call outside the annotation write lock avoids nesting the
        project artifact lock while still ensuring only successful writes can
        make an existing output stale.
        """
        from invalidation_service import annotation_content_changed

        annotation_content_changed(project, slide_ids)

    # ------------------------------------------------------------ 校验

    def _project_or_404(self, db: Session, project_id: str) -> Project:
        project = (
            db.query(Project)
            .filter(Project.id == project_id, Project.account_id == get_current_account_id())
            .first()
        )
        if not project:
            raise HTTPException(status_code=404, detail="项目不存在")
        return project

    def _run_dir(self, project: Project) -> str:
        return str(validated_project_run_dir(RUNS_DIR, project.run_dir, project.id))

    def _canvas_for(self, project: Project) -> Tuple[int, int]:
        profile_id = getattr(project, "canvas_profile", None)
        if not profile_id:
            return tuple(self._canvas)
        from canvas_profile_service import get_project_canvas

        canvas = get_project_canvas(project)
        return int(canvas["width"]), int(canvas["height"])

    def _slide_ids_or_404(self, project: Project) -> List[str]:
        slide_ids = read_contract_slide_ids(self._run_dir(project))
        if not slide_ids:
            raise HTTPException(status_code=404, detail="分镜规划尚未生成")
        return slide_ids

    def _slide_file(self, project: Project, slide_id: str, filename: str) -> Path:
        return Path(slide_file(self._run_dir(project), slide_id, filename))

    def _store_error_to_http(self, exc: AnnotationStoreError) -> HTTPException:
        logger.warning("Annotation artifact unavailable: %s (%s)", exc.path, exc.code)
        if exc.code in ("corrupt", "schema"):
            filename = Path(exc.path).name if exc.path else "自动勾画记录"
            return HTTPException(status_code=500, detail=f"勾画记录损坏，请检查 {filename} 或从备份恢复。")
        return HTTPException(status_code=500, detail="勾画记录读写失败，请检查文件访问权限后重试。")

    # ------------------------------------------------------------ 输入哈希

    def _image_hash(self, project: Project, slide_id: str) -> Optional[str]:
        path = self._slide_file(project, slide_id, VISUAL_DRAFT_FILE)
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None

    def _narration_hash(self, project: Project, slide_id: str) -> Optional[str]:
        path = self._slide_file(project, slide_id, NARRATION_BEATS_FILE)
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None

    def _read_beats(self, project: Project, slide_id: str) -> List[Dict[str, Any]]:
        return self._narration_snapshot(project, slide_id)[0]

    def _narration_snapshot(self, project: Project, slide_id: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        from annotation_alignment import narration_snapshot

        return narration_snapshot(self._slide_file(project, slide_id, NARRATION_BEATS_FILE), slide_id)

    # ------------------------------------------------------------ 摘要

    def get_summary(self, db: Session, project_id: str) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        run_dir = self._run_dir(project)
        try:
            stored = self._store.read_settings(run_dir)
        except AnnotationStoreError as exc:
            raise self._store_error_to_http(exc) from exc
        if stored is not None:
            settings = stored
        else:
            # 未使用状态对外统一为 revision 0(缺文件),与 update_settings
            # 的 CAS 基线一致;首次 PUT expected_revision=0 创建文件到 revision 1。
            settings = AnnotationSettings(
                revision=0,
                enabled=False,
                defaults=default_annotation_settings().defaults,
                updated_at="",
            )
        slide_ids = self._slide_ids_or_404(project)
        canvas = self._canvas_for(project)
        slides: List[Dict[str, Any]] = []
        pages: List[Any] = []
        for slide_id in slide_ids:
            try:
                page = self._store.read_page(run_dir, slide_id, canvas=canvas)
            except AnnotationStoreError as exc:
                raise self._store_error_to_http(exc) from exc
            pages.append(page)
            counts = page_item_counts(page)
            counts["needs_review"] = 0
            counts["batch_eligible_draft"] = 0
            counts["manual_draft"] = 0
            if page and counts["total"] > counts["disabled"]:
                image_hash = self._image_hash(project, slide_id)
                review_ids = review_item_ids(run_dir, page, image_hash)
                counts["needs_review"] = len(review_ids)
                counts.update(draft_eligibility_counts(run_dir, page, image_hash, review_ids=review_ids))
            revision = page.revision if page else 0
            codes = plan_review_codes(run_dir, slide_id, revision)
            slides.append({"slide_id": slide_id, "revision": revision, "counts": counts,
                           **({"plan_review_issues": codes} if codes else {})})
        readiness = self._readiness(settings, run_dir, slide_ids, canvas)
        module_state = self._module_state(settings, pages)
        if module_state in {"not_started", "confirmed"} and any(s.get("plan_review_issues") for s in slides):
            module_state = "editing"
        if not readiness["can_render"] and module_state in {"confirmed", "not_started"}:
            module_state = "editing" if readiness.get("auto_scope") else "stale"
        scope = readiness.get("auto_scope")
        if (module_state == "not_started" and readiness["can_render"] and scope
                and all(row["state"] in {"empty", "manual_skip"} for row in scope)):
            # A valid empty pass is not the same as opting out permanently.
            module_state = "no_annotations"
        effective = settings.to_dict()
        if settings.decision == "no_annotations":
            effective["enabled"] = False  # honor conflicting legacy flags without rewriting the file
        return {"settings": effective, "slides": slides, "module_state": module_state,
                "readiness": readiness}

    def _module_state(self, settings: AnnotationSettings, pages: List[Any]) -> str:
        """模块六决策态(R2 方案 3.2):与 enabled 解耦。"""
        if settings.decision == "no_annotations":
            return "no_annotations"
        has_items = False
        all_confirmed = True
        has_stale = False
        for page in pages:
            for item in page.items if page else ():
                if item.status.content == "disabled":
                    continue
                has_items = True
                if item.status.spatial == "stale":
                    has_stale = True
                if item.status.content != "confirmed":
                    all_confirmed = False
        if not has_items:
            return "not_started"
        if has_stale:
            return "stale"
        if all_confirmed:
            return "confirmed"
        return "editing"

    def _readiness(self, settings: AnnotationSettings, run_dir: str, slide_ids: List[str], canvas: Tuple[int, int]) -> Dict[str, Any]:
        from annotation_readiness import annotation_readiness
        try:
            return annotation_readiness(self._store, settings, run_dir, slide_ids, canvas)
        except AnnotationStoreError as exc:
            raise self._store_error_to_http(exc) from exc

    # ------------------------------------------------------------ 设置

    def update_settings(self, db: Session, project_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        run_dir = self._run_dir(project)
        expected_revision = payload.get("expected_revision")
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
            raise HTTPException(status_code=422, detail="expected_revision 必须是非负整数")
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=422, detail="enabled 必须是布尔")
        with self._lock_for(project):
            try:
                current = self._store.read_settings(run_dir)
            except AnnotationStoreError as exc:
                raise self._store_error_to_http(exc) from exc
            current_revision = current.revision if current else 0
            if expected_revision != current_revision:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "revision_conflict", "current_revision": current_revision},
                )
            defaults = dict((current or default_annotation_settings()).defaults)
            raw_defaults = payload.get("defaults")
            if raw_defaults is not None:
                if not isinstance(raw_defaults, dict):
                    raise HTTPException(status_code=422, detail="defaults 必须是对象")
                defaults.update(raw_defaults)
            decision = (current.decision if current else "none") or "none"
            raw_decision = payload.get("decision")
            if raw_decision is not None:
                if raw_decision not in ("none", "no_annotations"):
                    raise HTTPException(status_code=422, detail="decision 必须是 none/no_annotations")
                decision = raw_decision
                if decision == "no_annotations":
                    enabled = False
            elif enabled:
                decision = "none"
            elif current and current.enabled:
                decision = "no_annotations"
            elif raw_defaults is None and decision == "none":
                # An equivalent legacy write is a no-op unless it interrupts
                # active AI work. For a persistent opt-out from a fresh project,
                # clients can send the explicit no_annotations decision.
                from annotation_auto_state import read_scope
                try:
                    if read_scope(run_dir).get("phase") == "processing":
                        decision = "no_annotations"
                except AnnotationStoreError as exc:
                    raise self._store_error_to_http(exc) from exc
            baseline = current or default_annotation_settings()
            if (
                enabled == baseline.enabled
                and defaults == baseline.defaults
                and decision == baseline.decision
            ):
                return {
                    "revision": current_revision,
                    "enabled": baseline.enabled,
                    "defaults": baseline.defaults,
                    "decision": baseline.decision,
                }
            updated = AnnotationSettings(
                revision=current_revision + 1,
                enabled=enabled,
                defaults=defaults,
                updated_at=self._now_iso(),
                decision=decision,
            )
            try:
                self._store.write_settings(run_dir, updated)
            except AnnotationStoreError as exc:
                raise self._store_error_to_http(exc) from exc
        self._annotation_content_changed(project, self._slide_ids_or_404(project))
        return {
            "revision": updated.revision,
            "enabled": updated.enabled,
            "defaults": updated.defaults,
            "decision": updated.decision,
        }

    # ------------------------------------------------------------ 页面读取

    # ------------------------------------------------------------ W5: 正式笔迹(两端统一)

    def _item_strokes(self, run_dir: str, item: AnnotationItem, layout: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """派生条目的正式 v2 笔迹:编辑预览与导出共用同一实现。

        - 文字目标:layout + token_ids 经 target resolver 合成片段(同行连续
          合并、跨行拆分),逐片段生成手写笔迹;
        - 区域目标:每个多边形一个片段。
        生成失败返回空列表;调用方据此把 spatial 标记为 needs_review。
        """

        from annotation_build import item_strokes
        try:
            return item_strokes(item, layout)
        except Exception as exc:
            logger.debug("stroke derivation failed for %s: %s", item.annotation_id, exc)
            return []

    def _items_with_strokes(
        self, run_dir: str, slide_id: str, items: Sequence[AnnotationItem], *,
        mismatched: Optional[set[str]] = None,
    ) -> List[Dict[str, Any]]:
        layout = None
        if self._layout_builder is not None:
            try:
                layout = self._layout_builder.load(run_dir, slide_id)
            except Exception:  # noqa: BLE001
                layout = None
        payloads: List[Dict[str, Any]] = []
        for item in items:
            payload = item.to_dict()
            # A legacy confirmation can outlive its original trigger. Surface it
            # for review on read, without rewriting the stored page or revision.
            if (mismatched and item.annotation_id in mismatched and item.status.content != "disabled"
                    and item.timing.trigger_mode == "anchor_start"):
                payload["status"]["temporal"] = "stale"
            payload["strokes"] = self._item_strokes(run_dir, item, layout)
            payloads.append(payload)
        return payloads

    def get_slide(self, db: Session, project_id: str, slide_id: str) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        slide_ids = self._slide_ids_or_404(project)
        if slide_id not in slide_ids:
            raise HTTPException(status_code=404, detail="Slide 不存在")
        run_dir = self._run_dir(project)
        canvas = self._canvas_for(project)
        try:
            page = self._store.read_page(run_dir, slide_id, canvas=canvas)
            settings = self._store.read_settings(run_dir) or default_annotation_settings()
        except AnnotationStoreError as exc:
            raise self._store_error_to_http(exc) from exc
        beats, narration_hash = self._narration_snapshot(project, slide_id)
        from annotation_build import read_json
        scene = read_json(self._slide_file(project, slide_id, "scene.json"), optional=True) or {}
        mask_groups = [{"id": layer["target_group_id"], "label": layer.get("visible_text") or layer["target_group_id"]}
                       for layer in scene.get("layers", []) if layer.get("target_group_id")]
        from annotation_build import AnnotationBuildError, annotation_audio_clock, file_hash
        from annotation_alignment import calibration_locator, calibration_audio_delay, mismatched_anchor_ids, narration_cues
        try:
            alignment = read_json(self._slide_file(project, slide_id, "word_alignment.json"), optional=True)
        except AnnotationBuildError:
            alignment = None
        if alignment and (alignment.get("slide_id", slide_id) != slide_id or not isinstance(alignment.get("tokens"), list)):
            alignment = None
        audio_hash = file_hash(self._slide_file(project, slide_id, "voice.mp3"))
        items = page.items if page else []
        # Report transient warnings without rewriting saved ink or the page revision.
        snapshot = page.ai_suggestion_snapshot if page else None
        codes = plan_review_codes(run_dir, slide_id, page.revision if page else 0)
        if codes:
            snapshot = {**(snapshot or {}), "review_issues": codes}
        stale_plans = stale_plan_ids(run_dir, page)
        if stale_plans:
            from dataclasses import replace
            issue = {"code": "stale_plan", "message": "原 AI 建议的讲稿或提示词已变化或无法核实，请重新核对"}
            items = [replace(i, review_issues=(*i.review_issues, issue)) if i.annotation_id in stale_plans else i
                     for i in items]
        mismatched = mismatched_anchor_ids(items, beats, narration_hash)
        locator = calibration_locator([item for item in items if item.annotation_id not in mismatched], alignment,
                                      audio_hash=audio_hash, narration_hash=narration_hash)
        audio_path = self._slide_file(project, slide_id, "audio_timeline.json")
        audio_timeline = None
        clock = None
        try:
            audio_timeline = read_json(audio_path, optional=True)
            if audio_timeline is not None:
                animation = read_json(audio_path.with_name("animation_timeline.json"), optional=True)
                clock = annotation_audio_clock(audio_path.parent, audio_timeline, animation)
        except (AnnotationBuildError, TypeError, OverflowError):
            # A corrupt derived audio/animation must not hide the saved ink.
            pass
        return {
            "audio_locator": locator,
            "audio_hash": audio_hash,
            "narration_cues": narration_cues(
                run_dir=run_dir, slide_id=slide_id, beats=beats, timeline=audio_timeline, alignment=alignment,
                audio_hash=audio_hash, narration_hash=narration_hash, duration=clock.audio_duration_sec if clock else None,
            ),
            "audio_start_sec": calibration_audio_delay(audio_timeline),
            "audio_content_duration_sec": clock.audio_duration_sec if clock else None,
            "slide_duration_sec": clock.slide_duration_sec if clock and clock.slide_duration_sec > 0 else None,
            "mask_groups": mask_groups,
            "slide_id": slide_id,
            "revision": page.revision if page else 0,
            "items": self._items_with_strokes(run_dir, slide_id, items, mismatched=mismatched) if page else [],
            "ai_suggestion_snapshot": snapshot,
            "narration": {
                "hash": narration_hash,
                "beats": [
                    {"beat_id": beat.get("id"), "spoken_text": str(beat.get("spoken_text") or "")}
                    for beat in beats
                ],
            },
            "image": {"hash": self._image_hash(project, slide_id)},
            "settings": {"enabled": settings.enabled},
            "layout": None,  # W3 文字布局层接入后填充
        }

    # ------------------------------------------------------------ 条目编辑

    def patch_slide(self, db: Session, project_id: str, slide_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        slide_ids = self._slide_ids_or_404(project)
        if slide_id not in slide_ids:
            raise HTTPException(status_code=404, detail="Slide 不存在")
        expected_revision = payload.get("expected_revision")
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
            raise HTTPException(status_code=422, detail="expected_revision 必须是非负整数")
        operations = payload.get("operations")
        if not isinstance(operations, list) or not operations:
            raise HTTPException(status_code=422, detail="operations 必须是非空数组")
        if len(operations) > LIMITS["max_ops_per_request"]:
            raise HTTPException(status_code=413, detail=f"单次操作数超过 {LIMITS['max_ops_per_request']}")

        run_dir = self._run_dir(project)
        canvas = self._canvas_for(project)
        with self._lock_for(project):
            # 输入哈希与讲稿在锁内读取:并发失效(图片/讲稿/音频)与
            # 本请求的窗口内,锁外读取会把过时哈希写进新条目。
            image_hash = self._image_hash(project, slide_id)
            narration_hash = self._narration_hash(project, slide_id)
            if image_hash is None:
                raise HTTPException(status_code=422, detail="当前页面缺少图片,请先在第三步生成或上传图片")
            if narration_hash is None:
                raise HTTPException(status_code=422, detail="当前页面缺少讲稿,请先完成旁白编辑")
            raw_beats = self._read_beats(project, slide_id)
            beats = {str(beat.get("id") or ""): beat for beat in raw_beats}
            try:
                page = self._store.read_page(run_dir, slide_id, canvas=canvas)
            except AnnotationStoreError as exc:
                raise self._store_error_to_http(exc) from exc
            current_revision = page.revision if page else 0
            if expected_revision != current_revision:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "revision_conflict", "current_revision": current_revision},
                )

            items: List[AnnotationItem] = list(page.items) if page else []
            snapshot = page.ai_suggestion_snapshot if page else None
            issues: List[Issue] = []
            events: Dict[str, Any] = {}
            for index, operation in enumerate(operations):
                self._apply_operation(operation, items, beats, image_hash, narration_hash, issues, path=f"operations[{index}]", canvas=canvas, events=events)
                if len(items) > LIMITS["max_items_per_slide"]:
                    issues.append(Issue(f"operations[{index}]", "too_many", f"每页条目超过 {LIMITS['max_items_per_slide']}"))

            if not issues:
                self._validate_changed_manual_audio_ranges(
                    self._slide_file(project, slide_id, "annotations.json").parent, page, items, issues,
                )
            if issues:
                raise HTTPException(status_code=422, detail={"code": "validation_failed", "issues": collect_issues(issues)})

            page_changed = page is None or tuple(items) != page.items
            if page_changed:
                updated_page = AnnotationPage(
                    slide_id=slide_id,
                    revision=current_revision + 1,
                    items=tuple(items),
                    ai_suggestion_snapshot=snapshot,
                    updated_at=self._now_iso(),
                )
                try:
                    self._store.write_page(run_dir, slide_id, updated_page, canvas=canvas)
                except AnnotationStoreError as exc:
                    raise self._store_error_to_http(exc) from exc
                if events.get("confirmed_reset"):
                    # R4-004: 确认后内容被编辑,确认时刻派生的旧时间轴立即失效,
                    # 不得通过导出门禁;重新确认后将按新内容重建。
                    from project_storage import slide_file

                    Path(slide_file(run_dir, slide_id, "annotation_timeline.json")).unlink(missing_ok=True)
            else:
                updated_page = page
        if page_changed:
            self._annotation_content_changed(project, (slide_id,))
        from annotation_alignment import mismatched_anchor_ids
        mismatched = mismatched_anchor_ids(updated_page.items, raw_beats, narration_hash)
        return {
            "slide_id": slide_id,
            "revision": updated_page.revision,
            "items": self._items_with_strokes(run_dir, slide_id, updated_page.items, mismatched=mismatched),
        }

    @staticmethod
    def _validate_changed_manual_audio_ranges(directory, previous_page, items, issues):
        """Validate an interval or stroke edit before replacing the saved draft."""
        from annotation_build import AnnotationBuildError, annotation_audio_clock, item_strokes, read_json
        from annotation_target_resolver import TargetResolutionError
        from annotation_timeline import validate_manual_audio_interval

        previous = {item.annotation_id: item for item in previous_page.items} if previous_page else {}
        changed = [
            item for item in items
            if item.timing.manual_end_sec is not None and not item.timing.calibration_stale
            and item.status.content != "disabled"
            and (item.annotation_id not in previous or
                 previous[item.annotation_id].status.content == "disabled" or
                 (item.timing, item.target) != (previous[item.annotation_id].timing, previous[item.annotation_id].target))
        ]
        if not changed:
            return
        try:
            audio = read_json(directory / "audio_timeline.json", optional=True)
            animation = read_json(directory / "animation_timeline.json", optional=True)
            clock = annotation_audio_clock(directory, audio, animation) if audio is not None else None
        except AnnotationBuildError:
            clock = None
        for item in changed:
            path = f"items.{item.annotation_id}.timing"
            if clock is None or clock.audio_duration_sec is None:
                issues.append(Issue(path, "manual_audio_unavailable", "无法读取本页旁白时长，请重新生成或检查本地音频"))
                continue
            try:
                layout = read_json(directory / "text_layout.json", optional=True) if item.target.kind == "text" else None
                strokes = item_strokes(item, layout)
            except (ValueError, TargetResolutionError):
                issues.append(Issue(path, "strokes_invalid", "无法从当前批注生成有效画笔"))
                continue
            _, issue = validate_manual_audio_interval(
                item.timing, strokes=strokes, audio_duration_sec=clock.audio_duration_sec,
                slide_duration=clock.slide_duration_sec, audio_start_sec=clock.audio_start_sec, fps=30,
            )
            if issue:
                reason = issue["reason"]
                if reason == "manual_audio_range_too_short":
                    message = f"当前笔画至少需要 {issue['minimum_draw_sec']:.3f} 秒，请延长选区"
                elif reason == "manual_audio_range_no_page_hold":
                    message = f"画完后须留至少 0.2 秒展示，请在音频 {issue['max_audio_end_sec']:.3f} 秒前画完"
                else:
                    message = f"起笔和画完须在本页音频 0–{clock.audio_duration_sec:.3f} 秒内"
                issues.append(Issue(path, reason, message))

    def _apply_operation(
        self,
        operation: Any,
        items: List[AnnotationItem],
        beats: Dict[str, Dict[str, Any]],
        image_hash: Optional[str],
        narration_hash: Optional[str],
        issues: List[Issue],
        *,
        path: str,
        canvas: Tuple[int, int],
        events: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not isinstance(operation, dict):
            issues.append(Issue(path, "not_object", "操作必须是对象"))
            return
        op = operation.get("op")
        if op == "add":
            self._op_add(operation, items, beats, image_hash, narration_hash, issues, path=path, canvas=canvas)
        elif op == "update":
            self._op_update(operation, items, beats, issues, path=path, canvas=canvas,
                            image_hash=image_hash, narration_hash=narration_hash, events=events)
        elif op == "delete":
            self._op_delete(operation, items, issues, path=path, events=events)
        elif op == "restore":
            self._op_restore(operation, items, beats, image_hash, narration_hash, issues, path=path, canvas=canvas)
        else:
            issues.append(Issue(f"{path}.op", "bad_enum", "op 必须是 add/update/delete/restore 之一"))

    def _validate_anchor(
        self,
        anchor_payload: Any,
        beats: Dict[str, Dict[str, Any]],
        issues: List[Issue],
        *,
        path: str,
    ):
        from annotation_contracts import AnnotationAnchor

        anchor = AnnotationAnchor.from_payload(anchor_payload, issues, path=path)
        if anchor is None:
            return None
        beat = beats.get(anchor.beat_id)
        if beat is None:
            issues.append(Issue(f"{path}.beat_id", "unknown_beat", f"讲稿语块 {anchor.beat_id} 不存在"))
            return anchor
        spoken = str(beat.get("spoken_text") or "")
        if not anchor_quote_matches(spoken, anchor):
            issues.append(
                Issue(f"{path}.quote", "quote_mismatch", "锚点文本与讲稿码点切片不一致")
            )
        if anchor.range_end > len(spoken):
            issues.append(Issue(f"{path}.range", "out_of_range", "锚点范围超出讲稿长度"))
        return anchor

    def _op_add(
        self,
        operation: Dict[str, Any],
        items: List[AnnotationItem],
        beats: Dict[str, Dict[str, Any]],
        image_hash: Optional[str],
        narration_hash: Optional[str],
        issues: List[Issue],
        *,
        path: str,
        canvas: Tuple[int, int],
    ) -> None:
        from annotation_contracts import AnnotationInputs, AnnotationProtection

        item_payload = operation.get("item")
        draft = AnnotationItem.from_payload(
            {"target": (item_payload or {}).get("target") if isinstance(item_payload, dict) else None,
             "anchor": (item_payload or {}).get("anchor") if isinstance(item_payload, dict) else None,
             "style": (item_payload or {}).get("style") if isinstance(item_payload, dict) else None,
             "timing": (item_payload or {}).get("timing") if isinstance(item_payload, dict) else None,
             "recommendation": (item_payload or {}).get("recommendation") if isinstance(item_payload, dict) else None},
            issues,
            canvas=canvas,
            path=f"{path}.item",
            require_id=False,
        )
        if draft is None:
            return
        anchor = None
        if draft.anchor is not None:
            anchor = self._validate_anchor(draft.anchor.to_dict(), beats, issues, path=f"{path}.item.anchor")
        if anchor is None and draft.target.kind == "text":
            issues.append(Issue(f"{path}.item.anchor", "required", "文字目标必须关联讲稿锚点"))
        spatial = "needs_review" if draft.target.granularity == "line" else "valid"
        item = AnnotationItem(
            annotation_id=next_annotation_id([i.annotation_id for i in items]),
            target=draft.target,
            anchor=anchor,
            style=draft.style,
            timing=draft.timing,
            status=AnnotationStatus(content="draft", spatial=spatial, temporal="awaiting_audio"),
            protection=AnnotationProtection(source="manual", modified_fields=(), locked=False),
            inputs=AnnotationInputs(
                image_hash=image_hash,
                narration_hash=narration_hash,
                audio_hash=None,
            ),
            recommendation=draft.recommendation,
        )
        items.append(item)

    def _op_update(
        self,
        operation: Dict[str, Any],
        items: List[AnnotationItem],
        beats: Dict[str, Dict[str, Any]],
        issues: List[Issue],
        *,
        path: str,
        canvas: Tuple[int, int],
        image_hash: Optional[str],
        narration_hash: Optional[str],
        events: Optional[Dict[str, Any]] = None,
    ) -> None:
        from annotation_contracts import AnnotationProtection, AnnotationStatus, AnnotationTarget, AnnotationStyle, AnnotationTiming
        from dataclasses import replace

        annotation_id = operation.get("annotation_id")
        target_item = next((i for i in items if i.annotation_id == annotation_id), None)
        if target_item is None:
            issues.append(Issue(f"{path}.annotation_id", "unknown_id", f"条目 {annotation_id} 不存在"))
            return
        patch = operation.get("patch")
        if not isinstance(patch, dict) or not patch:
            issues.append(Issue(f"{path}.patch", "required", "patch 必须是非空对象"))
            return
        unknown = set(patch) - {"target", "anchor", "style", "timing", "protection", "status"}
        if unknown:
            issues.append(Issue(f"{path}.patch", "bad_field", f"不可识别的可编辑字段:{sorted(unknown)}"))
            return

        replacements: Dict[str, Any] = {}
        modified: List[str] = []
        if "target" in patch:
            new_target = AnnotationTarget.from_payload(patch["target"], issues, canvas=canvas, path=f"{path}.patch.target")
            if new_target is not None:
                if new_target.to_dict() != target_item.target.to_dict():
                    modified.append("target")
                replacements["target"] = new_target
        if "anchor" in patch:
            if patch["anchor"] is None:
                if target_item.target.kind == "text":
                    issues.append(Issue(f"{path}.patch.anchor", "required", "文字目标不能移除讲稿锚点"))
                elif target_item.anchor is not None:
                    replacements["anchor"] = None
                    modified.append("anchor")
            else:
                anchor = self._validate_anchor(patch["anchor"], beats, issues, path=f"{path}.patch.anchor")
                if anchor is not None:
                    # 同值保存不产生 modified:编辑器 autosave 常携带未变化的
                    # anchor,无条件标记会把已确认条目重置为 draft。
                    current = target_item.anchor.to_dict() if target_item.anchor is not None else None
                    if (anchor.to_dict() if anchor is not None else None) != current:
                        modified.append("anchor")
                    replacements["anchor"] = anchor
        if "style" in patch:
            new_style = AnnotationStyle.from_payload(patch["style"], issues, path=f"{path}.patch.style")
            if new_style is not None:
                if new_style.to_dict() != target_item.style.to_dict():
                    modified.append("style")
                replacements["style"] = new_style
        if (
            not issues and ("target" in replacements or "anchor" in replacements)
            and replacements.get("target", target_item.target).kind == "text"
            and replacements.get("anchor", target_item.anchor) is None
        ):
            issues.append(Issue(f"{path}.patch.anchor", "required", "文字目标必须关联讲稿锚点"))
        if "timing" in patch:
            new_timing = AnnotationTiming.from_payload(patch["timing"], issues, path=f"{path}.patch.timing")
            if new_timing is not None:
                # Old clients omitting the stale marker must not silently
                # approve a calibration made against replaced audio.
                if (target_item.timing.calibration_stale and new_timing.trigger_mode == "manual"
                        and patch["timing"].get("calibration_stale") is not False):
                    new_timing = replace(new_timing, calibration_stale=True)
                if new_timing.to_dict() != target_item.timing.to_dict():
                    modified.append("timing")
                replacements["timing"] = new_timing
        if "protection" in patch:
            raw_protection = patch["protection"]
            if not isinstance(raw_protection, dict) or set(raw_protection) - {"locked"}:
                issues.append(Issue(f"{path}.patch.protection", "bad_field", "保护字段仅允许修改 locked"))
            else:
                locked = raw_protection.get("locked")
                if isinstance(locked, bool):
                    replacements["protection"] = AnnotationProtection(
                        source=target_item.protection.source,
                        modified_fields=target_item.protection.modified_fields,
                        locked=locked,
                    )
                    # 同值锁定不产生 modified,避免无效 revision 自增与输出失效。
                    if locked != target_item.protection.locked:
                        modified.append("protection.locked")
        if "status" in patch:
            raw_status = patch["status"]
            if not isinstance(raw_status, dict) or set(raw_status) - {"content"}:
                issues.append(Issue(f"{path}.patch.status", "bad_field", "状态字段仅允许修改 content,且只能是 draft/disabled"))
            else:
                content = raw_status.get("content")
                if content in ("draft", "disabled"):
                    replacements["status"] = AnnotationStatus(
                        content=content,
                        spatial=target_item.status.spatial,
                        temporal=target_item.status.temporal,
                    )
                    # 同值状态不产生 modified,避免无效 revision 自增与输出失效。
                    if content != target_item.status.content:
                        modified.append("status.content")
                else:
                    issues.append(Issue(f"{path}.patch.status.content", "bad_enum", "确认状态只能通过确认接口设置"))

        if issues or not replacements:
            if not replacements and not issues:
                issues.append(Issue(f"{path}.patch", "empty", "patch 未产生任何修改"))
            return
        index = items.index(target_item)
        updated = replace(target_item, **replacements)
        if "anchor" in modified and updated.anchor is not None:
            # Explicitly selecting a word establishes a new narration reference.
            updated = replace(updated, inputs=replace(updated.inputs, narration_hash=narration_hash))
            if updated.timing.trigger_mode == "anchor_start":
                updated = replace(updated, status=replace(updated.status, temporal="awaiting_audio"))
        from annotation_build import stale_spatial_issues
        if "target" in replacements and stale_spatial_issues((target_item,), image_hash):
            if operation.get("expected_image_hash") != image_hash:
                issues.append(Issue(f"{path}.expected_image_hash", "stale_target",
                    "画面已换，请在当前图片上重新框选或重画"))
                return
            if "target" not in modified:
                modified.append("target")  # Identical coordinates deliberately redrawn on a new image.
            retained_issues = () if updated.target.kind == "region" else updated.review_issues
            spatial = "needs_review" if updated.target.granularity == "line" or retained_issues else "valid"
            updated = replace(updated,
                status=replace(updated.status, content="disabled" if updated.status.content == "disabled" else "draft", spatial=spatial),
                inputs=replace(updated.inputs, image_hash=image_hash), confirmed_inputs=None, review_issues=retained_issues)
            if events is not None:
                events["confirmed_reset"] = True
        # R4-004: 已确认条目的内容(target/anchor/style/timing)真实变化时,
        # 重置为 draft 并由调用方删除派生时间轴——旧笔迹不得通过导出门禁。
        # 相同值的保存不产生 modified,不触发重置;locked 等非像素变化同样豁免。
        if events is not None:
            content_fields = {"target", "anchor", "style", "timing"}
            if modified and (content_fields & set(modified)) and updated.status.content == "confirmed":
                events["confirmed_reset"] = True
                updated = replace(
                    updated,
                    status=AnnotationStatus(
                        content="draft",
                        spatial=updated.status.spatial,
                        temporal=updated.status.temporal,
                    ),
                )
            elif "status.content" in modified and target_item.status.content == "confirmed":
                # 显式改 draft/disabled 同样使派生时间轴过期
                events["confirmed_reset"] = True
        if modified:
            merged = tuple(dict.fromkeys(target_item.protection.modified_fields + tuple(modified)))
            updated = replace(
                updated,
                protection=AnnotationProtection(
                    source=target_item.protection.source,
                    modified_fields=merged,
                    locked=updated.protection.locked,
                ),
            )
        items[index] = updated

    def _op_delete(
        self,
        operation: Dict[str, Any],
        items: List[AnnotationItem],
        issues: List[Issue],
        *,
        path: str,
        events: Optional[Dict[str, Any]] = None,
    ) -> None:
        annotation_id = operation.get("annotation_id")
        target_item = next((i for i in items if i.annotation_id == annotation_id), None)
        if target_item is None:
            issues.append(Issue(f"{path}.annotation_id", "unknown_id", f"条目 {annotation_id} 不存在"))
            return
        items.remove(target_item)
        # R4-004(B2): 删除已确认条目同样使派生时间轴失效,否则被删笔迹
        # 的墨迹帧仍会渲染进视频。
        if events is not None and target_item.status.content == "confirmed":
            events["confirmed_reset"] = True

    # ------------------------------------------------------------ W4: 确认门禁

    def prepare_slide(self, db, project_id, slide_id, payload, *, cancel_event=None, progress=None,
                      output_only=False):
        from annotation_build import (
            AnnotationBuildError, compile_slide, confirmed_output_page, input_snapshot, validate_timeline,
        )
        from pipeline_lifecycle import write_json_atomic
        project = self._project_or_404(db, project_id)
        if slide_id not in self._slide_ids_or_404(project):
            raise HTTPException(status_code=404, detail="Slide 不存在")
        canvas = self._canvas_for(project)
        directory = self._slide_file(project, slide_id, "annotations.json").parent
        with self._lock_for(project):
            page = self._store.read_page(self._run_dir(project), slide_id, canvas=canvas)
            revision = page.revision if page else 0
            expected = payload.get("expected_revision")
            if not isinstance(expected, int) or isinstance(expected, bool) or expected != revision:
                raise HTTPException(status_code=409, detail={"code": "revision_conflict", "current_revision": revision})
            if not page:
                raise HTTPException(status_code=422, detail={"code": "no_annotations"})
            if cancel_event and cancel_event.is_set():
                raise HTTPException(status_code=409, detail={"code": "cancelled"})
            if self._prepare_playback:
                if progress:
                    progress(10, "reveal")
                self._prepare_playback(project, slide_id)
            before = input_snapshot(directory, page.items, canvas)
            # /prepare also serves the editor's interactive proofing and
            # explicit confirmation. Neither is permission to export a draft.
            review = not output_only and payload.get("include_ai_drafts") is True
            selected, skipped = (page, 0) if review else confirmed_output_page(directory, page)
        try:
            if progress:
                progress(25, "target_check")
            if skipped or output_only:
                unconfirmed = [{"annotation_id": i.annotation_id, "reason": "unconfirmed"}
                               for i in selected.items if i.status.content == "draft"]
                if unconfirmed:
                    raise AnnotationBuildError(unconfirmed)
                compiled = validate_timeline(directory, selected, canvas=canvas)
                if not compiled:
                    raise AnnotationBuildError([{"reason": "no_confirmed_annotations"}])
            else:
                compiled = compile_slide(directory, page, canvas=canvas,
                    **({"cancel_event": cancel_event} if cancel_event else {}),
                    **({"progress": progress} if progress else {}))
        except AnnotationBuildError as exc:
            raise HTTPException(status_code=422, detail={"code": "annotation_prepare_failed", "items": exc.issues}) from exc
        with self._lock_for(project):
            if cancel_event and cancel_event.is_set():
                raise HTTPException(status_code=409, detail={"code": "cancelled"})
            latest = self._store.read_page(self._run_dir(project), slide_id, canvas=canvas)
            if (not latest or latest.revision != revision or input_snapshot(directory, latest.items, canvas) != before
                    or (skipped and confirmed_output_page(directory, latest)[1] != skipped)):
                raise HTTPException(status_code=409, detail={"code": "stale_input", "current_revision": latest.revision if latest else 0})
            # A partial preview must never replace the editor's full-page
            # confirmation candidate. Its frames already belong to the published timeline.
            if not skipped and not output_only:
                write_json_atomic(directory / "annotation_preview.json", compiled)
        from annotation_build import read_json
        scene = read_json(directory / "scene.json", optional=True) or {
            "slide_id": slide_id, "canvas": {"width": canvas[0], "height": canvas[1], "background": "#FEFDF9"},
            "layers": [{"id": "full_slide", "type": "png", "role": "full_slide", "asset": "visual_draft.png",
                        "box": {"x": 0, "y": 0, "w": canvas[0], "h": canvas[1]}, "z_index": 0}],
        }
        return {"revision": revision, "timeline": compiled, "build_id": compiled.get("build_id"),
                **({"skipped_ai_drafts": skipped} if skipped else {}),
                "scene": scene, "animation_timeline": read_json(directory / "animation_timeline.json", optional=True) or {"events": []},
                "audio_timeline": read_json(directory / "audio_timeline.json", optional=True),
                "audio_url": f"/api/projects/{project_id}/slides/{slide_id}/audio"}

    def export_preview(self, db, project_id, slide_id, payload):
        from annotation_preview_export import PreviewRuntimeUnavailable, export_preview
        if self._job_manager is None:
            raise HTTPException(503, "勾画任务引擎尚未配置")
        prepared = self.prepare_slide(db, project_id, slide_id, payload, output_only=True)
        source = self.preview_scene_asset(db, project_id, slide_id, "visual_draft.png").parent
        store = self._job_manager._deps.job_store
        job = store.create(project_id, job_type="annotation_preview", payload={"slide_id": slide_id, "export": True})
        store.mark_running(job.id, "render")
        try:
            token = export_preview(source, prepared, payload.get("subtitle_style"))
            from artifact_registry import record_artifact
            output = source / "preview_exports" / (token + ".mp4")
            record_artifact(db, project_id=project_id, artifact_type="annotation_preview_video",
                            path=output, relative_path=f"slides/{slide_id}/preview_exports/{token}.mp4",
                            mime_type="video/mp4", metadata={"slide_id": slide_id, "revision": prepared["revision"]})
            db.commit()
            store.mark_succeeded(job.id, "done", {"export_token": token})
        except PreviewRuntimeUnavailable as error:
            store.mark_failed(job.id, str(error))
            raise HTTPException(503, str(error)) from error
        except Exception as error:
            store.mark_failed(job.id, str(error))
            raise
        return {"success": True, "url": f"/api/projects/{project_id}/annotations/slides/{slide_id}/export-preview/{token}",
                **({"skipped_ai_drafts": prepared["skipped_ai_drafts"]} if prepared.get("skipped_ai_drafts") else {})}

    def confirm_slide(self, db, project_id, slide_id, payload, *, auto_guard=None):
        from annotation_auto_state import current_attempt
        from dataclasses import replace
        from annotation_build import file_hash, input_snapshot, read_json, stale_anchor_issues, stale_spatial_issues
        from pipeline_lifecycle import write_json_atomic
        from project_impact_service import resolve_impacts, snapshot_impacts
        project = self._project_or_404(db, project_id)
        if slide_id not in self._slide_ids_or_404(project):
            raise HTTPException(status_code=404, detail="Slide 不存在")
        expected = payload.get("expected_revision")
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
            raise HTTPException(status_code=422, detail="expected_revision 必须是非负整数")
        accepted = payload.get("accepted_review") or []
        if not isinstance(accepted, list):
            raise HTTPException(status_code=422, detail="accepted_review 必须是数组")
        run_dir, canvas = self._run_dir(project), self._canvas_for(project)
        directory = self._slide_file(project, slide_id, "annotations.json").parent
        with self._lock_for(project):
            if not current_attempt(run_dir, auto_guard, slide_id):
                raise HTTPException(status_code=409, detail={"code": "annotation_attempt_stale"})
            page = self._store.read_page(run_dir, slide_id, canvas=canvas)
            revision = page.revision if page else 0
            if revision != expected:
                raise HTTPException(status_code=409, detail={"code": "revision_conflict", "current_revision": revision})
            if not page or not page.items:
                raise HTTPException(status_code=422, detail={"code": "no_annotations"})
            stale = stale_spatial_issues(page.items, file_hash(directory / "visual_draft.png"))
            if stale:
                raise HTTPException(status_code=422, detail={"code": "spatial_review_required", "items": stale})
            # Older clients may reuse a preview built before quote validation.
            stale_anchors = stale_anchor_issues(directory, page.items)
            if stale_anchors:
                raise HTTPException(status_code=422, detail={"code": "annotation_prepare_failed", "items": stale_anchors})
            prompt_hash = (planning_prompt_hash(run_dir) if any(
                i.status.content == "draft" and i.protection.source == "ai" for i in page.items) else None)
            if auto_guard and plan_review_codes(run_dir, slide_id, revision):
                raise HTTPException(status_code=422, detail={"code": "review_required"})
            stale_plans = stale_plan_ids(run_dir, page)
            blocked = [{"annotation_id": item.annotation_id, "reason": "review_required"}
                       for item in page.items if item.status.content == "draft"
                       and (item.status.spatial == "needs_review" or item.review_issues
                            or item.annotation_id in stale_plans)
                       and (auto_guard or item.annotation_id not in accepted)]
            if blocked:
                raise HTTPException(status_code=422, detail={"code": "review_required", "items": blocked})
        requested_build = payload.get("prepared_build_id")
        if requested_build:
            compiled = read_json(directory / "annotation_preview.json", optional=True)
            if not compiled or compiled.get("build_id") != requested_build:
                raise HTTPException(status_code=409, detail={"code": "stale_preview"})
        else:
            compiled = self.prepare_slide(db, project_id, slide_id,
                                          {"expected_revision": expected, "include_ai_drafts": True})["timeline"]
        impact = snapshot_impacts(run_dir, affected=("annotation geometry", "annotation timing"), slide_ids=(slide_id,))
        with self._lock_for(project):
            if not current_attempt(run_dir, auto_guard, slide_id):
                raise HTTPException(status_code=409, detail={"code": "annotation_attempt_stale"})
            page = self._store.read_page(run_dir, slide_id, canvas=canvas)
            if (not page or page.revision != expected
                    or (auto_guard and plan_review_codes(run_dir, slide_id, expected))
                    or (prompt_hash and planning_prompt_hash(run_dir) != prompt_hash)
                    or any(compiled.get("inputs", {}).get(key) != value
                           for key, value in input_snapshot(directory, page.items, canvas).items())):
                raise HTTPException(status_code=409, detail={"code": "stale_preview", "current_revision": page.revision if page else 0})
            existing = read_json(directory / "annotation_timeline.json", optional=True)
            changed = existing != compiled or any(i.status.content not in ("confirmed", "disabled") for i in page.items)
            if changed:
                event_by_id = {event["annotation_id"]: event for event in compiled["events"]}
                items = tuple(replace(item, status=AnnotationStatus(
                    content="confirmed", spatial=item.status.spatial,
                    temporal="manual" if event_by_id[item.annotation_id]["timing_source"] == "manual" else "word_aligned"),
                    confirmed_inputs={**compiled["inputs"], "build_id": compiled.get("build_id"), "confirmed_at": self._now_iso()})
                    if item.status.content != "disabled" else item for item in page.items)
                page = replace(page, revision=page.revision + 1, items=items, updated_at=self._now_iso())
                # Publish only complete immutable assets; a crash between files is blocked by readiness.
                write_json_atomic(directory / "annotation_timeline.json", compiled)
                self._store.write_page(run_dir, slide_id, page, canvas=canvas)
        if changed:
            self._annotation_content_changed(project, (slide_id,))
        resolve_impacts(run_dir, affected=("annotation geometry", "annotation timing"), slide_ids=(slide_id,), snapshot=impact)
        settings = self._store.read_settings(run_dir)
        return {"slide_id": slide_id, "revision": page.revision,
                "confirmed": sum(i.status.content == "confirmed" for i in page.items),
                "timeline_built": True, "timeline_changed": changed, "build_id": compiled.get("build_id"),
                "readiness": self._readiness(settings, run_dir, self._slide_ids_or_404(project), canvas)}

    def annotation_editor_ink(self, db, project_id, slide_id, annotation_id, stroke_index, revision):
        from io import BytesIO
        from annotation_build import ink_request
        from annotation_ink import render_stroke_rgba
        project = self._project_or_404(db, project_id)
        if slide_id not in self._slide_ids_or_404(project):
            raise HTTPException(status_code=404, detail="Slide 不存在")
        canvas = self._canvas_for(project)
        with self._lock_for(project):
            run_dir = self._run_dir(project)
            page = self._store.read_page(run_dir, slide_id, canvas=canvas)
            if not page or page.revision != revision:
                raise HTTPException(status_code=409, detail="勾画已更新，请刷新画面")
            item = next((item for item in page.items if item.annotation_id == annotation_id), None)
            if item is None:
                raise HTTPException(status_code=404, detail="勾画不存在")
            payload = self._items_with_strokes(run_dir, slide_id, [item])[0]
            if not 0 <= stroke_index < len(payload["strokes"]):
                raise HTTPException(status_code=404, detail="笔迹不存在")
            request = ink_request(item, payload["strokes"][stroke_index], canvas, stroke_index)
        output = BytesIO()
        render_stroke_rgba(request, arc=1.0).save(output, format="PNG")
        return output.getvalue()

    def annotation_asset(self, db, project_id, slide_id, build_id, annotation_id, stroke_index, frame_index):
        from annotation_build import read_json
        project = self._project_or_404(db, project_id)
        if slide_id not in self._slide_ids_or_404(project):
            raise HTTPException(status_code=404, detail="Slide 不存在")
        directory = self._slide_file(project, slide_id, "annotations.json").parent
        for filename in ("annotation_preview.json", "annotation_timeline.json"):
            manifest = read_json(directory / filename, optional=True)
            if not manifest or manifest.get("build_id") != build_id:
                continue
            event = next((e for e in manifest.get("events", []) if e["annotation_id"] == annotation_id), None)
            if event and 0 <= stroke_index < len(event["strokes"]):
                ink = event["strokes"][stroke_index].get("ink", {})
                if 0 <= frame_index < int(ink.get("frame_count", 0)):
                    path = directory / "annotation_ink" / annotation_id / ink["dir"] / f"frame_{frame_index:03d}.png"
                    if path.is_file() and path.resolve().is_relative_to(directory.resolve()):
                        return path
        raise HTTPException(status_code=404, detail="勾画帧不存在或预览已更新")

    def preview_scene_asset(self, db, project_id, slide_id, asset):
        from annotation_build import read_json
        project = self._project_or_404(db, project_id)
        if slide_id not in self._slide_ids_or_404(project):
            raise HTTPException(status_code=404, detail="Slide 不存在")
        directory = self._slide_file(project, slide_id, "annotations.json").parent
        scene = read_json(directory / "scene.json", optional=True) or {}
        allowed = {"visual_draft.png"}
        allowed.update(layer.get("asset") for layer in scene.get("layers", []))
        allowed.add(scene.get("canvas", {}).get("background_asset"))
        path = directory / asset
        if asset not in allowed or not path.resolve().is_relative_to(directory.resolve()) or not path.is_file():
            raise HTTPException(status_code=404, detail="预览图片不存在")
        return path

    def _op_restore(
        self,
        operation: Dict[str, Any],
        items: List[AnnotationItem],
        beats: Dict[str, Dict[str, Any]],
        image_hash: Optional[str],
        narration_hash: Optional[str],
        issues: List[Issue],
        *,
        path: str,
        canvas: Tuple[int, int],
    ) -> None:
        from annotation_contracts import AnnotationInputs, AnnotationProtection, AnnotationStatus

        if operation.get("source") != "ai":
            issues.append(Issue(f"{path}.source", "bad_enum", "restore 仅支持 source=ai"))
            return
        snapshot_items = (operation.get("items") or []) if isinstance(operation.get("items"), list) else None
        if snapshot_items is None:
            issues.append(Issue(f"{path}.items", "required", "restore 需要携带要恢复的建议条目"))
            return
        for snapshot_index, raw in enumerate(snapshot_items):
            draft = AnnotationItem.from_payload(
                raw, issues, canvas=canvas, path=f"{path}.items[{snapshot_index}]", require_id=False
            )
            if draft is None:
                continue
            if draft.inputs.image_hash and draft.inputs.image_hash != image_hash:
                issues.append(Issue(f"{path}.items[{snapshot_index}].inputs.image_hash", "stale_target",
                    "旧图片的 AI 建议不可恢复为当前图片上的标注"))
                continue
            anchor = None
            if draft.anchor is not None:
                anchor = self._validate_anchor(draft.anchor.to_dict(), beats, issues, path=f"{path}.items[{snapshot_index}].anchor")
            items.append(
                AnnotationItem(
                    annotation_id=next_annotation_id([i.annotation_id for i in items]),
                    target=draft.target,
                    anchor=anchor,
                    style=draft.style,
                    timing=draft.timing,
                    geometry_mode=draft.geometry_mode,
                    status=AnnotationStatus(content="draft", spatial="needs_review", temporal="awaiting_audio"),
                    protection=AnnotationProtection(source="ai", modified_fields=(), locked=False),
                    inputs=AnnotationInputs(image_hash=image_hash, narration_hash=narration_hash, audio_hash=None),
                )
            )

    # ------------------------------------------------------------ W3: 文字布局

    def get_text_layout(self, db: Session, project_id: str, slide_id: str) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        slide_ids = self._slide_ids_or_404(project)
        if slide_id not in slide_ids:
            raise HTTPException(status_code=404, detail="Slide 不存在")
        if self._layout_builder is None:
            raise HTTPException(status_code=503, detail="文字识别引擎尚未配置")
        run_dir = self._run_dir(project)
        try:
            layout = self._layout_builder.load(run_dir, slide_id)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if layout is None:
            return {"slide_id": slide_id, "layout": None}
        from annotation_text_layout import candidate_tokens

        return {
            "slide_id": slide_id,
            "layout_revision": layout.get("layout_revision"),
            "image_hash": layout.get("image_hash"),
            "engine": layout.get("engine"),
            "candidates": candidate_tokens(layout),
            "lines": layout.get("lines", []),
            "corrections": layout.get("corrections") or {},
        }

    def patch_text_layout(self, db: Session, project_id: str, slide_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        slide_ids = self._slide_ids_or_404(project)
        if slide_id not in slide_ids:
            raise HTTPException(status_code=404, detail="Slide 不存在")
        if self._layout_builder is None:
            raise HTTPException(status_code=503, detail="文字识别引擎尚未配置")
        expected_layout_revision = payload.get("expected_layout_revision")
        if not isinstance(expected_layout_revision, int) or isinstance(expected_layout_revision, bool):
            raise HTTPException(status_code=422, detail="expected_layout_revision 必须是整数")
        corrections = payload.get("corrections")
        if not isinstance(corrections, dict) or not corrections:
            raise HTTPException(status_code=422, detail="corrections 必须是非空对象 {token_id: text}")

        run_dir = self._run_dir(project)
        with self._lock_for(project):
            try:
                layout = self._layout_builder.load(run_dir, slide_id)
            except ValueError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            if layout is None:
                raise HTTPException(status_code=422, detail="请先运行文字识别(detect_text)")
            if int(layout.get("layout_revision") or 0) != expected_layout_revision:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "layout_revision_conflict", "current_layout_revision": layout.get("layout_revision")},
                )
            changed = False
            changed_token_ids = set()
            for token_id, text in corrections.items():
                if not isinstance(text, str):
                    raise HTTPException(status_code=422, detail=f"token {token_id} 的纠正文本必须是字符串")
                if len(text) > 200:
                    raise HTTPException(status_code=413, detail="纠正文本过长")
                try:
                    layout, updated = self._layout_builder.apply_correction(layout, str(token_id), text)
                except KeyError:
                    raise HTTPException(status_code=422, detail=f"未知候选 token_id: {token_id}") from None
                changed = changed or updated
                if updated:
                    changed_token_ids.add(str(token_id))
            if changed:
                self._layout_builder.save(run_dir, slide_id, layout)
                from annotation_invalidation import invalidate_for_layout_correction
                affected = invalidate_for_layout_correction(project, slide_id, layout, changed_token_ids,
                    store=self._store, canvas=self._canvas_for(project))
            else:
                affected = False
            page_revision = self._store.read_page(run_dir, slide_id, canvas=self._canvas_for(project)).revision if affected else None
        if affected:
            self._annotation_content_changed(project, (slide_id,))
        from annotation_text_layout import candidate_tokens

        return {
            "slide_id": slide_id,
            "layout_revision": layout.get("layout_revision"),
            "corrections": layout.get("corrections") or {},
            "candidates": candidate_tokens(layout),
            "page_changed": affected,
            "page_revision": page_revision,
        }

    # ------------------------------------------------------------ W3: 任务

    def submit_job(self, db: Session, project_id: str, payload: Dict[str, Any], *, auto_guard=None) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        operation = payload.get("operation")
        if operation not in ("detect_text", "plan", "align", "preview"):
            raise HTTPException(status_code=422, detail="operation 仅支持 detect_text / plan / align / preview")
        if self._job_manager is None or self._layout_builder is None:
            raise HTTPException(status_code=503, detail="勾画任务引擎尚未配置")
        if operation == "detect_text" and not self._ocr_ready():
            error = (self._project_ocr_error(project) if self._project_ocr_error else
                     "请在设置中配置百度 OCR 或支持读图的视觉模型")
            if error:
                raise HTTPException(status_code=503, detail=error)
        if operation == "plan" and getattr(self._job_manager, "_deps", None) is not None and self._job_manager._deps.planner is None:
            raise HTTPException(status_code=503, detail="AI 规划依赖未配置")
        slide_ids = self._slide_ids_or_404(project)
        requested = payload["slide_ids"] if "slide_ids" in payload else slide_ids
        if not isinstance(requested, list) or not requested or not all(isinstance(sid, str) and sid for sid in requested):
            raise HTTPException(status_code=422, detail="slide_ids 必须是包含页面 ID 的非空数组")
        if len(requested) > 40:
            raise HTTPException(status_code=413, detail="单次任务页数超过上限 40")
        if len(set(requested)) != len(requested):
            raise HTTPException(status_code=422, detail="slide_ids 不得包含重复页面")
        for slide_id in requested:
            if slide_id not in slide_ids:
                raise HTTPException(status_code=404, detail=f"Slide {slide_id} 不存在")
        request_key = payload.get("request_key")
        if request_key is not None and (not isinstance(request_key, str) or not request_key.strip()
                                        or len(request_key) > 256):
            raise HTTPException(status_code=422, detail="request_key 必须是 1 到 256 字符的非空字符串")
        # Close any open caller transaction before AnnotationJobStore opens its
        # own SQLite session to insert the persistent LocalJob (prevents
        # SQLite single-writer lock deadlocks inside One-Click orchestration).
        try:
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
        try:
            return self._submit_validated_job(project, operation, requested, payload, request_key, auto_guard)
        except AnnotationRequestConflict as exc:
            raise HTTPException(status_code=409, detail={"code": "IDEMPOTENCY_CONFLICT",
                                "message": str(exc)}) from exc

    def _submit_validated_job(self, project, operation, requested, payload, request_key, auto_guard):
        options = {}
        if auto_guard:
            from annotation_auto_state import current_attempt
            with self._lock_for(project):
                if not all(current_attempt(project.run_dir, auto_guard, sid) for sid in requested):
                    raise HTTPException(409, detail={"code": "annotation_attempt_stale"})
            if operation in {"detect_text", "plan", "align"}:
                options["auto_guard"] = auto_guard
        if request_key:
            # Canonical JSON handles key order; an omitted scope is expanded
            # before comparison. Never persist untrusted extra request fields.
            data = {k: v for k, v in payload.items() if k != "request_key"}
            data["slide_ids"] = requested
            options["request_signature"] = hashlib.sha256(
                json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if operation == "preview":
            if len(requested) != 1:
                raise HTTPException(status_code=422, detail="预览任务只支持单页")
            expected = payload.get("expected_revision")
            if not isinstance(expected, int) or isinstance(expected, bool):
                raise HTTPException(status_code=422, detail="expected_revision 必须是整数")
            job, _created = self._job_manager.submit_preview(project.id, requested[0],
                {"expected_revision": expected, "include_ai_drafts": payload.get("include_ai_drafts") is True},
                self.prepare_slide, request_key=request_key, **options)
        elif operation == "detect_text":
            run_dir = self._run_dir(project)
            canvas = self._canvas_for(project)
            from project_storage import slide_file

            targets: List[Tuple[str, str, Tuple[int, int], bytes]] = []
            for slide_id in requested:
                image_path = Path(slide_file(run_dir, str(slide_id), VISUAL_DRAFT_FILE))
                try:
                    image_bytes = image_path.read_bytes()
                except OSError:
                    # Keep the page in the result, but never send an empty image to OCR.
                    image_bytes = b""
                targets.append(
                    (str(slide_id), hashlib.sha256(image_bytes).hexdigest(), canvas, image_bytes)
                )
            if not any(target[3] for target in targets):
                label = f"页面 {requested[0]}" if len(requested) == 1 else "所选页面均"
                raise HTTPException(status_code=422, detail=f"{label} 缺少图片,请先在第三步生成")
            job, _created = self._job_manager.submit_detect(
                project.id,
                targets,
                request_key=request_key, **options,
            )
        else:
            job, _created = self._job_manager.submit_plan(
                project.id,
                requested,
                request_key=request_key,
                operation=operation, **options,
            )
        return {
            "job_id": job.id,
            "job_type": job.job_type,
            "error_detail": job.get_payload().get("error_detail"),
            "status": job.status,
            **annotation_job_outcome(job),
        }

    # ------------------------------------------------------------ W3: Prompt 编辑

    def get_prompts(self, db: Session, project_id: str, slide_id: Optional[str] = None) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        if self._prompt_store is None:
            raise HTTPException(status_code=503, detail="勾画 Prompt 模块尚未配置")
        run_dir = self._run_dir(project)
        system_prompt, source = self._prompt_store.effective_system_prompt(run_dir)
        overrides = self._prompt_store.load_overrides(run_dir)
        payload_path = self._prompt_store.prompts_path_for(run_dir)
        current = None
        if isinstance(payload_path, (str, Path)) or payload_path is not None:
            current = self._prompt_store.read_json_file(payload_path)
        revision = int(current.get("revision") or 0) if isinstance(current, dict) else 0
        response: Dict[str, Any] = {
            "builtin_version": self._prompt_store_version(),
            "source": source,
            "revision": revision,
            "builtin_system_prompt": BUILTIN_ANNOTATION_PLAN_SYSTEM_PROMPT,
            "override_system_prompt": overrides.get("plan_system_prompt"),
            "system_prompt": system_prompt,
        }
        # 完整输入预览:基于当前页真实快照(不含凭据)
        if slide_id:
            slide_ids = self._slide_ids_or_404(project)
            if slide_id not in slide_ids:
                raise HTTPException(status_code=404, detail="Slide 不存在")
            preview = self._prompt_preview(project, run_dir, slide_id, system_prompt)
            response["preview"] = preview
        return response

    def _prompt_store_version(self) -> str:
        from annotation_prompt_templates import ANNOTATION_PLAN_PROMPT_VERSION  # noqa: F811

        return ANNOTATION_PLAN_PROMPT_VERSION

    def _prompt_preview(self, project: Project, run_dir: str, slide_id: str, system_prompt: str) -> Dict[str, Any]:
        from annotation_prompt_templates import compose_plan_prompts
        from annotation_spatial import enrich_candidates_with_mask_groups
        from annotation_text_layout import candidate_tokens

        layout = self._layout_builder.load(run_dir, slide_id) if self._layout_builder else None
        candidates = candidate_tokens(layout) if layout else []
        # 与真实 plan 任务(annotation_jobs)一致:语块 id 映射为 beat_id,
        # 否则预览 user payload 里 beat_id 恒为 null。
        beats = [
            {
                "beat_id": beat.get("id"),
                "spoken_text": beat.get("spoken_text"),
                **({"group_id": beat.get("group_id")} if beat.get("group_id") else {}),
            }
            for beat in self._read_beats(project, slide_id)
            if isinstance(beat, dict)
        ]
        beats, candidates = enrich_candidates_with_mask_groups(run_dir, slide_id, candidates, beats)
        canvas = self._canvas_for(project)
        try:
            page = self._store.read_page(run_dir, slide_id, canvas=canvas)
        except AnnotationStoreError:
            page = None
        protected = []
        for item in page.items if page else ():
            if item.protection.source == "manual" or item.protection.locked or item.protection.modified_fields:
                protected.append({
                    "quote": item.anchor.quote if item.anchor else (item.target.quote or ""),
                    "beat_id": item.anchor.beat_id if item.anchor else None,
                    "style": item.style.type,
                    "locked": item.protection.locked,
                    "source": item.protection.source,
                    "target_kind": item.target.kind,
                    "target_candidate_ids": list(item.target.token_ids),
                })
        settings = self._store.read_settings(run_dir) or default_annotation_settings()
        emphasis = settings.defaults.get("emphasis", "moderate")
        if emphasis not in EMPHASIS_LEVELS:
            emphasis = "moderate"
        prompts = compose_plan_prompts(
            system_prompt=system_prompt,
            beats=beats,
            candidates=candidates,
            protected_items=protected,
            emphasis=emphasis,
        )
        return {
            "slide_id": slide_id,
            "user_payload": json.loads(prompts["user"]),
            "candidate_count": len(candidates),
            "beat_count": len(beats),
            "note": "预览不含 API 密钥;实际请求还会附带当前项目的模型配置。",
        }

    def put_prompts(self, db: Session, project_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        if self._prompt_store is None:
            raise HTTPException(status_code=503, detail="勾画 Prompt 模块尚未配置")
        run_dir = self._run_dir(project)
        action = payload.get("action", "save")
        # Serialize the edit with the final stale-input check and publication.
        with self._lock_for(project):
            if action == "reset_default":
                updated = self._prompt_store.reset_override(run_dir, now_iso=self._now_iso())
            else:
                updated = self._prompt_store.save_override(
                    run_dir,
                    payload.get("system_prompt"),
                    expected_revision=payload.get("expected_revision"),
                    now_iso=self._now_iso(),
                )
        return {"revision": updated["revision"], "builtin_version": updated["builtin_version"]}

    def get_job(self, db: Session, project_id: str, job_id: str) -> Dict[str, Any]:
        project = self._project_or_404(db, project_id)
        if self._job_manager is None:
            raise HTTPException(status_code=503, detail="勾画任务引擎尚未配置")
        job = self._deps_job_or_404(project_id, job_id)
        payload = job.get_payload()
        if job.job_type == "annotation_preview" and job.status == "succeeded" and not payload.get("export"):
            from annotation_build import confirmed_output_page, input_snapshot, stale_anchor_issues
            sid = payload.get("slide_id")
            canvas = self._canvas_for(project)
            page = self._store.read_page(self._run_dir(project), sid, canvas=canvas)
            result = payload.get("result") or {}
            directory = self._slide_file(project, sid, "annotations.json").parent
            if result.get("skipped_ai_drafts"):
                page, count = confirmed_output_page(directory, page)
                if count != result["skipped_ai_drafts"]:
                    raise HTTPException(status_code=409, detail={"code": "stale_preview"})
            if (not page or page.revision != result.get("revision") or stale_anchor_issues(directory, page.items)
                    or any(result.get("timeline", {}).get("inputs", {}).get(key) != value
                           for key, value in input_snapshot(directory, page.items, canvas).items())):
                raise HTTPException(status_code=409, detail={"code": "stale_preview"})
        business = annotation_job_outcome(job)
        return {
            "job_id": job.id,
            "job_type": job.job_type,
            "status": job.status,
            "stage": job.stage,
            "progress": job.progress,
            "error_detail": payload.get("error_detail"),
            "error": job.error,
            "retryable": bool(payload.get("retryable") or business.get("retry_slide_ids")),
            **business,
            "result": payload.get("result"),
            "created_at": str(job.created_at or ""),
            "finished_at": str(job.finished_at or ""),
        }

    def cancel_job(self, db: Session, project_id: str, job_id: str) -> Dict[str, Any]:
        self._project_or_404(db, project_id)
        if self._job_manager is None:
            raise HTTPException(status_code=503, detail="勾画任务引擎尚未配置")
        self._deps_job_or_404(project_id, job_id)
        cancelled = self._job_manager.cancel(job_id)
        return {"job_id": job_id, "cancelled": bool(cancelled)}

    def _deps_job_or_404(self, project_id: str, job_id: str):
        job = self._job_manager.get_job(job_id)
        if job is None or job.project_id != project_id or not str(job.job_type).startswith("annotation_"):
            raise HTTPException(status_code=404, detail="任务不存在")
        return job


class _ItemWithStrokesView:
    """时间轴构建器用的只读包装:附加 strokes 字段。"""

    def __init__(self, item, strokes):
        self._item = item
        self.strokes = tuple(strokes)

    def __getattr__(self, name):
        return getattr(self._item, name)


_SERVICE: Optional[AnnotationService] = None


def configure_annotation_service(dependencies: AnnotationServiceDependencies) -> None:
    global _SERVICE
    _SERVICE = AnnotationService(dependencies)


def get_annotation_service() -> AnnotationService:
    if _SERVICE is None:
        raise RuntimeError("annotation service 尚未配置依赖(启动装配缺失)")
    return _SERVICE
