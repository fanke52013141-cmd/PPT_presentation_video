"""Approval-to-worker regressions using deterministic delayed threads and no providers."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import one_click_orchestrator as one_click
from pipeline_lifecycle import project_artifact_lock, write_json_atomic


@pytest.mark.parametrize("review_stage", ["storyboard", "images"])
@pytest.mark.parametrize("edit_time", ["none", "before_worker", "during_preflight"])
def test_worker_applies_only_the_reviewed_input(
    tmp_path, monkeypatch, review_stage, edit_time
):
    project = SimpleNamespace(
        id=f"review-{review_stage}-{edit_time}",
        run_dir=str(tmp_path),
        name="fixture",
        revision=7,
        review_policy="all_stages",
        ai_mode="auto",
        account_id="default",
        get_step_status=lambda: {"1": "completed", "2": "completed", "3": "completed"},
    )
    run_id = "synthetic-run"
    article = tmp_path / "inputs/article.md"
    article.parent.mkdir()
    article.write_text("Approved source", encoding="utf-8")
    contract = tmp_path / "planning/visual_contract.json"
    write_json_atomic(
        contract, {"slides": [{"slide_id": "slide_001", "main_title": "Approved page"}]}
    )
    image = tmp_path / "slides/slide_001/visual_draft.png"
    if review_stage == "images":
        image.parent.mkdir(parents=True)
        image.write_bytes(b"approved bitmap")
    watched = contract if review_stage == "storyboard" else image

    class Db:
        def query(self, _model):
            return self

        def filter(self, _criteria):
            return self

        def first(self):
            return project

        def close(self):
            pass

    next_calls = []
    delayed = []

    def invoke_next(name):
        next_calls.append(name)
        raise RuntimeError("test intentionally stops after first next-stage call")

    services = SimpleNamespace(
        image_prompts=lambda: invoke_next("images"),
        confirm_images=lambda: invoke_next("confirm_images"),
    )
    deps = one_click.OneClickDependencies(
        session_factory=Db,
        project_model=SimpleNamespace(id="id"),
        get_setting=lambda *_: "fixture",
        resolve_media_tool=lambda *_: "fixture",
        repo_root=Path(__file__).resolve().parents[1],
        read_project_article_source=lambda *_, **__: None,
        write_project_log=lambda *_, **__: None,
        inspect_tts_preflight=lambda *_, **__: {"success": True},
        pipeline_service_factory=lambda *_: services,
    )

    class DelayedWorker:
        def __init__(self, *, name, target, args, daemon):
            self.target = target
            self.args = args

        def start(self):
            delayed.append(self)

        def is_alive(self):
            return True

    def mutate():
        with project_artifact_lock(tmp_path):
            watched.write_bytes(b"edited after approval")

    def preflight(*_, **_scope):
        if edit_time == "during_preflight":
            mutate()
        return []

    monkeypatch.setattr(one_click.threading, "Thread", DelayedWorker)
    monkeypatch.setattr(one_click, "get_one_click_dependencies", lambda: deps)
    monkeypatch.setattr(one_click, "_preflight_errors", preflight)
    monkeypatch.setattr(one_click, "_should_annotate_narration", lambda *_: False)
    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda *_: False)
    checkpoint = f"{'image' if review_stage == 'images' else review_stage}_review"
    status = one_click._initial_status(project.id, run_id)
    status["stop_at"] = checkpoint
    assert one_click._pause_for_requested_review(project, status, review_stage)
    stamp = status["review_input_stamp"]
    approval = one_click.CheckpointDecision(checkpoint, f"pipeline:{run_id}", 7)
    try:
        started = one_click.start_one_click(project, db=Db(), review=approval)
        assert started["status"]["status"] == "running" and len(delayed) == 1
        if edit_time == "before_worker":
            mutate()
        delayed[0].target(*delayed[0].args)
        result = one_click._status_for_project(project, project.id)
        if edit_time == "none":
            assert next_calls == [
                "images" if review_stage == "storyboard" else "confirm_images"
            ]
            assert result["review_decision"] == "approved"
        else:
            assert next_calls == []
            assert result["status"] == "waiting_for_review"
            assert result["review_checkpoint"] == checkpoint
            assert result["review_input_stamp"] == stamp
            assert "审批后输入已变化" in result["message"]
            with pytest.raises(one_click.ReviewConflictError, match="已变化"):
                one_click.start_one_click(project, db=Db(), review=approval)
    finally:
        one_click._RUNNING.pop(project.id, None)
