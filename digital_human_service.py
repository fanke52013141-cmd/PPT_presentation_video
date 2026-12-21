# -*- coding: utf-8 -*-
"""数字人推理服务（独立进程，默认端口 9001）。

职责：
1. 管理数字人形象素材（参考视频 avatar），提供上传/列表/预览。
2. 封装 LatentSync（音频驱动口型重同步）为异步任务：创建 → 轮询 → 下载。
3. 提供 ffmpeg 圆形窗口合成（圆形遮罩 + 叠加主画面）。
4. 模型未部署时可进入 MOCK 模式，便于先打通对接链路。

与主系统（PPT 演示视频系统 :8000）通过 HTTP 通信，音频/视频共享本地磁盘路径。

启动：python digital_human_service.py   （监听 127.0.0.1:9001）
环境变量：
  PPT_DIGITAL_HUMAN_PORT        监听端口（默认 9001）
  PPT_DIGITAL_HUMAN_DATA_DIR    数据目录（默认 <repo>/data/digital_human）
  PPT_DIGITAL_HUMAN_LATENTSYNC_REPO   LatentSync 仓库根目录（就绪检测用）
  PPT_DIGITAL_HUMAN_MOCK        =1 时启用 mock 推理（ffmpeg 生成测试视频）
"""

from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
import uvicorn
from urllib.parse import urlsplit

# 复用项目已有的 killable 子进程执行器（超时后终止整个进程树，含孙进程）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_support import run_subprocess_killable
from digital_human_contracts import (
    DEFAULT_CIRCLE,
    DEFAULT_MATTING_BLEND,
    DEFAULT_MATTING_COLOR,
    DEFAULT_MATTING_MODE,
    DEFAULT_MATTING_SIMILARITY,
    DIGITAL_HUMAN_ENGINES,
    SMALL_WINDOW_ENGINE_RADIUS_THRESHOLD,
    SYNC_MODES,
)

logger = logging.getLogger("PPTStudio.DigitalHuman")

REPO_ROOT = Path(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = Path(
    os.environ.get("PPT_DIGITAL_HUMAN_DATA_DIR")
    or (REPO_ROOT / "data" / "digital_human")
)
AVATAR_DIR = DATA_DIR / "avatars"
JOB_DIR = DATA_DIR / "jobs"
PAGE_CACHE_DIR = DATA_DIR / "page_cache"
MAX_AVATAR_BYTES = int(
    os.environ.get("PPT_DIGITAL_HUMAN_MAX_AVATAR_BYTES", str(200 * 1024 * 1024))  # 200MB
)
MAX_JOBS = 32
_latentsync_gpu_lock = threading.Lock()

MOCK_MODE = os.environ.get("PPT_DIGITAL_HUMAN_MOCK", "") == "1"


def _log(*parts: Any, level: str = "info") -> None:
    """统一的日志输出，支持 info/debug/warning/error 级别。

    默认 info 级别输出到控制台。verbose 操作日志可通过 level="debug" 降级，
    在需要排查问题时设置 logging.DEBUG 即可查看。
    """
    msg = " ".join(str(p) for p in parts)
    getattr(logger, level, logger.info)(msg)


def _run_subprocess_safe(
    cmd: list[str],
    *,
    cwd: Optional[str] = None,
    timeout: int = 3600,
) -> subprocess.CompletedProcess:
    """安全的 subprocess 执行：超时后终止整个进程树（含孙进程）。

    替代直接 subprocess.run，确保 GPU 推理进程在超时后不会残留，
    避免 Windows 上 subprocess.run 只 kill 直接子进程的问题。
    """
    result = run_subprocess_killable(
        cmd,
        timeout_sec=float(timeout),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
    )
    if result.returncode == 124:
        raise RuntimeError(f"子进程超时（{timeout}s），已终止进程树: {' '.join(cmd[:3])}...")
    return result


def _is_relative(child: Path, parent: Path) -> bool:
    """判断 child 是否在 parent 目录下（含自身）。"""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _assert_path_safe(path_str: str, label: str = "file") -> Path:
    """验证路径在允许范围内，防止路径遍历攻击。

    允许的根目录：DATA_DIR、REPO_ROOT、系统临时目录。
    """
    if not path_str:
        raise HTTPException(status_code=400, detail=f"{label} 路径为空")
    p = Path(path_str).resolve()
    from repository_paths import RUNS_DIR
    allowed_roots = [DATA_DIR, REPO_ROOT, Path(RUNS_DIR)]
    # 加入系统临时目录（mock 生成的临时视频可能在这里）
    import tempfile
    allowed_roots.append(Path(tempfile.gettempdir()))
    if not any(_is_relative(p, root) for root in allowed_roots):
        raise HTTPException(
            status_code=403,
            detail=f"{label} 路径超出允许范围: {p}",
        )
    return p


def _ensure_ffmpeg_in_path() -> Optional[str]:
    """启动时探测 ffmpeg/ffprobe 并加入 PATH（mock 推理与圆形合成依赖）。"""
    candidates = [
        Path(os.environ.get("PPT_DIGITAL_HUMAN_FFMPEG_DIR") or ""),
        Path(os.environ.get("PPT_STUDIO_FFMPEG_DIR") or ""),
        REPO_ROOT / "tools" / "ffmpeg" / "bin",
    ]
    for cand in candidates:
        if cand and (cand / "ffmpeg.exe").exists() and (cand / "ffprobe.exe").exists():
            os.environ["PATH"] = str(cand) + os.pathsep + os.environ.get("PATH", "")
            return str(cand)
    return None


# ============================================================
# 任务存储（进程内 + 简单 JSON 持久化）
# ============================================================

JOB_STATUS_QUEUED = "queued"
JOB_STATUS_PROCESSING = "processing"
JOB_STATUS_WAITING_EXTERNAL = "waiting_external"
JOB_STATUS_DONE = "done"
JOB_STATUS_FAILED = "failed"
JOB_STATUS_UNAVAILABLE = "unavailable"  # 模型未部署

_jobs_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}
_recovering_jobs: set[str] = set()

