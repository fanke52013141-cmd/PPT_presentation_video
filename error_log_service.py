"""Structured pipeline error logging for easy diagnosis and sharing.

Every error entry is written as a JSON Lines record to
``logs/errors/error_log_YYYYMMDD.jsonl``.  The format is intentionally
human-readable so that users can open the file, copy the relevant entry,
and paste it directly into a bug report.

Each entry contains::

    {
        "timestamp": "2026-09-02T10:54:05",
        "project_id": "9bb33709_102011",
        "project_name": "三色法错题整理",
        "step": "Step 8 视频调速",
        "error_type": "VideoRenderError",
        "message": "生成调速视频失败：...",
        "details": { ... }
    }
"""

from __future__ import annotations

from collections import deque
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from typing import Any, Optional

from error_log_contract import ERROR_LOG_MAX_LIMIT
from repository_paths import LOGS_DIR
from video_contracts import VideoRenderError


logger = logging.getLogger("PPTStudio.ErrorLog")

ERROR_LOG_DIR = os.path.join(LOGS_DIR, "errors")

# Human-readable step labels for known pipeline stages.
_STEP_LABELS: dict[str, str] = {
    "step1": "Step 1 文章导入",
    "step2": "Step 2 分镜规划",
    "step3": "Step 3 图片生成",
    "step4": "Step 4 AI Mask 标注",
    "step5": "Step 5 Mask 编辑",
    "step6": "Step 6 配音文案",
    "step7": "Step 7 语音合成",
    "step8": "Step 8 视频渲染",
    "step9": "Step 9 数字人",
    "speed": "Step 8 视频调速",
    "pptx": "Step 8 PPTX 导出",
    "render": "Step 8 视频渲染",
}

_DAILY_LOG = re.compile(r"error_log_\d{8}\.jsonl")
_PROJECT_ID_RE = re.compile(r"/projects/([^/^]+)")


def _resolve_step_label(step: str) -> str:
    """Map short step keys to human-readable labels."""
    return _STEP_LABELS.get(step, step)


def _extract_project_id_from_path(path: str) -> str:
    """Best-effort extraction of project_id from a URL path."""
    match = _PROJECT_ID_RE.search(path)
    if match:
        return match.group(1)
    return ""


def log_pipeline_error(
    *,
    project_id: str = "",
    project_name: str = "",
    step: str,
    error_message: str,
    error_type: str = "",
    details: dict[str, Any] | None = None,
    request_path: str = "",
) -> str | None:
    """Write a structured error entry to the daily error log.

    Parameters
    ----------
    project_id
        The project identifier (e.g. ``"9bb33709_102011"``).
    project_name
        The user-visible project name (e.g. ``"三色法错题整理"``).
    step
        A short step key (``"speed"``, ``"step8"``) or a full label.
    error_message
        The main error text shown to the user.
    error_type
        The exception class name (``"VideoRenderError"``, etc.).
    details
        Optional dictionary with extra diagnostic information
        (FFmpeg stderr, command, payload, …).
    request_path
        The HTTP request path, used to infer ``project_id`` when it
        was not supplied explicitly.

    Returns
    -------
    str or None
        The log path only when this write succeeded. Logging errors never
        replace the failure that the caller is already handling.
    """
    if not project_id and request_path:
        project_id = _extract_project_id_from_path(request_path)

    now = datetime.now()
    log_file = os.path.join(ERROR_LOG_DIR, f"error_log_{now:%Y%m%d}.jsonl")

    entry: dict[str, Any] = {
        "event_id": uuid4().hex,
        "timestamp": now.isoformat(timespec="seconds"),
        "project_id": project_id,
        "project_name": project_name,
        "step": _resolve_step_label(step),
        "error_type": error_type,
        "message": error_message,
        "details": details or {},
    }

    try:
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        os.makedirs(ERROR_LOG_DIR, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(line)
    except (OSError, TypeError, ValueError, RecursionError) as write_exc:
        logger.warning("Failed to write error log to %s: %s", log_file, write_exc)
        return None

    return log_file


def log_video_render_error(error: VideoRenderError, *, project_id: str, step: str) -> None:
    """The HTTP/Agent boundaries both call this once with service details."""
    context = error.diagnostics
    log_pipeline_error(
        project_id=project_id,
        project_name=context.project_name if context else "",
        step=step,
        error_message=str(error.detail),
        error_type=context.error_type if context else type(error).__name__,
        details=context.details if context else None,
    )


def read_recent_error_logs(limit: int, *, directory: str | Path | None = None) -> dict[str, Any]:
    """Return newest entries first across days, skipping damaged lines only."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= ERROR_LOG_MAX_LIMIT:
        raise ValueError(f"log limit must be an integer between 1 and {ERROR_LOG_MAX_LIMIT}")
    log_dir = Path(directory) if directory is not None else Path(ERROR_LOG_DIR)
    entries: list[dict[str, Any]] = []
    invalid_lines = 0
    try:
        paths = sorted(
            (path for path in log_dir.iterdir() if _DAILY_LOG.fullmatch(path.name)),
            key=lambda path: path.name, reverse=True,
        )
    except OSError:
        paths = []
    for path in paths:
        recent = deque(maxlen=limit - len(entries))
        try:
            # Binary lines let us skip individual invalid UTF-8 records too.
            with path.open("rb") as file:
                for raw in file:
                    if not raw.strip():
                        continue
                    try:
                        entry = json.loads(raw)
                        if not isinstance(entry, dict):
                            raise ValueError("error log records must be objects")
                    except (ValueError, RecursionError):
                        invalid_lines += 1
                        continue
                    recent.append(entry)
        except OSError:
            continue
        entries.extend(reversed(recent))
        if len(entries) >= limit:
            break
    return {
        "success": True,
        "entries": entries,
        "total": len(entries),
        "skipped_invalid_lines": invalid_lines,
        "log_dir": str(log_dir),
    }


def get_latest_error_log_path() -> Optional[str]:
    """Return the path to today's error log, or ``None`` if none exists."""
    today = datetime.now().strftime("%Y%m%d")
    log_file = os.path.join(ERROR_LOG_DIR, f"error_log_{today}.jsonl")
    return log_file if os.path.isfile(log_file) else None
