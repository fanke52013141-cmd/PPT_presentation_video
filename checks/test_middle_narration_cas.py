"""Real Web narration routes with temporary artifacts and an injected offline model."""

from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import narration_audio_service as audio
import narration_service as service
from narration_routes import router
from artifact_fingerprint import sha256_json
from database import get_db
from pipeline_lifecycle import write_json_atomic
from runtime_support import read_json_file
from visual_contract_service import dedupe_narration_beats


def _payload(*texts):
    return {"slides": [{"slide_id": "s1", "beats": [
        {"id": f"b{index}", "spoken_text": text, "tts_text": text}
        for index, text in enumerate(texts, start=1)
    ]}]}


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    project = SimpleNamespace(id="p1", run_dir=str(tmp_path))
    db = SimpleNamespace(commit=lambda: None)
    monkeypatch.setattr(audio, "_dependencies", audio.NarrationAudioDependencies(
        dedupe_narration_beats=dedupe_narration_beats, probe_media_duration_sec=lambda *_: None,
        read_contract_slide_ids=lambda *_: ["s1"], read_json_file=read_json_file,
        write_json_atomic=write_json_atomic, repo_root=tmp_path,
    ))
    for name, func in {
        "project_or_404": lambda *_: project,
        "read_json_file": read_json_file,
        "prepare_narration_payload": audio.prepare_narration_payload,
        "persist_narration_beats": audio.persist_narration_beats,
        "read_contract_slide_ids": lambda *_: ["s1"],
        "configured_narration_annotation_llm": lambda *_: ("test-only", "https://never-used.invalid", "fake", 128),
        "read_narration_annotation_prompts": lambda *_: ("test", "{}"),
        "governed_llm_request": lambda *_: nullcontext(),
        "clean_tts_text": audio.clean_tts_text,
        "beat_tts_text": audio.beat_tts_text,
        "clean_json_markdown": lambda value: value,
        "parse_json_or_repair_with_llm": lambda **kwargs: json.loads(kwargs["cleaned_content"]),
        "normalize_minimax_tts_markup": audio.normalize_minimax_tts_markup,
        "ensure_minimax_delivery_markup": audio.ensure_minimax_delivery_markup,
        "handle_step_navigation": lambda *_: None,
    }.items():
        monkeypatch.setattr(service, name, func)
    monkeypatch.setattr(service.invalidation_service, "narration_content_changed", lambda *_: None)
    monkeypatch.setattr(service.subprocess, "run", lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(service, "TTS_MARKUP_RE", audio.TTS_MARKUP_RE)
    write_json_atomic(tmp_path / "planning" / "visual_contract.json", {"slides": [{"slide_id": "s1"}]})
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        yield project, db, client


def test_web_distinct_and_repeated_phrases_keep_all_beat_ids(workflow):
    project, _db, client = workflow
    base = "/api/projects/p1/steps/6/result"
    initial = _payload("增长3.5%", "增长35%", "相同。", "相同。")
    saved = client.put(base, json={**initial, "expected_narration_sha256": None})
    assert saved.status_code == 200, saved.text
    result = client.get(base).json()
    assert result["narration_sha256"] == sha256_json(result["beats"])
    assert [x["id"] for x in result["beats"]["slides"][0]["beats"]] == ["b1", "b2", "b3", "b4"]
    retry = client.put(base, json={**initial, "expected_narration_sha256": None})
    assert retry.json()["changed"] is False
    assert (Path(project.run_dir) / "slides/s1/tts_text.txt").read_text().splitlines() == ["增长3.5%", "增长35%", "相同。", "相同。"]


def test_web_discards_ai_response_after_another_editor_saves(workflow, monkeypatch):
    project, db, client = workflow
    initial = audio.persist_narration_beats(project, _payload("旧稿"))
    baseline = sha256_json(initial)

    def local_model(**_kwargs):
        # Complete a later save while the model is in flight, without invoking
        # any provider. This is the same shared service that Web PUT uses.
        service.update_step6_result("p1", {**_payload("新稿"), "expected_narration_sha256": baseline}, db)
        response = json.dumps(_payload("旧稿"), ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=response))])

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=local_model)))
    monkeypatch.setattr(service, "get_openai_client", lambda **_kwargs: fake)
    result = client.post("/api/projects/p1/steps/6/annotate", json={**initial, "expected_narration_sha256": baseline})
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "narration_revision_conflict"
    stored = client.get("/api/projects/p1/steps/6/result").json()
    assert stored["beats"]["slides"][0]["beats"][0]["spoken_text"] == "新稿"


def test_failed_page_write_rolls_back_earlier_text(workflow, monkeypatch):
    from dataclasses import replace

    project, _db, _client = workflow
    audio.persist_narration_beats(project, _payload("旧稿"))
    planning = Path(project.run_dir) / "planning/narration_beats.json"
    page = Path(project.run_dir) / "slides/s1/tts_text.txt"
    before = (planning.read_bytes(), page.read_bytes(), page.stat().st_mtime_ns)

    def fail_page(path, value):
        if path.parent.name == "s1":
            raise OSError("test I/O failure")
        write_json_atomic(path, value)

    monkeypatch.setattr(audio, "_dependencies", replace(audio._dependencies, write_json_atomic=fail_page))
    with pytest.raises(OSError, match="test I/O failure"):
        audio.persist_narration_beats(project, _payload("新稿"))
    assert (planning.read_bytes(), page.read_bytes(), page.stat().st_mtime_ns) == before