# 全局取消令牌：服务关闭时通知所有活跃任务停止轮询和推理
_cancel_event = threading.Event()


def _shutdown_gracefully(*_args: Any) -> None:
    """服务关闭时通知所有活跃任务取消（atexit / signal handler）。"""
    _log("[shutdown] 通知活跃任务取消...")
    _cancel_event.set()
    # 等待活跃任务退出（最多 10s）
    for _ in range(100):
        with _jobs_lock:
            active = sum(
                1 for j in _jobs.values()
                if j.get("status") == JOB_STATUS_PROCESSING
            )
        if active == 0:
            break
        time.sleep(0.1)
    try:
        from digital_human_worker_pool import shutdown_all_workers
        shutdown_all_workers()
    except Exception:
        logger.debug("shutdown_all_workers ignored", exc_info=True)
    _log("[shutdown] 所有任务已停止")


def _job_file(job_id: str) -> Path:
    return JOB_DIR / f"{job_id}.json"


def _persist_job(job: Dict[str, Any], *, required: bool = False) -> None:
    try:
        JOB_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _job_file(job["job_id"]).with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(_job_file(job["job_id"]))
    except OSError as exc:  # pragma: no cover
        if required:
            raise
        logger.warning("persist job failed: %s", exc)


def _load_persisted_jobs() -> None:
    if not JOB_DIR.exists():
        return
    for path in sorted(JOB_DIR.glob("*.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(job, dict) and job.get("job_id"):
                # 服务重启后修复中断的 job：
                # 后台线程在执行中被杀死，磁盘上的 job 可能停留在
                # queued/processing 状态，但已无线程继续执行。
                status = job.get("status")
                if status in (JOB_STATUS_QUEUED, JOB_STATUS_PROCESSING, JOB_STATUS_WAITING_EXTERNAL):
                    out = Path(job.get("output_path") or "")
                    from scripts.media_tools import probe_video_metadata
                    if out.is_file() and probe_video_metadata(out) is not None:
                        # 输出文件已生成（ComfyUI 完成了但标记前被中断）
                        job["status"] = JOB_STATUS_DONE
                        job["error"] = None
                        job["progress"] = 100
                        job["finished_at"] = _now()
                        job["result_url"] = f"/api/digital-human/jobs/{job['job_id']}/result"
                        _log("[restore] job %s output exists → done", job["job_id"], level="debug")
                    elif job.get("engine_prompt_id"):
                        job["status"] = JOB_STATUS_WAITING_EXTERNAL
                        job["error"] = "服务已恢复，正在查询原引擎任务结果"
                        job.pop("finished_at", None)
                    else:
                        # No acknowledged engine ID: never blindly submit again.
                        job["status"] = JOB_STATUS_FAILED
                        job["error"] = "服务重启导致任务中断，请重新生成"
                        job["finished_at"] = _now()
                        _log("[restore] job %s was interrupted → failed", job["job_id"], level="debug")
                    _persist_job(job)
                _jobs[job["job_id"]] = job
        except (OSError, json.JSONDecodeError):
            continue


# ============================================================
# 双引擎就绪检测与智能路由（MuseTalk 1.5 + LatentSync 1.6）
# ============================================================


def latentsync_ready() -> bool:
    from digital_human_latentsync import missing_runtime_files

    return MOCK_MODE or not missing_runtime_files()


def musetalk_ready() -> bool:
    from digital_human_musetalk import missing_musetalk_files

    return MOCK_MODE or not missing_musetalk_files()


def available_engines() -> list[str]:
    engines: list[str] = []
    if musetalk_ready():
        engines.append("musetalk")
    if latentsync_ready():
        engines.append("latentsync")
    return engines


def resolve_inference_engine(
    requested: str,
    *,
    sync_mode: str = "fast",
    window_radius: float = DEFAULT_CIRCLE["r"],
) -> str:
    """Resolve 'auto' / 'musetalk' / 'latentsync' into the concrete runnable backend."""
    engine = str(requested or "latentsync").strip().lower()
    mt_ok = musetalk_ready()
    ls_ok = latentsync_ready()

    if engine == "musetalk":
        if not mt_ok:
            raise RuntimeError("MuseTalk 1.5 运行文件未齐备，请检查健康状态或切换引擎")
        return "musetalk"
    if engine == "latentsync":
        if not ls_ok:
            raise RuntimeError("LatentSync 1.6 运行文件未齐备，请检查健康状态或切换引擎")
        return "latentsync"
    if engine == "auto":
        prefer_fast = (
            sync_mode == "fast"
            and float(window_radius) <= SMALL_WINDOW_ENGINE_RADIUS_THRESHOLD
        )
        if prefer_fast and mt_ok:
            return "musetalk"
        if ls_ok:
            return "latentsync"
        if mt_ok:
            return "musetalk"
        raise RuntimeError("未检测到就绪的对口型引擎（MuseTalk 1.5 / LatentSync 1.6）")
    raise ValueError(f"不支持的对口型引擎：{requested}")


def _update_job_progress(job_id: str, progress: int, detail: str = "") -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job.get("status") != JOB_STATUS_PROCESSING:
            return
        job["progress"] = max(0, min(99, int(progress)))
        if detail:
            job["progress_detail"] = detail
        _persist_job(job)


def _run_real_inference(job, avatar_path, audio_path, output_path) -> None:
    from digital_human_matting import valid_alpha_matte
    from scripts.media_tools import resolve_media_tool

    _ensure_ffmpeg_in_path()
    ffmpeg = resolve_media_tool("ffmpeg", repo_root=REPO_ROOT)
    if not ffmpeg:
        raise ValueError("FFmpeg 不可用")

    resolved_engine = resolve_inference_engine(
        job.get("backend", "latentsync"),
        sync_mode=job.get("sync_mode", "fast"),
        window_radius=float(job.get("window_radius", DEFAULT_CIRCLE["r"])),
    )
    with _jobs_lock:
        if job["job_id"] in _jobs:
            _jobs[job["job_id"]]["resolved_backend"] = resolved_engine
            _persist_job(_jobs[job["job_id"]])

    alpha_footage = valid_alpha_matte(avatar_path)
    alpha_output = output_path.with_suffix(".alpha.mp4") if alpha_footage is not None else None
    progress_cb = lambda pct, detail: _update_job_progress(job["job_id"], pct, detail)

    if resolved_engine == "musetalk":
        from digital_human_musetalk import synthesize as run_engine
    else:
        from digital_human_latentsync import synthesize as run_engine

    with _latentsync_gpu_lock:
        stats = run_engine(
            avatar_path,
            audio_path,
            output_path,
            ffmpeg,
            offset_sec=job.get("offset_sec", 0.0),
            sync_mode=job["sync_mode"],
            page_windows=job.get("page_windows", ()),
            page_audio_hashes=job.get("page_audio_hashes", ()),
            cache_dir=PAGE_CACHE_DIR,
            on_progress=progress_cb,
            alpha_footage=alpha_footage,
            alpha_output=alpha_output,
        )
    if alpha_output is not None and alpha_output.is_file():
        from digital_human_matting import seal_alpha_matte
        seal_alpha_matte(output_path, alpha_output, backend="paired_avatar_matte")
        with _jobs_lock:
            if job["job_id"] in _jobs:
                _jobs[job["job_id"]]["alpha_path"] = str(alpha_output)
                _jobs[job["job_id"]]["alpha_url"] = f"/api/digital-human/jobs/{job['job_id']}/alpha"
                _jobs[job["job_id"]]["stats"] = stats
    elif stats:
        with _jobs_lock:
            if job["job_id"] in _jobs:
                _jobs[job["job_id"]]["stats"] = stats


def _run_mock_inference(
    job: Dict[str, Any],
    avatar_path: Path,
    audio_path: Path,
    output_path: Path,
) -> None:
    """Mock：用 ffmpeg 生成一段带音频的测试视频，验证对接链路。"""
    out_dir = output_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    # 用一张参考帧拼成测试视频（若 avatar 是视频则取首帧）
    probe = ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(avatar_path)]
    size = None
    try:
        size = _run_subprocess_safe(probe, timeout=20).stdout.strip()
    except Exception:
        size = None
    if not size:
        size = "512x512"
    # 动态获取系统字体路径（兼容不同 Windows 版本和 SystemRoot 配置）
    _font_path = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "Fonts", "msyh.ttc"
    )
    _font_arg = _font_path.replace("\\", "/").replace(":", "\\:")
    cmd = [
        "ffmpeg", "-y", "-i", str(avatar_path), "-i", str(audio_path),
        "-filter_complex", (
            f"scale={size},setsar=1,fps=30,"
            "drawbox=x=8:y=8:w=iw-16:h=ih-16:color=0x5B7893@1:t=4,"
            f"drawtext=text='DIGI MOCK {job.get('slide_id','')}':fontfile='{_font_arg}':"
            "x=(w-text_w)/2:y=(h-text_h)/2:fontsize=48:fontcolor=white:"
            "shadowcolor=black@0.6:shadowx=2:shadowy=2"
        ),
        "-shortest", "-pix_fmt", "yuv420p", "-c:v", "libx264",
        "-c:a", "aac", "-movflags", "+faststart", str(output_path),
    ]
    _log("[mock] run:", " ".join(cmd), level="debug")
    proc = _run_subprocess_safe(cmd, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            "Mock 推理失败（需 ffmpeg）:\n" + (proc.stderr or "")[-2000:]
        )


