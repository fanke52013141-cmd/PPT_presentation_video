import json
import hashlib
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai_mask_manifest_apply as ai_mask
import generation_governor
import one_click_orchestrator as one_click
import one_click_resume_policy as policy
import one_click_routes
from fastapi import HTTPException
from route_inventory import iter_effective_routes
import server


def project_for(root: Path) -> SimpleNamespace:
    return SimpleNamespace(id="project-test", run_dir=str(root))


def test_quality_gates_use_normalized_project_profile_values() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        planning = root / "planning"
        planning.mkdir(parents=True)
        (planning / "project_profile.json").write_text(
            '{"quality_gates":{"pause_on_render_failure":"false"}}',
            encoding="utf-8",
        )

        gates = one_click._quality_gates(project)

        assert gates["pause_on_render_failure"] is False
        assert gates["pause_on_tts_failure"] is True


def test_image_parallelism_defaults_to_five_and_is_bounded() -> None:
    """项目级并发只是**子配额**：默认 5，上限放宽到 12。

    上游网关的全局速率与全局并发由 generation_governor 负责，项目配置不得
    把它当成唯一闸门（旧实现用"每项目一个、只降不升"的 _AdaptiveImageLimiter
    模拟限流，无法约束多账号叠加的请求速率）。
    """
    project = SimpleNamespace()
    assert one_click._bounded_parallelism(
        project,
        config_path="automation.image_concurrency",
        environment_name="PPT_STUDIO_TEST_IMAGE_CONCURRENCY",
        default=5,
        maximum=12,
    ) == 5
    # 项目配置不得突破项目级上限。
    assert one_click._bounded_parallelism(
        project,
        config_path="automation.image_concurrency",
        environment_name="PPT_STUDIO_TEST_IMAGE_CONCURRENCY",
        default=5,
        maximum=12,
    ) <= 12


def test_project_concurrency_is_capped_by_the_project_setting(monkeypatch) -> None:
    project = SimpleNamespace()
    monkeypatch.setattr(one_click, "get_config_value", lambda *_args: 99)
    assert (
        one_click._bounded_parallelism(
            project,
            config_path="automation.image_concurrency",
            environment_name="PPT_STUDIO_TEST_IMAGE_CONCURRENCY",
            default=5,
            maximum=12,
        )
        == 12
    )


def test_narration_annotation_is_opt_in_for_automatic_runs(monkeypatch) -> None:
    project = SimpleNamespace()

    monkeypatch.setattr(one_click, "get_config_value", lambda *_args: False)
    assert one_click._should_annotate_narration(project) is False

    monkeypatch.setattr(one_click, "get_config_value", lambda *_args: True)
    assert one_click._should_annotate_narration(project) is True


def test_ai_mask_annotation_is_opt_in_for_automatic_runs(monkeypatch) -> None:
    project = SimpleNamespace()

    monkeypatch.setattr(policy, "get_config_value", lambda *_args: False)
    assert one_click._should_annotate_ai_mask(project) is False

    monkeypatch.setattr(policy, "get_config_value", lambda *_args: True)
    assert one_click._should_annotate_ai_mask(project) is True


def test_image_rate_limit_detection_and_backoff_hint() -> None:
    """限流判定与退避提示已下沉到 generation_governor（单一事实来源）。

    编排器保留 _is_rate_limit_error 作为兼容入口，但退避计算只有一份实现，
    避免"每个模块各写一套 429 正则"再次漂移。
    """
    error = RuntimeError("HTTP 429: Retry-After: 7")
    assert one_click._is_rate_limit_error(error)
    assert generation_governor.is_rate_limit_error(error)
    assert generation_governor.rate_limit_delay_seconds(error, 1) == 7.0
    assert generation_governor.rate_limit_delay_seconds(RuntimeError("429"), 0) == 5.0
    assert generation_governor.rate_limit_delay_seconds(RuntimeError("429"), 60) == 60.0
    assert not generation_governor.is_rate_limit_error(RuntimeError("invalid size"))


def test_manual_project_rejects_one_click_before_background_work_starts(monkeypatch) -> None:
    project = SimpleNamespace(id="manual-project", ai_mode="manual", run_dir="unused")
    dependencies_requested = False

    def unexpected_dependencies():
        nonlocal dependencies_requested
        dependencies_requested = True
        raise AssertionError("manual project must not initialize the one-click worker")

    monkeypatch.setattr(one_click, "get_one_click_dependencies", unexpected_dependencies)

    try:
        one_click.start_one_click(project)
    except one_click.ManualModeOneClickError as exc:
        assert "手动模式项目" in str(exc)
    else:
        raise AssertionError("manual project should reject one-click automation")

    assert dependencies_requested is False
    assert "manual-project" not in one_click._RUNNING


def test_auto_project_still_starts_one_click_worker(monkeypatch, tmp_path: Path) -> None:
    project = SimpleNamespace(id="auto-project", ai_mode="auto", run_dir=str(tmp_path), account_id="acct-a")
    status = one_click._initial_status(project.id, "run-test")
    started_threads = []

    class FakeThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False

        def is_alive(self):
            return False

        def start(self):
            self.started = True
            started_threads.append(self)

    monkeypatch.setattr(one_click, "get_one_click_dependencies", lambda: object())
    monkeypatch.setattr(one_click, "_status_for_project", lambda *_args: {"status": "idle"})
    monkeypatch.setattr(one_click, "_resume_status", lambda *_args: (dict(status), 0))
    monkeypatch.setattr(one_click, "_save_status", lambda *_args: None)
    monkeypatch.setattr(one_click.threading, "Thread", FakeThread)

    try:
        result = one_click.start_one_click(project)
        assert result["started"] is True
        assert started_threads and started_threads[0].started is True
    finally:
        one_click._RUNNING.pop(project.id, None)


