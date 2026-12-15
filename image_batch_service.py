"""Persistent Step 3 batch jobs, shared by the workspace and Agent adapters."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
import json
import logging
from pathlib import Path
from threading import Lock, Thread

from fastapi import HTTPException
from sqlalchemy.orm import Session

from account_context import account_scope
from artifact_fingerprint import sha256_file
from database import LocalJob, SessionLocal
from image_batch_contracts import ImageBatchLatest, ImageBatchOutcome, ImageBatchRequest, ImageBatchStatus
from image_change_preview import preview_image_change
from pipeline_lifecycle import project_artifact_lock
import image_workflow_service as images
from project_path_service import project_or_404, read_current_slide_ids_or_404


JOB_TYPE = "image_batch"
ACTIVE = ("queued", "running")
_lock = Lock()
logger = logging.getLogger(__name__)


def _status(row: LocalJob) -> ImageBatchStatus:
    payload = row.get_payload()
    return ImageBatchStatus(
        job_id=row.id, status=row.status,
        slide_ids=payload["slide_ids"], running_slide_ids=payload["running"] if row.status in ACTIVE else [],
        skipped_existing_slide_ids=payload.get("skipped_existing_slide_ids", []),
        skip_reason="已有图片，未勾选重绘" if payload.get("skipped_existing_slide_ids") else "",
        outcomes=payload["outcomes"], stop_requested=payload["stop_requested"], error=row.error or "",
    )


def _latest(db: Session, project_id: str):
    return db.query(LocalJob).filter_by(project_id=project_id, job_type=JOB_TYPE).order_by(
        LocalJob.created_at.desc(), LocalJob.id.desc(),
    )


def has_active_image_batch(project_id: str, db: Session) -> bool:
    return db.query(LocalJob.id).filter(
        LocalJob.project_id == project_id, LocalJob.job_type == JOB_TYPE, LocalJob.status.in_(ACTIVE),
    ).first() is not None


def submit(project_id: str, payload: ImageBatchRequest, db: Session) -> ImageBatchStatus:
    project = project_or_404(db, project_id)
    job_id = f"imgbatch_{payload.request_id.hex}"
    with _lock, project_artifact_lock(project.run_dir):
        existing = db.get(LocalJob, job_id)
        if existing:
            if (
                existing.project_id != project_id or existing.job_type != JOB_TYPE
                or existing.get_payload().get("requested_slide_ids") != payload.slide_ids
                or existing.get_payload().get("replace_existing", False) != payload.replace_existing
                or existing.get_payload().get("expected_order_version") != payload.expected_order_version
            ):
                raise HTTPException(409, "批量任务请求编号已被使用")
            return _status(existing)
        if has_active_image_batch(project_id, db):
            raise HTTPException(409, "此项目已有批量生图任务")
        contract_path = Path(project.run_dir) / "planning" / "visual_contract.json"
        contract_hash = sha256_file(contract_path)
        current_ids = read_current_slide_ids_or_404(project)
        requested = payload.slide_ids if payload.slide_ids is not None else current_ids
        if len(set(requested)) != len(requested) or any(sid not in current_ids for sid in requested):
            raise HTTPException(422, "批量任务包含重复或不存在的页面")
        if payload.replace_existing and (not payload.slide_ids or not payload.expected_order_version):
            raise HTTPException(422, "重绘前请明确选中页面，并核对最新图片版本")
        if payload.expected_order_version and payload.expected_order_version != images.step3_image_assignment_version(
            project.run_dir, current_ids,
        ):
            raise HTTPException(409, "分镜或图片已变化，本次未提交。请刷新后重新核对范围")
        # Individual page versions include the manual Mask and annotations.
        # Check again before the model call AND before applying each result.
        previews = {sid: preview_image_change(project.run_dir, sid) for sid in requested}
        skipped = []
        if not payload.replace_existing:
            skipped = [sid for sid in requested if previews[sid]["has_image"]]
            requested = [sid for sid in requested if not previews[sid]["has_image"]]
            if not requested:
                raise HTTPException(409, {
                    "message": "所选页面已有图片，未发起生图。如需重绘，请先确认替换范围",
                    "skipped_existing_slide_ids": skipped, "skip_reason": "已有图片，未勾选重绘",
                })
        prompts = {item["slide_id"]: item for item in images.get_slide_prompts(project_id, db, include_input_versions=True)["prompts"]}
        if any(not prompts.get(sid, {}).get("prompt") or not prompts.get(sid, {}).get("input_version") for sid in requested):
            raise HTTPException(422, "部分页面缺少生图提示词")

        workers, anchor = images.step3_image_batch_plan(project, requested, workers=2)
        tasks = [
            (sid, prompts[sid]["prompt"], prompts[sid]["input_version"], previews[sid]["version"])
            for sid in requested
        ]
        if not contract_hash or sha256_file(contract_path) != contract_hash:
            raise HTTPException(409, "分镜已变化，请重新提交")
        account_id = project.account_id
        row = LocalJob(
            id=job_id, project_id=project_id, job_type=JOB_TYPE,
            payload_json=json.dumps({
                "requested_slide_ids": payload.slide_ids, "slide_ids": requested,
                "replace_existing": payload.replace_existing, "expected_order_version": payload.expected_order_version,
                "skipped_existing_slide_ids": skipped,
                "outcomes": [], "running": [], "stop_requested": False,
            }),
        )
        db.add(row)
        db.commit()
        status = _status(row)
        worker = Thread(
            target=_run, name=job_id, daemon=True,
            args=(job_id, project_id, account_id, tasks, workers, anchor, contract_path, contract_hash),
        )
        try:
            worker.start()
        except RuntimeError:
            _finish(row, "failed", "无法启动批量生图任务")
            db.commit()
            raise HTTPException(503, row.error) from None
        return status


def get_latest(project_id: str, db: Session) -> ImageBatchLatest:
    project_or_404(db, project_id)
    row = _latest(db, project_id).first()
    return ImageBatchLatest(job=_status(row) if row else None)


def stop(project_id: str, job_id: str, db: Session) -> ImageBatchStatus:
    project_or_404(db, project_id)
    with _lock:
        row = db.query(LocalJob).filter_by(project_id=project_id, id=job_id, job_type=JOB_TYPE).first()
        if row is None:
            raise HTTPException(404, "批量生图任务不存在")
        if row.status in ACTIVE:
            payload = row.get_payload()
            payload["stop_requested"] = True
            row.payload_json = json.dumps(payload)
            db.commit()
        return _status(row)


def _finish(row: LocalJob, status: str, error: str | None = None) -> None:
    row.status = row.stage = status
    row.finished_at = datetime.now()
    row.error = error
    if status == "succeeded":
        row.progress = 100


def recover_interrupted() -> None:
    """Mark requests interrupted on restart without replaying paid writes of unknown result."""
    with SessionLocal() as db:
        for row in db.query(LocalJob).filter(LocalJob.job_type == JOB_TYPE, LocalJob.status.in_(ACTIVE)):
            _finish(row, "interrupted", "服务已重启，请检查已保存的页面后重新提交")
        db.commit()


def _generate(project_id, account_id, task, contract_path, contract_hash):
    slide_id, prompt, input_version, expected_version = task
    with account_scope(account_id), SessionLocal() as db:
        if not contract_hash or sha256_file(contract_path) != contract_hash:
            return ImageBatchOutcome(slide_id=slide_id, success=False, error="分镜已变化")
        try:
            result = images.generate_slide_image(
                project_id, slide_id, prompt, False, db,
                expected_input_version=input_version, expected_version=expected_version,
            )
            if result.get("success"):
                return ImageBatchOutcome(slide_id=slide_id, success=True)
        except HTTPException as exc:
            detail = exc.detail
            if isinstance(detail, dict):
                detail = detail.get("message")
            error = detail if isinstance(detail, str) else "图片生成失败"
            return ImageBatchOutcome(slide_id=slide_id, success=False, error=error[:300])
        except Exception:
            logger.exception("Image batch page failed: %s", slide_id)
        return ImageBatchOutcome(slide_id=slide_id, success=False, error="图片生成失败")


def _record(job_id, *, started=(), completed=()):
    with _lock, SessionLocal() as db:
        row = db.get(LocalJob, job_id)
        payload = row.get_payload()
        if not payload["stop_requested"]:
            payload["running"].extend(started)
        for result in completed:
            payload["running"].remove(result.slide_id)
            payload["outcomes"].append(result.model_dump())
        row.payload_json = json.dumps(payload, ensure_ascii=False)
        row.progress = round(100 * len(payload["outcomes"]) / len(payload["slide_ids"]))
        db.commit()
        return payload["stop_requested"]


def _run(job_id, project_id, account_id, tasks, workers, anchor, contract_path, contract_hash):
    def generate(task):
        return _generate(project_id, account_id, task, contract_path, contract_hash)

    try:
        with _lock, SessionLocal() as db:
            row = db.get(LocalJob, job_id)
            row.status = row.stage = "running"
            row.started_at = datetime.now()
            db.commit()

        if anchor:
            anchor_task = next(task for task in tasks if task[0] == anchor)
            tasks = [task for task in tasks if task[0] != anchor]
            if not _record(job_id, started=[anchor]):
                _record(job_id, completed=[generate(anchor_task)])

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=job_id) as executor:
            remaining = iter(tasks)
            running = set()
            exhausted = False
            while running or not exhausted:
                while not exhausted and len(running) < workers:
                    task = next(remaining, None)
                    if task is None or _record(job_id, started=[task[0]]):
                        exhausted = True
                    else:
                        running.add(executor.submit(generate, task))
                if running:
                    done, running = wait(running, return_when=FIRST_COMPLETED)
                    _record(job_id, completed=[future.result() for future in done])

        with _lock, SessionLocal() as db:
            row = db.get(LocalJob, job_id)
            payload = row.get_payload()
            if len(payload["outcomes"]) < len(payload["slide_ids"]):
                _finish(row, "cancelled")
            elif any(not item["success"] for item in payload["outcomes"]):
                _finish(row, "failed", "部分页面生成失败")
            else:
                _finish(row, "succeeded")
            db.commit()
    except Exception:
        logger.exception("Batch image job failed: %s", job_id)
        with _lock, SessionLocal() as db:
            row = db.get(LocalJob, job_id)
            if row is not None:
                _finish(row, "failed", "批量任务异常退出，请检查已保存的图片")
                db.commit()
