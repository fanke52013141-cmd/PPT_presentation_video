"""Business-entry regressions for source identity, staged publishing, and confirmation.

Payloads, files, external validator, and provider are isolated test fixtures.
"""
from __future__ import annotations
import hashlib
import os
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException

from artifact_fingerprint import sha256_file
import image_workflow_service as images
import one_click_resume_policy as resume
from pipeline_lifecycle import project_artifact_lock, read_json_file, write_json_atomic
from project_impact_service import list_impacts, record_impact
import storyboard_contract_validation as validator
import storyboard_service as storyboard
from visual_contract_service import normalize_visual_contract
from visual_provenance import write_visual_provenance


def data(tmp_path):
    project = NS(run_dir=str(tmp_path), id="test", name="T", target_duration_sec=None)
    article = tmp_path / "inputs/article.md"
    article.parent.mkdir()
    article.write_text("initial article", encoding="utf-8")
    contract = tmp_path / "planning/visual_contract.json"
    write_json_atomic(contract, {"slides":[{"slide_id":"slide_001", "main_title":"Before",
                                           "narration_beats":[{"spoken_text":"Original narration"}]}]})
    return project, article, contract


def test_article_change_selects_regenerate_for_auto_and_review_for_manual(tmp_path):
    project, article, _ = data(tmp_path)
    script = tmp_path / "planning/slide_script_plan.json"
    prior = sha256_file(article)
    for origin, expected in [("auto", "regenerate"), ("manual", "review")]:
        article.write_text("initial article", encoding="utf-8")
        write_json_atomic(script, {"slides":[{"narration":"Old draft"}],
                                   "article_source":{"sha256":prior, "origin":origin}})
        assert resume.storyboard_script_resume_action(project) == "reuse"
        article.write_text("new source", encoding="utf-8")
        os.utime(article, (1, 1))  # bytes, not newest timestamp, decide
        assert resume.storyboard_script_resume_action(project) == expected
        assert read_json_file(script)["slides"][0]["narration"] == "Old draft"
    write_json_atomic(script, {"slides":[{"narration":"Unknown authorship"}]})
    os.utime(script,(1,1))
    os.utime(article,(2,2))
    assert resume.storyboard_script_resume_action(project) == "review"


def test_resume_uses_per_slide_provenance_not_contract_write_time(tmp_path):
    project, _, contract = data(tmp_path)
    stored = read_json_file(contract)
    for sid in ("slide_001", "slide_002"):
        if sid != "slide_001":
            stored["slides"].append({"slide_id":sid,"main_title":"Other"})
    write_json_atomic(contract, stored)
    for slide in stored["slides"]:
        sid = slide["slide_id"]
        img = tmp_path / "slides" / sid / "visual_draft.png"
        img.parent.mkdir(parents=True)
        img.write_bytes(b"mock image")
        write_visual_provenance(tmp_path, sid, image_path=img, provider="openai_compatible", source_type="api_generation")
        os.utime(img, (1, 1))
    stored["slides"][0]["narration_beats"][0]["spoken_text"] = "New audio only"
    write_json_atomic(contract, stored)
    assert resume.slides_requiring_images(project) == []
    stored["slides"][0]["main_title"] = "Different geometry"
    write_json_atomic(contract, stored)
    assert resume.slides_requiring_images(project) == ["slide_001"]
    (tmp_path / "slides/slide_002/visual_provenance.json").unlink()
    assert resume.slides_requiring_images(project) == ["slide_001"]
    assert resume.slides_requiring_image_review(project) == ["slide_002"]