def test_pause_at_preflight_boundary_stops_downstream_stages(monkeypatch, tmp_path: Path) -> None:
    """A requested pause is durable before the next stage can begin."""
    project = SimpleNamespace(id="pause-boundary", run_dir=str(tmp_path), account_id="acct-a")
    article = tmp_path / "inputs" / "article.md"
    article.parent.mkdir(parents=True)
    article.write_text("article", encoding="utf-8")
    calls: list[str] = []

    class Db:
        def query(self, _model):
            return self

        def filter(self, _criterion):
            return self

        def first(self):
            return project

        def close(self):
            return None

    monkeypatch.setattr("one_click_preflight.remotion_runtime_errors", lambda _: [])
    dependencies = one_click.OneClickDependencies(
        session_factory=Db,
        project_model=SimpleNamespace(id="id"),
        get_setting=lambda _key, _default="": "configured",
        resolve_media_tool=lambda _name: "available",
        repo_root=ROOT,
        read_project_article_source=lambda *_args, **_kwargs: None,
        write_project_log=lambda *_args, **_kwargs: None,
        inspect_tts_preflight=lambda _workflow: {"success": True},
        pipeline_service_factory=lambda *_args: SimpleNamespace(
            storyboard_script=lambda: calls.append("storyboard") or {},
        ),
    )
    original_finish = one_click._finish_stage

    def request_pause_after_preflight(*args, **kwargs):
        original_finish(*args, **kwargs)
        if args[2] == "preflight":
            one_click._PAUSE_REQUESTS.add(project.id)

    monkeypatch.setattr(one_click, "_finish_stage", request_pause_after_preflight)
    try:
        one_click._run_pipeline(dependencies, project.id, "run-pause", mode="restart")
        status = one_click._status_for_project(project, project.id)
        assert status["status"] == "paused"
        assert status["current_stage"] == "preflight"
        assert one_click._stage(status, "preflight")["status"] == "done"
        assert one_click._stage(status, "storyboard")["status"] == "pending"
        assert calls == []
        assert "未能产出可下载的视频" not in status.get("message", "")
    finally:
        one_click._PAUSE_REQUESTS.discard(project.id)


def test_manual_project_route_returns_conflict(monkeypatch) -> None:
    project = SimpleNamespace(id="manual-project", ai_mode="manual", run_dir="unused")
    monkeypatch.setattr(one_click_routes, "_project_or_404", lambda *_args: project)

    try:
        one_click_routes.start_one_click_route(project.id, {}, db=object())
    except HTTPException as exc:
        assert exc.status_code == 409
        assert "手动模式项目" in str(exc.detail)
    else:
        raise AssertionError("manual project route should return HTTP 409")


def test_one_click_route_enables_reveal_only_when_package_requests_ai_mask(monkeypatch) -> None:
    project = SimpleNamespace(id="auto-project", ai_mode="auto", run_dir="unused")
    commits: list[str] = []

    class Db:
        def commit(self):
            commits.append("commit")

        def refresh(self, value):
            assert value is project

    monkeypatch.setattr(one_click_routes, "_project_or_404", lambda *_args: project)
    class FakeThread:
        def __init__(self, **kwargs):
            pass

        def is_alive(self):
            return False

        def start(self):
            pass

    from tempfile import TemporaryDirectory
    temp = TemporaryDirectory()
    monkeypatch.setattr(project, "run_dir", temp.name)
    monkeypatch.setattr(one_click.threading, "Thread", FakeThread)
    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda *_args: True)
    monkeypatch.setattr(one_click.AgentIdempotencyService, "bump_revision",
                        lambda _db, obj: setattr(obj, "revision", 1))
    result = one_click_routes.start_one_click_route(project.id, {}, db=Db())
    assert result["success"] is True
    assert project.presentation_mode == "reveal"
    assert project.mask_enabled == 1
    assert project.revision == 1
    assert commits == ["commit"]

    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda *_args: False)
    one_click_routes.start_one_click_route(project.id, {}, db=Db())
    assert project.presentation_mode == "full_frame"
    assert project.mask_enabled == 0


def test_ai_mask_stage_runs_when_enabled_and_rebuilds_reveal_assets(monkeypatch, tmp_path: Path) -> None:
    project = SimpleNamespace(id="ai-mask-project", run_dir=str(tmp_path), account_id="acct-a")
    planning = tmp_path / "planning"
    planning.mkdir(parents=True)
    (planning / "visual_contract.json").write_text(
        '{"slides":[{"slide_id":"slide_001"}]}',
        encoding="utf-8",
    )
    calls: list[tuple[str, object]] = []

    class Db:
        def query(self, _model):
            return self

        def filter(self, _criterion):
            return self

        def first(self):
            return project

        def close(self):
            return None

    services = SimpleNamespace(
        annotate_ai_mask=lambda payload: calls.append(("annotate", payload)) or {
            "success": True,
            "complete": True,
            "processed_slide_count": 1,
            "updated_group_count": 2,
            "slides": [],
        },
        mask_manifest=lambda: calls.append(("manifest", None)) or {
            "success": True,
            "manifest": {"slides": [{"slide_id": "slide_001"}]},
        },
        build_mask_assets=lambda manifest: calls.append(("build", manifest)) or {"success": True},
    )
    monkeypatch.setattr("one_click_preflight.remotion_runtime_errors", lambda _: [])
    dependencies = one_click.OneClickDependencies(
        session_factory=Db,
        project_model=SimpleNamespace(id="id"),
        get_setting=lambda _key, _default="": "configured",
        resolve_media_tool=lambda _name: "available",
        repo_root=ROOT,
        read_project_article_source=lambda *_args, **_kwargs: None,
        write_project_log=lambda *_args, **_kwargs: None,
        inspect_tts_preflight=lambda _workflow: {"success": True},
        pipeline_service_factory=lambda *_args: services,
    )
    original_finish = one_click._finish_stage

    def pause_after_ai_mask(*args, **kwargs):
        original_finish(*args, **kwargs)
        if args[2] == "ai_mask":
            one_click._PAUSE_REQUESTS.add(project.id)

    monkeypatch.setattr(one_click, "_finish_stage", pause_after_ai_mask)
    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda _project: True)
    try:
        one_click._run_pipeline(
            dependencies,
            project.id,
            "run-ai-mask",
            mode="restart",
            start_from="ai_mask",
        )
        status = one_click._status_for_project(project, project.id)
        assert status["status"] == "paused"
        assert one_click._stage(status, "ai_mask")["status"] == "done"
        assert one_click._stage(status, "narration")["status"] == "pending"
        assert [name for name, _value in calls] == ["annotate", "manifest", "build"]
        annotation_payload = calls[0][1]
        assert annotation_payload["slide_ids"] == ["slide_001"]
        assert annotation_payload["settings"]["overwrite_existing_manual_mask"] is False
    finally:
        one_click._PAUSE_REQUESTS.discard(project.id)


