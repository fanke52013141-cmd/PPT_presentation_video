import json

from creation_config_service import redact_sensitive_payload
from image_workflow_service import _prefer_qa_candidate
from narration_audio_service import split_subtitle_text
from scripts.build_remotion_props import read_audio_mix_config, restore_caption_boundaries
from scripts.minimax_tts import split_subtitles
from storyboard_planning import _reassign_narrations_from_source


def test_punctuation_repair_keeps_unequal_spans():
    elements = [{"narration": "开场。"}, {"narration": "屋顶材料能够吸收阳光中的能量"}]
    _reassign_narrations_from_source(elements, "开场。屋顶材料能够吸收阳光中的能量。")
    assert [e["narration"] for e in elements] == ["开场。", "屋顶材料能够吸收阳光中的能量。"]


def test_missing_word_changes_only_the_unmatched_fragment():
    elements = [{"narration": t} for t in ("开头。", "屋顶热量。", "接着观察通风的变化。")]
    _reassign_narrations_from_source(elements, "开头。屋顶吸收热量。接着观察通风的变化。")
    assert [e["narration"] for e in elements] == ["开头。", "屋顶吸收热量。", "接着观察通风的变化。"]


def test_number_at_capacity():
    for split in (split_subtitle_text, split_subtitles):
        for number in ("1.5", "12.34", "0.07%", "1.67", "-12.3%"):
            for offset in range(26):
                parts = split("甲" * offset + number + "乙" * 30, 26)
                assert any(number in p for p in parts)
                assert max(map(len, parts)) <= 26


def test_caption_boundaries_and_hard_wrap():
    parts = [{"text": t} for t in ("潮水", "退了", "沙滩露出来")]
    restore_caption_boundaries({"segments": parts}, [{"spoken_text": "潮水退了。沙滩露出来。"}])
    assert "boundary_before" not in parts[1]
    assert parts[2]["boundary_before"] == "。"


def test_clean_redraw_beats_missing_title():
    assert _prefer_qa_candidate({"defects": ["title"], "score": 3.1}, [], 2.975)
    assert not _prefer_qa_candidate({"defects": [], "score": 2.975}, ["title"], 3.1)
    assert _prefer_qa_candidate({"defects": [], "score": 2}, [], 3)


def test_package_and_project_overrides(tmp_path):
    mix = {"scratch_pen_enabled": True, "transition_type": "none"}
    (tmp_path / "planning").mkdir()
    (tmp_path / "planning/project_config.json").write_text(json.dumps({"payload": {"audio_mix": mix}}))
    assert read_audio_mix_config(tmp_path)["scratch_pen_enabled"] is True
    (tmp_path / "visual_settings.json").write_text(json.dumps({"audio_mix": {"scratch_pen_enabled": False}}))
    assert read_audio_mix_config(tmp_path)["scratch_pen_enabled"] is False
    assert read_audio_mix_config(tmp_path)["transition_type"] == "none"


def test_preserve_boolean_highlight_only():
    cfg = redact_sensitive_payload({"subtitle": {"token_highlight": False, "token": "x"}})
    assert cfg["subtitle"]["token_highlight"] is False
    assert cfg["subtitle"]["token"] != "x"
    assert redact_sensitive_payload({"subtitle": {"token_highlight": "x"}})["subtitle"]["token_highlight"] != "x"


def test_numeric_ocr_gate_requires_reliable_context():
    from image_layout_service import audit_step3_ocr_text_fidelity as audit

    for expected, actual in [
        ("增长1.5%", "增长15%"), ("室温-5℃", "室温5℃"), ("占比30%", "占比30"),
        ("浓度≤5", "浓度≥5"), ("比值1:2", "比值12"), ("长度10cm", "长度10mm"),
    ]:
        slide = {"main_title": expected}
        high = audit([{"text": actual, "probability_average": .99}], slide)
        assert high["defect_code"] == "ocr_quantity_mismatch"
        low = audit([{"text": actual, "probability_average": .55}], slide)
        assert not low["severe_defect"] and low["avg_ratio"] < 1
        ambiguous = audit([actual, expected], slide)
        assert not ambiguous["severe_defect"] and ambiguous["avg_ratio"] == 1
    assert audit(["占比３０％"], {"main_title": "占比30%"})["avg_ratio"] == 1


def test_text_height_soft_score_is_resolution_independent():
    from image_layout_service import step3_image_qa_score as score
    base = dict(width=1080, height=1920)
    small = score(dict(base, matched_text_heights=[14, 16]))
    assert small < score(dict(base, matched_text_heights=[30, 34])) == score(base)
    assert small == score(dict(width=3840, height=2160, matched_text_heights=[28, 32]))


def test_out_of_order_and_shared_scratch_window(tmp_path):
    from scripts.bind_reveal_timeline import bind_slide
    audio = {"segments": [dict(id=k, start=t, end=t+1) for k, t in zip("ABC", (0, 0, 3))]}
    events = [dict(id=k, linked_segment_id=k, action="scratch_reveal", duration=1) for k in "CAB"]
    events.append(dict(id="manual", link_to_narration=False, at=1.25, duration=.6))
    path = tmp_path / "animation_timeline.json"
    path.write_text(json.dumps({"events": events}))
    (tmp_path / "audio_timeline.json").write_text(json.dumps(audio))
    bind_slide(tmp_path, .45, False)
    actual = json.loads(path.read_text())["events"]
    assert [e["id"] for e in actual] == ["C", "A", "B", "manual"]
    assert [e["at"] for e in actual] == [3, 0, 0, 1.25]
    assert actual[1]["duration"] == actual[2]["duration"] == 1.95
    assert actual[-1] == events[-1]
