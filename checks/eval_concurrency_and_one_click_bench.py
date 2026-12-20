#!/usr/bin/env python3
"""Deterministic Before/After benchmark for Batch A (concurrency & waiting queues)
and Batch B (one-click optional stages: AI Mask, AI Annotation, Digital Human).

Usage:
  python checks/eval_concurrency_and_one_click_bench.py
  python checks/eval_concurrency_and_one_click_bench.py --check
  python checks/eval_concurrency_and_one_click_bench.py --out path/to/report.json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import creation_config_defaults as ccd
import generation_governor as gg
import image_workflow_service as iws
import one_click_annotation_stage as ocas
import one_click_orchestrator as oco
import tts_provider_service as tps
import tts_service as ts


def _bench_v1_image_queue() -> dict:
    """Measure governor dynamic reload, cancel responsiveness, and image queue cap."""
    settings = {"generation_queue_max_wait_sec": 600, "generation_governor_enabled": 1}
    gov = gg.GenerationGovernor(
        gg.GovernorDependencies(
            get_bounded_int_setting=lambda k, d, lo, hi: settings.get(k, d)
        )
    )
    init_wait = gov.budget(gg.RESOURCE_IMAGE).max_wait_sec
    settings["generation_queue_max_wait_sec"] = 1800
    after_wait = gov.budget(gg.RESOURCE_IMAGE).max_wait_sec
    dynamic_wait_reload = after_wait == 1800.0

    # Check if _acquire supports cancel_check
    acquire_sig = inspect.signature(gov.request)
    supports_cancel_check = "cancel_check" in acquire_sig.parameters

    # Check image queue cap (before: hard-capped at 120s < governor 1800s)
    img_cap = getattr(iws, "_IMAGE_QUEUE_WAIT_CAP_SEC", None)
    img_cap_uncapped_to_governor = img_cap is None or float(img_cap) >= 1800.0

    # Simulate 4 projects x 6 slides = 24 images on a concurrency=2 relay (fast 15ms/image)
    sim_settings = {
        "image_gateway_requests_per_minute": 500,
        "image_gateway_max_concurrency": 12,
        "generation_queue_max_wait_sec": 30,
        "generation_governor_enabled": 1,
    }
    sim_gov = gg.GenerationGovernor(
        gg.GovernorDependencies(
            get_bounded_int_setting=lambda k, d, lo, hi: sim_settings.get(k, d)
        )
    )
    relay_url = f"https://{gg.MINIMAL_IMAGE_RELAY_HOST}/v1"
    active = 0
    peak_active = 0
    completed = 0
    lock = threading.Lock()

    def run_img(_idx: int) -> None:
        nonlocal active, peak_active, completed
        with sim_gov.request(gg.RESOURCE_IMAGE, relay_url):
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            time.sleep(0.015)
            with lock:
                active -= 1
                completed += 1

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(run_img, range(24)))

    passed = (
        dynamic_wait_reload
        and supports_cancel_check
        and img_cap_uncapped_to_governor
        and completed == 24
        and peak_active <= gg.MINIMAL_IMAGE_RELAY_CONCURRENCY
    )
    return {
        "default_max_wait_sec": gg._DEFAULT_MAX_WAIT_SEC,
        "dynamic_max_wait_reload": dynamic_wait_reload,
        "supports_cancel_check": supports_cancel_check,
        "image_queue_wait_cap_sec": img_cap,
        "image_cap_aligned_with_governor": img_cap_uncapped_to_governor,
        "sim_24_images_completed": completed,
        "sim_relay_peak_concurrency": peak_active,
        "passed": passed,
    }


def _bench_v2_tts_governance() -> dict:
    """Measure TTS multi-provider governance, ComfyUI cap=1, AIMD recovery, no cascade cancel."""
    providers = [
        ("minimax", "https://api.minimaxi.com/v1/t2a_async_v2"),
        ("aliyun_cosyvoice", "https://dashscope.aliyuncs.com/api/v1"),
        ("tencent_tts", "https://tts.tencentcloudapi.com"),
        ("volcengine_seed", "https://openspeech.bytedance.com/api/v1/tts"),
        ("comfyui_tts", "http://127.0.0.1:8188"),
    ]
    tts_src = inspect.getsource(ts)
    tps_src = inspect.getsource(tps.run_tts_command_with_retries)

    if hasattr(ts, "_tts_governor_policy"):
        governed = []
        comfy_cap = None
        for prov, ep in providers:
            pol = ts._tts_governor_policy(prov, ep, gg.GenerationGovernor())
            if pol.get("governed"):
                governed.append(prov)
            if prov == "comfyui_tts":
                comfy_cap = pol.get("max_concurrency")
    else:
        governed = ["minimax"] if 'provider == "minimax"' in tts_src else []
        comfy_cap = None

    # AIMD recovery check: hit 429 once -> drops 4 -> 2, then 20 successes -> recovers?
    gov = gg.GenerationGovernor(
        gg.GovernorDependencies(get_bounded_int_setting=lambda k, d, lo, hi: d)
    )
    ep = "https://api.minimaxi.com"
    gov.record_rate_limit(gg.RESOURCE_TTS, ep)
    after_429 = next(s for s in gov.snapshot() if s["resource"] == gg.RESOURCE_TTS)["concurrency_limit_current"]
    calls_note_success = "note_success" in tps_src
    if calls_note_success:
        for _ in range(40):
            gov.note_success(gg.RESOURCE_TTS, ep)
    after_recovery = next(s for s in gov.snapshot() if s["resource"] == gg.RESOURCE_TTS)["concurrency_limit_current"]

    cancels_remaining_on_timeout = "pending_future.cancel()" in tts_src

    passed = (
        len(governed) == len(providers)
        and comfy_cap == 1
        and calls_note_success
        and after_recovery >= 4
        and not cancels_remaining_on_timeout
    )
    return {
        "providers_governed": governed,
        "providers_governed_count": len(governed),
        "providers_total": len(providers),
        "comfyui_concurrency_cap": comfy_cap,
        "aimd_after_429_limit": after_429,
        "aimd_calls_note_success": calls_note_success,
        "aimd_after_recovery_limit": after_recovery,
        "cancels_remaining_on_timeout": cancels_remaining_on_timeout,
        "passed": passed,
    }


def _bench_v3_one_click_queue() -> dict:
    """Measure multi-project one-click concurrency gate."""
    has_gate = hasattr(oco, "_ONE_CLICK_RUN_GATE") or hasattr(oco, "one_click_max_concurrent_projects")
    default_limit = (
        oco.one_click_max_concurrent_projects()
        if hasattr(oco, "one_click_max_concurrent_projects")
        else None
    )
    passed = bool(has_gate and isinstance(default_limit, int) and 1 <= default_limit <= 8)
    return {
        "has_project_queue_gate": has_gate,
        "default_max_concurrent_projects": default_limit,
        "passed": passed,
    }


def _bench_v4_one_click_optional_stages() -> dict:
    """Measure one-click optional stages: AI Mask, AI Annotation (batch align + policy), Digital Human."""
    stage_ids = [s[0] for s in oco.STAGES]
    has_ai_mask = "ai_mask" in stage_ids
    has_annotation = "annotation" in stage_ids
    has_digital_human = "digital_human" in stage_ids
    dh_before_render = (
        has_digital_human
        and "render" in stage_ids
        and stage_ids.index("digital_human") < stage_ids.index("render")
    )

    ann_src = inspect.getsource(ocas._run_auto_annotation_stage)
    ann_batch_align = 'run_job("align", [sid])' not in ann_src and "run_job(\"align\"" in ann_src
    ann_supports_skip_policy = "confirm_clean_skip_review" in ann_src

    defaults = ccd.default_creation_config_payload()
    auto_cfg = defaults.get("automation") or {}
    has_ann_policy_default = auto_cfg.get("annotation_review_policy") == "pause_on_review"
    has_dh_auto_default = "digital_human_generation" in auto_cfg and auto_cfg.get("digital_human_generation") is False

    passed = (
        has_ai_mask
        and has_annotation
        and dh_before_render
        and ann_batch_align
        and ann_supports_skip_policy
        and has_ann_policy_default
        and has_dh_auto_default
    )
    return {
        "stages": stage_ids,
        "has_ai_mask": has_ai_mask,
        "has_annotation": has_annotation,
        "has_digital_human": has_digital_human,
        "digital_human_before_render": dh_before_render,
        "annotation_uses_batch_align": ann_batch_align,
        "annotation_supports_skip_review_policy": ann_supports_skip_policy,
        "creation_config_has_annotation_review_policy": has_ann_policy_default,
        "creation_config_has_digital_human_generation": has_dh_auto_default,
        "passed": passed,
    }


def evaluate() -> dict:
    v1 = _bench_v1_image_queue()
    v2 = _bench_v2_tts_governance()
    v3 = _bench_v3_one_click_queue()
    v4 = _bench_v4_one_click_optional_stages()
    sections = {"V1_image_queue": v1, "V2_tts_governance": v2, "V3_one_click_queue": v3, "V4_optional_stages": v4}
    passed_count = sum(1 for sec in sections.values() if sec["passed"])
    return {
        "sections_passed": passed_count,
        "sections_total": len(sections),
        "passed": passed_count == len(sections),
        **sections,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    report = evaluate()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    if args.check and not report["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
