"""Step 7 TTS generation, audio status, download, and confirmation."""

from __future__ import annotations

from contextlib import contextmanager

import concurrent.futures
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
import json
import hashlib
import inspect
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import uuid
_ACTIVE_TTS_SLIDES: set[tuple[str, str]] = set()
_ACTIVE_TTS_LOCK = threading.Lock()

import generation_control
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from database import LocalJob, Project
from project_path_service import project_or_404
from reference_audio_paths import resolve_reference_audio_path
from artifact_fingerprint import sha256_file, sha256_json
from runtime_credential_values import (
    connection_value as _connection_value,
    credential_value as _credential_value,
    redact_runtime_secrets as _redact_runtime_secrets,
)
import invalidation_service
from artifact_registry import record_artifact
from pipeline_lifecycle import project_artifact_lock, write_json_atomic
from tts_artifacts import (
    artifact_paths as tts_artifact_paths,
    artifact_status as tts_artifact_status,
    build_confirmation_payload as build_audio_confirmation_payload,
    confirmation_status as audio_confirmation_status,
    set_confirmation_runtime_resolver,
)
from project_config_runtime import get_config_value
from account_context import get_current_account_id, reset_current_account_id, set_current_account_id
import generation_governor
from tts_provider_service import is_minimax_async_endpoint
from tts_silence_service import compress_staged_tts_silence
from tts_scene_preflight import initialize_fresh_narration, require_tts_timelines, scene_error, tts_targets


logger = logging.getLogger("PPTStudio.TTS")