def test_ai_mask_stage_records_full_frame_skip_when_disabled(monkeypatch, tmp_path: Path) -> None:
    project = SimpleNamespace(id="no-mask-project", run_dir=str(tmp_path), account_id="acct-a")
    calls: list[str] = []

    class Db:
        def query(self, _model):
            return self

        def filter(self, _criterion):
            return self

        def first(self):
            return project

        def close(self):
            return None

    services = SimpleNamespace(
        annotate_ai_mask=lambda _payload: calls.append("annotate") or {"success": True},
    )
    monkeypatch.setattr("one_click_preflight.remotion_runtime_errors", lambda _: [])
    dependencies = one_click.OneClickDependencies(
        session_factory=Db,
        project_model=SimpleNamespace(id="id"),
        get_setting=lambda _key, _default="": "configured",
        resolve_media_tool=lambda _name: "available",
        repo_root=ROOT,
        read_project_article_source=lambda *_args, **_kwargs: None,
        write_project_log=lambda *_args, **_kwargs: None,
        inspect_tts_preflight=lambda _workflow: {"success": True},
        pipeline_service_factory=lambda *_args: services,
    )
    original_finish = one_click._finish_stage

    def pause_after_ai_mask(*args, **kwargs):
        original_finish(*args, **kwargs)
        if args[2] == "ai_mask":
            one_click._PAUSE_REQUESTS.add(project.id)

    monkeypatch.setattr(one_click, "_finish_stage", pause_after_ai_mask)
    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda _project: False)
    try:
        one_click._run_pipeline(
            dependencies,
            project.id,
            "run-no-mask",
            mode="restart",
            start_from="ai_mask",
        )
        status = one_click._status_for_project(project, project.id)
        item = one_click._stage(status, "ai_mask")
        assert status["status"] == "paused"
        assert item["status"] == "done"
        assert "已跳过" in item["message"]
        assert calls == []
    finally:
        one_click._PAUSE_REQUESTS.discard(project.id)


def test_batch_statuses_are_limited_to_current_account(tmp_path: Path) -> None:
    class AccountColumn:
        def __eq__(self, value):
            return ("account_id", value)

    class ProjectModel:
        account_id = AccountColumn()

    account_a = SimpleNamespace(id="project-a", name="A", account_id="acct-a", run_dir=str(tmp_path / "a"))
    account_b = SimpleNamespace(id="project-b", name="B", account_id="acct-b", run_dir=str(tmp_path / "b"))

    class Query:
        def __init__(self, projects):
            self.projects = projects
            self.account_id = None

        def filter(self, criterion):
            assert criterion[0] == "account_id"
            self.account_id = criterion[1]
            return self

        def all(self):
            return [project for project in self.projects if project.account_id == self.account_id]

    class Db:
        def __init__(self):
            self.query_instance = Query([account_a, account_b])

        def query(self, _model):
            return self.query_instance

        def close(self):
            return None

    db = Db()
    result = one_click.batch_one_click_status(ProjectModel, lambda: db, "acct-a")

    assert [item["project_id"] for item in result["items"]] == ["project-a"]
    assert db.query_instance.account_id == "acct-a"


def test_atomic_status_write_and_resume_rewinds_when_upstream_is_missing() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        status = one_click._initial_status(project.id, "run-old")
        one_click._finish_stage(project, status, "preflight", "ok")
        one_click._finish_stage(project, status, "storyboard", "ok")
        one_click._fail_stage(project, status, "images", "provider failed")

        resumed, start_index = one_click._resume_status(project, project.id, "run-new", "resume")
        assert start_index == one_click._stage_index("preflight")
        assert resumed["run_id"] == "run-new"
        assert resumed["status"] == "running"
        assert one_click._stage(resumed, "preflight")["status"] == "pending"
        assert one_click._stage(resumed, "storyboard")["status"] == "pending"
        assert one_click._stage(resumed, "images")["status"] == "pending"
        assert resumed["effective_start_stage"] == "preflight"
        assert resumed["revalidation"][0]["reasons"] == ["article_missing"]
        assert not list((root / "planning").glob("*.tmp"))
        json.loads((root / "planning" / one_click.STATUS_FILENAME).read_text(encoding="utf-8"))

        one_click._save_status(project, resumed)
        thread_resumed, thread_start_index = one_click._resume_status(project, project.id, "run-new", "resume")
        assert thread_start_index == one_click._stage_index("preflight")
        assert thread_resumed["run_id"] == "run-new"


def test_resume_keeps_failed_stage_when_upstream_artifacts_are_valid() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        (root / "inputs").mkdir(parents=True)
        (root / "planning").mkdir(parents=True)
        article = root / "inputs" / "article.md"
        contract = root / "planning" / "visual_contract.json"
        article.write_text("article", encoding="utf-8")
        contract.write_text('{"slides":[{"slide_id":"slide_001"}]}', encoding="utf-8")
        os.utime(article, (10, 10))
        os.utime(contract, (20, 20))
        (root / "planning" / "visual_contract.validation.json").write_text(
            json.dumps({
                "valid": True,
                "contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
            }),
            encoding="utf-8",
        )
        status = one_click._initial_status(project.id, "run-old")
        one_click._finish_stage(project, status, "preflight", "ok")
        one_click._finish_stage(project, status, "storyboard", "ok")
        one_click._fail_stage(project, status, "images", "provider failed")

        resumed, start_index = one_click._resume_status(project, project.id, "run-new", "resume")

        assert start_index == one_click._stage_index("images")
        assert resumed["effective_start_stage"] == "images"
        assert all(item["valid"] for item in resumed["revalidation"][:-1])
        assert resumed["revalidation"][-1]["reasons"] == ["previous_stage_failed"]


