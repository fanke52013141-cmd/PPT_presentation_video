from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from remotion_runner import (
    RemotionRunner,
    RemotionRunnerDependencies,
    _remotion_hardware_acceleration,
)
from video_acceleration import (
    encoder_reencode_arguments,
    parse_ffmpeg_video_encoders,
    select_video_encoder,
)
from video_contracts import VideoRenderConfig


def _config(tmp_path: Path, *, mode: str = "auto") -> VideoRenderConfig:
    return VideoRenderConfig(
        repo_root=tmp_path,
        runs_root=tmp_path,
        pipeline_version="test",
        reveal_visual_lead_sec=0.2,
        bind_timeout_sec=1,
        build_props_timeout_sec=1,
        npm_install_timeout_sec=1,
        render_timeout_sec=1,
        color_process_timeout_sec=1,
        render_acceleration=mode,
    )


def test_hardware_encoder_selection_priority_and_cpu_fallback() -> None:
    available = parse_ffmpeg_video_encoders(
        " V..... h264_amf\n V..... h264_qsv\n V..... h264_nvenc\n V..... libx264"
    )
    selection = select_video_encoder("auto", available)
    assert selection.encoder == "h264_nvenc"
    assert selection.hardware is True

    cpu = select_video_encoder("auto", {"libx264"})
    assert cpu.encoder == "libx264"
    assert cpu.fallback_reason == "hardware_h264_encoder_not_advertised"
    assert select_video_encoder("cpu", available).encoder == "libx264"


def test_gpu_mode_is_explicit_when_hardware_encoder_is_not_advertised() -> None:
    with pytest.raises(RuntimeError, match="GPU 编码不可用"):
        select_video_encoder("gpu", {"libx264"})


def test_encoder_arguments_keep_hardware_and_cpu_quality_contracts() -> None:
    assert encoder_reencode_arguments("h264_nvenc") == [
        "-preset", "p5", "-rc", "vbr", "-cq", "19", "-b:v", "0",
    ]
    assert encoder_reencode_arguments("libx264") == [
        "-preset", "veryfast", "-crf", "18",
    ]


def test_remotion_uses_hardware_acceleration_for_selected_hardware_encoder() -> None:
    available = {"h264_nvenc", "libx264"}
    assert _remotion_hardware_acceleration(
        select_video_encoder("auto", available)
    ) == "if-possible"
    assert _remotion_hardware_acceleration(
        select_video_encoder("gpu", available)
    ) == "required"
    assert _remotion_hardware_acceleration(
        select_video_encoder("cpu", available)
    ) == "disable"


def test_runner_probes_ffmpeg_and_logs_cpu_fallback(tmp_path: Path) -> None:
    logs: list[tuple[str, dict[str, object]]] = []

    def command(args, **_kwargs):
        assert args[-1] == "-encoders"
        return SimpleNamespace(returncode=0, stdout=" V..... libx264", stderr="")

    runner = RemotionRunner(
        RemotionRunnerDependencies(
            config=_config(tmp_path),
            build_reveal_assets=lambda _project: None,
            write_project_log=lambda _project, event, **values: logs.append((event, values)),
            run_subprocess_bounded=command,
            resolve_media_tool=lambda name: "ffmpeg" if name == "ffmpeg" else None,
        )
    )
    selection = runner._select_video_encoder(SimpleNamespace(id="project"))
    assert selection.encoder == "libx264"
    assert logs[-1][0] == "step8_render_acceleration_selected"
    assert logs[-1][1]["fallback_reason"] == "hardware_h264_encoder_not_advertised"


def test_hardware_color_reencode_retries_cpu_on_failure(tmp_path: Path) -> None:
    commands: list[list[str]] = []
    logs: list[tuple[str, dict[str, object]]] = []
    target = tmp_path / "render.mp4"
    target.write_bytes(b"video")

    def command(args, **_kwargs):
        commands.append(args)
        output = Path(args[-1])
        if "h264_nvenc" in args:
            return SimpleNamespace(returncode=1, stdout="", stderr="encoder unavailable")
        output.write_bytes(b"cpu")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    runner = RemotionRunner(
        RemotionRunnerDependencies(
            config=_config(tmp_path),
            build_reveal_assets=lambda _project: None,
            write_project_log=lambda _project, event, **values: logs.append((event, values)),
            run_subprocess_bounded=command,
            resolve_media_tool=lambda name: "ffmpeg" if name == "ffmpeg" else None,
        )
    )
    runner._container_already_bt709 = lambda _path: False
    verification_calls = 0

    def verify(_path):
        nonlocal verification_calls
        verification_calls += 1
        # Force stream-copy to fall through; the CPU retry must still verify.
        return verification_calls >= 2

    runner._verify_color_metadata_with_ffprobe = verify
    assert runner._normalize_video_color_metadata(
        target,
        SimpleNamespace(id="project"),
        select_video_encoder("auto", {"h264_nvenc", "libx264"}),
    )
    assert any("h264_nvenc" in command for command in commands)
    assert any("libx264" in command for command in commands)
    assert any(event == "step8_color_metadata_hardware_fallback" for event, _ in logs)