def _execute_job(job_id: str) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["status"] = JOB_STATUS_PROCESSING
        job["started_at"] = _now()
        job["progress"] = 5
        avatar_path = Path(job["avatar_path"])
        audio_path = Path(job["audio_path"])
        output_path = Path(job["output_path"])
        _persist_job(job)

    try:
        requested_backend = str(job.get("backend") or "latentsync")
        if not MOCK_MODE:
            resolve_inference_engine(
                requested_backend,
                sync_mode=str(job.get("sync_mode") or "fast"),
                window_radius=float(job.get("window_radius", DEFAULT_CIRCLE["r"])),
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if MOCK_MODE:
            _run_mock_inference(job, avatar_path, audio_path, output_path)
        else:
            _run_real_inference(job, avatar_path, audio_path, output_path)
        with _jobs_lock:
            job = _jobs[job_id]
            job["status"] = JOB_STATUS_DONE
            job["error"] = None
            job["progress"] = 100
            job["progress_detail"] = "生成完成"
            job["finished_at"] = _now()
            job["result_url"] = (
                f"/api/digital-human/jobs/{job_id}/result"
            )
            _persist_job(job)
        _log("[job] done:", job_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("job %s failed", job_id)
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job:
                job.update(status=JOB_STATUS_FAILED, error=str(exc), finished_at=_now())
                _persist_job(job)



def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ============================================================
# ffmpeg 圆形窗口合成
# ============================================================


def _probe_video_size(path: Path) -> tuple[int, int]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path),
    ]
    out = _run_subprocess_safe(cmd, timeout=30).stdout.strip()
    if "x" in out:
        w, h = out.split("x", 1)
        return int(w), int(h)
    return 512, 512


def _probe_duration_sec(path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=s=x:p=0", str(path),
    ]
    out = _run_subprocess_safe(cmd, timeout=30).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def _probe_audio_codec(path: Path) -> str:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name",
        "-of", "csv=s=x:p=0", str(path),
    ]
    try:
        return _run_subprocess_safe(cmd, timeout=15).stdout.strip().lower()
    except Exception:
        return ""


_CACHED_COMPOSITE_ENCODERS: Optional[frozenset[str]] = None


