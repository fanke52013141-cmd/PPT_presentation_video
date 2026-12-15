"""Project creation, discovery, mode selection, and deletion."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import json
import logging
from pathlib import Path
from typing import Any, Callable, Optional
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import ArtifactRecord, Chapter, Course, LocalJob, Project
from account_context import get_current_account_id
from agent_idempotency_service import AgentIdempotencyService, IdempotencyConflictError
from project_storage import (
    UnsafeProjectPath,
    project_run_dir,
    safe_identifier,
)
from canvas_profile_service import (
    DEFAULT_CANVAS_PROFILE,
    get_canvas_profile,
    normalize_canvas_profile,
    write_project_canvas_snapshot,
)
from visual_settings_service import (
    PROJECT_VISUAL_SETTINGS_FILE,
    normalize_subtitle_style,
)
from storyboard_planning import normalize_target_duration_sec
from project_config_runtime import MAX_PROJECT_CONFIG_BYTES, ProjectConfigBindingError, load_project_config
from pipeline_lifecycle import read_json_file
from repository_paths import STEP3_IMAGE_PROMPT_TEMPLATE_PATH
from scripts.step3_prompt_policy import STEP3_IMAGE_PROMPTS_FILE, custom_image_prompt
import project_directory_transaction as directory_tx


logger = logging.getLogger("PPTStudio.Projects")


def _workspace_config_status(project: Project) -> dict[str, Any]:
    """Show the effective project references, never prompts, endpoints or keys."""
    try:
        payload = (load_project_config(project) or {}).get("payload", {})
    except ProjectConfigBindingError:
        # A broken binding is not an invitation to modify global defaults.
        return {"legacy_prompt_modules": [], "creation_model_bindings": None}
    refs = payload.get("model_bindings")
    refs = dict(refs) if isinstance(refs, dict) else {}
    tts = payload.get("tts")
    if isinstance(tts, dict) and isinstance(tts.get("connection"), dict):
        refs["tts"] = tts["connection"]
    # Match the two per-stage fallbacks used by the generation services.
    if refs.get("visualization") is None:
        refs["visualization"] = refs.get("storyboard")
    if refs.get("annotation_planning") is None:
        refs["annotation_planning"] = refs.get("ai_mask")
    role_ids = {}
    for role in ("article_generation", "storyboard", "visualization", "image_generation",
                 "ai_mask", "narration_annotation", "annotation_planning", "tts"):
        ref = refs.get(role)
        if isinstance(ref, dict) and isinstance(ref.get("connection_id"), str) and ref["connection_id"].strip():
            role_ids[role] = ref["connection_id"].strip()
    prompts = payload.get("prompts", {})
    aliases = {"storyboard": "script_system", "visualization": "visual_system"}
    missing = []
    for key in ("article_generation", "storyboard", "visualization", "image_generation",
                "narration_annotation", "ai_mask"):
        module = prompts.get(key) if isinstance(prompts, dict) else None
        module = module if isinstance(module, dict) else {}
        value = module.get(aliases.get(key, "system_content"), module.get("system_content"))
        if not isinstance(value, str) or not value.strip():
            missing.append(key)
    if "image_generation" not in missing:
        path = Path(project.run_dir) / "planning" / STEP3_IMAGE_PROMPTS_FILE
        if path.is_file() and custom_image_prompt(
            read_json_file(path), Path(STEP3_IMAGE_PROMPT_TEMPLATE_PATH).read_text(encoding="utf-8-sig")
        ):
            missing.append("image_generation")
    return {"legacy_prompt_modules": missing, "creation_model_bindings": role_ids}


def legacy_prompt_modules(project: Project) -> list[str]:
    return _workspace_config_status(project)["legacy_prompt_modules"]


def _normalize_mode(value: str, name: str, allowed: set[str]) -> str:
    mode = value.strip().lower()
    if mode not in allowed:
        raise HTTPException(status_code=400, detail=f"{name} 必须为 {' 或 '.join(sorted(allowed))}")
    return mode


def _normalize_ai_mode(value: str) -> str:
    return _normalize_mode(value, "ai_mode", {"auto", "manual"})


def _check_presentation_mode(production_mode: str, presentation_mode: str) -> None:
    if production_mode == "one_click" and presentation_mode == "reveal":
        raise HTTPException(status_code=400, detail="一键生成仅支持整页展示；请切换到分步制作后启用元素动画")


class ProjectCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    ai_mode: Optional[str] = "auto"
    canvas_profile: Optional[str] = DEFAULT_CANVAS_PROFILE
    # ``None`` is the intentional default: ordinary projects must keep the
    # current unconstrained Step 2 planning behaviour.
    target_duration_sec: Optional[int] = None
    review_policy: Optional[str] = "none"
    manual_pause_steps: Optional[list[str]] = None
    image_style_template: Optional[str] = "default"
    # Kept for callers using the old API.  New projects start as full-frame.
    mask_enabled: Optional[bool] = False
    production_mode: Optional[str] = "guided"
    presentation_mode: Optional[str] = "full_frame"
    creation_config_package_id: Optional[str] = None
    creation_config_version: Optional[int] = None
    creation_config_overrides: Optional[dict[str, Any]] = None
    # Short aliases are accepted by automation clients; the response always
    # exposes the canonical ``creation_config`` summary.
    config_package_id: Optional[str] = None
    config_package_version: Optional[int] = None
    config_overrides: Optional[dict[str, Any]] = None
    # New projects are normally created from a chapter.  Both fields remain
    # optional for legacy standalone projects and Agent compatibility.
    course_id: Optional[str] = None
    chapter_id: Optional[str] = None

    @field_validator("target_duration_sec")
    @classmethod
    def validate_target_duration_sec(cls, value: Optional[int]) -> Optional[int]:
        return normalize_target_duration_sec(value)


class AiModeUpdate(BaseModel):
    ai_mode: str
    expected_revision: Optional[int] = Field(None, ge=0)


class ProjectUpdate(BaseModel):
    config_package_id: Optional[str] = Field(None, min_length=1, max_length=120)
    expected_config_hash: Optional[str] = Field(None, pattern=r"^[0-9a-f]{64}$")
    expected_revision: Optional[int] = Field(None, ge=0)
    name: Optional[str] = None
    description: Optional[str] = None
    ai_mode: Optional[str] = None
    production_mode: Optional[str] = None
    presentation_mode: Optional[str] = None


@dataclass(frozen=True)
class ProjectDependencies:
    runs_root: Path
    project_audio_confirmed: Callable[[Project], bool]
    resolve_creation_config: Optional[
        Callable[[str, Optional[int], dict[str, Any]], dict[str, Any]]
    ] = None
    write_json_atomic: Optional[Callable[[str | Path, Any], None]] = None
    get_default_creation_config: Optional[Callable[[str, Session], dict[str, Any] | None]] = None
    materialize_image_style: Optional[
        Callable[[Project, dict[str, Any]], dict[str, Any] | None]
    ] = None
    session_factory: Optional[Callable[[], Session]] = None


class ProjectService:
    def __init__(self, dependencies: ProjectDependencies) -> None:
        self.dependencies = dependencies

    def create(
        self,
        payload: ProjectCreate,
        db: Session,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        account_id = account_id or get_current_account_id()
        project_id = (
            str(uuid.uuid4())[:8]
            + "_"
            + datetime.now().strftime("%H%M%S")
        )
        run_dir = project_run_dir(
            self.dependencies.runs_root,
            self.dependencies.runs_root / project_id,
            project_id,
        )
        initial_step_status = {
            str(index): "pending"
            for index in range(1, 9)
        }
        ai_mode = _normalize_ai_mode(payload.ai_mode if payload.ai_mode is not None else "auto")
        canvas_profile = normalize_canvas_profile(payload.canvas_profile)
        target_duration_sec = normalize_target_duration_sec(payload.target_duration_sec)
        review_policy = (payload.review_policy or "none").strip().lower()
        if review_policy not in {"none", "images_and_video", "all_stages"}:
            review_policy = "none"
        # Normalize manual pause steps — only accept known module names.
        # Keeps legacy "mask" for storage compatibility; the orchestrator
        # aliases it to "ai_mask" at read time. The other names mirror
        # _MANUAL_PAUSE_BEFORE_STAGE in one_click_orchestrator.
        _valid_pause = {
            "storyboard",
            "images",
            "ai_mask",
            "mask",
            "narration",
            "tts",
            "annotation",
            "digital_human",
            "render",
        }
        raw_pause = payload.manual_pause_steps or []
        manual_pause = [s for s in raw_pause if s in _valid_pause]
        image_style_template = (payload.image_style_template or "default").strip()
        production_mode = _normalize_mode(
            payload.production_mode if payload.production_mode is not None else "guided",
            "production_mode", {"one_click", "guided"},
        )
        if "presentation_mode" in payload.model_fields_set and payload.presentation_mode is not None:
            presentation_mode = _normalize_mode(payload.presentation_mode, "presentation_mode", {"full_frame", "reveal"})
        else:
            presentation_mode = "reveal" if payload.mask_enabled else "full_frame"
        _check_presentation_mode(production_mode, presentation_mode)
        mask_enabled = int(presentation_mode == "reveal")
        configured_subtitle_style: dict[str, Any] | None = None
        course_id = str(payload.course_id or "").strip() or None
        chapter_id = str(payload.chapter_id or "").strip() or None
        if chapter_id:
            chapter = (
                db.query(Chapter)
                .join(Course, Course.id == Chapter.course_id)
                .filter(
                    Chapter.id == chapter_id,
                    Course.account_id == account_id,
                )
                .first()
            )
            if chapter is None:
                raise HTTPException(status_code=404, detail="章节不存在或不属于当前创作账号")
            if course_id and course_id != chapter.course_id:
                raise HTTPException(status_code=400, detail="章节不属于指定课程")
            course_id = chapter.course_id
        elif course_id:
            course = (
                db.query(Course)
                .filter(Course.id == course_id, Course.account_id == account_id)
                .first()
            )
            if course is None:
                raise HTTPException(status_code=404, detail="课程不存在或不属于当前创作账号")
        creation_config: dict[str, Any] | None = None
        supplied_package_ids = [
            value.strip()
            for value in (
                payload.creation_config_package_id,
                payload.config_package_id,
            )
            if isinstance(value, str) and value.strip()
        ]
        if len(set(supplied_package_ids)) > 1:
            raise HTTPException(status_code=400, detail="创作配置包 ID 不能同时指定不同值")
        config_package_id = supplied_package_ids[0] if supplied_package_ids else None
        config_version = (
            payload.creation_config_version
            if payload.creation_config_version is not None
            else payload.config_package_version
        )
        if (
            payload.creation_config_version is not None
            and payload.config_package_version is not None
            and payload.creation_config_version != payload.config_package_version
        ):
            raise HTTPException(status_code=400, detail="创作配置版本不能同时指定不同值")
        config_overrides = (
            payload.creation_config_overrides
            if payload.creation_config_overrides is not None
            else payload.config_overrides
        )
        if (
            payload.creation_config_overrides is not None
            and payload.config_overrides is not None
            and payload.creation_config_overrides != payload.config_overrides
        ):
            raise HTTPException(status_code=400, detail="创作配置覆盖项不能同时指定不同值")
        if config_overrides is not None and not isinstance(config_overrides, dict):
            raise HTTPException(status_code=400, detail="creation_config_overrides 必须是对象")
        if config_package_id:
            if self.dependencies.resolve_creation_config is None:
                raise HTTPException(status_code=503, detail="创作配置服务尚未配置")
            overrides = config_overrides or {}
            try:
                creation_config = self.dependencies.resolve_creation_config(
                    config_package_id,
                    config_version,
                    overrides,
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"创作配置不可用: {exc}") from exc
        elif self.dependencies.get_default_creation_config is not None:
            default_config = self.dependencies.get_default_creation_config(account_id, db)
            if default_config:
                config_package_id = str(default_config.get("package_id") or "").strip() or None
                # Explicit creation parameters must behave identically whether
                # the package was selected directly or supplied by the account
                # default.  In particular, callers may override a default
                # package's version and/or only selected fields.
                if config_version is None:
                    config_version = default_config.get("version")
                if config_package_id and self.dependencies.resolve_creation_config is not None:
                    try:
                        creation_config = self.dependencies.resolve_creation_config(
                            config_package_id, config_version, config_overrides or {}
                        )
                    except Exception as exc:
                        raise HTTPException(status_code=400, detail=f"账号默认创作配置不可用: {exc}") from exc
        project_snapshot: dict[str, Any] | None = None
        if creation_config is not None:
            project_snapshot = {
                **creation_config,
                "project_overrides": deepcopy(config_overrides or {}),
            }
            if len(json.dumps(project_snapshot, ensure_ascii=False, indent=2).encode("utf-8")) > MAX_PROJECT_CONFIG_BYTES:
                raise HTTPException(status_code=400, detail="项目创作配置快照超过可读取大小")
        if creation_config is None and (config_version is not None or config_overrides):
            raise HTTPException(
                status_code=400,
                detail="指定创作配置版本或覆盖项时必须选择 creation_config_package_id",
            )
        # A creation package is the single owner of pipeline switches.  Once
        # resolved, its current value decides Mask and automatic pause
        # behavior; project creation must not silently replace those choices.
        if creation_config is not None:
            config_payload = creation_config.get("payload")
            if isinstance(config_payload, dict):
                automation = config_payload.get("automation")
                configured_pause = (
                    automation.get("manual_pause_steps")
                    if isinstance(automation, dict)
                    else None
                )
                if isinstance(configured_pause, list):
                    if "manual_pause_steps" not in payload.model_fields_set:
                        manual_pause = [
                            step for step in configured_pause if step in _valid_pause
                        ]
                configured_mode = automation.get("mode") if isinstance(automation, dict) else None
                if (
                    "ai_mode" not in payload.model_fields_set
                    and configured_mode in {"auto", "manual"}
                ):
                    ai_mode = configured_mode
                # ``mask`` is intentionally preserved in the immutable
                # configuration snapshot for package import/export
                # compatibility.  It no longer chooses the presentation mode
                # of a new project: the user selects that in the workspace.
                subtitle = config_payload.get("subtitle")
                if (
                    isinstance(subtitle, dict)
                    and isinstance(subtitle.get("enabled"), bool)
                ):
                    configured_subtitle_style = normalize_subtitle_style(
                        subtitle
                    )
        project = Project(
            id=project_id,
            name=payload.name,
            description=payload.description,
            current_step=1,
            status="active",
            run_dir=str(run_dir),
            account_id=account_id,
            course_id=course_id,
            chapter_id=chapter_id,
            ai_mode=ai_mode,
            canvas_profile=canvas_profile,
            target_duration_sec=target_duration_sec,
            review_policy=review_policy,
            manual_pause_steps=json.dumps(manual_pause),
            image_style_template=image_style_template,
            mask_enabled=mask_enabled,
            production_mode=production_mode,
            presentation_mode=presentation_mode,
            creation_config_package_id=(
                creation_config.get("package_id") if creation_config else None
            ),
            creation_config_version=(
                creation_config.get("version") if creation_config else None
            ),
            creation_config_hash=(
                creation_config.get("content_hash") if creation_config else None
            ),
        )
        project.set_step_status(initial_step_status)
        marker: Path | None = None
        db.add(project)
        try:
            # Flush before touching files: this acquires the SQLite writer and
            # validates within the same transaction that recovery serializes on.
            db.flush()
            marker = directory_tx.begin_creation(self.dependencies.runs_root, run_dir)
            for child in ("inputs", "planning", "slides", "review"):
                (run_dir / child).mkdir(parents=True)
            write_project_canvas_snapshot(project)
            if configured_subtitle_style is not None:
                visual_settings_path = run_dir / PROJECT_VISUAL_SETTINGS_FILE
                visual_settings_payload = {
                    "subtitle_style": configured_subtitle_style,
                    "subtitle_style_source": "package",
                }
                if self.dependencies.write_json_atomic is None:
                    visual_settings_path.write_text(
                        json.dumps(
                            visual_settings_payload,
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                else:
                    self.dependencies.write_json_atomic(
                        visual_settings_path,
                        visual_settings_payload,
                    )
            if project_snapshot is not None:
                snapshot_path = run_dir / "planning" / "project_config.json"
                if self.dependencies.write_json_atomic is None:
                    snapshot_path.write_text(
                        json.dumps(
                            project_snapshot,
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                else:
                    self.dependencies.write_json_atomic(snapshot_path, project_snapshot)
                config_payload = creation_config.get("payload")
                image_style = (
                    config_payload.get("image_style")
                    if isinstance(config_payload, dict)
                    else None
                )
                if (
                    isinstance(image_style, dict)
                    and self.dependencies.materialize_image_style is not None
                ):
                    self.dependencies.materialize_image_style(project, image_style)
            db.commit()
        except Exception:
            db.rollback()
            if marker is not None and db.get(Project, project_id) is None and directory_tx.discard(run_dir):
                directory_tx.discard(marker)
            raise
        if marker is not None:
            directory_tx.discard(marker)
        db.refresh(project)
        canvas = get_canvas_profile(project.canvas_profile)
        return {
            "success": True,
            "project": {
                "id": project.id,
                "name": project.name,
                "description": project.description,
                "current_step": project.current_step,
                "step_status": project.get_step_status(),
                "audio_confirmed": False,
                "ai_mode": project.ai_mode or "auto",
                "canvas_profile": project.canvas_profile or DEFAULT_CANVAS_PROFILE,
                "canvas": canvas,
                "target_duration_sec": project.target_duration_sec,
                "manual_pause_steps": json.loads(project.manual_pause_steps or "[]"),
                "image_style_template": project.image_style_template or "default",
                "mask_enabled": bool(project.mask_enabled if project.mask_enabled is not None else 1),
                "production_mode": project.production_mode or "guided",
                "presentation_mode": project.presentation_mode or "full_frame",
                "creation_config": self._creation_config_summary(project),
                "course_id": project.course_id,
                "chapter_id": project.chapter_id,
            },
        }

    def list(self, db: Session, account_id: str | None = None) -> list[dict[str, Any]]:
        account_id = account_id or get_current_account_id()
        projects = (
            db.query(Project)
            .filter(Project.account_id == account_id)
            .order_by(Project.created_at.desc())
            .all()
        )
        return [
            {
                "id": project.id,
                "name": project.name,
                "description": project.description,
                "current_step": project.current_step,
                "status": project.status,
                "step_status": project.get_step_status(),
                "audio_confirmed": (
                    self.dependencies.project_audio_confirmed(project)
                ),
                "ai_mode": project.ai_mode or "auto",
                "canvas_profile": project.canvas_profile or DEFAULT_CANVAS_PROFILE,
                "canvas": get_canvas_profile(project.canvas_profile),
                "target_duration_sec": project.target_duration_sec,
                "created_at": project.created_at.isoformat(),
                "manual_pause_steps": json.loads(project.manual_pause_steps or "[]"),
                "image_style_template": project.image_style_template or "default",
                "mask_enabled": bool(project.mask_enabled if project.mask_enabled is not None else 1),
                "production_mode": project.production_mode or "guided",
                "presentation_mode": project.presentation_mode or "full_frame",
                "creation_config": self._creation_config_summary(project),
                "course_id": project.course_id,
                "chapter_id": project.chapter_id,
            }
            for project in projects
        ]

    def get(self, project_id: str, db: Session, account_id: str | None = None) -> dict[str, Any]:
        project = self._project(project_id, db, account_id or get_current_account_id())
        return {
            "id": project.id,
            "name": project.name,
            "description": project.description,
            "current_step": project.current_step,
            "status": project.status,
            "step_status": project.get_step_status(),
            "audio_confirmed": (
                self.dependencies.project_audio_confirmed(project)
            ),
            "run_dir": project.run_dir,
            "ai_mode": project.ai_mode or "auto",
            "canvas_profile": project.canvas_profile or DEFAULT_CANVAS_PROFILE,
            "canvas": get_canvas_profile(project.canvas_profile),
            "target_duration_sec": project.target_duration_sec,
            "manual_pause_steps": json.loads(project.manual_pause_steps or "[]"),
            "image_style_template": project.image_style_template or "default",
            "mask_enabled": bool(project.mask_enabled if project.mask_enabled is not None else 1),
            "production_mode": project.production_mode or "guided",
            "presentation_mode": project.presentation_mode or "full_frame",
            "creation_config": self._creation_config_summary(project),
            **_workspace_config_status(project),
            "revision": project.revision,
            "course_id": project.course_id,
            "chapter_id": project.chapter_id,
        }

    @staticmethod
    def _creation_config_summary(project: Project) -> dict[str, Any] | None:
        package_id = getattr(project, "creation_config_package_id", None)
        if not package_id:
            return None
        return {
            "package_id": package_id,
            "version": getattr(project, "creation_config_version", None),
            "content_hash": getattr(project, "creation_config_hash", None),
        }

    def get_ai_mode(
        self,
        project_id: str,
        db: Session,
    ) -> dict[str, str]:
        project = self._project(project_id, db, get_current_account_id())
        return {"ai_mode": project.ai_mode or "auto"}

    def update_ai_mode(
        self,
        project_id: str,
        payload: AiModeUpdate,
        db: Session,
    ) -> dict[str, Any]:
        project, _ = self.apply_update(
            project_id, ProjectUpdate(ai_mode=payload.ai_mode, expected_revision=payload.expected_revision), db,
        )
        return {"success": True, "ai_mode": project.ai_mode, "revision": project.revision}

    def apply_update(self, project_id: str, payload: ProjectUpdate, db: Session) -> tuple[Project, bool]:
        """Single Web/Agent metadata edit command and optimistic write boundary."""
        if payload.config_package_id is not None or payload.expected_config_hash is not None:
            from project_config_binding import apply_project_package
            from project_execution_guard import project_execution_guard

            with project_execution_guard(project_id):
                project = self._project(project_id, db, get_current_account_id())
                return project, apply_project_package(project, payload, db, self.dependencies)
        project = self._project(project_id, db, get_current_account_id())
        changes: dict[str, Any] = {}
        if payload.name is not None:
            changes["name"] = payload.name.strip()
        if payload.description is not None:
            changes["description"] = payload.description
        if payload.ai_mode is not None:
            changes["ai_mode"] = _normalize_ai_mode(payload.ai_mode)
        production_mode = (
            _normalize_mode(payload.production_mode, "production_mode", {"one_click", "guided"})
            if payload.production_mode is not None else project.production_mode or "guided"
        )
        if payload.production_mode is not None:
            changes["production_mode"] = production_mode
            if production_mode == "one_click":
                changes.update(presentation_mode="full_frame", mask_enabled=0)
        if payload.presentation_mode is not None:
            presentation_mode = _normalize_mode(payload.presentation_mode, "presentation_mode", {"full_frame", "reveal"})
            _check_presentation_mode(production_mode, presentation_mode)
            changes.update(presentation_mode=presentation_mode, mask_enabled=int(presentation_mode == "reveal"))
        try:
            AgentIdempotencyService.check_revision(project, payload.expected_revision)
            if all(getattr(project, name) == value for name, value in changes.items()):
                return project, False
            AgentIdempotencyService.bump_revision(db, project)
            for name, value in changes.items():
                setattr(project, name, value)
            db.commit()
            db.refresh(project)
            return project, True
        except IdempotencyConflictError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409, detail={**exc.details, "message": str(exc)},
            ) from exc

    def update(
        self, project_id: str, payload: ProjectUpdate, db: Session,
    ) -> dict[str, Any]:
        project, _ = self.apply_update(project_id, payload, db)
        return {
            "success": True,
            "project": {
                "id": project.id,
                "name": project.name,
                "description": project.description,
                "ai_mode": project.ai_mode or "auto",
                "production_mode": project.production_mode or "guided",
                "presentation_mode": project.presentation_mode or "full_frame",
                "revision": project.revision,
                "creation_config": self._creation_config_summary(project),
            },
        }

    def delete(
        self, project_id: str, db: Session, account_id: str | None = None,
    ) -> dict[str, Any]:
        from project_execution_guard import project_execution_guard

        with project_execution_guard(project_id):
            return self._delete_under_lease(project_id, db, account_id)

    def _delete_under_lease(
        self,
        project_id: str,
        db: Session,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        from one_click_orchestrator import active_one_click_operation_id

        project = self._project(project_id, db, account_id or get_current_account_id())
        if active_one_click_operation_id(project):
            raise HTTPException(status_code=409, detail="项目正在一键生成，请暂停并等待任务结束后再删除。")
        # 拒绝在活跃渲染/一键生成任务期间删除，避免渲染线程重建
        # 已删除目录（幽灵目录）或对已删除记录继续写库。
        active_job = (
            db.query(LocalJob)
            .filter(
                LocalJob.project_id == project_id,
                LocalJob.status.in_(("queued", "running")),
            )
            .first()
        )
        if active_job is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "项目仍有正在进行的渲染任务，请先等待完成或取消后再删除。"
                ),
            )
        try:
            run_dir = project_run_dir(
                self.dependencies.runs_root,
                project.run_dir,
                project.id,
            )
        except UnsafeProjectPath as exc:
            # Old records can outlive a temporary or moved runs directory.
            # Only remove the record when neither location contains project files.
            if not self._is_missing_run_record(project):
                raise HTTPException(
                    status_code=500,
                    detail="项目目录与当前工作区不匹配，请先核对项目文件位置。",
                ) from exc
            run_dir = None
        staged: Path | None = None
        try:
            db.query(ArtifactRecord).filter(
                ArtifactRecord.project_id == project_id,
            ).delete(synchronize_session=False)
            db.query(LocalJob).filter(LocalJob.project_id == project_id).delete(
                synchronize_session=False,
            )
            db.delete(project)
            db.flush()
            if run_dir is not None and run_dir.exists():
                staged = directory_tx.stage_deletion(self.dependencies.runs_root, run_dir)
            db.commit()
        except Exception as exc:
            db.rollback()
            if staged is not None and db.get(Project, project_id) is not None:
                try:
                    directory_tx.restore_staged_directory(staged, run_dir)
                except OSError:
                    logger.exception("Project directory kept in recovery journal for %s", project_id)
            raise HTTPException(status_code=500, detail="项目未能完整删除，请检查后重试") from exc
        if staged is not None:
            directory_tx.discard(staged)
        # Render's runtime shadow is a rebuildable cache, not user material.
        runtime_cache = (
            Path(__file__).resolve().parent
            / "scripts" / "remotion" / "public" / "runtime" / project_id
        )
        directory_tx.discard(runtime_cache)
        return {"success": True, "message": "项目删除成功"}

    def reconcile_project_directories(self, db: Session) -> None:
        root = self.dependencies.runs_root
        if not (root / ".project-transactions").is_dir():
            return
        # Do not reconcile a staging directory while another worker is deleting
        # or creating its row. SQLite serializes this with the workers' flushes.
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            def project_exists(project_id: str, path: Path) -> bool:
                project = db.get(Project, project_id)
                if project is None:
                    return False
                try:
                    return project_run_dir(root, project.run_dir, project_id) == path
                except UnsafeProjectPath:
                    # An unexpected/moved project is not a license to erase its
                    # journal. Leave manual recovery available.
                    raise ValueError("Project recovery path does not match the stored row")
            directory_tx.reconcile(root, project_exists)
        finally:
            db.rollback()

    def _is_missing_run_record(self, project: Project) -> bool:
        try:
            project_id = safe_identifier(project.id, label="project_id")
            recorded = Path(project.run_dir).expanduser()
            current = Path(self.dependencies.runs_root) / project_id
            if not recorded.is_absolute() or recorded.name != project_id:
                return False
            for path in (recorded, current):
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                return False
            return True
        except (OSError, UnsafeProjectPath):
            return False

    @staticmethod
    def _project(project_id: str, db: Session, account_id: str = "default") -> Project:
        project = (
            db.query(Project)
            .filter(Project.id == project_id, Project.account_id == account_id)
            .first()
        )
        if not project:
            raise HTTPException(status_code=404, detail="项目不存在")
        return project


_SERVICE: ProjectService | None = None


def configure_project_service(
    dependencies: ProjectDependencies,
) -> ProjectService:
    global _SERVICE
    service = ProjectService(dependencies)
    if dependencies.session_factory is not None:
        with dependencies.session_factory() as db:
            service.reconcile_project_directories(db)
    _SERVICE = service
    return service


def get_project_service() -> ProjectService:
    if _SERVICE is None:
        raise RuntimeError("Project service has not been configured")
    return _SERVICE
