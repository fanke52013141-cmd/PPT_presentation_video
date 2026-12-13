"""No real providers, network I/O, or user data: TestClient and a fake side effect."""
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from agent_idempotency_service import AgentIdempotencyDependencies, AgentIdempotencyService
import agent_idempotency_service
from database import SessionLocal, get_db
import image_generation_errors as errors
from image_generation_retry import ImageRetryPolicy, decide_retry
import image_workflow_routes as routes
import project_path_service


@pytest.mark.parametrize("error", [TimeoutError("read after submit"), ConnectionResetError("transport reset")])
def test_unknown_submit_without_task_id_does_not_retry(error):
    info = errors.classify_image_error(error, phase=errors.PHASE_SUBMIT)
    assert info.outcome_unknown and info.upstream_task_id == ""
    verdict = decide_retry(info, attempt=1, policy=ImageRetryPolicy(), remaining_sec=600)
    assert not verdict.retry and verdict.reason == "submission_outcome_unknown"


def test_unknown_poll_can_resume_existing_task():
    info = errors.classify_image_error(TimeoutError(), phase=errors.PHASE_POLL, upstream_task_id="synthetic-task")
    assert info.retry_scope == errors.RETRY_SCOPE_RESUME_TASK
    assert decide_retry(info, attempt=1, policy=ImageRetryPolicy(), remaining_sec=600).retry


def test_retry_after_can_exceed_backoff_cap_but_not_budget():
    info = errors.ImageGenerationErrorInfo(
        code=errors.CODE_RATE_LIMITED, phase=errors.PHASE_SUBMIT,
        retryable=True, retry_after_seconds=120,
    )
    policy = ImageRetryPolicy(max_backoff_sec=60)
    assert not decide_retry(info, attempt=1, policy=policy, remaining_sec=90).retry
    verdict = decide_retry(info, attempt=1, policy=policy, remaining_sec=121)
    assert verdict.retry and verdict.delay_sec == 120


@pytest.mark.parametrize("status,text,expected", [
    (401,"image edit not supported",False),(403,"reference image rejected",False),
    (429,"rate limit",False),(400,"image is too large",False),(422,"reference images are not supported",True),(422,"unsupported reference image format",False), (404,"model not found",False),
    (404,"edit endpoint not found",True),(503,"edit unavailable",False),
])
def test_reference_fallback_requires_an_unsupported_capability(status,text,expected):
    error = HTTPException(status_code=status, detail=text)
    assert errors.reference_edit_not_supported(error) is expected


@pytest.mark.parametrize("post_submit_conflict", [False, True])
def test_web_generate_replays_exact_submission_without_duplicate_call(monkeypatch,post_submit_conflict):
    service = AgentIdempotencyService(AgentIdempotencyDependencies(SessionLocal))
    monkeypatch.setattr(agent_idempotency_service,"get_idempotency_service",lambda:service)
    monkeypatch.setattr(project_path_service,"project_or_404",lambda db,p:SimpleNamespace(id=p))
    calls=[]
    def generate(*args,**kwargs):
        calls.append((args[1],args[2]))
        if post_submit_conflict:
            exc = HTTPException(409, detail="fixture conflict happened after provider submit")
            exc.execution_may_have_completed = True
            raise exc
        return {"success":True,"candidate_url":"local-candidate"}
    monkeypatch.setattr(routes.service,"generate_slide_image",generate)
    app=FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_db]=lambda:None
    client=TestClient(app)
    url=f"/api/projects/{uuid4().hex}/steps/3/generate"
    fields={"slide_id":"slide_001","prompt":"fixture prompt","preview":"true","idempotency_key":uuid4().hex}
    first=client.post(url,data=fields)
    replay=client.post(url,data=fields)
    assert len(calls)==1
    if post_submit_conflict:
        assert first.status_code == replay.status_code == 409
        assert replay.json()["detail"]["code"] == "OPERATION_OUTCOME_UNKNOWN"
    else:
        assert first.status_code == replay.status_code == 200
        assert first.json()==replay.json()
        changed=client.post(url,data={**fields,"prompt":"different"})
        assert changed.status_code==409 and len(calls)==1