def test_resume_rewinds_render_to_tts_when_audio_is_not_confirmed() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        planning = root / "planning"
        slide_dir = root / "slides" / "slide_001"
        inputs = root / "inputs"
        planning.mkdir(parents=True)
        slide_dir.mkdir(parents=True)
        inputs.mkdir(parents=True)
        article = inputs / "article.md"
        contract = planning / "visual_contract.json"
        image = slide_dir / "visual_draft.png"
        manifest = root / "reveal_manifest.json"
        narration = planning / "narration_beats.json"
        article.write_text("article", encoding="utf-8")
        contract.write_text('{"slides":[{"slide_id":"slide_001"}]}', encoding="utf-8")
        (planning / "visual_contract.validation.json").write_text(
            json.dumps({
                "valid": True,
                "contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
            }),
            encoding="utf-8",
        )
        image.write_bytes(b"image")
        from visual_provenance import write_visual_provenance
        write_visual_provenance(root, "slide_001", image_path=image,
                                provider="openai_compatible", source_type="api_generation")
        manifest.write_text(
            json.dumps({
                "slides": [{"slide_id": "slide_001"}],
                "ai_mask_annotation": {"status": "completed"},
            }),
            encoding="utf-8",
        )
        for filename in ("scene.json", "reveal_report.json"):
            (slide_dir / filename).write_text("{}", encoding="utf-8")
        (slide_dir / "animation_timeline.json").write_text('{"events":[]}', encoding="utf-8")
        narration.write_text(
            '{"slides":[{"slide_id":"slide_001","beats":[]}]}',
            encoding="utf-8",
        )
        for path, stamp in (
            (article, 10),
            (contract, 20),
            (image, 30),
            (manifest, 40),
            (slide_dir / "scene.json", 50),
            (slide_dir / "animation_timeline.json", 50),
            (slide_dir / "reveal_report.json", 50),
            (narration, 60),
        ):
            os.utime(path, (stamp, stamp))
        status = one_click._initial_status(project.id, "run-old")
        one_click._fail_stage(project, status, "render", "render failed")

        resumed, start_index = one_click._resume_status(project, project.id, "run-new", "resume")

        assert start_index == one_click._stage_index("tts")
        assert resumed["effective_start_stage"] == "tts"
        tts_check = next(item for item in resumed["revalidation"] if item["stage"] == "tts")
        assert tts_check["reasons"] == ["audio_not_confirmed:missing_confirmation"]


def test_restart_does_not_reuse_failed_stage_state() -> None:
    with tempfile.TemporaryDirectory() as value:
        project = project_for(Path(value))
        status = one_click._initial_status(project.id, "run-old")
        one_click._fail_stage(project, status, "ai_mask", "low quality")
        restarted, start_index = one_click._resume_status(project, project.id, "run-new", "restart")
        assert start_index == 0
        assert restarted["run_id"] == "run-new"
        assert all(stage["status"] == "pending" for stage in restarted["stages"])


def test_completed_run_smart_resume_revalidates_from_render() -> None:
    with tempfile.TemporaryDirectory() as value:
        project = project_for(Path(value))
        status = one_click._initial_status(project.id, "run-old")
        one_click._complete(
            project,
            status,
            SimpleNamespace(commit=lambda: None, rollback=lambda: None),
            video={"url": "/video.mp4"},
        )

        resumed, start_index = one_click._resume_status(project, project.id, "run-new", "resume")

        assert start_index == one_click._stage_index("preflight")
        assert resumed["previous_failed_stage"] == "render"
        assert resumed["effective_start_stage"] == "preflight"


def test_completion_syncs_step_status_through_pipeline_state() -> None:
    with tempfile.TemporaryDirectory() as value:
        project = project_for(Path(value))
        store: dict[str, dict[str, str]] = {}
        project.get_step_status = lambda: dict(store.get("statuses", {}))
        project.set_step_status = lambda updated: store.__setitem__("statuses", dict(updated))
        project.current_step = 3
        status = one_click._initial_status(project.id, "run-full")
        for stage in status["stages"]:
            stage["status"] = "done"

        one_click._complete(
            project,
            status,
            SimpleNamespace(commit=lambda: None, rollback=lambda: None),
            video={"url": "/video.mp4"},
        )

        statuses = store["statuses"]
        for step in ("1", "2", "3", "5", "6", "8"):
            assert statuses[step] == "completed"
        assert project.current_step == 8


def test_completion_sync_does_not_downgrade_confirmed_steps() -> None:
    """完成同步不得把本运行真实完成的步骤(含 4 图片确认/7 音频确认)降级:
    此前升序 complete_step 链 + 阶段映射缺 4/7,终态会把 4/7 压成 pending,
    导致 stepper 失真与下次 resume 重复重建场景。"""
    with tempfile.TemporaryDirectory() as value:
        project = project_for(Path(value))
        store: dict[str, dict[str, str]] = {}
        project.get_step_status = lambda: dict(store.get("statuses", {}))
        project.set_step_status = lambda updated: store.__setitem__("statuses", dict(updated))
        project.current_step = 8
        # 模拟运行中各服务已按真实结果写入的完成态。
        store["statuses"] = {str(step): "completed" for step in range(1, 9)}
        status = one_click._initial_status(project.id, "run-full")
        for stage in status["stages"]:
            stage["status"] = "done"

        one_click._complete(
            project,
            status,
            SimpleNamespace(commit=lambda: None, rollback=lambda: None),
            video={"url": "/video.mp4"},
        )

        statuses = store["statuses"]
        for step in range(1, 9):
            assert statuses[str(step)] == "completed", f"step {step} 被完成同步降级"
        # 空状态起步时,confirm_images/tts 阶段也必须补标 4/7。
        store["statuses"] = {}
        status2 = one_click._initial_status(project.id, "run-full-2")
        for stage in status2["stages"]:
            stage["status"] = "done"
        one_click._complete(
            project,
            status2,
            SimpleNamespace(commit=lambda: None, rollback=lambda: None),
            video={"url": "/video.mp4"},
        )
        for step in range(1, 9):
            if step in (9, 10):
                continue
            assert store["statuses"].get(str(step)) == "completed", f"step {step} 未被阶段映射覆盖"


def test_legacy_status_is_migrated_in_memory_to_v2() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        status = one_click._initial_status(project.id, "run-old")
        status["version"] = "one_click_orchestrator_v1"
        status.pop("requested_mode", None)
        status.pop("effective_start_stage", None)
        status.pop("revalidation", None)
        one_click._write_json(root / "planning" / one_click.STATUS_FILENAME, status)

        migrated = one_click._status_for_project(project, project.id)

        assert migrated["version"] == one_click.STATUS_VERSION
        assert migrated["effective_start_stage"] == "preflight"
        assert migrated["revalidation"] == []


def test_one_click_run_duration_uses_the_current_invocation() -> None:
    status = {
        "started_at": "2026-09-06T08:00:00",
        "run_started_at": "2026-09-06T09:00:00",
        "run_finished_at": "2026-09-06T09:02:05",
        "status": "completed",
    }

    assert one_click._run_elapsed_seconds(status) == 125


