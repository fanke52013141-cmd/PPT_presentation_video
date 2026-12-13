"""Observable regressions from the two-page Agent acceptance test."""
import json
import time

from checks.agent.test_full_workflow_mocked import api, invoke  # noqa: F401


def _fixture(monkeypatch):
    from annotation_service import get_annotation_service
    from checks.test_annotation_routes import _make_project
    from checks.test_annotation_jobs import build_real_layout
    from annotation_job_store import AnnotationJobStore
    from annotation_jobs import AnnotationJobDependencies, AnnotationJobManager
    from annotation_store import AnnotationStore, AnnotationStoreDependencies
    from annotation_text_layout import TextLayoutBuilder, TextLayoutDependencies
    from database import SessionLocal
    from pipeline_lifecycle import read_json_file, write_json_atomic
    from project_runtime_service import reveal_lock_for

    pid, root = _make_project()
    ids = ["slide_001", "slide_002"]
    (root / "planning/visual_contract.json").write_text(json.dumps({"slides": [{"slide_id": sid} for sid in ids]}))
    builder = TextLayoutBuilder(TextLayoutDependencies(
        write_json_atomic=write_json_atomic, read_json_file=read_json_file, ocr_config_provider=lambda: None))
    calls = []

    class Planner:
        def plan_slide(self, run_dir, sid, *args, **kwargs):
            calls.append(sid)
            if sid == ids[1] and calls.count(sid) == 1:
                raise TimeoutError("simulation")
            return [], {}, []

    service = get_annotation_service()
    store = AnnotationStore(AnnotationStoreDependencies(write_json_atomic=write_json_atomic))
    manager = AnnotationJobManager(AnnotationJobDependencies(
        job_store=AnnotationJobStore(SessionLocal), session_factory=SessionLocal, text_layout_builder=builder,
        recognize=None, annotation_store=store, planner=Planner(), lock_for=reveal_lock_for))
    monkeypatch.setattr(service, "_job_manager", manager)
    monkeypatch.setattr(service, "_layout_builder", builder)
    for sid in ids:
        directory = root / "slides" / sid
        directory.mkdir(exist_ok=True)
        (directory / "visual_draft.png").write_bytes(b"stable-image-bytes")
        (directory / "narration_beats.json").write_text(json.dumps({"beats": []}))
        builder.save(str(root), sid, {**build_real_layout(None), "slide_id": sid})
    return pid, root, ids, calls


def test_public_job_and_operation_preserve_partial_retry_and_missing_input(api, monkeypatch):
    pid, root, ids, calls = _fixture(monkeypatch)

    def submit(key, pages=None, **options):
        payload = {"operation": "plan", "request_key": key, **options}
        if pages is not None:
            payload["slide_ids"] = pages
        return invoke(api, "annotation.jobs.submit", {"project_id": pid, "payload": payload})

    def wait(result):
        assert result.status_code == 200, result.text
        jid = result.json()["job_id"]
        for _ in range(100):
            result = invoke(api, "annotation.jobs.get", {"project_id": pid, "job_id": jid})
            assert result.status_code == 200, result.text
            body = result.json()
            if body["status"] not in {"queued", "running"}:
                break
            time.sleep(.025)
        view = invoke(api, "operation.get", {"project_id": pid, "operation_id": f"job:{jid}"})
        assert view.status_code == 200, view.text
        for key in ("outcome", "page_outcomes", "retry_slide_ids", "blocked_slide_ids", "review_slide_ids"):
            assert body[key] == view.json()[key]
        return body

    first = wait(submit("missing"))
    assert first["outcome"] == "blocked" and first["blocked_slide_ids"] == ids
    assert first["retry_slide_ids"] == [] and not calls
    assert submit("missing", ids).json()["job_id"] == first["job_id"]
    for response in (submit("missing", ids[:1]), submit("missing", ids, emphasis="strong")):
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    for sid in ids:
        (root / "slides" / sid / "narration_beats.json").write_text(json.dumps(
            {"beats": [{"id": "b", "spoken_text": "Hello"}]}))
    second = wait(submit("timeout"))
    assert second["outcome"] == "partial" and second["retry_slide_ids"] == [ids[1]]
    assert second["retryable"] and sorted(calls) == ids
    last = wait(submit("retry", second["retry_slide_ids"]))
    assert last["outcome"] == "completed" and last["retry_slide_ids"] == []
    assert sorted(calls) == [ids[0], ids[1], ids[1]]


def test_operation_returns_real_render_progress_without_private_worker_payload(api):
    from database import LocalJob, SessionLocal
    from checks.test_annotation_routes import _make_project

    pid, _ = _make_project()
    jid = f"video_{pid}"
    with SessionLocal() as db:
        db.add(LocalJob(id=jid, project_id=pid, job_type="video_render", status="running", stage="rendering",
                        progress=84, payload_json=json.dumps({
                            "progress_label": "已完成 2/2 页，改用 CPU 合片",
                            "render_progress": {"phase": "retry", "total": 2, "completed": 2, "reused": 2,
                                                "internal": "private_worker_data"}})))
        db.commit()
    response = invoke(api, "operation.get", {"project_id": pid, "operation_id": "job:" + jid})
    assert response.status_code == 200
    assert response.json()["progress"] == 84
    assert "CPU" in response.json()["message"]
    assert response.json()["render_progress"]["reused"] == 2
    assert "private_worker_data" not in response.text
