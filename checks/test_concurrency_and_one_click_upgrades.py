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


def test_p0_governor_note_success_and_rate_limit_preserve_overrides():
    gov = gg.GenerationGovernor(gg.GovernorDependencies())

    # ComfyUI TTS: concurrency=1, rpm=0 (unlimited RPM, strictly serial GPU)
    comfy_ep = "http://127.0.0.1:8188"
    with gov.job(gg.RESOURCE_TTS, comfy_ep, concurrency_override=1, rpm_override=0):
        pass
    for _ in range(10):
        gov.note_success(gg.RESOURCE_TTS, comfy_ep)
    gov.record_rate_limit(gg.RESOURCE_TTS, comfy_ep)
    comfy_snap = next(
        s for s in gov.snapshot()
        if s["resource"] == gg.RESOURCE_TTS and "127.0.0.1:8188" in s["gateway"]
    )
    assert comfy_snap["max_concurrency"] == 1
    assert comfy_snap["requests_per_minute"] == 0
    assert comfy_snap["concurrency_limit_current"] == 1

    # Volcengine TTS: concurrency=5, rpm=0 -> 429 halves to 2 -> successes recover to 5, RPM stays 0
    volc_ep = "https://openspeech.bytedance.com/api/v1/tts"
    with gov.job(gg.RESOURCE_TTS, volc_ep, concurrency_override=5, rpm_override=0):
        pass
    gov.record_rate_limit(gg.RESOURCE_TTS, volc_ep)
    volc_after_429 = next(
        s for s in gov.snapshot()
        if s["resource"] == gg.RESOURCE_TTS and "bytedance" in s["gateway"]
    )
    assert volc_after_429["max_concurrency"] == 5
    assert volc_after_429["requests_per_minute"] == 0
    assert volc_after_429["concurrency_limit_current"] == 2
    for _ in range(60):
        gov.note_success(gg.RESOURCE_TTS, volc_ep)
    volc_recovered = next(
        s for s in gov.snapshot()
        if s["resource"] == gg.RESOURCE_TTS and "bytedance" in s["gateway"]
    )
    assert volc_recovered["max_concurrency"] == 5
    assert volc_recovered["requests_per_minute"] == 0
    assert volc_recovered["concurrency_limit_current"] == 5


def test_p0_confirm_clean_skip_review_passes_readiness_and_confirmed_output(tmp_path):
    from annotation_auto_state import SCOPE_FILE
    from annotation_build import confirmed_output_page, validate_timeline
    from annotation_contracts import AnnotationItem, AnnotationPage, AnnotationSettings
    from annotation_readiness import annotation_readiness
    from annotation_store import AnnotationStore, AnnotationStoreDependencies
    from pipeline_lifecycle import write_json_atomic

    run_dir = tmp_path / "proj_skip"
    (run_dir / "planning").mkdir(parents=True)
    for sid in ("slide_002", "slide_003"):
        sdir = run_dir / "slides" / sid
        sdir.mkdir(parents=True)
        (sdir / "visual_draft.png").write_bytes(b"fake-png-bytes")
        (sdir / "narration_beats.json").write_text(
            json.dumps({"slide_id": sid, "beats": [{"id": f"{sid}_b1", "spoken_text": "关键结论"}]}),
            encoding="utf-8",
        )

    store = AnnotationStore(AnnotationStoreDependencies(write_json_atomic=write_json_atomic))
    settings = AnnotationSettings(enabled=True, revision=1, decision="none")
    store.write_settings(run_dir, settings)

    # slide_002 has an unconfirmed AI draft item (0 confirmed items)
    issues = []
    draft_item = AnnotationItem.from_payload(
        {
            "annotation_id": "ann_001",
            "target": {"kind": "region", "polygons": [[[100, 100], [300, 100], [300, 200], [100, 200]]]},
            "style": {"type": "ellipse", "color": "#E53935", "width": 5, "opacity": 1.0, "padding": 10, "seed": 7},
            "timing": {"trigger_mode": "manual", "manual_start_sec": 0.5, "draw_duration_sec": 0.4},
            "status": {"content": "draft", "spatial": "valid", "temporal": "manual"},
            "protection": {"source": "ai", "locked": False, "modified_fields": []},
        },
        issues,
        canvas=(1920, 1080),
    )
    assert not issues and draft_item is not None
    page_2 = AnnotationPage(slide_id="slide_002", revision=1, items=(draft_item,))
    store.write_page(run_dir, "slide_002", page_2, canvas=(1920, 1080))

    # Write applied auto_scope marking both slide_002 (draft) and slide_003 (empty/failed) as auto_skipped
    write_json_atomic(
        run_dir / "planning" / SCOPE_FILE,
        {
            "version": 1,
            "attempt": "att1",
            "phase": "applied",
            "settings_revision": 1,
            "pages": {
                "slide_002": {"state": "auto_skipped", "reason": "review_required"},
                "slide_003": {"state": "auto_skipped", "reason": "ocr_failed"},
            },
        },
    )

    readiness = annotation_readiness(store, settings, run_dir, ["slide_002", "slide_003"], (1920, 1080))
    assert readiness["can_render"] is True
    assert readiness["blocking"] == []
    assert readiness["skipped_ai_drafts"] == 1

    # confirmed_output_page & validate_timeline used by build_remotion_props must skip cleanly
    slide2_dir = run_dir / "slides" / "slide_002"
    projected, count = confirmed_output_page(slide2_dir, page_2)
    assert count == 1
    assert len(projected.items) == 0
    assert validate_timeline(slide2_dir, page_2, canvas=(1920, 1080)) is None