def test_running_one_click_duration_uses_current_time() -> None:
    status = {
        "run_started_at": "2026-09-06T09:00:00",
        "run_finished_at": "",
        "status": "running",
    }

    assert one_click._run_elapsed_seconds(status, "2026-09-06T09:01:01") == 61


def test_legacy_terminal_status_backfills_total_duration() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        status = one_click._initial_status(project.id, "run-old")
        status.update(
            {
                "status": "completed",
                "started_at": "2026-09-06T09:00:00",
                "completed_at": "2026-09-06T09:03:20",
            }
        )
        for key in ("run_started_at", "run_finished_at", "run_elapsed_seconds"):
            status.pop(key, None)
        one_click._write_json(root / "planning" / one_click.STATUS_FILENAME, status)

        migrated = one_click._status_for_project(project, project.id)

        assert migrated["run_finished_at"] == "2026-09-06T09:03:20"
        assert migrated["run_elapsed_seconds"] == 200


def test_missing_narration_is_the_only_safe_initialization_fallback() -> None:
    calls = []
    services = SimpleNamespace(
        narration=lambda: {"success": False, "message": "演讲稿尚未生成"},
    )

    assert one_click._load_existing_narration(services, lambda: calls.append("backup")) is None
    assert calls == []


def test_narration_read_failure_pauses_instead_of_becoming_empty() -> None:
    def fail_read():
        raise OSError("disk unavailable")

    services = SimpleNamespace(narration=fail_read)

    try:
        one_click._load_existing_narration(services, lambda: None)
    except RuntimeError as exc:
        assert "读取现有演讲稿失败" in str(exc)
    else:
        raise AssertionError("narration read failures must block initialization")


def test_narration_is_backed_up_before_repair() -> None:
    calls = []
    services = SimpleNamespace(
        narration=lambda: {
            "success": True,
            "beats": {"slides": []},
            "repair": {"required": True},
        },
        repair_narration=lambda: calls.append("repair") or {
            "success": True,
            "beats": {"slides": []},
        },
    )

    payload = one_click._load_existing_narration(services, lambda: calls.append("backup"))

    assert payload["success"] is True
    assert calls == ["backup", "repair"]


def test_one_click_narration_backup_preserves_original_bytes() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        source = root / "planning" / "narration_beats.json"
        source.parent.mkdir(parents=True)
        original = b'{"slides":[{"slide_id":"slide_001"}]}'
        source.write_bytes(original)

        backup = one_click._backup_narration(project, "run-safe")

        assert backup is not None
        assert backup.read_bytes() == original
        assert source.read_bytes() == original


def test_contract_and_narration_are_only_reused_when_fresh_and_validated() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        (root / "planning").mkdir(parents=True)
        (root / "inputs").mkdir(parents=True)
        article = root / "inputs" / "article.md"
        contract = root / "planning" / "visual_contract.json"
        narration = root / "planning" / "narration_beats.json"
        article.write_text("article", encoding="utf-8")
        contract.write_text('{"slides":[{"slide_id":"slide_001"}]}', encoding="utf-8")
        narration.write_text('{"slides":[{"slide_id":"slide_001","beats":[]}]}', encoding="utf-8")
        for path, stamp in ((article, 10), (contract, 20), (narration, 30)):
            os.utime(path, (stamp, stamp))
        validation = {
            "valid": True,
            "contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
        }
        (root / "planning" / "visual_contract.validation.json").write_text(
            json.dumps(validation),
            encoding="utf-8",
        )
        assert one_click._has_fresh_narration(project)
        # 演讲稿比合约旧（合约最后落盘）时合约仍然新鲜可复用。
        (root / "planning" / "slide_script_plan.json").write_text(
            '{"slides":[{"slide_id":"slide_001"}]}',
            encoding="utf-8",
        )
        os.utime(root / "planning" / "slide_script_plan.json", (15, 15))
        assert one_click._storyboard_rebuild_reasons(project) == []

        os.utime(article, (40, 40))
        assert not policy.has_contract(project)
        # 演讲稿在合约之后被保存过（例如在分镜规划里增删页面）时，即使旧
        # 合约仍通过校验也必须判定过期，resume 才会从当前演讲稿重建分镜。
        os.utime(article, (10, 10))
        os.utime(contract, (20, 20))
        os.utime(root / "planning" / "slide_script_plan.json", (45, 45))
        assert not policy.has_contract(project)
        assert policy.storyboard_rebuild_reasons(project) == ["visual_contract_stale_or_invalid"]

        contract.write_text('{"slides":[{"slide_id":"changed"}]}', encoding="utf-8")
        os.utime(contract, (50, 50))
        assert not policy.has_contract(project), "changed contracts require a matching validation hash"
        assert not one_click._has_fresh_narration(project)


def test_resume_starts_from_storyboard_when_step2_is_reopened() -> None:
    """分镜规划里增删页后 step 2 回到 in_progress：resume 必须从分镜阶段重建，
    而不是带着旧合约直接渲染已删除页面的图片和音频。"""
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        (root / "planning").mkdir(parents=True)
        (root / "inputs").mkdir(parents=True)
        (root / "inputs" / "article.md").write_text("article", encoding="utf-8")
        contract = root / "planning" / "visual_contract.json"
        contract.write_text('{"slides":[{"slide_id":"slide_001"}]}', encoding="utf-8")
        validation = {
            "valid": True,
            "contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
        }
        (root / "planning" / "visual_contract.validation.json").write_text(
            json.dumps(validation),
            encoding="utf-8",
        )

        class ProjectWithSteps(SimpleNamespace):
            def get_step_status(self):
                return dict(self.step_status)

        stepped = ProjectWithSteps(id=project.id, run_dir=project.run_dir, step_status={"2": "in_progress"})
        assert policy.storyboard_rebuild_reasons(stepped) == ["project_step_state:in_progress"]
        plan = policy.build_resume_plan(stepped, "render")
        assert plan["effective_start_stage"] == "storyboard"

        stepped.step_status = {"2": "completed"}
        assert policy.storyboard_rebuild_reasons(stepped) == []


def test_disabled_quality_gate_marks_terminal_failure() -> None:
    with tempfile.TemporaryDirectory() as value:
        project = project_for(Path(value))
        status = one_click._initial_status(project.id, "run-old")
        one_click._fail_stage(project, status, "render", "render failed", pause=False)
        assert status["status"] == "failed"
        restarted, start_index = one_click._resume_status(project, project.id, "run-new", "resume")
        assert start_index == 0
        assert restarted["run_id"] == "run-new"