def _select_composite_video_encoder():
    from video_acceleration import parse_ffmpeg_video_encoders, select_video_encoder

    global _CACHED_COMPOSITE_ENCODERS
    mode = os.environ.get("PPT_STUDIO_DIGITAL_HUMAN_ACCEL", "auto").strip().lower() or "auto"
    if _CACHED_COMPOSITE_ENCODERS is None:
        try:
            proc = _run_subprocess_safe(["ffmpeg", "-hide_banner", "-encoders"], timeout=15)
            if proc.returncode == 0:
                _CACHED_COMPOSITE_ENCODERS = parse_ffmpeg_video_encoders(
                    (proc.stdout or "") + "\n" + (proc.stderr or "")
                )
            else:
                _CACHED_COMPOSITE_ENCODERS = frozenset({"libx264"})
        except Exception:
            _CACHED_COMPOSITE_ENCODERS = frozenset({"libx264"})
    return select_video_encoder(mode, _CACHED_COMPOSITE_ENCODERS)


def _composite_video_encoder_args(encoder: str) -> list[str]:
    from video_acceleration import encoder_reencode_arguments

    return ["-c:v", encoder, *encoder_reencode_arguments(encoder), "-pix_fmt", "yuv420p"]


def _build_static_circle_mask_png(diameter: int, out_path: Path) -> Path:
    """Pre-render an anti-aliased static circular grayscale mask PNG.

    Replaces ffmpeg's per-frame CPU `geq` expression evaluator with a single
    pre-computed mask consumed via `alphamerge`.
    """
    from PIL import Image, ImageDraw

    ss = 4 if diameter <= 768 else 2
    hi = diameter * ss
    img = Image.new("L", (hi, hi), 0)
    draw = ImageDraw.Draw(img)
    draw.ellipse((0, 0, hi - 1, hi - 1), fill=255)
    mask = img.resize((diameter, diameter), Image.Resampling.LANCZOS)
    mask.save(out_path, format="PNG")
    return out_path


class PresenterTimingError(RuntimeError):
    """An actionable timing error safe to show the user."""


