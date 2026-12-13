"""Parity checks for shared projection and provider/storage helpers."""

from __future__ import annotations

from copy import deepcopy
import json

import pytest

import image_workflow_service as images
from impact_source_version import impact_source_version
import project_style_reference_service as references
import project_style_reference_store as store
import runtime_credential_values as credentials
from storyboard_contract_diff import _visual_slide_input, diff_storyboard_contracts, visual_slide_input
import tts_service as audio


@pytest.mark.parametrize("edit,changes_visual,changes_narration", [
    ("speech", False, True),
    ("reveal_mapping", True, False),
    ("visible_element", True, False),
    ("legacy_missing_input", True, True),
])
def test_visual_diff_and_stored_impact_use_same_projection(tmp_path, edit, changes_visual, changes_narration):
    slide = {
        "slide_id": "slide_001",
        "main_title": "Fixture slide",
        "visual_groups": [{"id": "g1", "visible_text": "shown"}],
        "narration_beats": [{"group_id": "g1", "spoken_text": "spoken", "tts_text": "", "source_text": ""}],
    }
    older = {"slides": [slide]}
    newer = deepcopy(older)
    page = newer["slides"][0]
    if edit == "speech":
        page["narration_beats"][0]["spoken_text"] = "new words"
    elif edit == "reveal_mapping":
        page["narration_beats"][0]["group_id"] = "g2"
    elif edit == "visible_element":
        page["visual_groups"][0]["visible_text"] = "new shape label"
    else:
        del page["narration_beats"]
    contract = tmp_path / "planning" / "visual_contract.json"
    contract.parent.mkdir()
    contract.write_text(json.dumps(older), encoding="utf-8")
    older_hash = impact_source_version(tmp_path, "storyboard_visual_changed", "slide_001")
    contract.write_text(json.dumps(newer), encoding="utf-8")
    newer_hash = impact_source_version(tmp_path, "storyboard_visual_changed", "slide_001")
    classified = diff_storyboard_contracts(older, newer)
    assert bool(classified.visual_slide_ids) == changes_visual == (newer_hash != older_hash)
    assert bool(classified.narration_slide_ids) == changes_narration
    assert _visual_slide_input is visual_slide_input


def test_runtime_connections_and_log_redaction_keep_one_implementation():
    from types import SimpleNamespace

    for entry in (images, audio):
        assert entry._connection_value is credentials.connection_value
        assert entry._credential_value is credentials.credential_value
        assert entry._redact_runtime_secrets is credentials.redact_runtime_secrets
    assert credentials.connection_value({"kind": "image"}, "kind") == "image"
    assert credentials.connection_value(SimpleNamespace(kind="tts"), "kind") == "tts"
    assert credentials.connection_value(SimpleNamespace(), "kind", "fallback") == "fallback"
    assert credentials.credential_value({"API-KEY": "  ", "Access-Token": " fixture-token "}, "api_key", "access_token") == "fixture-token"
    assert credentials.credential_value({"API-KEY": 123, "key": None}, "api_key", "key") == ""
    assert credentials.credential_value(["not a dict"], "api_key") == ""
    assert credentials.redact_runtime_secrets("a fixture-token; another placeholder", {
        "token": "fixture-token", "secret": "placeholder", "number": 123, "blank": "",
    }) == "a [REDACTED]; another [REDACTED]"
    assert credentials.redact_runtime_secrets(None, {}) == "None"


def test_reference_json_preserves_fallback_null_scalars_and_bom(tmp_path):
    assert references.read_reference_json is store.read_reference_json
    fallback = object()
    path = tmp_path / "reference.json"
    assert store.read_reference_json(path, fallback) is fallback
    for payload in (b"not-json", b"\xff\xfe\xfa"):
        path.write_bytes(payload)
        assert store.read_reference_json(path, fallback) is fallback
    path.write_text("null", encoding="utf-8")
    assert store.read_reference_json(path, fallback) is None
    path.write_text("17", encoding="utf-8")
    assert store.read_reference_json(path, fallback) == 17
    path.write_text('{"images": []}', encoding="utf-8-sig")
    assert store.read_reference_json(path, fallback) == {"images": []}


def test_image_reference_plan_preserves_order_and_short_circuits_missing_minimum(monkeypatch):
    from fastapi import HTTPException

    calls = []
    monkeypatch.setattr(images, "project_reference_paths", lambda _: ["style-A", "style-B", "style-C"])
    monkeypatch.setattr(images, "ip_character_reference_paths", lambda *_: ["person-A", "person-B"])

    def capacity(*args, **kwargs):
        calls.append((tuple(args[3]), kwargs["provider"]))
        return True, 3

    monkeypatch.setattr(images, "_image_reference_capability", capacity)
    choices = {"preview": False, "model": "fixture", "base_url": "", "image_provider": "fixture",
               "image_public_config": {}}
    required = images._plan_generation_references(None, "slide_001", "fixture prompt", **choices,
                                                  reference_policy={"policy": "required", "minimum": 1})
    assert required.paths == ["style-A", "person-A", "person-B"]
    assert required.requested_style_count == 3
    assert required.use_images and required.prompt == "fixture prompt"
    assert calls == [(("style-A", "style-B", "style-C", "person-A", "person-B"), "fixture")]
    monkeypatch.setattr(images, "project_reference_paths", lambda _: ["style-A"])
    with pytest.raises(HTTPException) as error:
        images._plan_generation_references(None, "slide_001", "fixture prompt", **choices,
                                          reference_policy={"policy": "required", "minimum": 2})
    assert error.value.status_code == 409
    text = images._plan_generation_references(None, "slide_001", "fixture prompt", **choices,
                                              reference_policy={"policy": "text_only", "minimum": 0})
    assert not text.paths and text.status == "text_only" and len(calls) == 1


def test_project_visual_settings_still_invalidate_step2_and_queued_image_inputs(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from storyboard_plan_store import step2_input_revision
    from project_config_runtime import PROJECT_VISUAL_SETTINGS_FILENAME

    project = SimpleNamespace(run_dir=str(tmp_path))
    monkeypatch.setattr(images, "preview_image_change", lambda *_: {"version": "fixture-slot"})
    monkeypatch.setattr(images, "step3_image_prompts_path", lambda *_: tmp_path / "planning/image-prompts.json")
    settings = tmp_path / PROJECT_VISUAL_SETTINGS_FILENAME
    settings.write_text('{"layout": "before"}', encoding="utf-8")
    story_before = step2_input_revision(project)
    image_before = images.step3_generation_input_version(project, "slide_001", slide_contract_hash="fixture-page")
    settings.write_text('{"layout": "after"}', encoding="utf-8")
    story_after = step2_input_revision(project)
    image_after = images.step3_generation_input_version(project, "slide_001", slide_contract_hash="fixture-page")
    assert story_before[:2] == story_after[:2], "article/script tuple positions are persistence contracts"
    assert story_before != story_after
    assert image_before != image_after
