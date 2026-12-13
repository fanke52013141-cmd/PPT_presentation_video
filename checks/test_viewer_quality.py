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
        for number in ("1.5", "12.34", "0.07%", "1.67", "-12.3%", "1:2", "9:30", "3.12.1",
                       "1,234.5", "1.2万元", "-5℃", "2026-12-12", "30%", "3/4", "12.34%"):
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


def test_internal_original_anchors():
    parts = ["看房顶。", "阳光会提高房间温度。", "再看门窗。", "玻璃减少热量损失。"]
    elements = [dict(narration=t) for t in ["看屋顶。", *parts[1:3], "玻璃减少损失。"]]
    _reassign_narrations_from_source(elements, "".join(parts))
    assert [e["narration"] for e in elements] == parts


def test_provider_cuts_use_word_times_and_consume_repeated_text():
    from narration_audio_service import _provider_beat_segments
    words = [dict(text="看温度", start=0), dict(text="温度", start=1.75)]
    segments = [dict(text="看温度温度", start=0, end=2, words=words),
                dict(text="下降", start=2, end=3)]
    result = list(_provider_beat_segments(["看温度", "温度下降"], segments))
    assert [i for _, i in result] == [0, 1, 1]
    assert result[0][0]["end"] == result[1][0]["start"] == 1.75
    assert "".join(seg["text"] for seg, _ in result) == "看温度温度下降"


def test_automatic_and_edited_srt(tmp_path):
    from artifact_fingerprint import sha256_file
    from subtitle_export_service import build_subtitle_export
    folder = tmp_path / "slides/slide_001"
    folder.mkdir(parents=True)
    srt = folder / "subtitles.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n比例1:2\n", encoding="utf8")
    timeline = dict(duration_sec=2, generated_srt_sha256=sha256_file(srt),
                    segments=[dict(text="比例1:2", start=0.25, end=1.85)])
    (folder / "audio_timeline.json").write_text(json.dumps(timeline), encoding="utf8")
    assert "00:00:00,250" in build_subtitle_export(tmp_path, ["slide_001"]).content
    srt.write_text("1\n00:00:00,100 --> 00:00:02,000\n人工校准\n", encoding="utf8")
    edited = build_subtitle_export(tmp_path, ["slide_001"]).content
    assert "00:00:00,100" in edited and "人工校准" in edited


def test_partial_alignment_keeps_entire_cue():
    from annotation_alignment import enrich_audio_timeline_with_word_alignment
    cue = dict(id="a", beat_id="a", start=0, end=6, text="甲乙丙丁戊己")
    token = dict(beat_id="a", range=[3, 4], text="丁", source="forced_alignment",
                 precision="character", start=3, end=4)
    result = enrich_audio_timeline_with_word_alignment(
        dict(segments=[cue]), dict(tokens=[token]), [dict(id="a", spoken_text=cue["text"])])
    assert result["segments"] == [cue]


def test_numeric_identity_and_ocr_labels():
    from visual_contract_service import narration_dedupe_key
    from image_layout_service import audit_step3_ocr_text_fidelity
    for expected, actual in [("增长1.5%", "增长：15%"), ("长度10厘米", "长度10毫米"),
                             ("配比1:2", "配比12"), ("温度-5℃", "温度5℃")]:
        assert narration_dedupe_key(expected) != narration_dedupe_key(actual)
        result = audit_step3_ocr_text_fidelity(
            [dict(text=actual, probability_average=.99)], dict(main_title=expected))
        assert result["quantity_conflicts"] == [expected]


def test_body_text_mismatch_penalizes_candidate_without_breaking_hard_defect_check():
    from image_layout_service import detect_severe_step3_image_defects, step3_image_qa_score

    baseline = {"border_pure_white_ratio": 1.0, "body_check": {"expected": ["body"], "matched": True}}
    mismatch = {**baseline, "body_check": {"expected": ["body"], "matched": False}}
    assert detect_severe_step3_image_defects(mismatch) == []
    assert step3_image_qa_score(baseline) - step3_image_qa_score(mismatch) == 0.25