def composite_circle(
    *,
    digi_video: Path,
    base_video: Optional[Path],
    output: Path,
    circle: Dict[str, Any],
    position: Optional[Dict[str, Any]] = None,
    border: Optional[Dict[str, Any]] = None,
    video: Optional[Dict[str, Any]] = None,
    shape: str = "circle",
    start_sec: float = 0,
    short_video_policy: str = "reject",
    matting_mode: str = DEFAULT_MATTING_MODE,
    matting_color: str = DEFAULT_MATTING_COLOR,
    matting_similarity: float = DEFAULT_MATTING_SIMILARITY,
    matting_blend: float = DEFAULT_MATTING_BLEND,
) -> Dict[str, Any]:
    """把 digi_video 裁剪成圆形/矩形窗口或透明人像抠像并叠加到 base_video 上。

    circle: {cx, cy, r}，归一化坐标（0~1，圆心相对页面宽/高，r 相对页面短边）。
    video: {ox, oy, zoom} 视频与框的相对位置：
        - ox/oy ∈ [0,1]：窗口显示的是视频的哪个子区域（0=左/上边，0.5=居中，1=右/下边）
        - zoom：视频额外放大倍数（默认 1.0 = cover 填满窗口）
    shape: "circle" | "rect" | "cutout" 窗口形状（cutout = 无边框透明抠像半身讲师）。
    position: {x, y} 叠加位置（像素）；省略时由 cx,cy 推导（窗口中心对齐）。
    """
    raw_shape = str(shape).lower()
    if raw_shape in ("rect", "rectangle", "square"):
        shape = "rect"
    elif raw_shape in ("cutout", "transparent", "matting"):
        shape = "cutout"
    else:
        shape = "circle"
    digi_size = _probe_video_size(digi_video)
    from digital_human_source_service import PRESENTER_ISSUE_MESSAGES, upload_timing_issue

    if short_video_policy not in ("reject", "loop", "hold"):
        raise PresenterTimingError("无效的短视频处理方式")
    presenter_duration = _probe_duration_sec(digi_video)
    if issue := upload_timing_issue(start_sec, presenter_duration, short_video_policy):
        raise PresenterTimingError(PRESENTER_ISSUE_MESSAGES[issue])
    start_sec = float(start_sec)
    presenter_input = (["-stream_loop", "-1"] if short_video_policy == "loop" else [])
    presenter_input += ["-ss", str(start_sec), "-i", str(digi_video)]
    base_size = _probe_video_size(base_video) if base_video else None
    if base_size is None:
        base_size = digi_size
    from digital_human_geometry import cover_crop_pixels, normalize_circle, normalize_video_crop, positive_round

    circle = normalize_circle(circle, DEFAULT_CIRCLE)
    diameter = max(2, positive_round(circle["r"] * min(base_size)) * 2)
    cx_px = positive_round(circle["cx"] * base_size[0])
    cy_px = positive_round(circle["cy"] * base_size[1])
    if position:
        x = int(position.get("x", 0))
        y = int(position.get("y", 0))
    else:
        x = cx_px - diameter // 2
        y = cy_px - diameter // 2
    crop_config = normalize_video_crop(video)
    scaled_w, scaled_h, crop_x, crop_y = cover_crop_pixels(diameter, digi_size, crop_config)

    cx_local = diameter / 2
    cy_local = diameter / 2
    radius = diameter / 2

    output.parent.mkdir(parents=True, exist_ok=True)
    use_fast_mask = os.environ.get("PPT_STUDIO_DIGITAL_HUMAN_FAST_MASK", "1").strip() != "0"
    mask_png_path: Optional[Path] = None
    extra_inputs: list[str] = []
    matting_meta: dict[str, Any] = {}

    # Explicit scale and exact crop avoid chroma rounding of edge offsets.
    base_digi = (
        f"[0:v]scale={scaled_w}:{scaled_h},"
        f"crop={diameter}:{diameter}:{crop_x}:{crop_y}:exact=1,setsar=1"
    )
    if shape == "rect":
        digi_filter = f"{base_digi},format=yuv420p[digi]"
    elif shape == "cutout":
        from digital_human_matting import build_cutout_filter, prepare_alpha_matte, valid_alpha_matte
        from scripts.media_tools import resolve_media_tool

        _ensure_ffmpeg_in_path()
        ffmpeg_bin = resolve_media_tool("ffmpeg", repo_root=REPO_ROOT) or "ffmpeg"
        alpha_video: Optional[Path] = None
        if matting_mode in ("auto", "ai"):
            alpha_video = valid_alpha_matte(digi_video)
            if alpha_video is None and matting_mode == "ai":
                alpha_video = prepare_alpha_matte(digi_video, ffmpeg_bin)
        alpha_idx: Optional[int] = None
        if alpha_video is not None:
            alpha_idx = 2 if base_video is not None else 1
            extra_inputs = (["-stream_loop", "-1"] if short_video_policy == "loop" else [])
            extra_inputs += ["-ss", str(start_sec), "-i", str(alpha_video)]
        digi_filter, matting_meta = build_cutout_filter(
            base_digi_chain=base_digi,
            scaled_w=scaled_w,
            scaled_h=scaled_h,
            crop_x=crop_x,
            crop_y=crop_y,
            diameter=diameter,
            digi_video=digi_video,
            ffmpeg=ffmpeg_bin,
            matting_mode=matting_mode,
            matting_color=matting_color,
            matting_similarity=matting_similarity,
            matting_blend=matting_blend,
            alpha_input_index=alpha_idx,
        )
    elif use_fast_mask:
        mask_png_path = _build_static_circle_mask_png(
            diameter,
            output.parent / f".circle_mask_{diameter}_{uuid.uuid4().hex[:8]}.png",
        )
        mask_idx = 2 if base_video is not None else 1
        extra_inputs = ["-loop", "1", "-i", str(mask_png_path)]
        digi_filter = (
            f"{base_digi},format=rgba[digi_rgb];"
            f"[{mask_idx}:v]format=gray[digi_mask];"
            f"[digi_rgb][digi_mask]alphamerge=shortest=1[digi]"
        )
    else:
        alpha_expr = (
            f"if(lt((X-{cx_local:.2f})^2+(Y-{cy_local:.2f})^2,{radius:.2f}^2),255,0)"
        )
        digi_filter = (
            f"{base_digi},format=rgba,"
            f"geq=a='{alpha_expr}':r='r(X,Y)':g='g(X,Y)':b='b(X,Y)'[digi]"
        )

    v_enc_selection = _select_composite_video_encoder()
    v_enc_args = _composite_video_encoder_args(v_enc_selection.encoder)
    cpu_fallback_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]

    def _build_composite_cmd(enc_args: list[str], audio_args: list[str]) -> list[str]:
        if base_video is not None:
            overlay_opts = ":format=auto" if shape == "cutout" else ""
            fc = f"{digi_filter};[1:v][digi]overlay={x}:{y}{overlay_opts}[v]"
            return [
                "ffmpeg", "-y", *presenter_input, "-i", str(base_video), *extra_inputs,
                "-filter_complex", fc, "-map", "[v]", "-map", "1:a?",
                "-t", f"{base_duration:.6f}",
                *enc_args,
                *audio_args,
                "-movflags", "+faststart", str(output),
            ]
        fc = f"{digi_filter};[digi]format=yuv420p[v]"
        return [
            "ffmpeg", "-y", "-ss", str(start_sec), "-i", str(digi_video), *extra_inputs,
            "-filter_complex", fc, "-map", "[v]", "-map", "0:a?",
            *enc_args,
            *audio_args,
            "-shortest", "-movflags", "+faststart", str(output),
        ]

    try:
        if base_video is not None:
            # Keep the lesson's full duration when the presenter is shorter, while
            # preventing a longer uploaded presenter from extending the lesson.
            base_duration = _probe_duration_sec(base_video)
            if base_duration <= 0:
                raise RuntimeError("无法读取课程视频时长，数字人合成已停止。")
            if issue := upload_timing_issue(start_sec, presenter_duration, short_video_policy, base_duration):
                raise PresenterTimingError(PRESENTER_ISSUE_MESSAGES[issue])
            audio_args = ["-c:a", "copy"] if _probe_audio_codec(base_video) == "aac" else ["-c:a", "aac"]
        else:
            base_duration = 0.0
            audio_args = ["-c:a", "aac"]

        cmd = _build_composite_cmd(v_enc_args, audio_args)
        _log("[composite] run:", " ".join(cmd), level="debug")
        proc = _run_subprocess_safe(cmd, timeout=600)
        if proc.returncode != 0 and (v_enc_selection.hardware or audio_args == ["-c:a", "copy"]):
            _log(
                f"[composite] fast encode ({v_enc_selection.encoder}/{audio_args[-1]}) failed, retrying CPU fallback",
                level="warning",
            )
            cmd = _build_composite_cmd(cpu_fallback_args, ["-c:a", "aac"])
            proc = _run_subprocess_safe(cmd, timeout=600)
        if proc.returncode != 0:
            raise RuntimeError(
                "圆形合成失败（需 ffmpeg）:\n" + (proc.stderr or "")[-2000:]
            )
    finally:
        if mask_png_path is not None:
            try:
                mask_png_path.unlink(missing_ok=True)
            except OSError:
                pass
    return {
        "output": str(output),
        "diameter": diameter,
        "position": {"x": x, "y": y},
        "base_size": base_size,
        "video": {**crop_config, "crop": [crop_x, crop_y]},
        "shape": shape,
        **matting_meta,
    }


# ============================================================
# FastAPI 应用
# ============================================================

app = FastAPI(title="Digital Human Service", description="LatentSync + 圆形讲解窗口")