def test_only_uncorrected_ai_masks_are_replaceable() -> None:
    base = {
        "source": "ai_auto_mask",
        "review_status": "ai_matched",
        "manual_mask": {
            "source": "ai_auto_mask_v3_exact_rle",
            "rle": {"runs": [[1, 1, 5]]},
            "strokes": [],
        },
    }
    assert ai_mask._replaceable_ai_mask(base)

    corrected = {**base, "manual_mask": {**base["manual_mask"], "strokes": [{"mode": "erase", "points": [{"x": 2, "y": 2}]}]}}
    assert not ai_mask._replaceable_ai_mask(corrected)

    locked = {**base, "review_status": "locked"}
    assert not ai_mask._replaceable_ai_mask(locked)

    manual = {**base, "manual_mask": {**base["manual_mask"], "source": "manual_paint"}}
    assert not ai_mask._replaceable_ai_mask(manual)


def test_ai_mask_retry_selects_only_failed_slides() -> None:
    result = {
        "slides": [
            {"slide_id": "slide_001", "quality": {"passed": True}},
            {"slide_id": "slide_002", "quality": {"passed": False}},
            {"slide_id": "slide_003", "quality": {"passed": True}, "review_required": True},
        ],
        "review_issues": [{"slide_id": "slide_003", "reason": "check"}],
    }

    selected = one_click._ai_mask_failed_slide_ids(
        result,
        ["slide_001", "slide_002", "slide_003"],
    )

    assert selected == ["slide_002", "slide_003"]


def test_ai_mask_retry_falls_back_to_all_slides_without_slide_details() -> None:
    assert one_click._ai_mask_failed_slide_ids(
        {"complete": False, "slides": []},
        ["slide_001", "slide_002"],
    ) == ["slide_001", "slide_002"]


def test_one_click_uses_configured_mask_or_full_frame_and_safe_audio_modes() -> None:
    source = Path("one_click_orchestrator.py").read_text(encoding="utf-8")
    services_source = Path("pipeline_services.py").read_text(encoding="utf-8")
    assert "Build full-frame scenes" in source
    assert "services.annotate_ai_mask" in source
    assert "automatic_ai_mask_enabled(project)" in source
    assert "automation.ai_mask_annotation" in Path("one_click_resume_policy.py").read_text(encoding="utf-8")
    assert '"ai_mask", "AI Mask 标注"' in source
    assert '"confirmation_mode": "automatic_technical"' in services_source
    assert "pipeline_service_factory" in source
    assert "services.narration" in source
    assert "services.save_narration" in source
    assert "TestClient" not in source
    assert "client.get(" not in source
    assert "client.post(" not in source
    assert "client.put(" not in source
    assert '_storyboard_rebuild_reasons(project)' in source
    assert "one_click_storyboard_reuse_saved_script" in source
    assert "from project_profile_store import DEFAULT_QUALITY_GATES, load_profile" in source
    assert "dict(load_profile(project)[\"quality_gates\"])" in source
    for gate_name in one_click.DEFAULT_QUALITY_GATES:
        if gate_name == "pause_on_ai_mask_low_confidence":
            continue
        assert gate_name in source


def test_one_click_builds_static_scenes_without_ai_mask() -> None:
    """One-click keeps full-frame assets as the default optional-Mask path."""
    source = Path("one_click_orchestrator.py").read_text(encoding="utf-8")
    assert 'if should_run("confirm_images"):' in source
    assert 'services.build_mask_assets(manifest)' in source
    assert "已跳过（创作包未启用 AI Mask 标注，使用整页展示）" in source


def test_preflight_migrates_legacy_article_before_checking_source() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        calls = []

        def migrate_article(_project, *, required=True):
            calls.append(required)
            article_path = root / "inputs" / "article.md"
            article_path.parent.mkdir(parents=True, exist_ok=True)
            article_path.write_text("legacy article", encoding="utf-8")
            return {"content": "legacy article"}

        module = SimpleNamespace(
            read_project_article_source=migrate_article,
            get_setting=lambda _key: "configured",
            resolve_media_tool=lambda _name: "available",
            repo_root=ROOT,
        )

        errors = one_click._preflight_errors(module, project)

        assert calls == [False]
        assert not any("导入文章" in error for error in errors)


def test_preflight_does_not_require_cloud_tts_key_for_local_comfyui() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        article_path = root / "inputs" / "article.md"
        article_path.parent.mkdir(parents=True, exist_ok=True)
        article_path.write_text("local tts article", encoding="utf-8")
        workflow_path = root / "data" / "digital_human" / "comfyui_tts_workflow.json"
        workflow_path.parent.mkdir(parents=True, exist_ok=True)
        workflow_path.write_text("{}", encoding="utf-8")

        def get_setting(key, default=""):
            return {
                "tts_provider": "IndexTTS-2.5",
                "tts_endpoint": str(workflow_path),
                "tts_api_key": "",
                "llm_api_key": "configured",
                "image_api_key": "configured",
            }.get(key, default)

        module = SimpleNamespace(
            read_project_article_source=lambda *_args, **_kwargs: None,
            get_setting=get_setting,
            resolve_media_tool=lambda _name: "available",
            repo_root=root,
            inspect_tts_preflight=lambda _workflow: {"success": True, "errors": []},
        )

        errors = one_click._preflight_errors(module, project)

        assert not any("TTS API Key" in error for error in errors)
        assert not any("工作流不存在" in error for error in errors)


def test_preflight_blocks_offline_comfyui_before_storyboard_generation() -> None:
    with tempfile.TemporaryDirectory() as value:
        root = Path(value)
        project = project_for(root)
        article_path = root / "inputs" / "article.md"
        article_path.parent.mkdir(parents=True, exist_ok=True)
        article_path.write_text("local tts article", encoding="utf-8")
        workflow_path = root / "data" / "digital_human" / "comfyui_tts_workflow.json"
        workflow_path.parent.mkdir(parents=True, exist_ok=True)
        workflow_path.write_text(
            json.dumps({"1": {"class_type": "BSAI_IndexTTS2.5Synthesis", "inputs": {}}}),
            encoding="utf-8",
        )

        module = SimpleNamespace(
            read_project_article_source=lambda *_args, **_kwargs: None,
            get_setting=lambda key, default="": {
                "tts_provider": "comfyui_tts",
                "tts_endpoint": str(workflow_path),
                "tts_api_key": "",
                "llm_api_key": "configured",
                "image_api_key": "configured",
            }.get(key, default),
            resolve_media_tool=lambda _name: "available",
            repo_root=root,
            inspect_tts_preflight=lambda _workflow: {
                "success": False,
                "errors": ["ComfyUI 连接失败: ConnectError"],
            },
        )

        errors = one_click._preflight_errors(module, project)

        assert any("ComfyUI/IndexTTS 不可用" in error for error in errors)
        assert any("127.0.0.1:8188" in error for error in errors)


