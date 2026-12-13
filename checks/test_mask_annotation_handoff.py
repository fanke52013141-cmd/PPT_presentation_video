import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from ai_mask_manifest_apply import _audit_saved_masks, _review_issues
from annotation_spatial import enrich_candidates_with_mask_groups
from one_click_orchestrator import _run_auto_annotation_stage


def test_annotation_playback_only_builds_and_binds_requested_slide(tmp_path, monkeypatch):
    from annotation_runtime import _annotation_prepare_playback

    folder = tmp_path / "slides" / "slide_002"
    folder.mkdir(parents=True)
    (folder / "audio_timeline.json").touch()
    (tmp_path / "reveal_manifest.json").touch()
    calls = []
    monkeypatch.setattr("mask_manifest_service.build_current_reveal_assets",
                        lambda project, *, slide_id: calls.append(("build", slide_id)))
    def bind(directory, _lead, _preserve_unmatched, *, preserve_audio_timeline):
        calls.append(("bind", directory.name, preserve_audio_timeline))

    monkeypatch.setattr("scripts.bind_reveal_timeline.bind_slide", bind)
    _annotation_prepare_playback(SimpleNamespace(run_dir=str(tmp_path)), "slide_002")
    assert calls == [("build", "slide_002"), ("bind", "slide_002", True)]


def mask(start, end, strokes=()):
    return {
        "rle": {"encoding": "row_runs_v1", "width": 40, "height": 20,
                "runs": [[y, start, end] for y in range(2, 18)]},
        "strokes": list(strokes),
    }


def test_saved_mask_conflict_counts_actual_pixels():
    left, right = mask(2, 14), mask(12, 24)
    groups = [{"id": "locked", "manual_mask": left}, {"id": "new", "manual_mask": right}]
    original = json.dumps(groups)
    match = {"quality": {"passed": True, "semantic_quality_passed": True}}
    _audit_saved_masks(groups, [{"mask_rle": m["rle"]} for m in (left, right)], match, 40, 20)
    assert json.dumps(groups) == original
    assert match["quality"]["overlap_pixel_count"] == 32
    assert match["quality"]["passed"] is False
    assert any(issue.get("metrics", {}).get("pairs") == [
        {"group_ids": ["locked", "new"], "overlap_pixel_count": 32}
    ] for issue in _review_issues(match))


def test_batch_target_uses_corrected_mask_and_canonical_group(tmp_path):
    stroke = {"size": 10, "points": [{"x": 8, "y": 10}]}
    groups = [
        {"id": "scene_title", "visual_group_id": "title", "role": "body_content",
         "manual_mask": mask(2, 14, [dict(stroke, mode="erase")])},
        {"id": "scene_body", "visual_group_id": "body",
         "manual_mask": mask(18, 30, [stroke])},
    ]
    beats = [{"id": "first", "group_id": "title"}, {"id": "second", "group_id": "body"}]
    (tmp_path / "reveal_manifest.json").write_text(json.dumps({
        "canvas": {"width": 40, "height": 20}, "slides": [{"slide_id": "s", "groups": groups}]
    }))
    (tmp_path / "planning").mkdir()
    (tmp_path / "planning/visual_contract.json").write_text(json.dumps({"slides": [{
        "slide_id": "s", "visual_groups": [{"id": "title", "role": "title"}], "narration_beats": beats,
    }]}))
    planned_beats, candidates = enrich_candidates_with_mask_groups(
        str(tmp_path), "s", [{"polygon": [[6, 8], [10, 8], [10, 12], [6, 12]]}],
        [{"beat_id": "first"}],
    )
    assert planned_beats[0]["group_role"] == "title"
    assert candidates[0]["group_id"] == "body"
    assert candidates[0]["mask_group_id"] == "scene_body"
    assert candidates[0]["reveal_order"] == 1


def test_one_click_respects_partial_results_and_reuses_confirmation(monkeypatch):
    import annotation_service

    class Service:
        def __init__(self):
            self.pages = {sid: [] for sid in ("empty", "good", "bad")}
            self.jobs = []
            self.aligned = False

        def get_summary(self, *_):
            return {"settings": {"enabled": True}}

        def get_slide(self, db, pid, sid):
            return {"revision": 1, "items": self.pages[sid]}

        def submit_job(self, db, pid, payload):
            self.jobs.append((payload["operation"], payload["slide_ids"]))
            if payload["operation"] == "align":
                self.aligned = True
            return {"job_id": str(len(self.jobs) - 1)}

        def get_job(self, db, pid, jid):
            op, pages = self.jobs[int(jid)]
            if op == "plan" and "good" in pages:
                self.pages["good"] = [{"status": {"content": "draft"}}]
            status = {"detect_text": "cached", "plan": "planned", "align": "aligned"}[op]
            return {"status": "succeeded", "result": {"slides": [
                {"slide_id": sid, "status": status, "added": int(sid == "good"),
                 "review_issues": ["quote_mismatch"] if sid == "bad" else []}
                for sid in pages
            ]}}

        def confirm_slide(self, db, pid, sid, payload):
            assert sid == "good"
            if not self.aligned:
                raise HTTPException(422, {"code": "annotation_prepare_failed", "items": [
                    {"reason": "anchor_unresolved"}
                ]})
            self.pages[sid][0]["status"]["content"] = "confirmed"

    service = Service()
    monkeypatch.setattr(annotation_service, "get_annotation_service", lambda: service)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="已确认 1 页，无勾画 1 页.*bad.*quote_mismatch"):
            _run_auto_annotation_stage(SimpleNamespace(), None, "p", list(service.pages), enabled=True)
    assert service.jobs == [
        ("detect_text", ["empty", "good", "bad"]), ("plan", ["empty", "good", "bad"]),
        ("align", ["good"]), ("detect_text", ["empty", "bad"]), ("plan", ["empty", "bad"]),
    ]