# 安全边界（审查 L-05）：本服务仅面向本机主应用，默认绑定 127.0.0.1:9001，
# 且有 localhost Origin 守卫；未内置令牌认证。若需绑定非回环地址，
# 必须先补齐与主应用 PPT_STUDIO_ACCESS_TOKEN 对等的认证机制。

# CORS 来源可通过环境变量配置，默认仅允许本机
_cors_env = os.environ.get("PPT_DIGITAL_HUMAN_CORS_ORIGINS", "").strip()
_default_cors = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://127.0.0.1:9001",
    "http://localhost:9001",
]
_cors_origins = [o.strip() for o in _cors_env.split(",") if o.strip()] or _default_cors

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def localhost_origin_guard(request, call_next):
    """仅允许本机来源的浏览器请求，阻止恶意网页借浏览器调用本服务。"""
    origin = request.headers.get("origin")
    if origin:
        host = (urlsplit(origin).hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return JSONResponse({"detail": "Origin not allowed."}, status_code=403)
    return await call_next(request)


@app.get("/api/digital-human/health")
def health() -> Dict[str, Any]:
    active_statuses = {JOB_STATUS_QUEUED, JOB_STATUS_PROCESSING, JOB_STATUS_WAITING_EXTERNAL}
    with _jobs_lock:
        active_job_count = sum(
            1
            for job in _jobs.values()
            if str(job.get("status") or "") in active_statuses
        )
        total_job_count = len(_jobs)
    from digital_human_latentsync import missing_runtime_files
    from digital_human_matting import available_matting_backends
    from digital_human_musetalk import missing_musetalk_files

    ls_ready = latentsync_ready()
    mt_ready = musetalk_ready()
    ready = ls_ready or mt_ready
    engines = available_engines()
    backend_label = (
        "mock" if MOCK_MODE
        else "+".join(engines) if engines
        else "unavailable"
    )
    return {
        "success": True,
        "service": "digital_human",
        "model_ready": ready,
        "latentsync_ready": ls_ready and not MOCK_MODE,
        "musetalk_ready": mt_ready and not MOCK_MODE,
        "available_engines": [] if MOCK_MODE else engines,
        "missing_runtime_files": missing_runtime_files(),
        "missing_musetalk_files": missing_musetalk_files(),
        "matting_backends": available_matting_backends(),
        "mock_mode": MOCK_MODE,
        "inference_backend": backend_label,
        "data_dir": str(DATA_DIR),
        # 只统计队列中仍在运行的任务；历史完成/失败任务单独暴露总数。
        "active_jobs": active_job_count,
        "job_count": total_job_count,
    }


@app.get("/api/digital-human/status")
def status() -> Dict[str, Any]:
    with _jobs_lock:
        summary = [
            {
                "job_id": j["job_id"],
                "status": j.get("status"),
                "slide_id": j.get("slide_id"),
                "error": j.get("error"),
                "progress": j.get("progress"),
            }
            for j in _jobs.values()
        ]
    return {"success": True, "jobs": summary}


# ---------- 形象（参考视频） ----------


@app.post("/api/digital-human/avatars")
def upload_avatar(
    name: str = Form("数字人形象"),
    file: UploadFile = File(...),
) -> Dict[str, Any]:
    content = file.file.read(MAX_AVATAR_BYTES + 1)
    if len(content) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=413, detail="文件超过大小限制")
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    avatar_id = f"av_{uuid.uuid4().hex[:10]}"
    from tempfile import TemporaryDirectory
    from digital_human_latentsync import normalize_footage

    raw_ext = Path(file.filename or "").suffix.lower()
    if raw_ext not in {".mp4", ".mov"} or not content:
        raise HTTPException(status_code=422, detail="请上传 MP4 或 MOV 实拍底片")
    from scripts.media_tools import resolve_media_tool

    _ensure_ffmpeg_in_path()
    ffmpeg = resolve_media_tool("ffmpeg", repo_root=REPO_ROOT)
    if not ffmpeg:
        raise HTTPException(status_code=503, detail="FFmpeg 不可用")
    filename = f"{avatar_id}.mp4"
    target = AVATAR_DIR / filename
    try:
        with TemporaryDirectory(dir=AVATAR_DIR) as directory:
            source = Path(directory) / ("source" + raw_ext)
            normalized = Path(directory) / filename
            source.write_bytes(content)
            duration = normalize_footage(source, normalized, ffmpeg)
            normalized.replace(target)
    except (ValueError, TimeoutError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    has_alpha = False
    if os.environ.get("PPT_DIGITAL_HUMAN_AUTO_MATTING", "1").strip() != "0":
        try:
            from digital_human_matting import prepare_alpha_matte
            has_alpha = prepare_alpha_matte(target, ffmpeg) is not None
        except Exception as exc:
            logger.warning("Optional one-time avatar matting skipped: %s", exc)
    return {"success": True, "avatar_id": avatar_id, "name": name,
            "filename": filename, "duration": duration, "has_alpha": has_alpha,
            "url": f"/api/digital-human/avatars/{avatar_id}/video"}


@app.get("/api/digital-human/avatars")
def list_avatars() -> Dict[str, Any]:
    avatars = []
    if AVATAR_DIR.exists():
        for path in sorted(AVATAR_DIR.glob("av_*")):
            if not path.is_file():
                continue
            avatar_id = path.stem
            is_image = path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
            avatars.append(
                {
                    "avatar_id": avatar_id,
                    "filename": path.name,
                    "url": (
                        f"/api/digital-human/avatars/{avatar_id}/image"
                        if is_image
                        else f"/api/digital-human/avatars/{avatar_id}/video"
                    ),
                }
            )
    return {"success": True, "avatars": avatars}


@app.get("/api/digital-human/avatars/{avatar_id}/video")
def avatar_video(avatar_id: str) -> FileResponse:
    for path in AVATAR_DIR.glob(f"{avatar_id}.*"):
        if path.is_file():
            if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                continue
            return FileResponse(str(path), media_type="video/mp4")
    raise HTTPException(status_code=404, detail="形象不存在")


@app.get("/api/digital-human/avatars/{avatar_id}/image")
def avatar_image(avatar_id: str) -> FileResponse:
    """Serve still avatars with an image content type for InfiniteTalk previews."""
    media_types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
    }
    for path in AVATAR_DIR.glob(f"{avatar_id}.*"):
        media_type = media_types.get(path.suffix.lower())
        if path.is_file() and media_type:
            return FileResponse(str(path), media_type=media_type)
    raise HTTPException(status_code=404, detail="形象不存在")