def test_p1_llm_concurrency_no_cross_gateway_hol_blocking_and_429_aimd(monkeypatch):
    import llm_concurrency as lc

    settings = {
        "generation_governor_enabled": 1,
        "llm_gateway_requests_per_minute": 600,
        "llm_gateway_max_concurrency": 4,
        "generation_queue_max_wait_sec": 30,
    }
    gov = gg.GenerationGovernor(
        gg.GovernorDependencies(
            get_bounded_int_setting=lambda k, d, lo, hi: max(lo, min(hi, int(settings.get(k, d))))
        )
    )
    monkeypatch.setattr(gg, "get_generation_governor", lambda: gov)
    monkeypatch.setattr(lc, "_resolve_limit", lambda: 2)

    gw_a = "https://gw-a.example/v1"
    gw_b = "https://gw-b.example/v1"

    # Saturate gw_a's concurrency slot (override=1) and queue 2 waiters on gw_a
    # without holding llm_request_slot(), then prove gw_b passes immediately.
    a_entered = threading.Event()
    a_release = threading.Event()

    def hold_a():
        with gov.request(gg.RESOURCE_LLM, gw_a, concurrency_override=1, rpm_override=600):
            with lc.llm_request_slot():
                a_entered.set()
                a_release.wait(2.0)

    def wait_a():
        with gov.request(gg.RESOURCE_LLM, gw_a, concurrency_override=1, rpm_override=600):
            with lc.llm_request_slot():
                pass

    t_hold = threading.Thread(target=hold_a)
    t_wait1 = threading.Thread(target=wait_a)
    t_wait2 = threading.Thread(target=wait_a)
    t_hold.start()
    try:
        assert a_entered.wait(1.0)
        t_wait1.start()
        t_wait2.start()
        time.sleep(0.05)  # Both waiters are now queued on gw_a's governor (NOT holding llm_request_slot!)

        # Gateway B must run immediately without being head-of-line blocked by gw_a's waiters
        b_done = threading.Event()
        def run_b():
            with lc.governed_llm_request(gw_b):
                b_done.set()

        tb = threading.Thread(target=run_b)
        tb.start()
        assert b_done.wait(0.8), "Gateway B was head-of-line blocked by Gateway A waiters"
        tb.join(timeout=1.0)

        # Verify 429 inside governed_llm_request triggers AIMD backoff on gw_b
        class Fake429(Exception):
            status_code = 429

        with pytest.raises(Fake429):
            with lc.governed_llm_request(gw_b):
                raise Fake429("429 too many requests")
        snap_b = next(s for s in gov.snapshot() if s["resource"] == gg.RESOURCE_LLM and "gw-b" in s["gateway"])
        assert snap_b["concurrency_limit_current"] == 2
        assert snap_b["rate_limit_events"] == 1
    finally:
        a_release.set()
        t_hold.join(timeout=2.0)
        t_wait1.join(timeout=2.0)
        t_wait2.join(timeout=2.0)


