"""TTS provider configuration, secret transport, and retry runtime."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import logging
import os
import subprocess
import sys
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional

from runtime_support import decode_process_output, run_subprocess_killable
import generation_governor
from generation_governor import RESOURCE_TTS


logger = logging.getLogger("PPTStudio.TTSProvider")
TTS_API_KEY_ENV = "PPT_STUDIO_TTS_API_KEY"
TTS_SECRET_KEY_ENV = "PPT_STUDIO_TTS_SECRET_KEY"
MINIMAX_ASYNC_ENDPOINT_MARKER = "t2a_async_v2"


def is_minimax_async_endpoint(endpoint: Any) -> bool:
    """判断 MiniMax 端点是否为**异步**合成端点。

    这个区别直接决定每页的上游请求数：
    - 异步（``t2a_async_v2``）：上传文本 + 提交任务 + 轮询 + 取回音频 = 4 次起；
    - 同步（``t2a_v2``）：一次请求直接返回音频 = 1 次。

    额度是网关全局的（默认 10 请求/分钟），所以两种端点的页吞吐相差约 4 倍。
    判定逻辑必须与 ``scripts/minimax_tts.py:203-204`` 保持一致。
    """
    path = urllib.parse.urlparse(str(endpoint or "").strip()).path
    return MINIMAX_ASYNC_ENDPOINT_MARKER in path

# MiniMax 异步合成在服务端排队时，单个任务可能超过数分钟。轮询窗口要
# 明显长于普通请求超时，避免服务端仍在 Processing 时被本地误判为失败。
# 进程额外保留 90 秒，用于上传文本、下载音频和写入时间轴。
STEP7_TTS_TIMEOUT_SEC = 900
STEP7_TTS_PROCESS_TIMEOUT_SEC = STEP7_TTS_TIMEOUT_SEC + 90
STEP7_TTS_RETRY_ATTEMPTS = 3
STEP7_TTS_SERVER_ERROR_ATTEMPTS = 5
STEP7_TTS_RETRY_BASE_DELAY_SEC = 4
STEP7_TTS_SERVER_ERROR_MAX_DELAY_SEC = 60
STEP7_TTS_RATE_LIMIT_BASE_DELAY_SEC = 15
STEP7_TTS_RATE_LIMIT_MAX_DELAY_SEC = 90
_RATE_LIMIT_MARKERS = (
    "429",
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota exceeded",
)
_SERVER_ERROR_MARKERS = (
    "internal server error", "bad gateway", "service unavailable",
    "gateway timeout", "server error", "http 500", "http 502",
    "http 503", "http 504", "status 500", "status 502",
    "status 503", "status 504", "status_code=500", "status_code=502",
    "status_code=503", "status_code=504",
)

TTS_PROVIDER_ALIASES = {
    "doubao": "volcengine_seed",
    "volcengine": "volcengine_seed",
    "seed_audio": "volcengine_seed_audio",
    "seed-audio": "volcengine_seed_audio",
    "seed-audio-1.0": "volcengine_seed_audio",
    "aliyun": "aliyun_cosyvoice",
    "dashscope": "aliyun_cosyvoice",
    "cosyvoice": "aliyun_cosyvoice",
    "tencent": "tencent_tts",
    "comfyui": "comfyui_tts",
    "indextts": "comfyui_tts",
    "index_tts": "comfyui_tts",
    "index_tts_2.5": "comfyui_tts",
    "index tts 2.5": "comfyui_tts",
    "index tts-2.5": "comfyui_tts",
    "indextts2.5": "comfyui_tts",
    "indextts-2.5": "comfyui_tts",
    "index_tts2": "comfyui_tts",
}
TTS_PROVIDER_DEFAULTS = {
    "minimax": {
        "endpoint": "https://api.minimaxi.com/v1/t2a_async_v2",
        "model": "speech-2.8-hd",
        "voice_id": "Chinese (Mandarin)_Soft_Girl",
        "api_key_env": "MINIMAX_API_KEY",
    },
    "aliyun_cosyvoice": {
        "endpoint": "https://dashscope.aliyuncs.com/api/v1",
        "model": "cosyvoice-v3-flash",
        "voice_id": "longxiaochun",
        "api_key_env": "DASHSCOPE_API_KEY",
    },
    "tencent_tts": {
        "endpoint": "https://tts.tencentcloudapi.com",
        "model": "1",
        "voice_id": "101001",
        "api_key_env": "TENCENTCLOUD_SECRET_ID",
        "secret_key_env": "TENCENTCLOUD_SECRET_KEY",
        "region": "ap-guangzhou",
    },
    "volcengine_seed": {
        "endpoint": "https://openspeech.bytedance.com/api/v1/tts",
        "model": "seed-tts-1.1",
        "voice_id": "zh_female_qingxinnvsheng_mars_bigtts",
        "api_key_env": "VOLCENGINE_TTS_TOKEN",
    },
    "volcengine_seed_audio": {
        "endpoint": "https://openspeech.bytedance.com/api/v3/tts/create",
        "model": "seed-audio-1.0",
        "voice_id": "",
        "api_key_env": "VOLCENGINE_TTS_API_KEY",
    },
    "comfyui_tts": {
        "endpoint": "",
        "model": "IndexTTS-2",
        "voice_id": "",
        "api_key_env": "",
    },
}


@dataclass(frozen=True)
class TtsProviderDependencies:
    get_setting: Callable[..., Any]
    write_project_log: Callable[..., Any]
    # Keep the process boundary injectable: production uses the killable
    # runner while unit tests can deterministically model retries/timeouts.
    run_subprocess: Callable[..., subprocess.CompletedProcess] = (
        run_subprocess_killable
    )


_dependencies: TtsProviderDependencies | None = None


def configure_tts_provider_dependencies(
    dependencies: TtsProviderDependencies,
) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> TtsProviderDependencies:
    if _dependencies is None:
        raise RuntimeError(
            "TTS provider dependencies have not been configured"
        )
    return _dependencies


def normalize_tts_provider(provider: Optional[str]) -> str:
    value = str(provider or "minimax").strip().lower()
    normalized = TTS_PROVIDER_ALIASES.get(value)
    if normalized:
        return normalized
    # Settings exported by ComfyUI workflows often contain display labels
    # such as "IndexTTS-2.5". Treat harmless spacing/punctuation variants as
    # the same local provider without changing unrelated provider names.
    compact = value.replace(" ", "").replace("-", "_")
    if compact in {"indextts_2.5", "indextts2.5", "indextts_2", "indextts2"}:
        return "comfyui_tts"
    return value or "minimax"


def tts_provider_defaults(provider: str) -> Dict[str, str]:
    return TTS_PROVIDER_DEFAULTS.get(
        provider,
        TTS_PROVIDER_DEFAULTS["minimax"],
    )


def first_non_empty(*values: Optional[str]) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def configured_tts_api_key(
    provider: str,
    explicit: Optional[str] = None,
) -> str:
    defaults = tts_provider_defaults(provider)
    return first_non_empty(
        explicit,
        _deps().get_setting("tts_api_key"),
        os.environ.get(str(defaults.get("api_key_env") or "")),
        (
            os.environ.get("MINIMAX_API_KEY")
            if provider == "minimax"
            else ""
        ),
    )


def configured_tts_secret_key(
    provider: str,
    explicit: Optional[str] = None,
) -> str:
    defaults = tts_provider_defaults(provider)
    return first_non_empty(
        explicit,
        _deps().get_setting("tts_secret_key"),
        os.environ.get(
            str(defaults.get("secret_key_env") or "")
        ),
    )


def provider_tts_command(
    *,
    provider: str,
    text_file: str,
    out_audio: str,
    out_meta: str,
    out_srt: str,
    out_timeline: str,
    slide_id: str,
    endpoint: str,
    region: str,
    model: str,
    voice_id: str,
    clone_voice_id: str,
    provider_extra: str,
    speed: str,
    volume: str,
    pitch: str,
) -> List[str]:
    script = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "scripts",
            "generic_tts.py",
        )
    )
    command = [
        sys.executable,
        script,
        "--provider",
        provider,
        "--text-file",
        text_file,
        "--out-audio",
        out_audio,
        "--out-meta",
        out_meta,
        "--out-srt",
        out_srt,
        "--out-timeline",
        out_timeline,
        "--slide-id",
        slide_id,
        "--endpoint",
        endpoint,
        "--region",
        region,
        "--model",
        model,
        "--voice-id",
        voice_id,
        "--clone-voice-id",
        clone_voice_id,
        "--provider-extra",
        provider_extra,
        "--speed",
        speed,
        "--volume",
        volume,
        "--pitch",
        pitch,
        "--timeout",
        str(STEP7_TTS_TIMEOUT_SEC),
    ]
    if provider == "volcengine_seed_audio":
        command.extend(["--audio-format", "mp3", "--sample-rate", "48000"])
    return command


def provider_tts_environment(
    api_key: str,
    secret_key: str,
) -> Dict[str, str]:
    environment = os.environ.copy()
    environment[TTS_API_KEY_ENV] = str(api_key or "")
    environment[TTS_SECRET_KEY_ENV] = str(secret_key or "")
    # 子进程按 Windows 代码页（GBK）写管道，父进程按 UTF-8 解码会把中文
    # 报错变成乱码。只强制 stdio 编码，不影响子进程的文件读写行为。
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def _safe_process_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return decode_process_output(value)
    return str(value)


def _is_rate_limited(value: Any) -> bool:
    text = _safe_process_text(value).lower()
    return any(marker in text for marker in _RATE_LIMIT_MARKERS)


def _is_server_error(value: Any) -> bool:
    text = _safe_process_text(value).lower()
    return any(marker in text for marker in _SERVER_ERROR_MARKERS)


def _retry_delay_seconds(attempt: int, output: Any) -> int:
    """Use longer bounded backoff when the provider explicitly rate limits."""
    safe_attempt = max(1, int(attempt))
    if _is_rate_limited(output):
        return min(
            STEP7_TTS_RATE_LIMIT_BASE_DELAY_SEC * (2 ** (safe_attempt - 1)),
            STEP7_TTS_RATE_LIMIT_MAX_DELAY_SEC,
        )
    if _is_server_error(output):
        return min(
            STEP7_TTS_RETRY_BASE_DELAY_SEC * (2 ** (safe_attempt - 1)),
            STEP7_TTS_SERVER_ERROR_MAX_DELAY_SEC,
        )
    return STEP7_TTS_RETRY_BASE_DELAY_SEC * safe_attempt


def _redact_tts_process_output(value: Any, tts_env: Dict[str, str]) -> str:
    text = _safe_process_text(value)
    for name in (
        TTS_API_KEY_ENV,
        TTS_SECRET_KEY_ENV,
        "MINIMAX_API_KEY",
        "MINIMAX_TTS_API_KEY",
    ):
        secret = str(tts_env.get(name) or "")
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def run_tts_command_with_retries(
    project: Any,
    slide_id: str,
    tts_args: List[str],
    tts_env: Dict[str, str],
    *,
    reservation: Optional[Callable[[], Any]] = None,
    gateway_base_url: str = "",
) -> Dict[str, Any]:
    """执行一页语音合成，失败/限流时重试。

    ``reservation`` 是"上游额度租约"工厂（由 ``tts_service`` 注入
    ``generation_governor.job``）。**每一次尝试都会重新申请租约**，因为
    重试会重新上传文本、重新提交任务，同样消耗网关额度；旧实现只在
    任务开始时过闸一次，导致"上游限流时重试恰好放大请求量"。
    """
    last_result: Dict[str, Any] = {
        "ok": False,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "attempts": 0,
    }
    for attempt in range(1, STEP7_TTS_SERVER_ERROR_ATTEMPTS + 1):
        last_result["attempts"] = attempt
        try:
            lease = reservation() if reservation is not None else nullcontext()
            with lease:
                result = _deps().run_subprocess(
                    tts_args,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout_sec=STEP7_TTS_PROCESS_TIMEOUT_SEC,
                    env=tts_env,
                )
            last_result.update(
                {
                    "returncode": result.returncode,
                    "stdout": result.stdout.strip(),
                    "stderr": result.stderr.strip(),
                }
            )
        except (generation_governor.GovernorTimeout, generation_governor.GovernorCancelled):
            # 额度排队超时或用户取消直接上抛，不退化成重复重试。
            raise
        except Exception as exc:
            # run_subprocess_killable 内部已处理超时（returncode=124）并真正
            # 杀死进程树；此处仅兜底捕获意料之外的启动异常。
            logger.warning(
                "TTS subprocess launch failed: %s", type(exc).__name__
            )
            last_result.update(
                {
                    "returncode": 1,
                    "stdout": "",
                    "stderr": f"TTS subprocess failed to start: {exc}",
                }
            )

        if last_result["returncode"] == 0:
            generation_governor.get_generation_governor().note_success(
                RESOURCE_TTS,
                gateway_base_url,
            )
            last_result["ok"] = True
            return last_result

        # Do not persist process output before masking credentials.  Provider
        # failures are usually safe, but a proxy may echo an authorization
        # value in its diagnostic response.
        last_result["stdout"] = _redact_tts_process_output(
            last_result["stdout"], tts_env
        )
        last_result["stderr"] = _redact_tts_process_output(
            last_result["stderr"], tts_env
        )
        combined_output = f"{last_result['stderr']}\n{last_result['stdout']}"
        max_attempts = (
            STEP7_TTS_SERVER_ERROR_ATTEMPTS
            if (_is_server_error(combined_output) or _is_rate_limited(combined_output))
            else STEP7_TTS_RETRY_ATTEMPTS
        )
        _deps().write_project_log(
            project,
            "step7_slide_tts_attempt_failed",
            slide_id=slide_id,
            attempt=attempt,
            max_attempts=max_attempts,
            returncode=last_result["returncode"],
            stdout=last_result["stdout"],
            stderr=last_result["stderr"],
        )
        if attempt >= max_attempts:
            break
        if attempt < max_attempts:
            delay = _retry_delay_seconds(attempt, combined_output)
            if _is_rate_limited(combined_output):
                # 把上游限流反馈给全局治理器：减半该网关的并发上限（AIMD），
                # 并采用其中更保守的退避时长，避免各模块各退各的。
                governor_delay = generation_governor.get_generation_governor().record_rate_limit(
                    RESOURCE_TTS,
                    gateway_base_url,
                    error=RuntimeError(combined_output[:800]),
                    attempt=attempt - 1,
                )
                delay = max(delay, governor_delay)
            reason = "rate limit" if _is_rate_limited(combined_output) else "failure"
            logger.warning(
                "TTS %s for %s on attempt %s/%s; "
                "retrying in %ss",
                reason,
                slide_id,
                attempt,
                max_attempts,
                delay,
            )
            time.sleep(delay)
    return last_result