# ---------- 生成任务 ----------


@app.post("/api/digital-human/jobs", status_code=201)
def create_job(payload: Dict[str, Any]) -> Dict[str, Any]:
    request_id = str(payload.get("request_id") or "")
    if request_id and not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise HTTPException(status_code=400, detail="request_id 无效")
    request_signature = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    exact_job_id = "job_" + request_id if request_id else ""
    def replay():
        existing = _jobs.get(exact_job_id) if exact_job_id else None
        if existing:
            if existing.get("request_signature") != request_signature:
                raise HTTPException(status_code=409, detail="同一请求标识不能用于不同生成输入")
            return {"success": True, "job_id": exact_job_id, "status": existing["status"]}
        return None
    with _jobs_lock:
        existing_result = replay()
        if existing_result:
            return existing_result
    avatar_id = str(payload.get("avatar_id") or "").strip()
    audio_path_raw = str(payload.get("audio_path") or "").strip()
    slide_id = str(payload.get("slide_id") or "slide_000").strip()
    sync_mode = str(payload.get("sync_mode") or "accurate").strip()
    if sync_mode not in SYNC_MODES:
        raise HTTPException(status_code=422, detail="请选择有效的口型质量档位")

    if not re.fullmatch(r"av_[a-zA-Z0-9_-]+", avatar_id) or not audio_path_raw:
        raise HTTPException(status_code=400, detail="avatar_id 与 audio_path 必填")

    avatar_path = AVATAR_DIR / f"{avatar_id}.mp4"
    if not avatar_path.is_file():
        raise HTTPException(status_code=404, detail="形象不存在")

    audio_path = Path(audio_path_raw)
    if not audio_path.exists():
        raise HTTPException(status_code=400, detail=f"音频不存在: {audio_path}")

    import math
    requested_backend = str(payload.get("backend") or "latentsync").strip().lower()
    if requested_backend not in DIGITAL_HUMAN_ENGINES:
        raise HTTPException(status_code=422, detail="数字人生成仅支持 auto / musetalk / latentsync 引擎")
    try:
        window_radius = float(payload.get("window_radius", DEFAULT_CIRCLE["r"]))
        if not math.isfinite(window_radius) or window_radius <= 0:
            window_radius = DEFAULT_CIRCLE["r"]
    except (ValueError, TypeError):
        window_radius = DEFAULT_CIRCLE["r"]
    try:
        offset_sec = float(payload.get("offset_sec", 0))
        if not math.isfinite(offset_sec) or offset_sec < 0:
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="底片偏移必须是有限的非负秒数") from exc
    raw_windows = payload.get("page_windows", [])
    if not isinstance(raw_windows, list) or len(raw_windows) > 500 or any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0
        for value in raw_windows
    ):
        raise HTTPException(status_code=422, detail="无效的逐页音频时长")
    raw_hashes = payload.get("page_audio_hashes", [])
    if not isinstance(raw_hashes, list) or len(raw_hashes) > 500 or any(
        not isinstance(value, str) for value in raw_hashes
    ):
        raise HTTPException(status_code=422, detail="无效的逐页音频指纹")
    if avatar_path.suffix.lower() != ".mp4":
        raise HTTPException(status_code=422, detail="请重新上传 MP4 或 MOV 实拍底片")
    if not MOCK_MODE:
        try:
            resolve_inference_engine(
                requested_backend,
                sync_mode=sync_mode,
                window_radius=window_radius,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    with _jobs_lock:
        existing_result = replay()
        if existing_result:
            return existing_result
        # 计数、上限判断与任务注册必须在同一临界区内，避免无锁遍历 _jobs
        # 时被 _execute_job 线程修改字典（RuntimeError: dict changed size）
        # 以及并发 create_job 双双读到 < MAX_JOBS 的 TOCTOU 竞态。
        active_count = sum(
            1
            for j in _jobs.values()
            if j.get("status") in (JOB_STATUS_QUEUED, JOB_STATUS_PROCESSING, JOB_STATUS_WAITING_EXTERNAL)
        )
        if active_count >= MAX_JOBS:
            raise HTTPException(status_code=429, detail="任务队列已满，请稍后重试")

        job_id = exact_job_id or f"job_{uuid.uuid4().hex[:10]}"
        JOB_DIR.mkdir(parents=True, exist_ok=True)
        output_path = JOB_DIR / f"{job_id}.mp4"
        job: Dict[str, Any] = {
            "job_id": job_id,
            "request_id": request_id,
            "request_signature": request_signature,
            "avatar_id": avatar_id,
            "avatar_path": str(avatar_path),
            "audio_path": str(audio_path),
            "slide_id": slide_id,
            "backend": requested_backend,
            "window_radius": window_radius,
            "sync_mode": sync_mode,
            "offset_sec": offset_sec,
            "page_windows": raw_windows,
            "page_audio_hashes": raw_hashes,
            "status": JOB_STATUS_QUEUED,
            "progress": 0,
            "progress_detail": "排队中",
            "output_path": str(output_path),
            "created_at": _now(),
        }
        try:
            _persist_job(job, required=True)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="数字人任务无法保存，请检查磁盘空间和权限后重试") from exc
        _jobs[job_id] = job

    thread = threading.Thread(target=_execute_job, args=(job_id,), daemon=True)
    thread.start()
    _log("[job] created:", job_id, "slide:", slide_id)
    return {
        "success": True,
        "job_id": job_id,
        "status": JOB_STATUS_QUEUED,
    }