def test_p1_ai_mask_grounding_retries_transient_429_and_503(monkeypatch):
    import ai_mask_grounding as amg

    monkeypatch.setattr(amg.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    class FakeErr(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.status_code = code

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FakeErr(429, "rate limit exceeded")
            if calls["n"] == 2:
                raise FakeErr(503, "service unavailable")
            msg = SimpleNamespace(content='{"groups":[{"id":"g1","conf":0.95,"boxes":[[10,10,200,200]]}]}')
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    caps = SimpleNamespace(clean_json_markdown=lambda s: s)
    value, usage, req_count = amg._call_grounding_once(
        caps,
        client,
        model="gpt-4o",
        temperature=0.1,
        vendor_options={},
        base_url="https://api.example/v1",
        system_prompt="sys",
        user_content=[{"type": "text", "text": "hi"}],
        timeout_sec=30.0,
    )
    assert calls["n"] == 3
    assert req_count == 1
    assert value["groups"][0]["id"] == "g1"


def test_p1_ai_mask_sam_serializes_per_endpoint(monkeypatch):
    import ai_mask_segmentation_backend as sam
    import numpy as np

    active = 0
    peak = 0
    lock = threading.Lock()

    class DummyClient:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_submit(_c, _w):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.03)
        return "pid_1"

    def fake_poll(_c, _pid, _t):
        nonlocal active
        with lock:
            active -= 1
        return {"ok": True}

    monkeypatch.setattr(sam, "_make_client", lambda url, timeout=30.0: DummyClient())
    monkeypatch.setattr(sam, "_submit", fake_submit)
    monkeypatch.setattr(sam, "_poll", fake_poll)
    monkeypatch.setattr(sam, "_output_info", lambda _e: {"filename": "m.png"})
    monkeypatch.setattr(sam, "_download_mask", lambda _c, _i: b"png")
    monkeypatch.setattr(sam, "_decode_mask", lambda _b, sz: np.ones((sz[1], sz[0]), dtype=bool))

    threads = [
        threading.Thread(
            target=sam._execute_workflow_mask,
            args=("http://127.0.0.1:8188", {}, (16, 16), 30.0),
        )
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)
    assert peak == 1


def test_p1_annotation_poll_respects_pause_and_thread_wait_tracking():
    cancelled = []

    class FakeAnnSvc:
        def get_job(self, db, pid, jid):
            return {"status": "running", "job_type": "align"}
        def cancel_job(self, db, pid, jid):
            cancelled.append(jid)

    assert ocas._default_poll_timeout_sec() >= 1800.0
    with pytest.raises(ocas.AnnotationPausedByUser):
        ocas._poll_annotation_job_until_terminal(
            FakeAnnSvc(), None, "p1", "job_99", pause_requested=lambda: True
        )
    assert cancelled == ["job_99"]

    # Verify governor tracks pure queue wait seconds per thread
    gov = gg.GenerationGovernor(gg.GovernorDependencies())
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with gov.request(gg.RESOURCE_IMAGE, "https://wait-track.example", concurrency_override=1, rpm_override=0):
            entered.set()
            release.wait(1.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(1.0)
        threading.Timer(0.06, release.set).start()
        before = gg.thread_wait_seconds()
        with gov.request(gg.RESOURCE_IMAGE, "https://wait-track.example", concurrency_override=1, rpm_override=0):
            pass
        waited = gg.thread_wait_seconds() - before
        assert waited >= 0.04
    finally:
        release.set()
        t.join(timeout=2.0)


def test_p2_digital_human_stage_retries_429_queue_full(tmp_path, monkeypatch):
    run_dir = tmp_path / "proj_dh_429"
    (run_dir / "planning").mkdir(parents=True)
    project = SimpleNamespace(id="p_dh_429", run_dir=str(run_dir))
    cfg = {"enabled": True, "mode": "latentsync", "avatar_id": "av_1", "sync_mode": "standard", "slides": {}}
    (run_dir / "planning" / "digital_human.json").write_text(json.dumps(cfg), encoding="utf-8")

    readiness_seq = iter([
        {"enabled": True, "ready": False, "issues": ["presenter_video_missing"]},
        {"enabled": True, "ready": True, "issues": []},
    ])
    monkeypatch.setattr(ocdh, "presenter_readiness", lambda rd: next(readiness_seq))
    monkeypatch.setattr(ocdh, "_DH_SUBMIT_RETRY_BASE_SEC", 0.005)
    monkeypatch.setattr(ocdh, "_DH_POLL_INTERVAL_SEC", 0.005)

    attempts = {"n": 0}
    import digital_human_routes as dhr
    monkeypatch.setattr(dhr, "export_full_audio", lambda pid, payload, db=None: {"success": True})

    def flaky_generate(pid, payload, db=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise HTTPException(status_code=429, detail="任务队列已满，请稍后重试")
        return {"job_id": "dh_job_retry", "status": "done"}

    monkeypatch.setattr(dhr, "generate_dh_full", flaky_generate)
    msg = ocdh._run_digital_human_stage(project, None, "p_dh_429")
    assert attempts["n"] == 3
    assert "已生成并就绪" in msg