def test_hardware_color_reencode_retries_cpu_when_verify_fails(tmp_path: Path) -> None:
    """7.x nvenc 可能 rc=0 但写不出 ffprobe 可读的 bt709，必须仍降级 libx264。"""
    commands: list[list[str]] = []
    logs: list[tuple[str, dict[str, object]]] = []
    target = tmp_path / "render.mp4"
    target.write_bytes(b"video")

    def command(args, **_kwargs):
        commands.append(args)
        output = Path(args[-1])
        # Stage1 是流拷贝（不含编码器名）；Stage2 用 nvenc；Stage3 是 libx264 回退。
        if "h264_nvenc" in args:
            output.write_bytes(b"nvenc")
        elif "libx264" in args:
            output.write_bytes(b"cpu")
        else:
            output.write_bytes(b"copy")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    runner = RemotionRunner(
        RemotionRunnerDependencies(
            config=_config(tmp_path),
            build_reveal_assets=lambda _project: None,
            write_project_log=lambda _project, event, **values: logs.append((event, values)),
            run_subprocess_bounded=command,
            resolve_media_tool=lambda name: "ffmpeg" if name == "ffmpeg" else None,
        )
    )
    runner._container_already_bt709 = lambda _path: False

    def verify(path):
        # 只有 libx264 产物能通过复核，模拟流拷贝与 nvenc 产物元数据均不可读。
        return path.read_bytes() == b"cpu"

    runner._verify_color_metadata_with_ffprobe = verify
    assert runner._normalize_video_color_metadata(
        target,
        SimpleNamespace(id="project"),
        select_video_encoder("auto", {"h264_nvenc", "libx264"}),
    )
    assert any("h264_nvenc" in command for command in commands)
    assert any("libx264" in command for command in commands)
    fallback = next(
        values for event, values in logs
        if event == "step8_color_metadata_hardware_fallback"
    )
    assert fallback["verify_failed"] is True


def test_only_live_hardware_is_selected_and_explicit_gpu_cannot_silently_downgrade(tmp_path):
    commands, events = [], []

    def command(args, **kwargs):
        commands.append(args)
        if "-encoders" in args:
            return SimpleNamespace(returncode=0, stdout="h264_nvenc h264_qsv libx264", stderr="")
        assert kwargs["timeout_sec"] <= 10
        assert args[args.index("-frames:v") + 1] == "1"
        return SimpleNamespace(returncode=1, stderr="Cannot load libcuda.so.1")

    runner = RemotionRunner(RemotionRunnerDependencies(
        config=_config(tmp_path), build_reveal_assets=lambda _: None,
        resolve_media_tool=lambda _: "ffmpeg", run_subprocess_bounded=command,
        write_project_log=lambda _, event, **fields: events.append((event, fields)),
    ))
    selection = runner._select_video_encoder(SimpleNamespace(id="p"))
    assert selection.encoder == "libx264"
    assert selection.fallback_reason == "hardware_h264_probe_failed"
    assert [c[c.index("-c:v") + 1] for c in commands[1:]] == ["h264_nvenc", "h264_qsv"]
    assert sum(e == "step8_encoder_probe_failed" for e, _ in events) == 2
    with pytest.raises(RuntimeError, match="试编码"):
        select_video_encoder("gpu", {"h264_nvenc"}, probe=lambda _: False)
    selection = select_video_encoder("auto", {"h264_nvenc", "h264_qsv"}, probe=lambda name: name == "h264_qsv")
    assert selection.encoder == "h264_qsv"


def test_nproc_and_per_slide_parallelism_share_one_budget(monkeypatch):
    import video_acceleration as va
    monkeypatch.setenv("OMP_NUM_THREADS", "1")
    assert va.render_budget(12, 3, 4) == (1, 1)
    monkeypatch.setattr(va, "available_render_cpus", lambda: 5)
    for total in [1, 2, 3, 6, 9, 99]:
        for workers in [1, 2, 3, 99]:
            n, per = va.render_budget(total, workers, 4)
            assert 1 <= n * per <= min(5, total)
    assert va.render_budget(5, 3, 1) == (1, 5)


def test_bt709_copy_uses_sps_filter_before_full_encode(tmp_path):
    calls = []

    def cmd(args, **kwargs):
        calls.append(args)
        Path(args[-1]).write_bytes(b"normalized")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    runner = RemotionRunner(RemotionRunnerDependencies(
        config=_config(tmp_path), build_reveal_assets=lambda _: None,
        resolve_media_tool=lambda name: "ffmpeg" if name == "ffmpeg" else None,
        run_subprocess_bounded=cmd, write_project_log=lambda *_a, **_k: None,
    ))
    target = tmp_path / "video.mp4"
    target.write_bytes(b"original")
    assert runner._normalize_video_color_metadata(target, SimpleNamespace(id="p"))
    assert len(calls) == 1 and "copy" in calls[0]
    assert "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1" in calls[0]
    assert target.read_bytes() == b"normalized"