def _recover_known_job(job_id):
    from comfyui_backend import ComfyUIExecutionError, recover_comfyui_result

    with _jobs_lock:
        job = _jobs.get(job_id)
        if (not job or job.get("status") != JOB_STATUS_WAITING_EXTERNAL
                or not job.get("engine_prompt_id") or job_id in _recovering_jobs):
            return
        _recovering_jobs.add(job_id)
    try:
        ready = recover_comfyui_result(job["engine_prompt_id"], job["output_path"], job.get("workflow_template"))
        if ready:
            with _jobs_lock:
                job.update(status=JOB_STATUS_DONE, progress=100, error=None, finished_at=_now(),
                    result_url=f"/api/digital-human/jobs/{job_id}/result")
                _persist_job(job)
    except ComfyUIExecutionError as exc:
        with _jobs_lock:
            job.update(status=JOB_STATUS_FAILED, error=str(exc), finished_at=_now())
            _persist_job(job)
    except Exception as exc:
        logger.warning("Original engine task recovery remains pending: %s", type(exc).__name__)
    finally:
        with _jobs_lock:
            _recovering_jobs.discard(job_id)


@app.get("/api/digital-human/jobs/{job_id}")
def get_job(job_id: str) -> Dict[str, Any]:
    _recover_known_job(job_id)
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "job_id": job_id,
        "status": job.get("status"),
        "progress": job.get("progress"),
        "progress_detail": job.get("progress_detail"),
        "slide_id": job.get("slide_id"),
        "backend": job.get("resolved_backend") or job.get("backend"),
        "error": job.get("error"),
        "result_url": job.get("result_url"),
        "alpha_url": job.get("alpha_url"),
        "stats": job.get("stats"),
        "engine_prompt_id": job.get("engine_prompt_id"),
        "recoverable": job.get("status") == JOB_STATUS_WAITING_EXTERNAL,
        "created_at": job.get("created_at"),
        "finished_at": job.get("finished_at"),
    }


@app.get("/api/digital-human/jobs/{job_id}/result")
def job_result(job_id: str) -> FileResponse:
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job.get("status") != JOB_STATUS_DONE:
        raise HTTPException(status_code=409, detail="任务尚未完成")
    path = Path(job.get("output_path") or "")
    if not path.exists():
        raise HTTPException(status_code=404, detail="结果文件不存在")
    return FileResponse(str(path), media_type="video/mp4")


@app.get("/api/digital-human/jobs/{job_id}/alpha")
def job_alpha_result(job_id: str) -> FileResponse:
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job.get("status") != JOB_STATUS_DONE:
        raise HTTPException(status_code=409, detail="任务尚未完成")
    raw_alpha = job.get("alpha_path") or ""
    path = Path(raw_alpha) if raw_alpha else Path(job.get("output_path") or "").with_suffix(".alpha.mp4")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="透明通道文件不存在")
    return FileResponse(str(path), media_type="video/mp4")


# ---------- 圆形窗口合成 ----------


@app.post("/api/digital-human/composite")
def composite(payload: Dict[str, Any]) -> Dict[str, Any]:
    digi_video = str(payload.get("digi_video") or "").strip()
    base_video = str(payload.get("base_video") or "").strip() or None
    circle = payload.get("circle") if isinstance(payload.get("circle"), dict) else {}
    position = payload.get("position") if isinstance(payload.get("position"), dict) else None
    border = payload.get("border") if isinstance(payload.get("border"), dict) else None
    video = payload.get("video") if isinstance(payload.get("video"), dict) else None
    shape = str(payload.get("shape") or "circle").strip() or "circle"
    output = str(payload.get("output") or "").strip()

    if not digi_video:
        raise HTTPException(status_code=400, detail="digi_video 必填且必须存在")
    digi_path = _assert_path_safe(digi_video, "digi_video")
    if not digi_path.exists():
        raise HTTPException(status_code=400, detail="digi_video 必填且必须存在")
    base_path = None
    if base_video:
        base_path = _assert_path_safe(base_video, "base_video")
        if not base_path.exists():
            raise HTTPException(status_code=400, detail=f"base_video 不存在: {base_video}")
    if output:
        _assert_path_safe(output, "output")
    else:
        output = str(JOB_DIR / f"composite_{uuid.uuid4().hex[:8]}.mp4")

    try:
        result = composite_circle(
            digi_video=Path(digi_video),
            base_video=Path(base_video) if base_video else None,
            output=Path(output),
            circle=circle,
            position=position,
            border=border,
            video=video,
            shape=shape,
            start_sec=payload.get("start_sec", 0),
            short_video_policy=payload.get("short_video_policy", "reject"),
            matting_mode=str(payload.get("matting_mode") or DEFAULT_MATTING_MODE),
            matting_color=str(payload.get("matting_color") or DEFAULT_MATTING_COLOR),
            matting_similarity=float(payload.get("matting_similarity", DEFAULT_MATTING_SIMILARITY)),
            matting_blend=float(payload.get("matting_blend", DEFAULT_MATTING_BLEND)),
        )
    except PresenterTimingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    result["success"] = True
    return result


def main() -> None:
    import atexit
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
    )
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _load_persisted_jobs()
    # 注册优雅关闭：服务退出时通知活跃任务停止
    atexit.register(_shutdown_gracefully)
    ffmpeg_dir = _ensure_ffmpeg_in_path()
    if ffmpeg_dir:
        logger.info("Using ffmpeg tools: %s", ffmpeg_dir)
    port = int(os.environ.get("PPT_DIGITAL_HUMAN_PORT", "9001"))
    _log("Digital Human service starting on 127.0.0.1:", port)
    _log(
        "  mock_mode:", MOCK_MODE,
        "| musetalk_ready:", musetalk_ready(),
        "| latentsync_ready:", latentsync_ready(),
    )
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
