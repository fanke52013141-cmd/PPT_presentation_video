"""OS-backed application ownership and cooperative local shutdown."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
import hmac
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import re
import secrets

from repository_paths import DATA_DIR, REPO_ROOT, RUNS_DIR


class StudioAlreadyRunning(RuntimeError):
    """At least one configured writable resource already has a live owner."""


def _canonical(path: str | Path) -> Path:
    return Path(os.path.normcase(str(Path(path).resolve())))


@dataclass(frozen=True)
class StudioPaths:
    repo: Path
    database: Path
    runs: Path
    data: Path

    @classmethod
    def from_environment(cls) -> "StudioPaths":
        # Resolve current environment, also for launcher/stop without loading ORM.
        repo = _canonical(REPO_ROOT)
        data = _canonical(os.environ.get("PPT_STUDIO_DATA_DIR") or DATA_DIR)
        return cls(
            repo,
            _canonical(os.environ.get("PPT_STUDIO_DB_PATH") or data / "projects.db"),
            _canonical(os.environ.get("PPT_STUDIO_RUNS_DIR") or RUNS_DIR),
            data,
        )

    @property
    def lock_files(self) -> tuple[Path, ...]:
        writable = (self.database, self.runs, self.data)
        return tuple(sorted({
            path.with_name(f".{path.name}.ppt-studio.lock") for path in writable
        }, key=str))

    @property
    def registration(self) -> Path:
        return self.database.with_name(f".{self.database.name}.ppt-studio.json")

    @property
    def identity(self) -> dict[str, str]:
        return {key: str(getattr(self, key)) for key in ("repo", "database", "runs", "data")}

    def request_file(self, token: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("invalid instance token")
        return self.registration.with_name(f"{self.registration.name}.{token}.stop")


@contextmanager
def _lock_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Do not unlink a lockfile. A blocked process could still hold the old
    # inode/handle and otherwise a new process could lock a different file.
    with path.open("a+b") as file:
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise StudioAlreadyRunning(f"PPT Studio 单实例：运行数据正在使用（{path.name}）。") from exc
            raise
        yield


def _write_private_json(path: Path, record: dict) -> None:
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            json.dump(record, file)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_registration(paths: StudioPaths) -> dict | None:
    try:
        record = json.loads(paths.registration.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("storage") != paths.identity:
        return None
    token = record.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        return None
    try:
        url = urlsplit(record.get("url", ""))
        if url.scheme != "http" or not url.hostname or not url.port or url.username:
            return None
    except (TypeError, ValueError):
        return None
    return record


class StudioLease:
    def __init__(self, paths: StudioPaths) -> None:
        self.paths = paths
        self.token = secrets.token_hex(16)
        self._locks = ExitStack()
        self._published = False

    def __enter__(self) -> "StudioLease":
        with ExitStack() as acquired:
            for path in self.paths.lock_files:
                acquired.enter_context(_lock_file(path))
            self._locks = acquired.pop_all()
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def publish(self, url: str, *, ready: bool) -> None:
        _write_private_json(self.paths.registration, {
            "token": self.token,
            "storage": self.paths.identity,
            "url": url,
            "pid": os.getpid(),
            "ready": ready,
        })
        self._published = True

    def stop_requested(self) -> bool:
        request = self.paths.request_file(self.token)
        try:
            value = json.loads(request.read_text(encoding="ascii"))
            token = value.get("token") if isinstance(value, dict) else None
            return isinstance(token, str) and hmac.compare_digest(token, self.token)
        except (OSError, ValueError):
            return False

    def close(self) -> None:
        try:
            if self._published:
                current = _read_registration(self.paths)
                if current and hmac.compare_digest(current["token"], self.token):
                    self.paths.registration.unlink(missing_ok=True)
                self.paths.request_file(self.token).unlink(missing_ok=True)
                self._published = False
        finally:
            self._locks.close()


def active_registration(paths: StudioPaths) -> dict | None:
    record = _read_registration(paths)
    if not record:
        return None
    # A leftover registration after a crash is not an owner. Importantly,
    # nothing looks up or signals the PID, so PID reuse cannot stop a stranger.
    try:
        with _lock_file(paths.database.with_name(f".{paths.database.name}.ppt-studio.lock")):
            return None
    except StudioAlreadyRunning:
        return record


def request_stop(paths: StudioPaths) -> bool:
    record = active_registration(paths)
    if not record:
        return False
    token = record["token"]
    _write_private_json(paths.request_file(token), {"token": token})
    return True
