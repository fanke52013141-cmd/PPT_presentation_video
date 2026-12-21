# -*- coding: utf-8 -*-
"""主系统 → 数字人推理服务 的 HTTP 客户端。

数字人服务（digital_human_service.py）默认运行在 http://127.0.0.1:9001，
地址可用环境变量 PPT_DIGITAL_HUMAN_SERVICE_URL 覆盖。

所有 HTTP 调用均使用 trust_env=False 的持久 httpx.Client，确保
127.0.0.1 / localhost 请求不受系统代理或 HTTP_PROXY / HTTPS_PROXY 等环境变量
干扰 —— 否则当代理（如 Clash Verge）在线时，localhost 请求会被错误地
转发给代理，导致 502 Bad Gateway。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger("PPTStudio.DigitalHumanClient")

DEFAULT_SERVICE_URL = os.environ.get(
    "PPT_DIGITAL_HUMAN_SERVICE_URL", "http://127.0.0.1:9001"
)


class DigitalHumanUnavailable(RuntimeError):
    """数字人服务不可用（未启动 / 模型未部署）。"""


class DigitalHumanSubmissionRejected(RuntimeError):
    """An explicit upstream 4xx response; the job was not accepted."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


class DigitalHumanClient:
    def __init__(self, base_url: str | None = None, timeout: float = 15.0):
        self.base_url = (base_url or DEFAULT_SERVICE_URL).rstrip("/")
        self._timeout = timeout
        # trust_env=False — 永不继承系统/环境代理，保证 localhost 直连。
        self._client = httpx.Client(trust_env=False)

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/digital-human{path}"

    def health(self) -> Dict[str, Any]:
        try:
            resp = self._client.get(self._url("/health"), timeout=self._timeout)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise DigitalHumanUnavailable(
                f"数字人服务不可用（{self.base_url}）：{exc}"
            ) from exc

    def model_ready(self) -> bool:
        try:
            return bool(self.health().get("model_ready"))
        except DigitalHumanUnavailable:
            return False

    def upload_avatar(self, name: str, file_path: str | Path) -> Dict[str, Any]:
        with open(file_path, "rb") as f:
            resp = self._client.post(
                self._url("/avatars"),
                files={"file": (Path(file_path).name, f)},
                data={"name": name},
                timeout=300.0,
            )
        resp.raise_for_status()
        return resp.json()

    def list_avatars(self) -> list[Dict[str, Any]]:
        resp = self._client.get(self._url("/avatars"), timeout=self._timeout)
        resp.raise_for_status()
        data = resp.json()
        return data.get("avatars", [])

    def create_job(
        self,
        avatar_id: str = "",
        audio_path: str | Path = "",
        slide_id: str = "slide_000",
        sync_mode: str = "accurate",
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """提交推理任务。

        可以传分散参数，也可以通过 payload 关键字传完整字典（含 ComfyUI 字段）。
        """
        if payload is not None:
            body = payload
        else:
            body = {
                "avatar_id": avatar_id,
                "audio_path": str(audio_path),
                "slide_id": slide_id,
                "sync_mode": sync_mode,
            }
        resp = self._client.post(
            self._url("/jobs"),
            json=body,
            timeout=self._timeout,
        )
        if resp.status_code >= 400:
            try:
                payload = resp.json()
            except ValueError:
                payload = {}
            detail = payload.get("detail") if isinstance(payload, dict) else None
            message = str(detail or f"数字人服务返回 HTTP {resp.status_code}")
            if 400 <= resp.status_code < 500:
                raise DigitalHumanSubmissionRejected(resp.status_code, message)
            raise DigitalHumanUnavailable(message)
        resp.raise_for_status()
        return resp.json()

    def get_job(self, job_id: str) -> Dict[str, Any]:
        resp = self._client.get(self._url(f"/jobs/{job_id}"), timeout=self._timeout)
        resp.raise_for_status()
        return resp.json()

    def download_result(self, job_id: str, dest: str | Path) -> Path:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._client.stream("GET", self._url(f"/jobs/{job_id}/result"), timeout=300.0) as resp:
            resp.raise_for_status()
            with dest.open("wb") as target:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    target.write(chunk)
        return dest

    def download_alpha(self, job_id: str, dest: str | Path) -> bool:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._client.stream("GET", self._url(f"/jobs/{job_id}/alpha"), timeout=300.0) as resp:
            if resp.status_code == 404:
                return False
            resp.raise_for_status()
            with dest.open("wb") as target:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    target.write(chunk)
        return True

    def composite(
        self,
        *,
        digi_video: str | Path,
        base_video: str | Path | None,
        output: str | Path,
        circle: Dict[str, Any],
        position: Optional[Dict[str, Any]] = None,
        border: Optional[Dict[str, Any]] = None,
        video: Optional[Dict[str, Any]] = None,
        shape: str = "circle",
        start_sec: float = 0,
        short_video_policy: str = "reject",
        matting_mode: Optional[str] = None,
        matting_color: Optional[str] = None,
        matting_similarity: Optional[float] = None,
        matting_blend: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "digi_video": str(digi_video),
            "output": str(output),
            "circle": circle,
            "shape": shape,
            "start_sec": start_sec,
            "short_video_policy": short_video_policy,
        }
        if base_video:
            payload["base_video"] = str(base_video)
        if position:
            payload["position"] = position
        if border:
            payload["border"] = border
        if video:
            payload["video"] = video
        if matting_mode is not None:
            payload["matting_mode"] = matting_mode
        if matting_color is not None:
            payload["matting_color"] = matting_color
        if matting_similarity is not None:
            payload["matting_similarity"] = matting_similarity
        if matting_blend is not None:
            payload["matting_blend"] = matting_blend
        resp = self._client.post(
            self._url("/composite"), json=payload, timeout=900.0
        )
        resp.raise_for_status()
        return resp.json()


_default_client: Optional[DigitalHumanClient] = None


def get_digital_human_client() -> DigitalHumanClient:
    global _default_client
    if _default_client is None:
        _default_client = DigitalHumanClient()
    return _default_client
