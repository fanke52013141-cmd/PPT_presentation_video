"""Apply a saved creation package to one existing project, never run a stage."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import uuid

from fastapi import HTTPException
from sqlalchemy.orm import Session

from agent_idempotency_service import AgentIdempotencyService, IdempotencyConflictError
from database import LocalJob, Project
from local_configuration_lock import configuration_lock
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from project_config_runtime import MAX_PROJECT_CONFIG_BYTES, _legacy_override_delta, _read_project_snapshot
from project_execution_guard import has_project_operation
from project_storage import UnsafeProjectPath, planning_path, project_run_dir


def _require_idle(project: Project, db: Session) -> None:
    import generation_control
    from image_workflow_service import active_slide_image_generation
    from one_click_orchestrator import active_one_click_operation_id

    if (active_one_click_operation_id(project) or has_project_operation(project.id)
            or any(generation_control.status(project.id, kind)["active"] for kind in generation_control.KINDS)
            or active_slide_image_generation(project.id)
            or db.query(LocalJob.id).filter(
                LocalJob.project_id == project.id, LocalJob.status.in_(("queued", "running")),
            ).first()):
        raise HTTPException(409, "项目有任务正在排队或生成，请等任务结束后再应用配置包。")


def _project_overrides(project, current, resolve):
    """Match runtime precedence, but never guess overrides on a damaged legacy snapshot."""
    if current is None:
        return {}
    old_id = project.creation_config_package_id
    if current.get("package_id") not in (None, "", old_id):
        raise HTTPException(409, "项目的配置快照与原配置包不一致，请先恢复快照。")
    if "project_overrides" in current:
        if not isinstance(current["project_overrides"], dict):
            raise HTTPException(409, "旧项目覆盖项不可读，请先恢复配置快照。")
        return deepcopy(current["project_overrides"])
    source_hash = current.get("source_content_hash")
    if source_hash and current.get("content_hash") == source_hash:
        return {}
    # Pre-override snapshots do not distinguish project edits from package
    # defaults. Only reconstruct the delta when the original can be proved.
    if old_id and source_hash:
        try:
            old = resolve(old_id, current.get("version"), {})
        except ValueError:
            old = {}
        if old.get("source_content_hash") == source_hash:
            return _legacy_override_delta(old["payload"], current["payload"])
    raise HTTPException(409, "旧配置的覆盖项无法区分，未替换原设置。请先恢复原配置包或项目快照。")


def _check_connections(payload: dict) -> None:
    """Only check local active metadata. No credentials, generation or provider probes."""
    from model_connection_service import bind_model_connection

    references = dict(payload.get("model_bindings") or {})
    tts = (payload.get("tts") or {}).get("connection")
    if tts:
        references["tts"] = tts
    seen = set()
    for key, ref in references.items():
        kind = {"image_generation": "image", "tts": "tts"}.get(key, "text")
        if (ref["connection_id"], kind) in seen:
            continue
        seen.add((ref["connection_id"], kind))
        try:
            connection = bind_model_connection(ref["connection_id"])
            if connection.kind != kind:
                raise ValueError("wrong model kind")
        except (KeyError, ValueError) as exc:
            label = {"text": "文本", "image": "图片", "tts": "语音"}[kind]
            raise HTTPException(409, f"{label}模型连接不可用，请在配置包中选择已启用的{label}模型。") from exc


def _restore_snapshot(path: Path, original: bytes | None) -> None:
    if original is None:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.restore")
    try:
        temporary.write_bytes(original)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def apply_project_package(project: Project, command, db: Session, dependencies) -> bool:
    """Caller holds project_execution_guard, the same lock as one-click start/delete."""
    if not command.config_package_id or not command.expected_config_hash or command.expected_revision is None:
        raise HTTPException(400, "应用配置包须先读取项目版本和配置包内容版本。")
    if any(getattr(command, key) is not None for key in (
        "name", "description", "ai_mode", "production_mode", "presentation_mode",
    )):
        raise HTTPException(400, "应用配置包与修改视频设定请分开提交。")
    resolve = dependencies.resolve_creation_config
    if resolve is None:
        raise HTTPException(503, "创作配置服务尚未就绪。")
    try:
        root = project_run_dir(dependencies.runs_root, project.run_dir, project.id)
        path = planning_path(root, "project_config.json")
        if path != root / "planning" / "project_config.json" or not root.is_dir():
            raise UnsafeProjectPath("invalid snapshot location")
    except UnsafeProjectPath as exc:
        raise HTTPException(409, "项目目录或快照路径异常，未改变创作配置。") from exc
    _require_idle(project, db)
    # Match the established order: project lifecycle, artifacts, config, SQLite.
    with project_artifact_lock(root), configuration_lock:
        try:
            AgentIdempotencyService.check_revision(project, command.expected_revision)
            raw = _read_project_snapshot(project)
            if raw is None and (path.exists() or project.creation_config_package_id):
                raise HTTPException(409, "项目配置快照缺失或不可读，未覆盖原项目。请先恢复快照。")
            overrides = _project_overrides(project, raw, resolve)
            try:
                effective = resolve(command.config_package_id, None, overrides)
            except ValueError as exc:
                raise HTTPException(409, "配置包不存在、已归档或不兼容项目覆盖项，请刷新后重新选择。") from exc
            if effective["source_content_hash"] != command.expected_config_hash:
                raise HTTPException(409, "配置包在确认期间已变化，请重新打开并核对后再应用。")
            if project.creation_config_package_id == effective["package_id"]:
                return False  # Active packages already follow saved edits.
            _check_connections(effective["payload"])
            snapshot = {**effective, "project_overrides": overrides}
            # Older visual_settings files have no provenance. Preserve the
            # original baseline for detecting *only* their manual differences.
            previous = raw or {}
            snapshot["legacy_subtitle_base"] = previous.get(
                "legacy_subtitle_base", previous.get("payload", {}).get("subtitle", {}),
            )
            if len((json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode()) > MAX_PROJECT_CONFIG_BYTES:
                raise HTTPException(400, "当前配置包与项目覆盖项合并后过大，未应用。")
            old_bytes = path.read_bytes() if raw is not None else None
            AgentIdempotencyService.bump_revision(db, project)
            project.creation_config_package_id = effective["package_id"]
            project.creation_config_version = effective["version"]
            project.creation_config_hash = effective["content_hash"]
            db.flush()
            try:
                (dependencies.write_json_atomic or write_json_atomic)(path, snapshot)
                db.commit()
            except Exception as exc:
                db.rollback()
                if (path.read_bytes() if path.is_file() else None) != old_bytes:
                    _restore_snapshot(path, old_bytes)
                raise HTTPException(500, "配置未能保存，已恢复原绑定。请重试。") from exc
        except IdempotencyConflictError as exc:
            db.rollback()
            raise HTTPException(409, {**exc.details, "message": "项目已变化，请重新核对后再应用。"}) from exc
        except Exception:
            db.rollback()
            raise
    db.refresh(project)
    return True