def _not_configured(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("TTS dependencies have not been configured")


audio_confirmation_path: Callable[..., Any] = _not_configured
configured_tts_api_key: Callable[..., Any] = _not_configured
configured_tts_secret_key: Callable[..., Any] = _not_configured
current_slide_file_or_404: Callable[..., Any] = _not_configured
ensure_slide_tts_text_file: Callable[..., Any] = _not_configured
first_non_empty: Callable[..., Any] = _not_configured
get_setting: Callable[..., Any] = _not_configured
handle_step_navigation: Callable[..., Any] = _not_configured
mark_step_retry_needed: Callable[..., Any] = _not_configured
normalize_tts_provider: Callable[..., Any] = _not_configured
project_audio_confirmed: Callable[..., Any] = _not_configured
provider_tts_command: Callable[..., Any] = _not_configured
provider_tts_environment: Callable[..., Any] = _not_configured
read_current_slide_ids_or_404: Callable[..., Any] = _not_configured
remove_tts_artifacts: Callable[..., Any] = _not_configured
rewrite_audio_timeline_by_beats: Callable[..., Any] = _not_configured
run_subprocess_bounded: Callable[..., Any] = _not_configured
run_tts_command_with_retries: Callable[..., Any] = _not_configured
slide_tts_artifact_paths: Callable[..., Any] = _not_configured
slide_tts_artifact_status: Callable[..., Any] = _not_configured
sync_narration_beats_to_contract: Callable[..., Any] = _not_configured
tts_provider_defaults: Callable[..., Any] = _not_configured
write_project_log: Callable[..., Any] = _not_configured
resolve_model_connection: Callable[..., Any] = _not_configured
get_credential: Callable[..., Any] = _not_configured
# 注意：运行时会由 server.py 的 configure_tts_dependencies 注入权威值（0.45 / 90）。
# 此处默认值必须与 server.py 保持一致，避免未注入时静默使用过时值。
REVEAL_VISUAL_LEAD_SEC = 0.45
STEP7_BIND_TIMEOUT_SEC = 90
TTS_PROVIDER_DEFAULTS: dict[str, Any] = {}
_DEFAULT_TTS_SYNTHESIS_CONCURRENCY = 10
_MAX_TTS_SYNTHESIS_CONCURRENCY = 10
_DEFAULT_SEED_AUDIO_SYNTHESIS_CONCURRENCY = 5
_MAX_SEED_AUDIO_SYNTHESIS_CONCURRENCY = 5
_DEFAULT_MINIMAX_REQUESTS_PER_MINUTE = 10
_DEFAULT_MINIMAX_POLL_INTERVAL_SEC = 8.0
_MINIMAX_REQUEST_BUDGET_RATIO = 0.6
# 单页语音合成的预期耗时，用于把"轮询次数"折算成网关额度占用。
_EXPECTED_TTS_PAGE_DURATION_SEC = 40.0


@dataclass(frozen=True)
class TtsDependencies:
    audio_confirmation_path: Callable[..., Any]
    configured_tts_api_key: Callable[..., Any]
    configured_tts_secret_key: Callable[..., Any]
    current_slide_file_or_404: Callable[..., Any]
    ensure_slide_tts_text_file: Callable[..., Any]
    first_non_empty: Callable[..., Any]
    get_setting: Callable[..., Any]
    handle_step_navigation: Callable[..., Any]
    mark_step_retry_needed: Callable[..., Any]
    normalize_tts_provider: Callable[..., Any]
    project_audio_confirmed: Callable[..., Any]
    provider_tts_command: Callable[..., Any]
    provider_tts_environment: Callable[..., Any]
    read_current_slide_ids_or_404: Callable[..., Any]
    remove_tts_artifacts: Callable[..., Any]
    rewrite_audio_timeline_by_beats: Callable[..., Any]
    run_subprocess_bounded: Callable[..., Any]
    run_tts_command_with_retries: Callable[..., Any]
    slide_tts_artifact_paths: Callable[..., Any]
    slide_tts_artifact_status: Callable[..., Any]
    sync_narration_beats_to_contract: Callable[..., Any]
    tts_provider_defaults: Callable[..., Any]
    write_project_log: Callable[..., Any]
    provider_defaults: dict[str, Any]
    reveal_visual_lead_sec: float
    bind_timeout_sec: float
    resolve_model_connection: Callable[..., Any] = _not_configured
    get_credential: Callable[..., Any] = _not_configured


def configure_tts_dependencies(
    dependencies: TtsDependencies,
) -> None:
    global REVEAL_VISUAL_LEAD_SEC
    global STEP7_BIND_TIMEOUT_SEC
    global TTS_PROVIDER_DEFAULTS
    global audio_confirmation_path
    global configured_tts_api_key
    global configured_tts_secret_key
    global current_slide_file_or_404
    global ensure_slide_tts_text_file
    global first_non_empty
    global get_setting
    global handle_step_navigation
    global mark_step_retry_needed
    global normalize_tts_provider
    global project_audio_confirmed
    global provider_tts_command
    global provider_tts_environment
    global read_current_slide_ids_or_404
    global remove_tts_artifacts
    global rewrite_audio_timeline_by_beats
    global run_subprocess_bounded
    global run_tts_command_with_retries
    global slide_tts_artifact_paths
    global slide_tts_artifact_status
    global sync_narration_beats_to_contract
    global tts_provider_defaults
    global write_project_log
    global resolve_model_connection
    global get_credential

    audio_confirmation_path = dependencies.audio_confirmation_path
    configured_tts_api_key = dependencies.configured_tts_api_key
    configured_tts_secret_key = dependencies.configured_tts_secret_key
    current_slide_file_or_404 = dependencies.current_slide_file_or_404
    ensure_slide_tts_text_file = dependencies.ensure_slide_tts_text_file
    first_non_empty = dependencies.first_non_empty
    get_setting = dependencies.get_setting
    handle_step_navigation = dependencies.handle_step_navigation
    mark_step_retry_needed = dependencies.mark_step_retry_needed
    normalize_tts_provider = dependencies.normalize_tts_provider
    project_audio_confirmed = dependencies.project_audio_confirmed
    provider_tts_command = dependencies.provider_tts_command
    provider_tts_environment = dependencies.provider_tts_environment
    read_current_slide_ids_or_404 = (
        dependencies.read_current_slide_ids_or_404
    )
    remove_tts_artifacts = dependencies.remove_tts_artifacts
    rewrite_audio_timeline_by_beats = (
        dependencies.rewrite_audio_timeline_by_beats
    )
    run_subprocess_bounded = dependencies.run_subprocess_bounded
    run_tts_command_with_retries = (
        dependencies.run_tts_command_with_retries
    )
    slide_tts_artifact_paths = dependencies.slide_tts_artifact_paths
    slide_tts_artifact_status = dependencies.slide_tts_artifact_status
    sync_narration_beats_to_contract = (
        dependencies.sync_narration_beats_to_contract
    )
    tts_provider_defaults = dependencies.tts_provider_defaults
    write_project_log = dependencies.write_project_log
    resolve_model_connection = dependencies.resolve_model_connection
    get_credential = dependencies.get_credential
    TTS_PROVIDER_DEFAULTS = dependencies.provider_defaults
    REVEAL_VISUAL_LEAD_SEC = dependencies.reveal_visual_lead_sec
    STEP7_BIND_TIMEOUT_SEC = dependencies.bind_timeout_sec
    # Audio confirmations carry the voice fingerprint that was in use; hook the
    # live resolver so a later voice/model/speed change invalidates the stored
    # confirmation everywhere it is read (render gate, status, one-click).
    set_confirmation_runtime_resolver(_confirmation_runtime_for_run_dir)


def _normalize_tts_number(value: Any) -> str:
    """数值型语音设置统一以 str(float(...)) 形式参与缓存键比对。

    供应商脚本端 argparse 类型不一（float/int/str），"2" 与 "2.0" 这类等值
    表示若直接比对会永久失配，导致恢复/续跑时音频被无谓地全量重合成。
    """
    try:
        return str(float(str(value).strip()))
    except (TypeError, ValueError):
        return str(value or "").strip()


def _tts_artifact_matches_runtime(paths: Dict[str, str], expected: Dict[str, Any]) -> bool:
    """Whether an existing slide audio was synthesized with this exact voice setup.

    Freshness used to track only narration text/file timestamps.  That let an
    old MP3 survive a changed voice, model, or pacing setting.  Provider
    scripts already persist the request in ``tts_metadata.json``; use that
    safe, non-secret record as the audio cache key.
    """
    metadata_path = paths.get("metadata")
    if not metadata_path:
        return False
    try:
        with open(metadata_path, "r", encoding="utf-8") as file:
            metadata = json.load(file)
    except (OSError, json.JSONDecodeError, TypeError):
        return False
    if not isinstance(metadata, dict):
        return False
    request = metadata.get("request")
    if not isinstance(request, dict):
        return False
    for key, expected_value in expected.items():
        if (key == "clone_voice_id" and expected.get("reference_audio_signature")
                and str(request.get("reference_audio_signature") or "")
                == str(expected.get("reference_audio_signature") or "")):
            continue
        if key == "region" and key not in request:
            continue
        if key == "provider":
            actual_value = metadata.get("provider")
            if not actual_value and "base_resp" in metadata and "trace_id" in metadata:
                actual_value = "minimax"
        else:
            actual_value = request.get(key)
        if str(actual_value or "").strip() != str(expected_value or "").strip():
            return False
    return True


def _tts_job_input_version(
    slide_id: str, text_file: str, beats: Any, cache_key: Dict[str, Any] | None,
) -> str:
    return sha256_json({
        "slide_id": slide_id,
        "text_sha256": sha256_file(text_file),
        "beats": beats,
        "tts_runtime": cache_key or {},
    })


def _tts_connection_hint(message: str) -> str:
    lowered = str(message or "").lower()
    if "winerror 10061" in lowered or (
        "127.0.0.1" in lowered and "connection refused" in lowered
    ):
        return f"{message}。本机代理连接被拒绝，请检查代理程序是否正在运行，或关闭系统代理后重试。"
    return message


def _promote_staged_tts_outputs(job: dict[str, Any], project: Project, db: Session) -> bool:
    """Return false for stale input; preserve live outputs on a failed promotion."""
    slide_id = job["slide_id"]
    with project_artifact_lock(project.run_dir):
        if hasattr(db, "refresh"):
            db.refresh(project)
        fresh_beats = _load_beats_by_slide(project, [slide_id], "TTS completion")
        current_version = _tts_job_input_version(
            slide_id, job["paths"]["text"],
            fresh_beats.get(slide_id, []), current_tts_cache_key(project),
        )
        if current_version != job["input_version"]:
            return False
        backup_dir = Path(project.run_dir) / "recovery" / "audio" / f"{slide_id}-{uuid.uuid4().hex}"
        backup_dir.mkdir(parents=True, exist_ok=False)
        keys = ("audio", "metadata", "srt", "timeline")
        for key in keys:
            target = Path(job["paths"][key])
            if target.is_file():
                shutil.copy2(target, backup_dir / target.name)
        originals = Path(job["stage_paths"]["audio"]).parent / "before_silence_compression"
        if originals.is_dir():
            shutil.copytree(originals, backup_dir / originals.name)
        promotion_files: dict[str, Path] = {}
        try:
            # System temp and the project may live on different volumes.
            # Copy beside each destination before the atomic replacement.
            for key in keys:
                target = Path(job["paths"][key])
                temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                promotion_files[key] = temporary
                shutil.copy2(job["stage_paths"][key], temporary)
            for key in keys:
                os.replace(promotion_files[key], job["paths"][key])
        except Exception:
            for key in keys:
                target = Path(job["paths"][key])
                previous = backup_dir / target.name
                if previous.is_file():
                    shutil.copy2(previous, target)
                elif target.exists():
                    target.unlink()
            raise
        finally:
            for temporary in promotion_files.values():
                temporary.unlink(missing_ok=True)
        return True


def _reference_audio_signature(path_value: str) -> str:
    """Return a non-secret content signature for a local reference recording."""
    path = str(path_value or "").strip()
    if not path:
        return ""
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return "missing"


def _project_tts_runtime(project: Project) -> Optional[Dict[str, Any]]:
    """Return the current TTS settings for a project-bound connection.

    A project without a TTS binding deliberately returns ``None`` so legacy
    projects keep using the pre-existing global settings path.
    """
    connection_binding = get_config_value(project, "tts.connection", None)
    if not isinstance(connection_binding, dict):
        connection_binding = get_config_value(project, "model_bindings.tts", None)
    if not isinstance(connection_binding, dict):
        return None
    connection_id = str(connection_binding.get("connection_id") or "").strip()
    if not connection_id:
        raise HTTPException(status_code=400, detail="项目语音模型连接配置无效。")
    try:
        # Voice selection is an operational setting.  Unlike a storyboard or
        # image contract, it must follow the latest saved voice revision so a
        # user can change a narrator and regenerate an existing project.
        connection = resolve_model_connection(connection_id, None)
    except Exception as exc:
        logger.warning("Project TTS connection cannot be resolved: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail="项目语音模型连接不可用。") from exc
    if _connection_value(connection, "kind") != "tts":
        raise HTTPException(status_code=400, detail="项目语音模型连接类型不正确。")
    provider = normalize_tts_provider(
        str(_connection_value(connection, "provider") or "")
    )
    public_config = _connection_value(connection, "public_config", {})
    # ComfyUI / IndexTTS is a local workflow transport.  It intentionally has
    # no cloud API credential; requiring one here made a valid project-bound
    # ComfyUI connection unusable even though the legacy settings path worked.
    if provider == "comfyui_tts":
        return {
            "provider": provider,
            "endpoint": _connection_value(connection, "endpoint") or "",
            "model": str(_connection_value(connection, "model") or "IndexTTS-2").strip(),
            "public_config": public_config if isinstance(public_config, dict) else {},
            "api_key": "",
            "secret_key": "",
            "secrets": {},
        }
    credential_ref = _connection_value(connection, "credential_ref")
    if not isinstance(credential_ref, str) or not credential_ref:
        raise HTTPException(status_code=400, detail="项目语音模型连接缺少凭据。")
    try:
        secrets = get_credential(credential_ref)
    except Exception as exc:
        logger.warning("Project TTS credential is unavailable: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail="项目语音模型凭据不可用。") from exc
    api_key = _credential_value(
        secrets, "api_key", "tts_api_key", "secret_id", "access_token", "token", "key"
    )
    secret_key = _credential_value(secrets, "secret_key", "tts_secret_key", "api_secret")
    if not api_key:
        raise HTTPException(status_code=400, detail="项目语音模型凭据缺少 API Key。")
    return {
        "provider": provider,
        "endpoint": _connection_value(connection, "endpoint") or "",
        "model": str(_connection_value(connection, "model") or "").strip(),
        "public_config": public_config if isinstance(public_config, dict) else {},
        "api_key": api_key,
        "secret_key": secret_key,
        "secrets": secrets,
    }

def _load_beats_by_slide(
    project: Any,
    slide_ids: List[str],
    context: str,
) -> Dict[str, List[Dict[str, Any]]]:
    """读取旁白 beats 并按 slide 分组（审查 M-09 去重）。

    TTS 合成与音频确认两条路径共用；读取失败仅降级为空映射并记录警告。
    """
    beats_by_slide: Dict[str, List[Dict[str, Any]]] = {}
    beats_path = os.path.join(project.run_dir, "planning", "narration_beats.json")
    if not os.path.exists(beats_path):
        return beats_by_slide
    try:
        sync_narration_beats_to_contract(project, slide_ids)
        with open(beats_path, "r", encoding="utf-8") as f:
            beats_payload = json.load(f)
        for slide_data in beats_payload.get("slides", []) or []:
            if isinstance(slide_data, dict):
                beats_by_slide[str(slide_data.get("slide_id", ""))] = slide_data.get("beats", []) or []
    except Exception as exc:
        logger.warning("Failed to load edited narration beats (%s): %s", context, exc)
    return beats_by_slide


def _run_bind_reveal_timeline(project: Any, *, only_slide_id: Optional[str] = None) -> Any:
    """有界运行 bind_reveal_timeline 子进程（审查 M-09 去重）。"""
    bind_script = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "scripts", "bind_reveal_timeline.py")
    )
    bind_env = os.environ.copy()
    # 与 TTS 子进程同理：强制 Python 子进程按 UTF-8 写管道，避免中文
    # 错误被父进程按 UTF-8 解码成乱码。
    bind_env["PYTHONIOENCODING"] = "utf-8"
    command = [sys.executable, bind_script, "--run-dir", project.run_dir,
               "--lead-sec", str(REVEAL_VISUAL_LEAD_SEC)]
    if only_slide_id:
        command.extend(("--slide-id", only_slide_id))
    return run_subprocess_bounded(
        command,
        timeout_sec=STEP7_BIND_TIMEOUT_SEC,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=bind_env,
    )


def _bounded_tts_concurrency(provider: str, value: Any = None) -> int:
    """Return a safe per-project TTS fan-out.

    Cloud providers benefit from a few concurrent asynchronous tasks, while a
    local ComfyUI worker generally owns one GPU and must stay serial.  The
    optional value is intentionally bounded so a malformed advanced config
    cannot flood a provider or exhaust local process slots.
    """
    if provider == "comfyui_tts":
        return 1
    if provider == "volcengine_seed_audio":
        try:
            requested = int(float(str(value).strip()))
        except (TypeError, ValueError):
            requested = _DEFAULT_SEED_AUDIO_SYNTHESIS_CONCURRENCY
        return max(1, min(_MAX_SEED_AUDIO_SYNTHESIS_CONCURRENCY, requested))
    try:
        requested = int(float(str(value).strip()))
    except (TypeError, ValueError):
        requested = _DEFAULT_TTS_SYNTHESIS_CONCURRENCY
    return max(1, min(_MAX_TTS_SYNTHESIS_CONCURRENCY, requested))


def _project_tts_concurrency(provider: str, snapshot_value: Callable[[str, Any], Any]) -> int:
    """Select the provider-specific creation-package concurrency setting."""
    config_path = (
        "tts.seed_audio_concurrency"
        if provider == "volcengine_seed_audio"
        else "tts.concurrency"
    )
    return _bounded_tts_concurrency(provider, snapshot_value(config_path, ""))


def _bounded_requests_per_minute(value: Any = None) -> int:
    """Return a conservative provider request budget for a project.

    MiniMax publishes RPM entitlement, which is not the same as the number of
    active asynchronous tasks.  Keep the value bounded so an imported config
    cannot turn a local retry into a request burst.
    """
    try:
        requested = int(float(str(value).strip()))
    except (TypeError, ValueError):
        requested = _DEFAULT_MINIMAX_REQUESTS_PER_MINUTE
    return max(1, min(600, requested))


def _minimax_poll_interval_seconds(
    active_jobs: int,
    requests_per_minute: int,
    requested_interval: Any = None,
) -> float:
    """Derive an async polling interval which leaves request budget for I/O.

    Each active MiniMax process uploads, submits, polls and downloads.  The
    polling budget intentionally uses only 60% of the advertised RPM so the
    other requests and retries still have room.  A user supplied value can
    make polling slower, never faster than the safe calculated cadence.
    """
    safe_jobs = max(1, int(active_jobs))
    safe_rpm = max(1, int(requests_per_minute))
    calculated = max(
        _DEFAULT_MINIMAX_POLL_INTERVAL_SEC,
        (60.0 * safe_jobs) / (safe_rpm * _MINIMAX_REQUEST_BUDGET_RATIO),
    )
    try:
        requested = float(str(requested_interval).strip())
    except (TypeError, ValueError):
        requested = 0.0
    return round(max(calculated, requested), 2)


def _tts_governor_policy(
    provider: str,
    tts_endpoint: str,
    governor: Any,
) -> dict[str, Any]:
    """Resolve global queue governance for every TTS provider (not just MiniMax).

    - minimax: RPM token bucket + async reservation + global concurrency ceiling;
    - comfyui_tts: strictly serial GPU queue (concurrency=1, unlimited RPM);
    - volcengine_seed / volcengine_seed_audio: global concurrency=5, unlimited RPM;
    - aliyun_cosyvoice / tencent_tts / other cloud: global concurrency=4, unlimited RPM.
    """
    normalized = str(provider or "").strip().lower()
    if normalized == "minimax":
        async_endpoint = is_minimax_async_endpoint(tts_endpoint)
        if async_endpoint:
            reserved_cost, poll_interval = governor.tts_async_reservation(
                base_url=tts_endpoint,
                expected_duration_sec=_EXPECTED_TTS_PAGE_DURATION_SEC,
            )
        else:
            reserved_cost, poll_interval = generation_governor.TTS_SYNC_FIXED_COST, None
        budget = governor.budget(generation_governor.RESOURCE_TTS, tts_endpoint)
        return {
            "governed": True,
            "scope": tts_endpoint,
            "reserved_cost": reserved_cost,
            "poll_interval": poll_interval,
            "max_concurrency": budget.max_concurrency,
            "concurrency_override": None,
            "rpm_override": None,
            "minimax_async": async_endpoint,
        }
    scope = str(tts_endpoint or "").strip() or normalized or "tts"
    if normalized == "comfyui_tts":
        cap = 1
    elif normalized in {"volcengine_seed", "volcengine_seed_audio"}:
        cap = _MAX_SEED_AUDIO_SYNTHESIS_CONCURRENCY
    else:
        cap = 4
    return {
        "governed": True,
        "scope": scope,
        "reserved_cost": 1,
        "poll_interval": None,
        "max_concurrency": cap,
        "concurrency_override": cap,
        "rpm_override": 0,
        "minimax_async": False,
    }


class _TtsLaunchThrottle:
    """Serialize cloud submission starts without reducing active job capacity."""

    def __init__(self, minimum_interval_sec: float) -> None:
        self._minimum_interval_sec = max(0.0, float(minimum_interval_sec))
        self._next_start_at = 0.0
        self._lock = threading.Lock()

    def tighten(self, minimum_interval_sec: float) -> None:
        with self._lock:
            self._minimum_interval_sec = max(
                self._minimum_interval_sec, max(0.0, float(minimum_interval_sec))
            )

    def wait_for_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait_sec = max(0.0, self._next_start_at - now)
            if wait_sec:
                time.sleep(wait_sec)
            self._next_start_at = time.monotonic() + self._minimum_interval_sec


# One launch gate per (provider, endpoint, credential).  Separate synthesis
# runs (different projects, or overlapping batches) against the same MiniMax
# connection must share one requests-per-minute budget, otherwise each batch
# builds its own throttle and the provider-side 429s come back.
_TTS_LAUNCH_THROTTLES: dict[tuple[str, str, str], _TtsLaunchThrottle] = {}
_TTS_LAUNCH_THROTTLE_LOCK = threading.Lock()


def _shared_tts_launch_throttle(
    provider: str,
    endpoint: str,
    api_key: str,
    minimum_interval_sec: float,
) -> _TtsLaunchThrottle:
    credential_hash = hashlib.sha256(str(api_key or "").encode("utf-8")).hexdigest()[:16]
    key = (str(provider), str(endpoint or "").strip().rstrip("/"), credential_hash)
    with _TTS_LAUNCH_THROTTLE_LOCK:
        throttle = _TTS_LAUNCH_THROTTLES.get(key)
        if throttle is None:
            throttle = _TtsLaunchThrottle(minimum_interval_sec)
            _TTS_LAUNCH_THROTTLES[key] = throttle
        else:
            throttle.tighten(minimum_interval_sec)
        return throttle


def _local_file_sha256_or_empty(path_value: str) -> str:
    """Match scripts/generic_tts.local_file_sha256 semantics: missing -> \"\"."""
    path = Path(str(path_value or "").strip())
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _comfyui_workflow_signature(endpoint_value: str) -> str:
    """Hash the workflow JSON that scripts/generic_tts will actually load.

    IndexTTS parameters live inside the workflow file, so an edited template
    must invalidate cached audio even when every voice setting is unchanged.
    """
    from repository_paths import resolve_comfyui_tts_workflow_path

    return _local_file_sha256_or_empty(str(resolve_comfyui_tts_workflow_path(endpoint_value)))


def _resolve_tts_voice_profile(project: Project) -> Dict[str, Any]:
    """Resolve provider credentials, voice parameters and the audio cache key."""
    project_runtime = _project_tts_runtime(project)
    provider = normalize_tts_provider(
        project_runtime["provider"]
        if project_runtime is not None
        else get_setting("tts_provider", "minimax")
    )
    defaults = tts_provider_defaults(provider)
    if provider not in TTS_PROVIDER_DEFAULTS:
        raise HTTPException(status_code=400, detail=f"不支持的 TTS Provider: {provider}")
    tts_api_key = (
        project_runtime["api_key"]
        if project_runtime is not None
        else configured_tts_api_key(provider)
    )
    tts_secret_key = (
        project_runtime["secret_key"]
        if project_runtime is not None
        else configured_tts_secret_key(provider)
    )
    runtime_secrets: Dict[str, Any] = (
        project_runtime["secrets"] if project_runtime is not None else {}
    )
    if provider != "comfyui_tts" and not tts_api_key:
        env_name = defaults.get("api_key_env") or "TTS_API_KEY"
        raise HTTPException(status_code=400, detail=f"未配置 {provider} 语音合成密钥，也没有读取到环境变量 {env_name}。")
    if provider == "tencent_tts" and not tts_secret_key:
        raise HTTPException(status_code=400, detail="腾讯云 TTS 需要同时配置 SecretId 和 SecretKey。")

    public_config = project_runtime["public_config"] if project_runtime else {}
    snapshot_value = lambda path, fallback: get_config_value(project, path, fallback)
    tts_endpoint = first_non_empty(
        project_runtime["endpoint"] if project_runtime else "",
        public_config.get("endpoint") if project_runtime else "",
        get_setting("tts_endpoint") if project_runtime is None else "",
        defaults.get("endpoint"),
    )
    tts_model = first_non_empty(
        project_runtime["model"] if project_runtime else "",
        public_config.get("model") if project_runtime else "",
        get_setting("tts_model") if project_runtime is None else "",
        defaults.get("model"),
    )
    tts_voice_id = first_non_empty(
        public_config.get("voice_id") if project_runtime else "",
        snapshot_value("tts.voice_id", "") if project_runtime else "",
        get_setting("tts_voice_id") if project_runtime is None else "",
        defaults.get("voice_id"),
    )
    tts_clone_voice_id = first_non_empty(
        public_config.get("clone_voice_id") if project_runtime else "",
        snapshot_value("tts.clone_voice_id", "") if project_runtime else "",
        get_setting("tts_clone_voice_id", "") if project_runtime is None else "",
    )
    if provider in {"volcengine_seed_audio", "comfyui_tts"}:
        tts_clone_voice_id = resolve_reference_audio_path(tts_clone_voice_id)
    tts_region = first_non_empty(
        snapshot_value("tts.region", "") if project_runtime else "",
        public_config.get("region") if project_runtime else "",
        get_setting("tts_region") if project_runtime is None else "",
        defaults.get("region"),
    )
    tts_provider_extra = first_non_empty(
        snapshot_value("tts.provider_extra", "") if project_runtime else "",
        public_config.get("provider_extra") if project_runtime else "",
        get_setting("tts_provider_extra", "") if project_runtime is None else "",
    )
    tts_speed = first_non_empty(
        snapshot_value("tts.speed", "") if project_runtime else "",
        public_config.get("speed") if project_runtime else "",
        get_setting("tts_speed", "1.2"),
        "1.2",
    )
    tts_volume = first_non_empty(
        snapshot_value("tts.volume", "") if project_runtime else "",
        public_config.get("volume") if project_runtime else "",
        get_setting("tts_volume", "1.0"),
        "1.0",
    )
    tts_pitch = first_non_empty(
        snapshot_value("tts.pitch", "") if project_runtime else "",
        public_config.get("pitch") if project_runtime else "",
        get_setting("tts_pitch", "0" if provider == "minimax" else "1.0"),
        "0" if provider == "minimax" else "1.0",
    )
    tts_concurrency = _project_tts_concurrency(
        provider,
        snapshot_value if project_runtime else lambda _path, _fallback: "",
    )
    tts_requests_per_minute = _bounded_requests_per_minute(
        snapshot_value("tts.requests_per_minute", "") if project_runtime else "",
    )
    tts_cache_key = {
        "provider": provider,
        "endpoint": tts_endpoint,
        "model": tts_model,
        "voice_id": tts_voice_id,
        "clone_voice_id": tts_clone_voice_id,
        "speed": _normalize_tts_number(tts_speed),
        "volume": _normalize_tts_number(tts_volume),
        "pitch": _normalize_tts_number(tts_pitch),
    }
    if provider != "minimax":
        tts_cache_key["region"] = tts_region
    if provider == "volcengine_seed_audio":
        tts_cache_key["reference_audio_signature"] = _reference_audio_signature(tts_clone_voice_id)
        tts_cache_key["provider_extra"] = tts_provider_extra
        tts_cache_key["audio_format"] = "mp3"
        tts_cache_key["sample_rate"] = 48000
    if provider == "comfyui_tts":
        # IndexTTS clones via a local reference file that model-connection
        # updates overwrite in place; content hashes are the only way a voice
        # swap becomes visible to the audio cache.
        tts_cache_key["reference_audio_signature"] = _local_file_sha256_or_empty(
            tts_clone_voice_id
        ) if Path(str(tts_clone_voice_id or "").strip()).is_file() else ""
        tts_cache_key["workflow_sha256"] = _comfyui_workflow_signature(tts_endpoint)
    return {
        "provider": provider,
        "project_runtime": project_runtime,
        "snapshot_value": snapshot_value,
        "tts_api_key": tts_api_key,
        "tts_secret_key": tts_secret_key,
        "runtime_secrets": runtime_secrets,
        "endpoint": tts_endpoint,
        "model": tts_model,
        "voice_id": tts_voice_id,
        "clone_voice_id": tts_clone_voice_id,
        "region": tts_region,
        "provider_extra": tts_provider_extra,
        "speed": tts_speed,
        "volume": tts_volume,
        "pitch": tts_pitch,
        "concurrency": tts_concurrency,
        "requests_per_minute": tts_requests_per_minute,
        "cache_key": tts_cache_key,
    }


def current_tts_cache_key(project: Project) -> Optional[Dict[str, str]]:
    """Current voice fingerprint, or ``None`` when the config is unresolvable."""
    try:
        return dict(_resolve_tts_voice_profile(project)["cache_key"])
    except Exception:
        logger.warning("Current TTS cache key cannot be resolved", exc_info=True)
        return None


def _confirmation_runtime_for_run_dir(run_dir: str | Path) -> Optional[Dict[str, str]]:
    """Resolver hook for tts_artifacts.confirmation_status (run dir -> voice)."""
    from database import SessionLocal

    target = os.path.normcase(os.path.abspath(str(run_dir)))
    db = SessionLocal()
    try:
        for candidate in db.query(Project).all():
            candidate_dir = str(getattr(candidate, "run_dir", "") or "")
            if candidate_dir and os.path.normcase(os.path.abspath(candidate_dir)) == target:
                return current_tts_cache_key(candidate)
    except Exception:
        logger.warning("TTS confirmation runtime lookup failed", exc_info=True)
    finally:
        db.close()
    return None


def _require_seed_audio_reference(clone_voice_id: Any) -> None:
    """Seed Audio 合成前校验参考音频，缺失时立即给出可操作的报错。"""
    raw = str(clone_voice_id or "").strip()
    if not raw:
        raise HTTPException(
            status_code=400,
            detail="Seed Audio 需要先在语音模型中上传一条参考音频",
        )
    if not os.path.isfile(raw):
        raise HTTPException(
            status_code=400,
            detail=(
                "Seed Audio 参考音频文件不存在："
                f"{raw}。请在语音模型设置中重新上传并关联参考音频后重试。"
            ),
        )


def _prepare_tts_page_jobs(
    project: Project, slide_ids: list[str], contract: dict[str, Any],
    profile: dict[str, Any], beats_by_slide: dict[str, Any], *,
    force: bool, stage_dirs: list[Path], skipped_slides: list[str],
) -> list[dict[str, Any]]:
    """Reuse current pages and stage immutable inputs; the caller owns cleanup."""
    pending_jobs: list[dict[str, Any]] = []
    for slide_id in slide_ids:
        final_paths = slide_tts_artifact_paths(project, slide_id)
        text_file = ensure_slide_tts_text_file(project, slide_id, contract)
        artifact_status = slide_tts_artifact_status(project, slide_id)

        if (
            not force
            and artifact_status["complete"]
            and _tts_artifact_matches_runtime(final_paths, profile["cache_key"])
        ):
            logger.info("Skipping TTS for %s because audio artifacts are already complete and fresh", slide_id)
            rewrite_audio_timeline_by_beats(final_paths["timeline"], slide_id, beats_by_slide.get(slide_id, []))
            skipped_slides.append(slide_id)
            continue

        if artifact_status["complete"]:
            logger.info(
                "Regenerating TTS for %s because it was forced or its voice settings changed",
                slide_id,
            )

        logger.info("Preparing TTS audio for slide %s via %s", slide_id, profile['provider'])
        # A running provider process must never replace a previously confirmed
        # MP3.  Promote the complete page only after its input snapshot still
        # matches the current narration and voice configuration.
        stage_dir = Path(tempfile.mkdtemp(prefix="tts-stage-"))
        stage_dirs.append(stage_dir)
        stage_paths = {
            key: str(stage_dir / Path(final_paths[key]).name)
            for key in ("text", "audio", "metadata", "srt", "timeline")
        }
        shutil.copy2(text_file, stage_paths["text"])
        tts_args = provider_tts_command(
            provider=profile['provider'],
            text_file=stage_paths["text"],
            out_audio=stage_paths["audio"],
            out_meta=stage_paths["metadata"],
            out_srt=stage_paths["srt"],
            out_timeline=stage_paths["timeline"],
            slide_id=slide_id,
            endpoint=profile["endpoint"],
            region=profile["region"],
            model=profile["model"],
            voice_id=profile["voice_id"],
            clone_voice_id=profile["clone_voice_id"],
            provider_extra=profile["provider_extra"],
            speed=profile["speed"],
            volume=profile["volume"],
            pitch=profile["pitch"],
        )

        pending_jobs.append(
            {
                "slide_id": slide_id,
                "paths": final_paths,
                "stage_paths": stage_paths,
                "stage_dir": str(stage_dir),
                "input_version": _tts_job_input_version(
                    slide_id, stage_paths["text"], beats_by_slide.get(slide_id, []), profile["cache_key"],
                ),
                "args": tts_args,
            }
        )
    return pending_jobs


def _finish_staged_tts_page(job: dict[str, Any], slide_id: str, beats: list[dict[str, Any]]) -> None:
    """Finalize privately staged audio before attempting to publish the page."""
    rewrite_audio_timeline_by_beats(
        job["stage_paths"]["timeline"],
        slide_id,
        beats,
    )
    compression = compress_staged_tts_silence(
        job["stage_paths"], repo_root=Path(__file__).resolve().parent,
    )
    logger.info("TTS silence compression for %s removed %.3fs",
                slide_id, compression["removed_sec"])
    try:
        from tts_silence_service import normalize_staged_tts_loudness

        norm_res = normalize_staged_tts_loudness(
            job["stage_paths"], repo_root=Path(__file__).resolve().parent,
        )
        if norm_res.get("normalized"):
            logger.info("TTS loudness normalized for %s (target=%s LUFS)", slide_id, norm_res.get("target_i_lufs"))
    except Exception:
        logger.debug("TTS loudness normalization skipped for %s", slide_id, exc_info=True)
    staged = job["stage_paths"]
    timeline = json.loads(Path(staged["timeline"]).read_text(encoding="utf-8-sig"))
    metadata = json.loads(Path(staged["metadata"]).read_text(encoding="utf-8-sig"))
    if not isinstance(timeline, dict) or not isinstance(metadata, dict):
        raise ValueError("合成时间轴或语音元数据格式无效")
    input_digest = sha256_file(staged["text"])
    if not input_digest:
        raise ValueError("缺少当前合成输入摘要")
    metadata["synthesis_input_sha256"] = input_digest
    timeline["generated_srt_sha256"] = sha256_file(Path(staged["srt"]))
    write_json_atomic(staged["metadata"], metadata)
    write_json_atomic(staged["timeline"], timeline)


def synthesize_tts_resumable(
    project_id: str,
    db: Session,
    *,
    only_slide_id: Optional[str] = None,
    force: bool = False,
    bind_timeline: bool = True,
):
    project = project_or_404(db, project_id)

    profile = _resolve_tts_voice_profile(project)
    provider = profile["provider"]
    project_runtime = profile["project_runtime"]
    snapshot_value = profile["snapshot_value"]
    tts_api_key = profile["tts_api_key"]
    tts_secret_key = profile["tts_secret_key"]
    runtime_secrets: Dict[str, Any] = profile["runtime_secrets"]
    tts_endpoint = profile["endpoint"]
    tts_clone_voice_id = profile["clone_voice_id"]
    tts_concurrency = profile["concurrency"]
    tts_requests_per_minute = profile["requests_per_minute"]

    contract, slide_ids = tts_targets(project, only_slide_id, bind_timeline=bind_timeline)
    initialize_fresh_narration(project, contract, db)
    beats_by_slide = _load_beats_by_slide(project, slide_ids, "TTS synthesis")

    invalidation_service.narration_synthesis_started(project)
    db.commit()

    generated_slides: List[str] = []
    skipped_slides: List[str] = []
    failed_slides: List[Dict[str, Any]] = []

    stage_dirs: list[Path] = []
    try:
        pending_jobs = _prepare_tts_page_jobs(
            project, slide_ids, contract, profile, beats_by_slide, force=force,
            stage_dirs=stage_dirs, skipped_slides=skipped_slides,
        )

        if pending_jobs and provider == "volcengine_seed_audio":
            # Seed Audio 必须有参考音频；缺失时快速失败，而不是每页空跑满
            # 额定重试次数后才在日志里留下报错。
            _require_seed_audio_reference(tts_clone_voice_id)

        if pending_jobs:
            worker_count = min(tts_concurrency, len(pending_jobs))
            # 上游额度是**网关全局**的（MiniMax 默认 10 请求/分钟）。每页的真实成本
            # 取决于端点：异步端点 = 上传 + 提交 + 取回 + 轮询（≥4 次），
            # 同步端点 = 1 次。旧实现按"1 页 = 1 请求"放行，等于超发约 4 倍。
            governor = generation_governor.get_generation_governor()
            policy = _tts_governor_policy(provider, tts_endpoint, governor)
            govern_tts = bool(governor.enabled and policy["governed"])
            minimax_async_endpoint = bool(policy["minimax_async"])
            global_poll_interval: Optional[float] = policy["poll_interval"] if govern_tts else None
            reserved_cost = int(policy["reserved_cost"]) if govern_tts else 1
            if govern_tts:
                worker_count = min(worker_count, int(policy["max_concurrency"]))
            minimax_poll_interval_sec = (
                _minimax_poll_interval_seconds(
                    worker_count,
                    tts_requests_per_minute,
                    snapshot_value("tts.poll_interval_seconds", "")
                    if project_runtime
                    else "",
                )
                if provider == "minimax"
                else None
            )
            if minimax_poll_interval_sec is not None and global_poll_interval is not None:
                # 项目级轮询间隔只能更慢，不能快过全局额度允许的节奏。
                minimax_poll_interval_sec = max(
                    minimax_poll_interval_sec, global_poll_interval
                )
            # A single shared launch gate prevents all slide processes from
            # uploading/submitting at once.  It does not reduce the number of
            # active async jobs after they have started.  闸口按连接（供应商+地址+密钥
            # 指纹）区分。这是**项目级子配额**：
            # 多项目/多账号的合计速率由 generation_governor 兜住。
            launch_throttle = (
                _shared_tts_launch_throttle(
                    provider, tts_endpoint, tts_api_key, 60.0 / tts_requests_per_minute
                )
                if provider == "minimax"
                else None
            )
            write_project_log(
                project,
                "step7_tts_parallel_start",
                provider=provider,
                submitted=len(pending_jobs),
                concurrency=worker_count,
                requests_per_minute=(
                    tts_requests_per_minute if provider == "minimax" else None
                ),
                poll_interval_sec=minimax_poll_interval_sec,
                launch_interval_sec=(
                    round(60.0 / tts_requests_per_minute, 2)
                    if provider == "minimax"
                    else None
                ),
                governed_by_gateway=govern_tts,
                reserved_cost_per_page=reserved_cost if govern_tts else None,
                minimax_async_endpoint=minimax_async_endpoint if provider == "minimax" else None,
            )

            def synthesize_one(job: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                key = (str(project.id), str(job["slide_id"]))
                with _ACTIVE_TTS_LOCK:
                    _ACTIVE_TTS_SLIDES.add(key)
                try:
                    return synthesize_one_impl(job)
                finally:
                    with _ACTIVE_TTS_LOCK:
                        _ACTIVE_TTS_SLIDES.discard(key)

            def synthesize_one_impl(job: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                generation_control.checkpoint(project.id, 'tts')
                tts_env = provider_tts_environment(tts_api_key, tts_secret_key)
                if minimax_poll_interval_sec is not None:
                    # generic_tts passes its process environment through to the
                    # MiniMax helper.  The setting is intentionally environment
                    # only so it never becomes part of project logs or metadata.
                    tts_env["MINIMAX_TTS_POLL_INTERVAL_SEC"] = str(
                        minimax_poll_interval_sec
                    )
                if launch_throttle is not None:
                    launch_throttle.wait_for_turn()
                generation_control.checkpoint(project.id, 'tts')
                # 每次尝试（含重试）都重新申请一次网关额度租约：重试会重新上传与
                # 提交，同样消耗额度，必须在同一份额度内排队。
                reservation = (
                    (
                        lambda: governor.job(
                            generation_governor.RESOURCE_TTS,
                            policy["scope"],
                            reserved_cost=reserved_cost,
                            cancel_check=lambda: generation_control.stop_requested(project.id, "tts"),
                            concurrency_override=policy["concurrency_override"],
                            rpm_override=policy["rpm_override"],
                        )
                    )
                    if govern_tts
                    else None
                )
                return (
                    job,
                    run_tts_command_with_retries(
                        project,
                        job["slide_id"],
                        job["args"],
                        tts_env,
                        reservation=reservation,
                        gateway_base_url=policy["scope"],
                    ),
                )

            successful_jobs: list[dict[str, Any]] = []
            # future -> slide_id 显式映射，任何一页的最终结果都能准确归位。
            future_to_slide: dict[Any, str] = {}
            gateway_busy_stop = False
            with ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="tts-slide",
            ) as executor:
                for job in pending_jobs:
                    future_to_slide[
                        executor.submit(synthesize_one, job)
                    ] = job["slide_id"]
                for future in as_completed(future_to_slide):
                    slide_id = future_to_slide[future]
                    try:
                        job, tts_result = future.result()
                    except (generation_control.GenerationStopped, generation_governor.GovernorCancelled):
                        continue
                    except concurrent.futures.CancelledError:
                        failed_slides.append({
                            "slide_id": slide_id,
                            "attempts": 0,
                            "returncode": None,
                            "error": "TTS 任务已取消（继续任务可补齐）",
                            "recoverable": True,
                        })
                        continue
                    except generation_governor.GovernorTimeout as exc:
                        # 单页排队超时不再连坐取消其余页面：多项目并发时后续页面
                        # 可能很快拿到释放的槽位，继续按 FIFO 排队完成。
                        logger.warning("TTS gateway queue timeout at %s: %s", slide_id, exc)
                        failed_slides.append({
                            "slide_id": slide_id,
                            "attempts": 0,
                            "returncode": None,
                            "error": _redact_runtime_secrets(
                                f"TTS 网关额度排队超时（上游忙，可稍后继续）：{exc}",
                                runtime_secrets,
                            )[-1200:],
                            "recoverable": True,
                        })
                        continue
                    except Exception as exc:
                        # 单页排队/执行异常不拖垮整批：记录后继续收集其余页面，
                        # 让成功页完成时间轴处理、失败页进入统一清单。
                        logger.error(
                            "TTS task crashed for %s: %s", slide_id, type(exc).__name__
                        )
                        failed_slides.append({
                            "slide_id": slide_id,
                            "attempts": 0,
                            "returncode": None,
                            "error": _redact_runtime_secrets(
                                f"{type(exc).__name__}: {exc}", runtime_secrets
                            )[-1200:],
                        })
                        continue
                    if not tts_result["ok"]:
                        error_text = _redact_runtime_secrets(
                            (tts_result["stderr"] or tts_result["stdout"] or "TTS synthesis failed").strip(),
                            runtime_secrets,
                        )
                        error_text = _tts_connection_hint(error_text)[-1200:]
                        logger.error("TTS synthesis failed for %s after %s attempts: %s", slide_id, tts_result["attempts"], error_text)
                        write_project_log(
                            project,
                            "step7_slide_tts_error",
                            slide_id=slide_id,
                            attempts=tts_result["attempts"],
                            returncode=tts_result["returncode"],
                            stdout=_redact_runtime_secrets(tts_result["stdout"], runtime_secrets),
                            stderr=_redact_runtime_secrets(tts_result["stderr"], runtime_secrets),
                        )
                        failed_slides.append({
                            "slide_id": slide_id,
                            "attempts": tts_result["attempts"],
                            "returncode": tts_result["returncode"],
                            "error": error_text,
                        })
                        continue
                    missing_staged = [
                        key for key in ("audio", "metadata", "srt", "timeline")
                        if not Path(job["stage_paths"][key]).is_file()
                        or Path(job["stage_paths"][key]).stat().st_size == 0
                    ]
                    if missing_staged:
                        error_text = "TTS command returned success but required audio artifacts are incomplete: " + ", ".join(missing_staged)
                        logger.error("%s for %s", error_text, slide_id)
                        write_project_log(
                            project,
                            "step7_slide_tts_incomplete_artifacts",
                            slide_id=slide_id,
                            missing_artifacts=missing_staged,
                        )
                        failed_slides.append({
                            "slide_id": slide_id,
                            "attempts": tts_result["attempts"],
                            "returncode": tts_result["returncode"],
                            "error": error_text,
                        })
                        continue
                    successful_jobs.append(job)

            for job in successful_jobs:
                slide_id = job["slide_id"]
                try:
                    _finish_staged_tts_page(job, slide_id, beats_by_slide.get(slide_id, []))
                    if not _promote_staged_tts_outputs(job, project, db):
                        failed_slides.append({
                            "slide_id": slide_id,
                            "attempts": 1,
                            "returncode": None,
                            "error": "合成期间旁白或语音配置已变化，旧任务结果未应用，请重新合成该页",
                            "recoverable": True,
                        })
                        continue
                    generated_slides.append(slide_id)
                except Exception as exc:
                    logger.warning("TTS staged promotion failed for %s: %s", slide_id, exc)
                    failed_slides.append({
                        "slide_id": slide_id,
                        "attempts": 1,
                        "returncode": None,
                        "error": f"音频写入失败，旧音频已保留：{exc}",
                        "recoverable": True,
                    })
    finally:
        for stage_dir in stage_dirs:
            shutil.rmtree(stage_dir, ignore_errors=True)

    generated_slides.sort(key=slide_ids.index)
    if generated_slides:
        invalidation_service.audio_artifacts_changed(project, generated_slides)
        db.commit()

    if generation_control.stop_requested(project.id, 'tts'):
        return {"success": False, "cancelled": True,
                "message": "已停止后续音频任务，已完成的音频保留，可继续补齐缺失页面",
                "generated": generated_slides, "skipped": skipped_slides, "failed": failed_slides}

    if failed_slides:
        mark_step_retry_needed(project, 7, db)
        write_project_log(
            project,
            "step7_tts_partial_failed",
            generated=generated_slides,
            skipped=skipped_slides,
            failed=failed_slides,
        )
        failed_ids = [item["slide_id"] for item in failed_slides]
        return {
            "success": False,
            "message": f"音频部分生成失败，请重试缺失页面：{', '.join(failed_ids)}",
            "generated": generated_slides,
            "skipped": skipped_slides,
            "failed": failed_slides,
            "audio_status": [slide_tts_artifact_status(project, sid) for sid in slide_ids],
            "audio_confirmed": False,
        }

    bind_res = (
        _run_bind_reveal_timeline(project, only_slide_id=slide_ids[0])
        if bind_timeline and only_slide_id
        else _run_bind_reveal_timeline(project) if bind_timeline else None
    )

    if bind_res is not None and bind_res.returncode != 0:
        logger.error("Timeline binding failed: %s", bind_res.stderr)
        write_project_log(
            project,
            "step7_timeline_bind_error",
            returncode=bind_res.returncode,
            stdout=bind_res.stdout.strip(),
            stderr=bind_res.stderr.strip(),
        )
        mark_step_retry_needed(project, 7, db)
        message = scene_error(project, slide_ids, after_audio=True).detail["message"]
        return {
            "success": False,
            "message": message,
            "generated": generated_slides,
            "skipped": skipped_slides,
            "failed": [{"slide_id": "timeline_binding", "error": message}],
            "audio_status": [slide_tts_artifact_status(project, sid) for sid in slide_ids],
            "audio_confirmed": False,
        }

    return {
        "success": True,
        "message": "音频生成完成",
        "generated": generated_slides,
        "skipped": skipped_slides,
        "failed": [],
        "audio_status": [slide_tts_artifact_status(project, sid) for sid in slide_ids],
        "audio_confirmed": False,
    }

@contextmanager
def _tts_operation_owner(project_id: str, operation_id: str | None):
    """Synchronous calls and the one-click workflow share the persistent job's gate."""
    try:
        if operation_id is None:
            with generation_control.operation(project_id, "tts"):
                yield
            return
        control = generation_control.status(project_id, "tts")
        if control["operation_id"] != operation_id:
            raise generation_control.GenerationAlreadyRunning("音频操作已变化，请刷新状态后重试")
        generation_control.checkpoint(project_id, "tts")
        yield
    except generation_control.GenerationAlreadyRunning as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def synthesize_tts_exclusive(
    project_id: str, db: Session, *, bind_timeline: bool = True, operation_id: str | None = None,
):
    with _tts_operation_owner(project_id, operation_id):
        if bind_timeline:
            return synthesize_tts_resumable(project_id, db)
        return synthesize_tts_resumable(project_id, db, bind_timeline=False)


def confirm_tts_exclusive(
    project_id: str, db: Session, payload: dict[str, Any] | None = None, *, operation_id: str | None = None,
):
    with _tts_operation_owner(project_id, operation_id):
        return confirm_tts_audio(project_id, db=db, payload=payload)


def inspect_tts_audio_tracks(project: Project, slide_ids: list[str]) -> tuple[list[dict], list[str], bool]:
    """One read-only narration + voice check for status, presenter and MP3 export."""
    slides = [tts_artifact_status(project.run_dir, sid) for sid in slide_ids]
    live_tts_config = current_tts_cache_key(project) if any(row["complete"] for row in slides) else None
    if live_tts_config:
        for item in slides:
            if item.get("complete") and not _tts_artifact_matches_runtime(
                tts_artifact_paths(project.run_dir, item["slide_id"]),
                live_tts_config,
            ):
                item["complete"] = False
                item["stale"] = True
                item["voice_config_stale"] = True
                item["missing_artifacts"] = list(item.get("missing_artifacts") or [])
                item["missing_artifacts"].append("voice_config")
    with _ACTIVE_TTS_LOCK:
        active_slide_ids = sorted(sid for pid, sid in _ACTIVE_TTS_SLIDES if pid == str(project.id))
    return slides, active_slide_ids, bool(live_tts_config)


def get_tts_audio_status(project_id: str, db: Session):
    project = project_or_404(db, project_id)
    slide_ids = read_current_slide_ids_or_404(project)
    slides, active_slide_ids, _ = inspect_tts_audio_tracks(project, slide_ids)
    missing = [item["slide_id"] for item in slides if not item["complete"]]
    confirmation = audio_confirmation_status(project.run_dir, slide_ids)
    return {
        "success": True,
        "slides": slides,
        "complete": not missing,
        "missing": missing,
        "audio_confirmed": bool(confirmation.get("confirmed")),
        "audio_confirmation_reason": confirmation.get("reason"),
        "active_slide_ids": active_slide_ids,
        "config_stale": confirmation.get("reason") == "config_changed",
        "voice_config_stale": any(item.get("voice_config_stale") for item in slides),
    }

def get_slide_audio_file(project_id: str, slide_id: str, db: Session):
    project = project_or_404(db, project_id)
        
    audio_path = current_slide_file_or_404(project, slide_id, "voice.mp3")
    status = slide_tts_artifact_status(project, slide_id)
    if not status["audio_exists"]:
        raise HTTPException(status_code=404, detail="该页面音频尚未生成")
        
    if status["stale"]:
        raise HTTPException(status_code=409, detail="该页面音频已过期，请重新生成。")

    return FileResponse(audio_path, media_type="audio/mp3")

def confirm_tts_audio(project_id: str, db: Session, payload: Optional[Dict[str, Any]] = None):
    project = project_or_404(db, project_id)
    with project_artifact_lock(project.run_dir):
        return _confirm_tts_audio(project, db, payload)


def _confirm_tts_audio(project: Any, db: Session, payload: Optional[Dict[str, Any]]):
    from project_impact_service import resolve_impacts, snapshot_impacts

    impact_snapshot = snapshot_impacts(
        project.run_dir, affected=("audio", "audio confirmation"),
    )
    slide_ids = read_current_slide_ids_or_404(project)
    present = [slide_tts_artifact_status(project, slide_id) for slide_id in slide_ids]
    stale_inputs = [sid for sid, entry in zip(slide_ids, present) if entry.get("stale")]
    if stale_inputs:
        raise HTTPException(status_code=409, detail=f"以下页面的音频无法核对当前旁白，请重新生成: {', '.join(stale_inputs)}")
    missing = [sid for sid, entry in zip(slide_ids, present) if not entry["complete"]]
    if missing:
        raise HTTPException(status_code=400, detail=f"以下页面尚未生成音频: {', '.join(missing)}")
    live_runtime = current_tts_cache_key(project)
    if not live_runtime:
        raise HTTPException(status_code=409, detail="无法核对当前语音配置，请检查配置后重新确认音频。")
    stale = [slide_id for slide_id in slide_ids if not _tts_artifact_matches_runtime(
        slide_tts_artifact_paths(project, slide_id), live_runtime,
    )]
    if stale:
        raise HTTPException(status_code=409, detail=f"以下页面音频与当前语音配置不匹配，请重新生成: {', '.join(stale)}")
    require_tts_timelines(project, slide_ids)
    beats_by_slide = _load_beats_by_slide(project, slide_ids, "audio confirm")
    for slide_id in slide_ids:
        rewrite_audio_timeline_by_beats(
            os.path.join(project.run_dir, "slides", slide_id, "audio_timeline.json"),
            slide_id,
            beats_by_slide.get(slide_id, []),
        )
    bind_res = _run_bind_reveal_timeline(project)
    if bind_res.returncode != 0:
        logger.error(f"Timeline binding failed during audio confirm: {bind_res.stderr}")
        raise scene_error(project, slide_ids, after_audio=True)
    confirmation_path = audio_confirmation_path(project)
    if current_tts_cache_key(project) != live_runtime:
        raise HTTPException(status_code=409, detail="确认期间语音配置已变化，请核对并重新生成音频。")
    os.makedirs(os.path.dirname(confirmation_path), exist_ok=True)
    write_json_atomic(
        confirmation_path,
        build_audio_confirmation_payload(
            project.run_dir,
            slide_ids,
            confirmation_mode=str((payload or {}).get("confirmation_mode") or "user_reviewed"),
            tts_runtime=live_runtime,
        ),
    )
    # A client may have initialized the script explicitly before synthesizing.
    # Only close this legacy pending state after confirming all current audio.
    from tts_scene_preflight import complete_initialized_narration

    complete_initialized_narration(project)
    handle_step_navigation(project, 7, db)
    resolve_impacts(
        project.run_dir, affected=("audio", "audio confirmation"), snapshot=impact_snapshot,
    )

    # Register audio artifacts as queryable for the Agent API.
    for slide_id in slide_ids:
        paths = tts_artifact_paths(project.run_dir, slide_id)
        audio_path = paths.get("audio")
        if audio_path and os.path.exists(audio_path):
            try:
                record_artifact(
                    db,
                    project_id=project.id,
                    artifact_type="audio",
                    path=audio_path,
                    relative_path=f"slides/{slide_id}/{audio_path.name}",
                    mime_type="audio/mpeg",
                    metadata={"slide_id": slide_id},
                )
            except Exception:
                logger.warning("Failed to register audio artifact for slide %s", slide_id, exc_info=True)

    return {"success": True, "audio_confirmed": True}


# ==================== 持久化 TTS 合成任务（审查 M-09 第二步） ====================

TTS_JOB_TYPE = "tts_synthesis"


@dataclass(frozen=True)
class TtsAsyncDependencies:
    """后台合成任务的最小依赖：会话工厂 + 同步合成入口。"""

    session_factory: Callable[[], Session]
    synthesize: Callable[..., dict[str, Any]]
    # 进程级合成并发（多账号/多项目同时生成音频时的全局上限）。
    # 注意与项目级 slide 扇出（tts.concurrency）区分：这里限制的是
    # 同时合成几个项目，而不是一个项目里同时合成几页。
    max_workers: int = 1


class TtsAsyncService:
    """SQLite 持久化的 TTS 合成后台任务（结构与 pptx_export 一致）。

    合成在独立线程执行，客户端断连/代理超时不再影响生成；状态经
    local_jobs 表持久化，进程重启时 running→interrupted、queued→重新排队。
    """

    def __init__(self, dependencies: TtsAsyncDependencies) -> None:
        self.dependencies = dependencies
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, int(dependencies.max_workers)),
            thread_name_prefix="tts-synthesis",
        )
        self._create_lock = threading.Lock()

    @staticmethod
    def _iso(value: datetime | None) -> str | None:
        return value.isoformat(timespec="seconds") if value else None

    def job_item(
        self,
        job: LocalJob,
        *,
        queue_ahead: int | None = None,
    ) -> dict[str, Any]:
        payload = job.get_payload() or {}
        return {
            "id": job.id,
            "project_id": job.project_id,
            "job_type": job.job_type,
            "status": job.status,
            "progress": int(job.progress or 0),
            "stage": job.stage,
            "error": job.error,
            "result": payload.get("result") or {},
            "created_at": self._iso(job.created_at),
            "started_at": self._iso(job.started_at),
            "finished_at": self._iso(job.finished_at),
            "updated_at": self._iso(job.updated_at),
            "queue_ahead": (
                queue_ahead if job.status == "queued" else None
            ),
        }

    @staticmethod
    def _queued_ahead(db: Session, job: LocalJob) -> int | None:
        """一个排队任务的跨项目队列位次（建议值，0 表示下一个就轮到）。"""
        if job.status != "queued":
            return None
        return (
            db.query(LocalJob)
            .filter(
                LocalJob.job_type == job.job_type,
                LocalJob.status == "queued",
                LocalJob.created_at < job.created_at,
            )
            .count()
        )

    def _active_job(self, db: Session, project_id: str) -> LocalJob | None:
        return (
            db.query(LocalJob)
            .filter(
                LocalJob.project_id == project_id,
                LocalJob.job_type == TTS_JOB_TYPE,
                LocalJob.status.in_(("queued", "running")),
            )
            .first()
        )

    def create_job(
        self,
        db: Session,
        project_id: str,
        request_payload: Optional[Dict[str, Any]] = None,
    ) -> dict[str, Any]:
        project = project_or_404(db, project_id)
        request_payload = request_payload if isinstance(request_payload, dict) else {}
        requested_slide_id = str(request_payload.get("slide_id") or "").strip()
        if requested_slide_id and requested_slide_id not in read_current_slide_ids_or_404(project):
            raise HTTPException(status_code=404, detail="指定的 Slide 不存在于当前分镜中。")
        force = request_payload.get("force") is True
        with self._create_lock:
            active = self._active_job(db, project.id)
            if active:
                active_payload = active.get_payload() or {}
                active_slide_id = str(active_payload.get("slide_id") or "").strip()
                active_force = active_payload.get("force") is True
                if active_slide_id == requested_slide_id and active_force == force:
                    return {
                        "success": True,
                        "reused": True,
                        "job": self.job_item(active),
                    }
                raise HTTPException(
                    status_code=409,
                    detail="该项目已有不同范围的音频生成任务，请完成后再提交。",
                )
            job = LocalJob(
                id=uuid.uuid4().hex,
                project_id=project.id,
                job_type=TTS_JOB_TYPE,
                status="queued",
                progress=0,
                stage="queued",
                payload_json=json.dumps(
                    {
                        "account_id": getattr(project, "account_id", None) or get_current_account_id(),
                        "slide_id": requested_slide_id or None,
                        "force": force,
                    },
                    ensure_ascii=False,
                ),
            )
            control_project_id, control_job_id = project.id, job.id
            # Claim before persisting. A refused overlap leaves neither a
            # second provider request nor a phantom interrupted job behind.
            try:
                generation_control.reserve(control_project_id, "tts", control_job_id)
            except generation_control.GenerationAlreadyRunning as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            try:
                tts_targets(project, requested_slide_id)
                db.add(job)
                db.commit()
                db.refresh(job)
            except BaseException:
                generation_control.finish(control_project_id, "tts", control_job_id)
                raise
        try:
            future = self.submit(job.id)
            if future is not None:
                def stop_queued():
                    if not future.cancel():
                        return
                    with self.dependencies.session_factory() as stop_db:
                        queued = stop_db.query(LocalJob).filter(LocalJob.id == control_job_id).first()
                        if queued and queued.status == 'queued':
                            queued.status = 'cancelled'
                            queued.stage = 'cancelled'
                            queued.error = None
                            queued.finished_at = datetime.now()
                            stop_db.commit()
                    generation_control.finish(control_project_id, 'tts', control_job_id)
                generation_control.bind_stop_handler(control_project_id, 'tts', control_job_id, stop_queued)
        except Exception as exc:
            generation_control.finish(project.id, 'tts', job.id)
            job.status = 'interrupted'
            job.stage = 'interrupted'
            job.error = '音频任务启动失败，请重试'
            job.finished_at = datetime.now()
            db.commit()
            if isinstance(exc, generation_control.GenerationAlreadyRunning):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise
        return {"success": True, "reused": False, "job": self.job_item(job)}

    def list_jobs(self, db: Session, project_id: str) -> dict[str, Any]:
        project_or_404(db, project_id)
        jobs = (
            db.query(LocalJob)
            .filter(
                LocalJob.project_id == project_id,
                LocalJob.job_type == TTS_JOB_TYPE,
            )
            .order_by(LocalJob.created_at.desc())
            .limit(20)
            .all()
        )
        return {"success": True, "jobs": [self.job_item(job) for job in jobs]}

    def get_job(
        self,
        db: Session,
        project_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        project_or_404(db, project_id)
        job = (
            db.query(LocalJob)
            .filter(
                LocalJob.id == job_id,
                LocalJob.project_id == project_id,
                LocalJob.job_type == TTS_JOB_TYPE,
            )
            .first()
        )
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {
            "success": True,
            "job": self.job_item(
                job,
                queue_ahead=self._queued_ahead(db, job),
            ),
        }

    def submit(self, job_id: str):
        return self.executor.submit(self.run_job, job_id)

    def recover_jobs(self) -> int:
        """进程重启恢复：running→interrupted，queued→重新排队。"""
        db = self.dependencies.session_factory()
        queued_ids: list[str] = []
        try:
            now = datetime.now()
            running = (
                db.query(LocalJob)
                .filter(
                    LocalJob.job_type == TTS_JOB_TYPE,
                    LocalJob.status == "running",
                )
                .all()
            )
            for job in running:
                job.status = "interrupted"
                job.stage = "interrupted"
                job.error = "服务重启导致合成中断，请重新生成音频。"
                job.finished_at = now
            queued_ids = [
                job.id
                for job in db.query(LocalJob)
                .filter(
                    LocalJob.job_type == TTS_JOB_TYPE,
                    LocalJob.status == "queued",
                )
                .all()
            ]
            db.commit()
        finally:
            db.close()
        for job_id in queued_ids:
            self.submit(job_id)
        return len(running)

    def run_job(self, job_id: str) -> None:
        account_context_token = None
        control_project_id = None
        db = self.dependencies.session_factory()
        try:
            job = (
                db.query(LocalJob)
                .filter(
                    LocalJob.id == job_id,
                    LocalJob.job_type == TTS_JOB_TYPE,
                )
                .first()
            )
            if not job:
                return
            if job.status != 'queued':
                return
            control_project_id = job.project_id
            control = generation_control.status(job.project_id, "tts")
            if not control["active"]:
                generation_control.reserve(job.project_id, "tts", job_id)
            elif control["operation_id"] != job_id:
                raise generation_control.GenerationAlreadyRunning("音频任务无法取得自己的执行占用")
            generation_control.checkpoint(job.project_id, "tts")
            payload = job.get_payload() or {}
            account_context_token = set_current_account_id(
                str(payload.get("account_id") or "default")
            )
            project = (
                db.query(Project).filter(
                    Project.id == job.project_id,
                    Project.account_id == get_current_account_id(),
                ).first()
            )
            if not project:
                job.status = "failed"
                job.stage = "failed"
                job.error = "项目不存在，无法继续合成"
                job.finished_at = datetime.now()
                db.commit()
                return
            job.status = "running"
            job.stage = "synthesizing"
            job.progress = 10
            job.started_at = datetime.now()
            db.commit()

            only_slide_id = str(payload.get("slide_id") or "").strip() or None
            force = payload.get("force") is True
            synthesize = self.dependencies.synthesize
            try:
                signature = inspect.signature(synthesize)
                parameters = signature.parameters
                supports_options = any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                ) or {"only_slide_id", "force"}.issubset(parameters)
            except (TypeError, ValueError):
                supports_options = False
            if supports_options:
                result = synthesize(
                    job.project_id,
                    db,
                    only_slide_id=only_slide_id,
                    force=force,
                )
            elif only_slide_id or force:
                raise TypeError("Configured TTS synthesizer does not support scoped generation")
            else:
                # Keep existing injected two-argument adapters compatible for
                # ordinary incremental batch jobs.
                result = synthesize(job.project_id, db)
            summary = {
                "generated": len(result.get("generated") or []),
                "skipped": len(result.get("skipped") or []),
                "failed_ids": [
                    item.get("slide_id")
                    for item in (result.get("failed") or [])
                    if isinstance(item, dict) and item.get("slide_id")
                ],
                "message": result.get("message") or "",
            }
            job.payload_json = json.dumps(
                {"result": summary}, ensure_ascii=False
            )
            if result.get('cancelled'):
                job.status = 'cancelled'
                job.stage = 'cancelled'
                job.error = None
            elif result.get("success"):
                job.status = "completed"
                job.stage = "completed"
                job.progress = 100
            else:
                job.status = "failed"
                job.stage = "failed"
                job.error = summary["message"] or "音频生成未完成，请重试。"
            job.finished_at = datetime.now()
            db.commit()
        except generation_control.GenerationStopped:
            db.rollback()
            job = db.query(LocalJob).filter(LocalJob.id == job_id).first()
            if job:
                job.status = 'cancelled'
                job.stage = 'cancelled'
                job.error = None
                job.finished_at = datetime.now()
                db.commit()
        except Exception as exc:
            logger.exception("Async TTS synthesis failed for job %s", job_id)
            try:
                db.rollback()
                stale = (
                    db.query(LocalJob)
                    .filter(
                        LocalJob.id == job_id,
                        LocalJob.job_type == TTS_JOB_TYPE,
                    )
                    .first()
                )
                if stale:
                    stale.status = "failed"
                    stale.stage = "failed"
                    stale.error = str(exc)[:2000] or "合成过程发生异常"
                    stale.finished_at = datetime.now()
                    db.commit()
            except Exception:
                logger.exception("Failed to persist TTS job failure state")
        finally:
            if control_project_id:
                generation_control.finish(control_project_id, 'tts', job_id)
            db.close()
            if account_context_token is not None:
                reset_current_account_id(account_context_token)


_SERVICE: TtsAsyncService | None = None
_SERVICE_LOCK = threading.Lock()


def configure_tts_async_service(
    dependencies: TtsAsyncDependencies,
    *,
    recover_jobs: bool = True,
) -> TtsAsyncService:
    global _SERVICE
    service = TtsAsyncService(dependencies)
    with _SERVICE_LOCK:
        _SERVICE = service
    if recover_jobs:
        service.recover_jobs()
    return service


def get_tts_async_service() -> TtsAsyncService:
    if _SERVICE is None:
        raise RuntimeError("TTS async service has not been configured")
    return _SERVICE
