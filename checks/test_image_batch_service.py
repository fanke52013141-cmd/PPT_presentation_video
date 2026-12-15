from __future__ import annotations

import json
import threading
import time
from uuid import uuid4

from fastapi import HTTPException
import pytest

from account_context import account_scope, get_current_account_id
from database import LocalJob, Project, SessionLocal
import image_batch_service as batch
from image_batch_contracts import ImageBatchRequest
from image_workflow_service import step3_image_batch_plan


@pytest.fixture
def queued_project(tmp_path, monkeypatch):
    slide_ids = [f"slide_{number:03d}" for number in range(1, 5)]
    path = tmp_path / "planning" / "visual_contract.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"slides": [{"slide_id": sid} for sid in slide_ids]}))
    project_id = uuid4().hex
    with SessionLocal() as db:
        db.add(Project(id=project_id, run_dir=str(tmp_path), name="Image batch"))
        db.commit()
    monkeypatch.setattr(batch.images, "get_slide_prompts", lambda *_, **_kw: {
        "prompts": [{"slide_id": sid, "prompt": f"prompt-{sid}", "input_version": f"snapshot-{sid}"} for sid in slide_ids],
    })
    monkeypatch.setattr(batch.images, "step3_image_batch_plan", lambda _project, requested, **_kw: (2, slide_ids[0] if slide_ids[0] in requested else None))
    return project_id, slide_ids