def test_one_click_routes_are_explicit_and_unique() -> None:
    route_methods = [
        (getattr(route, "path", ""), frozenset(getattr(route, "methods", set()) or set()))
        for route in iter_effective_routes(server.app)
    ]
    assert route_methods.count(("/api/projects/{project_id}/one-click-generate", frozenset({"POST"}))) == 1
    assert route_methods.count(("/api/projects/{project_id}/one-click-generate/status", frozenset({"GET"}))) == 1
    assert not hasattr(one_click, "_register")
    assert not hasattr(one_click, "PATCH_MARKER")
    assert not hasattr(one_click, "_install_when_ready")
    assert not hasattr(one_click, "_candidate_modules")
    dependencies = one_click.get_one_click_dependencies()
    assert dependencies.project_model is server.Project
    assert not hasattr(dependencies, "app")
    assert not hasattr(dependencies, "server_module")


if __name__ == "__main__":
    test_atomic_status_write_and_resume_rewinds_when_upstream_is_missing()
    test_restart_does_not_reuse_failed_stage_state()
    test_contract_and_narration_are_only_reused_when_fresh_and_validated()
    test_disabled_quality_gate_marks_terminal_failure()
    test_only_uncorrected_ai_masks_are_replaceable()
    test_one_click_uses_configured_mask_or_full_frame_and_safe_audio_modes()
    test_preflight_migrates_legacy_article_before_checking_source()
    test_one_click_routes_are_explicit_and_unique()
    print("one-click orchestrator checks passed")


def test_write_json_failure_keeps_old_state(tmp_path) -> None:
    """R2-008 回归:os.replace 失败时保留旧文件并上抛,绝不直写截断目标。"""
    import os as _os
    from pathlib import Path as _Path
    from unittest.mock import patch as _patch

    import one_click_orchestrator as _oco

    target = tmp_path / "one_click_status.json"
    target.write_text('{"running": true}', encoding="utf-8")
    real_replace = _os.replace

    def failing_replace(src, dst):
        if str(dst) == str(target):
            raise PermissionError(32, "另一个程序正在使用此文件")
        return real_replace(src, dst)

    with _patch.object(_oco.os, "replace", failing_replace):
        try:
            _oco._write_json(_Path(target), {"running": False})
        except RuntimeError as exc:
            assert "已保留旧状态" in str(exc)
        else:
            raise AssertionError("替换失败必须上抛,而不是静默降级直写")
    assert json.loads(target.read_text(encoding="utf-8")) == {"running": True}, (
        "旧状态文件必须原样保留"
    )


def test_parallel_av_eligibility_respects_review_and_manual_pauses(monkeypatch) -> None:
    svc = SimpleNamespace(synthesize_audio=lambda: {}, confirm_audio=lambda: {})
    project = SimpleNamespace(manual_pause_steps="[]")
    should_all = lambda _s: True

    monkeypatch.delenv("PPT_STUDIO_ONE_CLICK_PARALLEL_AV", raising=False)
    assert one_click._can_parallelize_visual_and_audio(project, {"stop_at": ""}, should_all, svc) is True
    assert one_click._can_parallelize_visual_and_audio(project, {"stop_at": "image_review"}, should_all, svc) is False
    assert one_click._can_parallelize_visual_and_audio(project, {"stop_at": "audio_review"}, should_all, svc) is False
    assert one_click._can_parallelize_visual_and_audio(project, {"stop_at": "video_review"}, should_all, svc) is True

    paused_project = SimpleNamespace(manual_pause_steps='["tts"]')
    assert one_click._can_parallelize_visual_and_audio(paused_project, {"stop_at": ""}, should_all, svc) is False

    monkeypatch.setenv("PPT_STUDIO_ONE_CLICK_PARALLEL_AV", "0")
    assert one_click._can_parallelize_visual_and_audio(project, {"stop_at": ""}, should_all, svc) is False


