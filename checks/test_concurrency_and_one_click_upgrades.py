"""Behavioral regression tests for Batch A (patient queues) & Batch B (one-click optional stages)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import creation_config_defaults as ccd
import creation_config_service as ccs
import generation_governor as gg
import one_click_annotation_stage as ocas
import one_click_digital_human_stage as ocdh
import one_click_orchestrator as oco
import one_click_preflight as ocp
import tts_service as ts


def test_governor_dynamic_max_wait_and_cancel_check():
    store = {"generation_queue_max_wait_sec": 1800}
    deps = gg.GovernorDependencies(
        get_bounded_int_setting=lambda k, d, lo, hi: max(lo, min(hi, int(store.get(k, d))))
    )
    gov = gg.GenerationGovernor(deps)
    assert gov.max_wait_sec == 1800.0
    store["generation_queue_max_wait_sec"] = 2400
    assert gov.max_wait_sec == 2400.0

    # Hold the single ComfyUI slot and verify cancel_check aborts the waiter promptly.
    stop_flag = threading.Event()
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with gov.job(gg.RESOURCE_TTS, "http://comfy.local", concurrency_override=1, rpm_override=0):
            entered.set()
            release.wait(2.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(1.0)
        threading.Timer(0.05, stop_flag.set).start()
        with pytest.raises(gg.GovernorCancelled):
            with gov.job(
                gg.RESOURCE_TTS,
                "http://comfy.local",
                concurrency_override=1,
                rpm_override=0,
                timeout_sec=5.0,
                cancel_check=stop_flag.is_set,
            ):
                pass
    finally:
        release.set()
        t.join(timeout=2.0)


def test_tts_policy_governs_all_providers_and_comfyui_serial():
    gov = gg.GenerationGovernor(gg.GovernorDependencies())
    cases = {
        "minimax": (True, None, None),
        "comfyui_tts": (True, 1, 0),
        "volcengine_seed": (True, 5, 0),
        "aliyun_cosyvoice": (True, 4, 0),
        "tencent_tts": (True, 4, 0),
    }
    for provider, (exp_gov, exp_conc, exp_rpm) in cases.items():
        pol = ts._tts_governor_policy(provider, f"https://{provider}.example", gov)
        assert pol["governed"] is exp_gov, provider
        assert pol["concurrency_override"] == exp_conc, provider
        assert pol["rpm_override"] == exp_rpm, provider


def test_one_click_project_gate_fifo_queue_and_cancel(monkeypatch):
    gate = oco._OneClickProjectGate()
    monkeypatch.setattr(oco, "one_click_max_concurrent_projects", lambda: 2)

    active_now = 0
    peak_active = 0
    started_order: list[str] = []
    queued_positions: dict[str, list[int]] = {}
    lock = threading.Lock()
    hold_first_two = threading.Event()

    def worker(pid: str, idx: int):
        nonlocal active_now, peak_active
        ok = gate.acquire(
            pid,
            on_queued=lambda pos, _lim: queued_positions.setdefault(pid, []).append(pos),
        )
        assert ok
        try:
            with lock:
                active_now += 1
                peak_active = max(peak_active, active_now)
                started_order.append(pid)
            if idx < 2:
                hold_first_two.wait(1.0)
            else:
                time.sleep(0.02)
        finally:
            with lock:
                active_now -= 1
            gate.release(pid)

    threads = [threading.Thread(target=worker, args=(f"proj_{i}", i)) for i in range(5)]
    for i, t in enumerate(threads):
        t.start()
        if i == 1:
            # Wait until first 2 acquire slots so proj_2..4 enqueue cleanly.
            deadline = time.monotonic() + 1.0
            while len(gate.snapshot()["active"]) < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
        elif i >= 2:
            time.sleep(0.01)

    hold_first_two.set()
    for t in threads:
        t.join(timeout=3.0)
        assert not t.is_alive()

    assert peak_active == 2
    assert len(started_order) == 5
    assert any(queued_positions.get(f"proj_{i}") for i in (2, 3, 4))

    # Cancel while queued returns False immediately.
    gate.reset()
    assert gate.acquire("p_hold_1")
    assert gate.acquire("p_hold_2")
    cancel_ev = threading.Event()
    threading.Timer(0.03, lambda: (cancel_ev.set(), gate.wake())).start()
    assert gate.acquire("p_cancel", is_cancelled=cancel_ev.is_set) is False
    gate.release("p_hold_1")
    gate.release("p_hold_2")


def test_one_click_annotation_batch_align_and_skip_review_policy(tmp_path, monkeypatch):
    run_dir = tmp_path / "proj"
    (run_dir / "planning").mkdir(parents=True)
    project = SimpleNamespace(id="p1", run_dir=str(run_dir))
    slide_ids = ["slide_001", "slide_002", "slide_003", "slide_004"]

    class FakeAnnService:
        def __init__(self):
            self.align_calls: list[list[str]] = []
            self.aligned_set: set[str] = set()
            self.settings = {"enabled": False, "decision": "none", "revision": 0}
            self.pages = {
                sid: {
                    "revision": 0,
                    "items": [{"id": f"it_{sid}", "status": {"content": "draft"}}],
                    "ai_suggestion_snapshot": (
                        {"review_issues": ["ambiguous_anchor"]} if sid == "slide_004" else {}
                    ),
                }
                for sid in slide_ids
            }

        def get_summary(self, db, pid):
            return {"settings": dict(self.settings), "readiness": {"can_render": False, "blocking": []}}

        def get_slide(self, db, pid, sid):
            return dict(self.pages[sid])

        def submit_job(self, db, pid, payload, **kwargs):
            op = payload["operation"]
            sids = list(payload["slide_ids"])
            if op == "align":
                self.align_calls.append(sids)
                self.aligned_set.update(sids)
            return {"job_id": f"job_{op}_{len(self.align_calls)}"}

        def get_job(self, db, pid, job_id):
            return {
                "status": "succeeded",
                "job_type": "align",
                "result": {"slides": [{"slide_id": sid, "status": "aligned"} for sid in self.aligned_set]},
            }

        def confirm_slide(self, db, pid, sid, payload, **kwargs):
            if sid not in self.aligned_set:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "annotation_prepare_failed", "items": [{"reason": "anchor_unresolved"}]},
                )
            self.pages[sid]["revision"] += 1
            slide_dir = run_dir / "slides" / sid
            slide_dir.mkdir(parents=True, exist_ok=True)
            (slide_dir / "annotations.json").write_text(
                json.dumps({"revision": self.pages[sid]["revision"]}), encoding="utf-8"
            )
            return {"revision": self.pages[sid]["revision"]}

        def update_settings(self, db, pid, payload):
            self.settings.update({k: v for k, v in payload.items() if k != "expected_revision"})
            self.settings["revision"] += 1
            return self.settings

    fake = FakeAnnService()
    import annotation_service
    monkeypatch.setattr(annotation_service, "get_annotation_service", lambda: fake)
    monkeypatch.setattr("project_config_runtime.get_config_value", lambda p, k, d=None: d)

    # 1) confirm_clean_skip_review: aligns all 3 clean slides in ONE batch, confirms 3, skips slide_004.
    msg = ocas._run_auto_annotation_stage(
        project, None, "p1", slide_ids, enabled=True, review_policy="confirm_clean_skip_review"
    )
    assert len(fake.align_calls) == 1
    assert fake.align_calls[0] == ["slide_001", "slide_002", "slide_003"]
    assert fake.settings["enabled"] is True
    assert "已确认 3/4 页" in msg and "跳过需核对 1 页" in msg

    # 2) pause_on_review (default): raises RuntimeError when slide_004 needs review.
    fake2 = FakeAnnService()
    monkeypatch.setattr(annotation_service, "get_annotation_service", lambda: fake2)
    with pytest.raises(RuntimeError, match="已确认 3 页"):
        ocas._run_auto_annotation_stage(
            project, None, "p1", slide_ids, enabled=True, review_policy="pause_on_review"
        )
    assert len(fake2.align_calls) == 1


def test_one_click_digital_human_stage_skip_reuse_and_generate(tmp_path, monkeypatch):
    run_dir = tmp_path / "proj_dh"
    (run_dir / "planning").mkdir(parents=True)
    project = SimpleNamespace(id="p_dh", run_dir=str(run_dir))

    monkeypatch.setattr("project_config_runtime.get_config_value", lambda p, k, d=None: d)

    # 1) Disabled -> skip
    msg_skip = ocdh._run_digital_human_stage(project, None, "p_dh")
    assert "跳过" in msg_skip

    # Write enabled latentsync config
    cfg = {
        "enabled": True,
        "mode": "latentsync",
        "avatar_id": "av_1",
        "sync_mode": "standard",
        "slides": {},
    }
    (run_dir / "planning" / "digital_human.json").write_text(json.dumps(cfg), encoding="utf-8")

    # 2) Already ready -> reuse
    monkeypatch.setattr(ocdh, "presenter_readiness", lambda rd: {"enabled": True, "ready": True, "issues": []})
    msg_reuse = ocdh._run_digital_human_stage(project, None, "p_dh")
    assert "复用" in msg_reuse

    # 3) Missing video -> export_full_audio -> generate_dh_full -> poll -> done
    calls: list[str] = []
    poll_states = iter([
        {"job": {"status": "queued", "progress": 0.1}},
        {"job": {"status": "processing", "progress": 0.6}},
        {"job": {"status": "done", "progress": 1.0}},
    ])
    readiness_states = iter([
        {"enabled": True, "ready": False, "issues": ["presenter_video_missing"]},
        {"enabled": True, "ready": True, "issues": []},
    ])
    monkeypatch.setattr(ocdh, "presenter_readiness", lambda rd: next(readiness_states))
    monkeypatch.setattr(ocdh, "_DH_POLL_INTERVAL_SEC", 0.005)

    import digital_human_routes as dhr
    monkeypatch.setattr(dhr, "export_full_audio", lambda pid, payload, db=None: (calls.append("export"), {"success": True})[1])
    monkeypatch.setattr(dhr, "generate_dh_full", lambda pid, payload, db=None: (calls.append("generate"), {"job_id": "dh_job_1", "status": "queued"})[1])
    monkeypatch.setattr(dhr, "get_dh_job", lambda pid, jid, db=None: (calls.append(f"poll:{jid}"), next(poll_states))[1])

    progress_events: list[tuple[float, str]] = []
    msg_done = ocdh._run_digital_human_stage(
        project, None, "p_dh", on_progress=lambda p, m: progress_events.append((p, m))
    )
    assert "已生成并就绪" in msg_done
    assert calls[:2] == ["export", "generate"]
    assert len([c for c in calls if c.startswith("poll:")]) == 3
    assert any(p >= 1.0 for p, _ in progress_events)

    # 4) Preflight defers presenter_video_missing when digital_human is planned for latentsync,
    #    but still blocks footage_missing.
    monkeypatch.setattr("digital_human_source_service.presenter_readiness", lambda rd: {
        "enabled": True, "ready": False, "issues": ["presenter_video_missing", "presenter_audio_stale"],
    })
    monkeypatch.setattr(ocp, "_requires_remotion", lambda *a, **k: False)
    errs_deferred = ocp.project_render_errors(project, Path("."), planned={"tts", "digital_human", "render"}, required=set())
    assert errs_deferred == []

    monkeypatch.setattr("digital_human_source_service.presenter_readiness", lambda rd: {
        "enabled": True, "ready": False, "issues": ["footage_missing"],
    })
    errs_footage = ocp.project_render_errors(project, Path("."), planned={"tts", "digital_human", "render"}, required=set())
    assert len(errs_footage) == 1 and "底片" in errs_footage[0]


def test_creation_config_validates_new_automation_fields():
    base = ccd.default_creation_config_payload()
    assert base["automation"]["annotation_review_policy"] == "pause_on_review"
    assert base["automation"]["digital_human_generation"] is False

    base["automation"]["annotation_review_policy"] = "confirm_clean_skip_review"
    base["automation"]["digital_human_generation"] = True
    normalized = ccs.validate_payload(base)
    assert normalized["automation"]["annotation_review_policy"] == "confirm_clean_skip_review"
    assert normalized["automation"]["digital_human_generation"] is True

    bad = ccd.default_creation_config_payload()
    bad["automation"]["annotation_review_policy"] = "invalid_policy"
    with pytest.raises(ccs.CreationConfigValidationError):
        ccs.validate_payload(bad)

    bad2 = ccd.default_creation_config_payload()
    bad2["automation"]["digital_human_generation"] = "yes"
    with pytest.raises(ccs.CreationConfigValidationError):
        ccs.validate_payload(bad2)