def wait_for_terminal(project_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with SessionLocal() as db:
            job = batch.get_latest(project_id, db).job
        if job.status not in batch.ACTIVE:
            return job
        time.sleep(0.01)
    pytest.fail("image batch did not finish")


def test_batch_reconnect_replay_anchor_and_parallel_pages(queued_project, monkeypatch):
    project_id, ids = queued_project
    anchor_entered, release_anchor = threading.Event(), threading.Event()
    workers = threading.Barrier(2)
    lock = threading.Lock()
    calls = []

    def generate(_project_id, slide_id, prompt, preview, db, *, expected_input_version, expected_version):
        assert expected_version
        assert not preview and expected_input_version == f"snapshot-{slide_id}" and get_current_account_id() == "default"
        assert prompt == f"prompt-{slide_id}"
        with lock:
            calls.append(slide_id)
        if slide_id == ids[0]:
            anchor_entered.set()
            assert release_anchor.wait(5)
        elif slide_id in ids[1:3]:
            workers.wait(5)
        return {"success": True}

    monkeypatch.setattr(batch.images, "generate_slide_image", generate)
    request = ImageBatchRequest(request_id=uuid4())
    with SessionLocal() as db:
        started = batch.submit(project_id, request, db)
    try:
        assert anchor_entered.wait(5)
        assert calls == ids[:1]
        with SessionLocal() as reconnected:
            latest = batch.get_latest(project_id, reconnected).job
            assert latest.job_id == started.job_id
            assert latest.running_slide_ids == ids[:1]
            assert batch.submit(project_id, request, reconnected).job_id == started.job_id
            with pytest.raises(HTTPException) as conflict:
                batch.submit(project_id, ImageBatchRequest(request_id=uuid4()), reconnected)
            assert conflict.value.status_code == 409
        with account_scope("other-account"), SessionLocal() as outsider:
            with pytest.raises(HTTPException) as forbidden:
                batch.stop(project_id, started.job_id, outsider)
            assert forbidden.value.status_code == 404
    finally:
        release_anchor.set()
    finished = wait_for_terminal(project_id)
    assert finished.status == "succeeded"
    assert sorted(calls) == ids
    assert sorted(item.slide_id for item in finished.outcomes if item.success) == ids


def test_batch_stop_keeps_in_flight_page(queued_project, monkeypatch):
    project_id, ids = queued_project
    entered, release = threading.Event(), threading.Event()

    def generate(*_args, **_kwargs):
        entered.set()
        assert release.wait(5)
        return {"success": True}

    monkeypatch.setattr(batch.images, "generate_slide_image", generate)
    with SessionLocal() as db:
        started = batch.submit(project_id, ImageBatchRequest(request_id=uuid4()), db)
    try:
        assert entered.wait(5)
        with SessionLocal() as db:
            assert batch.stop(project_id, started.job_id, db).stop_requested
    finally:
        release.set()
    finished = wait_for_terminal(project_id)
    assert finished.status == "cancelled"
    assert [item.slide_id for item in finished.outcomes] == ids[:1]


def test_recovery_does_not_resubmit_paid_pages(queued_project):
    project_id, ids = queued_project
    with SessionLocal() as db:
        db.add(LocalJob(
            id=uuid4().hex, project_id=project_id, job_type=batch.JOB_TYPE,
            status="running", payload_json=json.dumps({
                "slide_ids": ids, "running": ids[:1], "outcomes": [], "stop_requested": False,
            }),
        ))
        db.commit()
    batch.recover_interrupted()
    with SessionLocal() as db:
        assert batch.get_latest(project_id, db).job.status == "interrupted"


def test_text_only_relay_anchors_before_fanning_out_even_with_project_refs(queued_project, monkeypatch):
    project_id, ids = queued_project
    monkeypatch.setattr(batch.images, "_project_image_runtime", lambda _p: {
        "base_url": "https://api.999555999.com/v1",
        "model": "gpt-image-2.6",
        "public_config": {"supports_reference_images": True},
    })
    monkeypatch.setattr(batch.images, "project_reference_paths", lambda _p: ["style_reference_01.png"])
    monkeypatch.setattr(batch.images, "read_current_slide_ids_or_404", lambda _p: ids)
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        assert step3_image_batch_plan(project, ids, workers=5) == (2, ids[0])


def test_missing_only_and_explicit_batch_replacement(queued_project, tmp_path, monkeypatch):
    project_id, ids = queued_project
    first = tmp_path / "slides" / ids[0] / "visual_draft.png"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"ready")
    versions = {}
    def generate(_pid, sid, *_, **kw):
        versions[sid] = kw["expected_version"]
        return {"success": True}
    monkeypatch.setattr(batch.images, "generate_slide_image", generate)
    request = ImageBatchRequest(request_id=uuid4())
    with SessionLocal() as db:
        missing = batch.submit(project_id, request, db)
        assert missing.slide_ids == ids[1:]
        assert missing.skipped_existing_slide_ids == ids[:1]
        assert missing.skip_reason
    assert wait_for_terminal(project_id).status == "succeeded"
    assert set(versions) == set(ids[1:])
    order = batch.images.step3_image_assignment_version(str(tmp_path), ids)
    full = ImageBatchRequest(request_id=uuid4(), slide_ids=ids, replace_existing=True, expected_order_version=order)
    with SessionLocal() as db:
        for payload, code in [
            (ImageBatchRequest(request_id=uuid4(), slide_ids=ids[:1]), 409),
            (ImageBatchRequest(request_id=uuid4(), replace_existing=True), 422),
            (full.model_copy(update={"expected_order_version": "stale"}), 409),
            (full.model_copy(update={"request_id": request.request_id}), 409),
        ]:
            with pytest.raises(HTTPException) as error:
                batch.submit(project_id, payload, db)
            assert error.value.status_code == code
        job = batch.submit(project_id, full, db)
    assert wait_for_terminal(project_id).status == "succeeded"
    assert versions[ids[0]] == batch.preview_image_change(str(tmp_path), ids[0])["version"]
    first.write_bytes(b"new")
    with SessionLocal() as db:
        assert batch.submit(project_id, full, db).job_id == job.job_id
        with pytest.raises(HTTPException) as conflict:
            batch.submit(project_id, full.model_copy(update={"request_id": uuid4()}), db)
        assert conflict.value.status_code == 409
