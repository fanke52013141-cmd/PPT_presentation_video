"""Isolated Before vs After A/B benchmark for P0-2 One-Click Parallel AV.

Replays the exact measured stage durations of the real 17-slide run
`5841d4aa_220036` (scaled down by SCALE_DIVISOR) through the real
`one_click_orchestrator._run_pipeline` engine in a temporary directory.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import one_click_orchestrator as one_click

# Measured wall-clock seconds from runs/5841d4aa_220036/planning/one_click_status.json (17 slides)
REAL_17_SLIDE_SEC = {
    "storyboard": 119.0,
    "images": 326.0,
    "confirm_images": 26.0,
    "ai_mask": 20.0,
    "narration": 1.0,
    "tts": 278.0,
    "render": 485.0,
}
SCALE_DIVISOR = 100.0  # 1/100x time scale (~12.5s Before, ~9.7s After)


def _run_arm(parallel_enabled: bool) -> dict:
    with tempfile.TemporaryDirectory(prefix="one_click_ab_") as td:
        tmp_path = Path(td)
        project = SimpleNamespace(
            id=f"ab-{'after' if parallel_enabled else 'before'}",
            run_dir=str(tmp_path),
            account_id="acct-ab",
            manual_pause_steps="[]",
        )
        (tmp_path / "inputs").mkdir(parents=True)
        (tmp_path / "inputs" / "article.md").write_text("article", encoding="utf-8")
        (tmp_path / "planning").mkdir(parents=True)
        (tmp_path / "planning" / "visual_contract.json").write_text(
            '{"slides":[{"slide_id":"slide_001"}]}',
            encoding="utf-8",
        )
        events: list[tuple[str, dict]] = []

        class Db:
            def query(self, _m):
                return self
            def filter(self, _c):
                return self
            def first(self):
                return project
            def refresh(self, _o):
                return None
            def close(self):
                return None

        def _sleep(stage: str) -> None:
            time.sleep(REAL_17_SLIDE_SEC[stage] / SCALE_DIVISOR)

        def _gen_image(slide_id, prompt, defer_invalidation=True):
            _sleep("images")
            out = tmp_path / "slides" / slide_id / "visual_draft.png"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"png")
            return {"success": True}

        def _confirm_images():
            _sleep("confirm_images")
            return {"success": True}

        def _build_mask(_m):
            _sleep("ai_mask")
            return {"success": True}

        def _init_narration():
            _sleep("narration")
            return {"success": True, "beats": {"slide_001": []}}

        def _tts():
            _sleep("tts")
            return {"success": True}

        def _render_wait(*_a, **_k):
            _sleep("render")
            return {"video": {"url": "/v.mp4"}}

        def _sb_script():
            _sleep("storyboard")
            return {"success": True}

        services = SimpleNamespace(
            storyboard_script=_sb_script,
            storyboard_visual=lambda: {"success": True},
            storyboard_compose=lambda: {"success": True},
            image_prompts=lambda: {"prompts": [{"slide_id": "slide_001", "prompt": "p"}]},
            generate_image=_gen_image,
            finalize_images=lambda _ids: {"success": True},
            confirm_images=_confirm_images,
            mask_manifest=lambda: {"manifest": {"slides": [{"slide_id": "slide_001"}]}},
            build_mask_assets=_build_mask,
            narration=lambda: {"success": False, "message": "尚未生成"},
            init_narration=_init_narration,
            save_narration=lambda _b: {"success": True},
            synthesize_audio=_tts,
            confirm_audio=lambda: {"success": True},
            render_video=lambda: {"job_id": "r1", "status": "completed", "video": {"url": "/v.mp4"}},
            render_status=lambda _jid: {"status": "completed", "video": {"url": "/v.mp4"}},
        )
        deps = one_click.OneClickDependencies(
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

        orig_mask = one_click._should_annotate_ai_mask
        orig_narr = one_click._should_annotate_narration
        orig_ann = one_click._should_annotate_handdrawn_markup
        orig_run_ann = one_click._run_auto_annotation_stage
        orig_wait = one_click._wait_for_render_terminal
        orig_req = one_click._slides_requiring_images
        orig_env = os.environ.get("PPT_STUDIO_ONE_CLICK_PARALLEL_AV")
        try:
            one_click._should_annotate_ai_mask = lambda _p: False
            one_click._should_annotate_narration = lambda _p: False
            one_click._should_annotate_handdrawn_markup = lambda _p: False
            one_click._run_auto_annotation_stage = lambda *_a, **_k: "skip"
            one_click._wait_for_render_terminal = _render_wait
            one_click._slides_requiring_images = lambda _p: ["slide_001"]
            os.environ["PPT_STUDIO_ONE_CLICK_PARALLEL_AV"] = "1" if parallel_enabled else "0"

            t0 = time.monotonic()
            one_click._run_pipeline(deps, project.id, f"run-{'after' if parallel_enabled else 'before'}", mode="restart", start_from="storyboard")
            wall = time.monotonic() - t0
            status = one_click._status_for_project(project, project.id)
            assert status["status"] == "completed", status
        finally:
            one_click._should_annotate_ai_mask = orig_mask
            one_click._should_annotate_narration = orig_narr
            one_click._should_annotate_handdrawn_markup = orig_ann
            one_click._run_auto_annotation_stage = orig_run_ann
            one_click._wait_for_render_terminal = orig_wait
            one_click._slides_requiring_images = orig_req
            if orig_env is None:
                os.environ.pop("PPT_STUDIO_ONE_CLICK_PARALLEL_AV", None)
            else:
                os.environ["PPT_STUDIO_ONE_CLICK_PARALLEL_AV"] = orig_env

        par_ev = next((kw for ev, kw in events if ev == "one_click_parallel_av_completed"), None)
        return {
            "parallel_enabled": parallel_enabled,
            "scaled_wall_sec": round(wall, 3),
            "projected_17_slide_sec": round(wall * SCALE_DIVISOR, 1),
            "parallel_event": par_ev,
        }


def main() -> None:
    before = _run_arm(False)
    after = _run_arm(True)
    saved_scaled = round(before["scaled_wall_sec"] - after["scaled_wall_sec"], 3)
    saved_pct = round(saved_scaled / before["scaled_wall_sec"] * 100.0, 2)
    saved_17 = round(before["projected_17_slide_sec"] - after["projected_17_slide_sec"], 1)

    report = (
        "# P0-2 One-Click Parallel AV A/B Benchmark\n\n"
        f"- **Profile**: Real 17-slide run `5841d4aa_220036` stage durations scaled by `1/{int(SCALE_DIVISOR)}x` through real `one_click_orchestrator._run_pipeline`\n"
        f"- **Before (`PPT_STUDIO_ONE_CLICK_PARALLEL_AV=0`)**: scaled `{before['scaled_wall_sec']:.3f}s` -> projected 17-slide `{before['projected_17_slide_sec']:.1f}s` ({before['projected_17_slide_sec']/60:.2f} min)\n"
        f"- **After (`PPT_STUDIO_ONE_CLICK_PARALLEL_AV=1`)**: scaled `{after['scaled_wall_sec']:.3f}s` -> projected 17-slide `{after['projected_17_slide_sec']:.1f}s` ({after['projected_17_slide_sec']/60:.2f} min)\n"
        f"- **Wall-Clock Savings**: `-{saved_scaled:.3f}s` scaled / **`-{saved_17:.1f}s` (-{saved_17/60:.2f} min, -{saved_pct:.2f}%)** on 17-slide full pipeline\n"
        f"- **Parallel AV Event**: `{after['parallel_event']}`\n"
    )
    out_path = ROOT / "outputs" / "ab_vlm_sam3_20261201" / "one_click_parallel_ab.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
