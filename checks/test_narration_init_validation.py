from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import narration_service


def test_init_narration_reports_invalid_contract_as_recoverable_error(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planning = tmp_path / "planning"
    planning.mkdir()
    (planning / "visual_contract.json").write_text("{broken", encoding="utf-8")
    project = SimpleNamespace(id="narration-test", run_dir=str(tmp_path))

    monkeypatch.setattr(narration_service, "project_or_404", lambda *_args: project)
    monkeypatch.setattr(narration_service, "read_json_file", lambda *_args: {})
    monkeypatch.setattr(
        narration_service,
        "run_subprocess_killable",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stderr=""),
    )

    with pytest.raises(HTTPException) as invalid:
        narration_service.init_step6_narration(project.id, object())

    assert invalid.value.status_code == 500
    assert "分镜规划数据无效" in str(invalid.value.detail)


def test_init_narration_keeps_stdout_diagnostics_when_writer_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    planning = tmp_path / "planning"
    planning.mkdir()
    (planning / "visual_contract.json").write_text("{}", encoding="utf-8")
    project = SimpleNamespace(id="narration-test", run_dir=str(tmp_path))

    monkeypatch.setattr(narration_service, "project_or_404", lambda *_args: project)
    monkeypatch.setattr(narration_service, "read_json_file", lambda *_args: {})
    monkeypatch.setattr(
        narration_service,
        "run_subprocess_killable",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=17,
            stdout="writer failed with useful context",
            stderr="",
        ),
    )

    with pytest.raises(HTTPException):
        narration_service.init_step6_narration(project.id, object())

    assert "writer failed with useful context" in caplog.text


def test_init_narration_reports_invalid_slide_beats_as_recoverable_error(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planning = tmp_path / "planning"
    planning.mkdir()
    (planning / "visual_contract.json").write_text(
        json.dumps({"slides": [{"slide_id": "slide_001"}]}),
        encoding="utf-8",
    )
    beats = tmp_path / "slides" / "slide_001" / "narration_beats.json"
    beats.parent.mkdir(parents=True)
    beats.write_text('{"beats": "not-a-list"}', encoding="utf-8")
    project = SimpleNamespace(id="narration-test", run_dir=str(tmp_path))

    monkeypatch.setattr(narration_service, "project_or_404", lambda *_args: project)
    monkeypatch.setattr(narration_service, "read_json_file", lambda *_args: {})
    monkeypatch.setattr(
        narration_service,
        "run_subprocess_killable",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stderr=""),
    )

    with pytest.raises(HTTPException) as invalid:
        narration_service.init_step6_narration(project.id, object())

    assert invalid.value.status_code == 500
    assert "slide_001" in str(invalid.value.detail)


def _first_visit(tmp_path, monkeypatch):
    import server  # noqa: F401  registers the real local persistence dependencies

    project = SimpleNamespace(id="first-visit", run_dir=str(tmp_path))
    monkeypatch.setattr(narration_service, "project_or_404", lambda *_: project)
    monkeypatch.setattr(narration_service, "run_subprocess_killable",
                        lambda *a, **kw: pytest.fail("Do not invent fallback text"))
    planning = tmp_path / "planning"
    planning.mkdir()
    contract = {"version": "visual_contract_v1", "slides": [
        {"slide_id": "slide_001", "narration_beats": [
            {"id": "A", "spoken_text": "重复一遍。"},
            {"id": "B", "spoken_text": "重复一遍。"},
        ]},
        {"slide_id": "slide_002", "narration_beats": [
            {"id": "C", "spoken_text": "第二页的原文。"},
            {"id": "D", "spoken_text": "最后一句。"},
        ]},
    ]}
    path = planning / "visual_contract.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    return project, contract, path


def test_first_entry_preserves_distinct_beats_and_reuses_edits(tmp_path, monkeypatch):
    project, _, _ = _first_visit(tmp_path, monkeypatch)
    audio = tmp_path / "slides/slide_001/voice.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"synthetic audio placeholder")
    initialized = narration_service.init_step6_narration(project.id, None, only_if_empty=True)
    assert initialized["narration_sha256"]
    assert [beat["id"] for slide in initialized["beats"]["slides"] for beat in slide["beats"]] == list("ABCD")
    assert audio.read_bytes() == b"synthetic audio placeholder"
    assert (tmp_path / "slides/slide_002/narration.txt").read_text().splitlines() == ["第二页的原文。", "最后一句。"]
    edited = initialized["beats"]
    edited["slides"][0]["beats"][0]["tts_text"] = "人工修改。"
    narration_service.persist_narration_beats(project, edited)
    reopened = narration_service.init_step6_narration(project.id, None, only_if_empty=True)
    assert reopened["reused"]
    assert reopened["beats"]["slides"][0]["beats"][0]["tts_text"] == "人工修改。"


@pytest.mark.parametrize("existing", [
    "planning/narration.txt", "planning/tts_text.txt", "slides/slide_002/narration_beats.json",
    "slides/slide_001/tts_text.txt", "slides/slide_002/narration.txt",
])
def test_first_entry_never_replaces_legacy_text(tmp_path, monkeypatch, existing):
    project, _, _ = _first_visit(tmp_path, monkeypatch)
    old = tmp_path / existing
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"existing local draft")
    with pytest.raises(HTTPException) as conflict:
        narration_service.init_step6_narration(project.id, None, only_if_empty=True)
    assert conflict.value.status_code == 409
    assert old.read_bytes() == b"existing local draft"
    assert not (tmp_path / "planning/narration_beats.json").exists()


def test_first_entry_incomplete_page_is_not_improvised(tmp_path, monkeypatch):
    project, contract, path = _first_visit(tmp_path, monkeypatch)
    contract["slides"][1]["narration_beats"][0]["spoken_text"] = "  "
    path.write_text(json.dumps(contract), encoding="utf-8")
    with pytest.raises(HTTPException) as conflict:
        narration_service.init_step6_narration(project.id, None, only_if_empty=True)
    assert "第 2 页" in conflict.value.detail
    assert not (tmp_path / "planning/narration_beats.json").exists()
    assert not (tmp_path / "slides").exists()
