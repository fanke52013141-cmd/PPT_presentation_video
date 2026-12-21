"""Process-local persistent JSON-lines GPU worker manager with idle auto-unload.

Keeps heavy lip-sync models (LatentSync 1.6 / MuseTalk 1.5) resident in GPU VRAM
across slides and consecutive jobs, eliminating per-page 5 GB cold starts while
still releasing VRAM automatically after an idle period or service shutdown.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("PPTStudio.DigitalHumanWorkerPool")

DEFAULT_IDLE_TIMEOUT_SEC = 300.0
DEFAULT_STARTUP_TIMEOUT_SEC = 180.0


class WorkerProtocolError(RuntimeError):
    """Raised when a persistent worker fails to start, crashes, or times out."""


def persistent_worker_enabled(override: Optional[bool] = None) -> bool:
    if override is not None:
        return bool(override)
    raw = os.environ.get("PPT_DIGITAL_HUMAN_PERSISTENT_WORKER", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _idle_timeout_sec() -> float:
    raw = os.environ.get("PPT_DIGITAL_HUMAN_WORKER_IDLE_SEC", str(DEFAULT_IDLE_TIMEOUT_SEC)).strip()
    try:
        value = float(raw)
        return max(5.0, value)
    except ValueError:
        return DEFAULT_IDLE_TIMEOUT_SEC


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


class PersistentJsonlWorker:
    """One resident subprocess communicating via single-line JSON over stdin/stdout."""

    def __init__(
        self,
        *,
        name: str,
        command: list[str],
        cwd: Optional[str | Path] = None,
        env: Optional[dict[str, str]] = None,
        startup_timeout_sec: float = DEFAULT_STARTUP_TIMEOUT_SEC,
        idle_timeout_sec: Optional[float] = None,
    ) -> None:
        self.name = name
        self.command = list(command)
        self.cwd = str(cwd) if cwd is not None else None
        self.env = dict(env) if env is not None else None
        self.startup_timeout_sec = float(startup_timeout_sec)
        self.idle_timeout_sec = (
            float(idle_timeout_sec) if idle_timeout_sec is not None else _idle_timeout_sec()
        )
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._stdout_queue: queue.Queue[Optional[str]] = queue.Queue()
        self._stderr_tail: list[str] = []
        self._idle_timer: Optional[threading.Timer] = None
        self._pid: Optional[int] = None

    @property
    def pid(self) -> Optional[int]:
        with self._lock:
            return self._pid if self._proc and self._proc.poll() is None else None

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self.idle_timeout_sec <= 0:
            return
        timer = threading.Timer(self.idle_timeout_sec, self._on_idle_timeout)
        timer.daemon = True
        timer.start()
        self._idle_timer = timer

    def _on_idle_timeout(self) -> None:
        logger.info("[%s] idle timeout reached; releasing worker VRAM", self.name)
        self.shutdown()

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._cleanup_locked()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._stdout_queue = queue.Queue()
        self._stderr_tail = []
        proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        self._proc = proc
        self._pid = proc.pid

        def _pump_stdout(stream, q: queue.Queue[Optional[str]]) -> None:
            try:
                for line in stream:
                    q.put(line)
            finally:
                q.put(None)

        def _pump_stderr(stream, tail: list[str]) -> None:
            try:
                for line in stream:
                    text = line.rstrip("\r\n")
                    if text:
                        tail.append(text)
                        if len(tail) > 80:
                            del tail[: len(tail) - 80]
            except Exception:
                pass

        threading.Thread(target=_pump_stdout, args=(proc.stdout, self._stdout_queue), daemon=True).start()
        threading.Thread(target=_pump_stderr, args=(proc.stderr, self._stderr_tail), daemon=True).start()

        reply = self._read_message_locked(self.startup_timeout_sec, expected_label="启动")
        if reply.get("event") != "ready":
            detail = reply.get("error") or str(reply)
            self._cleanup_locked()
            raise WorkerProtocolError(f"{self.name} 常驻进程启动失败：{detail}")
        reported_pid = reply.get("pid")
        if isinstance(reported_pid, int) and reported_pid > 0:
            self._pid = reported_pid
        logger.info("[%s] persistent worker ready (pid=%s)", self.name, self._pid)

    def _read_message_locked(self, timeout_sec: float, *, expected_label: str) -> dict[str, Any]:
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tail = "\n".join(self._stderr_tail[-12:])
                self._cleanup_locked()
                raise WorkerProtocolError(f"{self.name} {expected_label}超时（{int(timeout_sec)}s）\n{tail}")
            try:
                raw = self._stdout_queue.get(timeout=min(1.0, remaining))
            except queue.Empty:
                if self._proc is not None and self._proc.poll() is not None:
                    tail = "\n".join(self._stderr_tail[-12:])
                    code = self._proc.returncode
                    self._cleanup_locked()
                    raise WorkerProtocolError(f"{self.name} 异常退出（code={code}）\n{tail}")
                continue
            if raw is None:
                tail = "\n".join(self._stderr_tail[-12:])
                self._cleanup_locked()
                raise WorkerProtocolError(f"{self.name} 管道提前关闭\n{tail}")
            line = raw.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                # Ignore stray non-JSON prints that slipped past stdout redirection.
                self._stderr_tail.append(f"[stdout] {line}")
                continue
            if isinstance(parsed, dict):
                return parsed

    def call(self, payload: dict[str, Any], *, timeout_sec: float = 3600.0) -> dict[str, Any]:
        with self._lock:
            self._cancel_idle_timer_locked()
            try:
                self._start_locked()
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
                reply = self._read_message_locked(timeout_sec, expected_label="推理")
            except WorkerProtocolError:
                raise
            except Exception as exc:
                self._cleanup_locked()
                raise WorkerProtocolError(f"{self.name} 通信失败：{exc}") from exc
            finally:
                if self._proc is not None and self._proc.poll() is None:
                    self._schedule_idle_timer_locked()
            if not reply.get("ok"):
                raise ValueError(f"{self.name} 推理失败：{reply.get('error') or '未知错误'}")
            return reply

    def _cleanup_locked(self) -> None:
        self._cancel_idle_timer_locked()
        proc = self._proc
        self._proc = None
        self._pid = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write('{"cmd":"shutdown"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=3)
                except Exception:
                    pass
            _kill_process_tree(proc)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def shutdown(self) -> None:
        with self._lock:
            self._cleanup_locked()


_registry_lock = threading.Lock()
_workers: dict[tuple[Any, ...], PersistentJsonlWorker] = {}


def get_or_create_worker(
    key: tuple[Any, ...],
    *,
    name: str,
    command: list[str],
    cwd: Optional[str | Path] = None,
    env: Optional[dict[str, str]] = None,
    startup_timeout_sec: float = DEFAULT_STARTUP_TIMEOUT_SEC,
    idle_timeout_sec: Optional[float] = None,
) -> PersistentJsonlWorker:
    """Keep at most one active resident GPU worker at a time to protect 16 GB VRAM."""
    with _registry_lock:
        existing = _workers.get(key)
        if existing is not None:
            return existing
        # Evict any other resident GPU worker before loading a different model/config.
        for other_key, other_worker in list(_workers.items()):
            if other_key != key:
                other_worker.shutdown()
                _workers.pop(other_key, None)
        worker = PersistentJsonlWorker(
            name=name,
            command=command,
            cwd=cwd,
            env=env,
            startup_timeout_sec=startup_timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
        )
        _workers[key] = worker
        return worker


def shutdown_all_workers() -> None:
    with _registry_lock:
        workers = list(_workers.values())
        _workers.clear()
    for worker in workers:
        try:
            worker.shutdown()
        except Exception:
            logger.debug("worker shutdown ignored", exc_info=True)