def test_validation_hash_identifies_the_input_read_by_subprocess(tmp_path, monkeypatch):
    project, _, contract = data(tmp_path)
    seen = []
    def fake(cmd, **_):
        target = type(contract)(cmd[cmd.index("--contract")+1])
        assert target != contract
        seen.append(hashlib.sha256(target.read_bytes()).hexdigest())
        write_json_atomic(contract, {"invalid":True})
        return NS(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr(validator.subprocess, "run", fake)
    result = validator.validate_visual_contract_file(project, str(contract), source="test")
    assert result["contract_sha256"] == seen[0] != sha256_file(contract)


@pytest.mark.parametrize("interleaving, code", [("invalid", 422), ("edited", 409)])
def test_compose_does_not_publish_invalid_or_superseded_candidate(tmp_path, monkeypatch, interleaving, code):
    project, article, contract = data(tmp_path)
    saved = contract.read_bytes()
    script = tmp_path / "planning/slide_script_plan.json"
    visual = tmp_path / "planning/slide_visual_plan.json"
    write_json_atomic(script, {"slides":[{"slide_id":"slide_001","narration":"mock draft"}]})
    write_json_atomic(visual, {"slides":[]})
    for name, fake in {
        "project_or_404":lambda *_:project,
        "read_project_article_source":lambda *_:{"title":"T","summary":"","content":article.read_text()},
        "read_project_pipeline_profile":lambda *_:{},
        "storyboard_profile_path":lambda *_:str(tmp_path/"profile.yaml"),
        "step2_script_plan_path":lambda *_:str(script),
        "step2_visual_plan_path":lambda *_:str(visual),
        "read_json_file":lambda path, default=None:read_json_file(path) or default,
        "normalize_visual_contract":normalize_visual_contract,
        "normalize_slide_visual_plan":lambda plan,*_,**__:plan,
        "compose_visual_contract_from_plans":lambda *_,**__:{"slides":[{"slide_id":"slide_001","main_title":"New"}]},
        "write_project_log":lambda *_,**__:None,
        "mark_step_retry_needed":lambda *_:None,
    }.items():
        monkeypatch.setattr(storyboard, name, fake)
    def staged(*_, **__):
        if interleaving == "edited":
            with project_artifact_lock(tmp_path):
                article.write_text("newer author draft", encoding="utf-8")
        return {"valid":interleaving == "edited", "stderr":"invalid fixture"}
    monkeypatch.setattr(storyboard, "_validate_staged_contract", staged)
    with pytest.raises(HTTPException) as err:
        storyboard.compose_step2_visual_contract(project.id, None)
    assert err.value.status_code == code
    assert contract.read_bytes() == saved
    assert not (tmp_path / "planning/visual_contract.validation.json").exists()


def test_confirm_rejects_newer_impact_without_publishing_manifest(tmp_path, monkeypatch):
    project, _, contract = data(tmp_path)
    image = tmp_path / "slides/slide_001/visual_draft.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"img")
    record_impact(tmp_path, reason="storyboard_visual_changed", slide_ids=["slide_001"])
    before = list_impacts(tmp_path)
    monkeypatch.setattr(images,"project_or_404",lambda *_:project)
    monkeypatch.setattr(images,"reveal_lock_for",lambda p:project_artifact_lock(p.run_dir))
    monkeypatch.setattr(images,"read_current_slide_ids_or_404",lambda *_:["slide_001"])
    monkeypatch.setattr(images,"validate_visual_provenance_set",lambda *_:[])
    monkeypatch.setattr(images,"read_json_file",read_json_file)
    monkeypatch.setattr(images,"_require_image_management_idle",lambda *_:None)
    monkeypatch.setattr(images,"handle_step_navigation",lambda *_, **__:pytest.fail("stale confirmation cannot advance workflow"))
    def template(cmd, **_):
        record_impact(tmp_path, reason="storyboard_visual_changed", slide_ids=["slide_001"])
        write_json_atomic(cmd[cmd.index("--out")+1], {"slides":[]})
        return NS(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(images,"run_subprocess_killable",template)
    with pytest.raises(HTTPException) as error:
        images.confirm_images(project.id, None)
    assert error.value.status_code == 409
    assert not (tmp_path / "reveal_manifest.json").exists()
    assert list_impacts(tmp_path)[0]["generation"] > before[0]["generation"]


def test_empty_image_change_previews_are_scoped_to_the_project(tmp_path):
    from image_change_preview import preview_image_change
    assert preview_image_change(tmp_path / "A", "slide_001")["version"] != preview_image_change(tmp_path / "B", "slide_001")["version"]


def test_apply_rejects_newer_candidate_and_preserves_current_image(tmp_path, monkeypatch):
    project, _, contract = data(tmp_path)
    slide = tmp_path / "slides/slide_001"
    slide.mkdir(parents=True)
    image = slide / "visual_draft.png"
    candidate = slide / "visual_candidate.png"
    image.write_bytes(b"current")
    candidate.write_bytes(b"A")
    version = images.preview_image_change(tmp_path, "slide_001")["version"]
    reviewed_hash = sha256_file(candidate)
    candidate.write_bytes(b"B")
    monkeypatch.setattr(images, "project_or_404", lambda *_: project)
    monkeypatch.setattr(images, "current_slide_file_or_404", lambda p, s, filename: str(slide/filename))
    monkeypatch.setattr(images, "reveal_lock_for", lambda p: project_artifact_lock(p.run_dir))
    with pytest.raises(HTTPException) as stale:
        images.apply_slide_candidate(project.id, {
            "slide_id":"slide_001","expected_candidate_sha256":reviewed_hash,
            "expected_version":version,
        }, None)
    assert stale.value.status_code == 409
    assert image.read_bytes() == b"current" and candidate.read_bytes() == b"B"


def test_batch_delete_rejects_unreviewed_new_image(tmp_path, monkeypatch):
    project, _, contract = data(tmp_path)
    slides = ["slide_001","slide_002"]
    for sid in slides:
        image = tmp_path / "slides" / sid / "visual_draft.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(sid.encode())
    first = images.preview_image_change(tmp_path, slides[0])["version"]
    monkeypatch.setattr(images, "project_or_404", lambda *_: project)
    monkeypatch.setattr(images, "reveal_lock_for", lambda p: project_artifact_lock(p.run_dir))
    monkeypatch.setattr(images, "read_current_slide_ids_or_404", lambda *_: slides)
    monkeypatch.setattr(images, "_require_image_management_idle", lambda *_:None)
    with pytest.raises(HTTPException) as stale:
        images.delete_all_slide_images(project.id, None, {"changes":[{"slide_id":slides[0],"expected_version":first}]})
    assert stale.value.status_code == 409
    assert [(tmp_path/"slides"/sid/"visual_draft.png").read_bytes() for sid in slides] == [sid.encode() for sid in slides]


def test_stale_queued_image_stops_before_provider_configuration(tmp_path, monkeypatch):
    project, _, contract = data(tmp_path)
    monkeypatch.setattr(images, "project_or_404", lambda *_: project)
    monkeypatch.setattr(images, "reveal_lock_for", lambda p: project_artifact_lock(p.run_dir))
    monkeypatch.setattr(images, "_project_image_runtime", lambda *_:pytest.fail("stale task reached provider setup"))
    tag = images.step3_generation_input_version(project,"slide_001")
    different = read_json_file(contract)
    different["slides"][0]["main_title"]="Changed after enqueue"
    write_json_atomic(contract, different)
    with pytest.raises(HTTPException) as stale:
        images._generate_slide_image_impl(project.id, "slide_001", "stale prompt", False, None,
                                           staging_dir=str(tmp_path), expected_input_version=tag)
    assert stale.value.status_code == 409
    assert not (tmp_path/"slides/slide_001/visual_draft.png").exists()
