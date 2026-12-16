"""Safety checks across the real public job, planner, persistence and apply paths."""
from dataclasses import replace
import json
import time

import pytest
from PIL import Image, ImageDraw

from checks.agent.test_full_workflow_mocked import api, invoke  # noqa: F401


@pytest.mark.parametrize(("narration", "screen", "selection", "safe"), [
    ("最终是百分之二十五", "25%", "25%", True),
    ("最终是百分之二十五", "25个百分点", "25个百分点", False),
    ("最终是五百元", "5000元", "5000元", False),
    ("最终是7.5分", "75分", "75分", False),
    ("最终是−12分", "12分", "12分", False),
    ("最终是82%", "82分", "82分", False),
    ("公布的数字是82%", "目标82%  实际82%", "82%", False),
    ("实际82%", "目标82%  实际82%", "82%", True),
])
def test_public_planning_checks_numeric_and_spatial_evidence(api, monkeypatch, narration, screen, selection, safe):
    from annotation_service import get_annotation_service
    from annotation_ocr_baidu import BaiduOcrChar, BaiduOcrLine, BaiduOcrResult
    from checks.test_annotation_routes import MANUAL_REGION_ITEM, _make_audio, _make_project

    pid, root = _make_project()
    slide_id = "slide_001"
    beat_id = "slide_001_beat_001"
    directory = root / "slides" / slide_id
    args = {"project_id": pid, "slide_id": slide_id}
    (directory / "narration_beats.json").write_text(json.dumps({
        "slide_id": slide_id, "beats": [{"id": beat_id, "spoken_text": narration}],
    }, ensure_ascii=False), encoding="utf-8")

    image = Image.new("RGB", (1920, 1080), "white")
    ink = ImageDraw.Draw(image)
    chars = []
    for index, char in enumerate(screen):
        if not char.isspace():
            x = 100 + index * 35
            ink.rectangle((x + 6, 207, x + 27, 231), fill="#27323b")
            chars.append(BaiduOcrChar(char, x, 200, 32, 40))
    image.save(directory / "visual_draft.png")
    _make_audio(root)
    manager = get_annotation_service()._job_manager
    planner = manager._deps.planner
    monkeypatch.setattr(get_annotation_service(), "_ocr_ready", lambda: True)
    ocr = BaiduOcrResult(lines=(BaiduOcrLine(screen, 100, 200, len(screen)*35, 40, tuple(chars)),),
        direction=0, log_id=1, granularity="char")
    monkeypatch.setattr(manager, "_deps", replace(manager._deps, recognize=lambda *_: ocr,
        recognize_fallback=None, ocr_fallback_ready=lambda: False))

    def plan(**kwargs):
        user = json.loads(kwargs["user_prompt"])
        line_id = next(c["line_id"] for c in user["candidates"] if c.get("line_id"))
        quote = narration[3:] if narration.startswith("最终是") else "82%"
        start = narration.index(quote)
        return {"schema_version": "annotation_plan_v2", "suggestions": [{
            "beat_id": beat_id, "range": [start, start + len(quote)], "quote": quote,
            "target_lines": [{"line_id": line_id, "text": selection}],
            "category": "evidence", "priority": 1, "style": "ellipse", "reason": "关键值",
            "ambiguous": False,
        }]}

    monkeypatch.setattr(planner, "_deps", replace(planner._deps, llm_generate=plan))

    def job(operation):
        response = invoke(api, "annotation.jobs.submit", {"project_id": pid,
            "payload": {"operation": operation, "slide_ids": [slide_id]}})
        assert response.status_code == 200, response.text
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            polled = invoke(api, "annotation.jobs.get", {"project_id": pid, "job_id": response.json()["job_id"]})
            assert polled.status_code == 200, polled.text
            body = polled.json()
            if body["status"] not in {"queued", "running"}:
                return body
            time.sleep(.02)
        raise AssertionError("job did not finish")

    assert job("detect_text")["status"] == "succeeded"
    before = invoke(api, "annotation.slide.get", args).json()
    added = invoke(api, "annotation.slide.patch", {**args, "payload": {
        "expected_revision": before["revision"], "operations": [{"op": "add", "item": MANUAL_REGION_ITEM}],
    }})
    assert added.status_code == 200, added.text
    manual_id = added.json()["items"][0]["annotation_id"]
    for _ in range(2):
        result = job("plan")
        expected_review = [] if safe else [slide_id]
        assert result["review_slide_ids"] == expected_review, result
        assert (result["outcome"] == "completed") is safe, result
        public_operation = invoke(api, "operation.get", {
            "project_id": pid, "operation_id": "job:" + result["job_id"],
        })
        assert public_operation.status_code == 200, public_operation.text
        assert public_operation.json()["review_slide_ids"] == expected_review, public_operation.text
        page = invoke(api, "annotation.slide.get", args).json()
        assert any(item["annotation_id"] == manual_id for item in page["items"]), page
        suggestions = [item for item in page["items"] if item["annotation_id"] != manual_id]
        if safe:
            assert len(suggestions) == 1 and not suggestions[0].get("review_issues"), page
            points = [point for polygon in suggestions[0]["target"]["polygons"] for point in polygon]
            assert min(point[0] for point in points) >= 100 + screen.rfind(selection) * 35 - 1, suggestions
        else:
            assert all(item["status"]["content"] != "confirmed" and item.get("review_issues") for item in suggestions), page
        assert not (directory / "annotation_timeline.json").exists()