def test_parallel_av_overlaps_images_and_tts_and_logs_savings(monkeypatch, tmp_path: Path) -> None:
    import time as _time

    project = SimpleNamespace(id="parallel-av-proj", run_dir=str(tmp_path), account_id="acct-a", manual_pause_steps="[]")
    (tmp_path / "inputs").mkdir(parents=True)
    (tmp_path / "inputs" / "article.md").write_text("article", encoding="utf-8")
    (tmp_path / "planning").mkdir(parents=True)
    (tmp_path / "planning" / "visual_contract.json").write_text(
        '{"slides":[{"slide_id":"slide_001"}]}',
        encoding="utf-8",
    )
    events: list[tuple[str, dict]] = []

    class Db:
        def query(self, _model):
            return self
        def filter(self, _criterion):
            return self
        def first(self):
            return project
        def refresh(self, _obj):
            return None
        def close(self):
            return None

    def slow_generate_image(slide_id, prompt, defer_invalidation=True, *, expected_input_version=None):
        assert expected_input_version == "snapshot-001"
        _time.sleep(0.35)
        out = tmp_path / "slides" / slide_id / "visual_draft.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"png")
        return {"success": True}

    def slow_tts(*, bind_timeline, operation_id):
        assert bind_timeline is False and operation_id
        _time.sleep(0.30)
        return {"success": True}

    services = SimpleNamespace(
        storyboard_script=lambda: {"success": True},
        storyboard_visual=lambda: {"success": True},
        storyboard_compose=lambda: {"success": True},
        image_prompts=lambda: {"prompts": [{"slide_id": "slide_001", "prompt": "p", "input_version": "snapshot-001"}]},
        generate_image=slow_generate_image,
        finalize_images=lambda _ids: {"success": True},
        confirm_images=lambda: {"success": True},
        mask_manifest=lambda: {"manifest": {"slides": [{"slide_id": "slide_001"}]}},
        build_mask_assets=lambda _m: {"success": True},
        narration=lambda: {"success": False, "message": "尚未生成"},
        init_narration=lambda: {"success": True, "beats": {"slide_001": []}},
        save_narration=lambda _b: {"success": True},
        synthesize_audio=slow_tts,
        confirm_audio=lambda **_kwargs: {"success": True},
        render_video=lambda: {"job_id": "r1", "status": "completed", "video": {"url": "/v.mp4"}},
        render_status=lambda _jid: {"status": "completed", "video": {"url": "/v.mp4"}},
    )
    monkeypatch.setattr("one_click_preflight.remotion_runtime_errors", lambda _: [])
    dependencies = one_click.OneClickDependencies(
        session_factory=Db,
        project_model=SimpleNamespace(id="id"),
        get_setting=lambda _k, _d="": "configured",
        resolve_media_tool=lambda _n: "available",
        repo_root=ROOT,
        read_project_article_source=lambda *_a, **_k: None,
        write_project_log=lambda _p, ev, **kw: events.append((ev, kw)),
        inspect_tts_preflight=lambda _w: {"success": True},
        pipeline_service_factory=lambda *_a: services,
    )
    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda _p: False)
    monkeypatch.setattr(one_click, "_should_annotate_narration", lambda _p: False)
    monkeypatch.setattr(one_click, "_should_annotate_handdrawn_markup", lambda _p: False)
    monkeypatch.setattr(one_click, "_run_auto_annotation_stage", lambda *_a, **_k: "未启用勾画标注，已跳过")
    monkeypatch.setattr(one_click, "_wait_for_render_terminal", lambda *_a, **_k: {"video": {"url": "/v.mp4"}})
    monkeypatch.setattr(one_click, "_slides_requiring_images", lambda _p: ["slide_001"])
    monkeypatch.delenv("PPT_STUDIO_ONE_CLICK_PARALLEL_AV", raising=False)

    t0 = _time.monotonic()
    one_click._run_pipeline(dependencies, project.id, "run-par", mode="restart", start_from="images")
    wall = _time.monotonic() - t0
    status = one_click._status_for_project(project, project.id)

    assert status["status"] == "completed", status
    assert wall < 0.58, f"Expected parallel overlap (<0.58s), got {wall:.3f}s"
    par_ev = [kw for ev, kw in events if ev == "one_click_parallel_av_completed"]
    assert len(par_ev) == 1
    assert par_ev[0]["saved_sec"] >= 0.20
    assert par_ev[0]["visual_ok"] is True and par_ev[0]["audio_ok"] is True


def test_parallel_av_reports_tts_failure_while_preserving_completed_images(monkeypatch, tmp_path: Path) -> None:
    project = SimpleNamespace(id="parallel-av-fail", run_dir=str(tmp_path), account_id="acct-a", manual_pause_steps="[]")
    (tmp_path / "inputs").mkdir(parents=True)
    (tmp_path / "inputs" / "article.md").write_text("article", encoding="utf-8")
    (tmp_path / "planning").mkdir(parents=True)
    (tmp_path / "planning" / "visual_contract.json").write_text(
        '{"slides":[{"slide_id":"slide_001"}]}',
        encoding="utf-8",
    )

    class Db:
        def query(self, _model):
            return self
        def filter(self, _criterion):
            return self
        def first(self):
            return project
        def refresh(self, _obj):
            return None
        def close(self):
            return None

    def ok_generate_image(slide_id, prompt, defer_invalidation=True, *, expected_input_version=None):
        assert expected_input_version == "snapshot-001"
        out = tmp_path / "slides" / slide_id / "visual_draft.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"png")
        return {"success": True}

    services = SimpleNamespace(
        storyboard_script=lambda: {"success": True},
        storyboard_visual=lambda: {"success": True},
        storyboard_compose=lambda: {"success": True},
        image_prompts=lambda: {"prompts": [{"slide_id": "slide_001", "prompt": "p", "input_version": "snapshot-001"}]},
        generate_image=ok_generate_image,
        finalize_images=lambda _ids: {"success": True},
        confirm_images=lambda: {"success": True},
        mask_manifest=lambda: {"manifest": {"slides": [{"slide_id": "slide_001"}]}},
        build_mask_assets=lambda _m: {"success": True},
        narration=lambda: {"success": False, "message": "尚未生成"},
        init_narration=lambda: {"success": True, "beats": {"slide_001": []}},
        save_narration=lambda _b: {"success": True},
        synthesize_audio=lambda **_kwargs: {"success": False, "error": "tts quota exceeded"},
        confirm_audio=lambda **_kwargs: {"success": True},
        render_video=lambda: {"job_id": "r1", "status": "completed", "video": {"url": "/v.mp4"}},
        render_status=lambda _jid: {"status": "completed", "video": {"url": "/v.mp4"}},
    )
    monkeypatch.setattr("one_click_preflight.remotion_runtime_errors", lambda _: [])
    dependencies = one_click.OneClickDependencies(
        session_factory=Db,
        project_model=SimpleNamespace(id="id"),
        get_setting=lambda _k, _d="": "configured",
        resolve_media_tool=lambda _n: "available",
        repo_root=ROOT,
        read_project_article_source=lambda *_a, **_k: None,
        write_project_log=lambda *_a, **_k: None,
        inspect_tts_preflight=lambda _w: {"success": True},
        pipeline_service_factory=lambda *_a: services,
    )
    monkeypatch.setattr(one_click, "_should_annotate_ai_mask", lambda _p: False)
    monkeypatch.setattr(one_click, "_should_annotate_narration", lambda _p: False)
    monkeypatch.setattr(one_click, "_should_annotate_handdrawn_markup", lambda _p: False)
    monkeypatch.setattr(one_click, "_run_auto_annotation_stage", lambda *_a, **_k: "未启用勾画标注，已跳过")
    monkeypatch.setattr(one_click, "_slides_requiring_images", lambda _p: ["slide_001"])
    monkeypatch.delenv("PPT_STUDIO_ONE_CLICK_PARALLEL_AV", raising=False)

    one_click._run_pipeline(dependencies, project.id, "run-par-fail", mode="restart", start_from="images")
    status = one_click._status_for_project(project, project.id)

    assert status["status"] == "paused", status
    assert status["current_stage"] == "tts", status
    assert one_click._stage(status, "images")["status"] == "done"
    assert one_click._stage(status, "tts")["status"] == "failed"


