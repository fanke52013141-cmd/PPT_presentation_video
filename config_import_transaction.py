"""Compensate writes to files during a configuration import.

Database ownership is injected by the composition root and commits before the
file snapshots are discarded. Copies contain local data and stay inside a
private, disposable directory. Recovery from a process crash is not automatic.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import shutil
from tempfile import mkdtemp
from typing import Any, Callable

logger = logging.getLogger("PPTStudio.ConfigImport")


@dataclass(frozen=True)
class ImportDatabaseBindings:
    get_settings: Callable[[], dict[str, Any]]
    update_settings: Callable[[dict[str, str]], Any]
    upsert_account: Callable[..., Any]


class FileRollback:
    def __init__(self) -> None:
        self._temporary = Path(mkdtemp(prefix="ppt-config-import-"))
        self._saved: dict[Path, Path | None] = {}
        self._writes_started = False

    def __enter__(self) -> FileRollback:
        return self

    def capture(self, path: str | Path | None) -> None:
        if path is None:
            return
        candidate = Path(path).absolute()
        if candidate in self._saved or candidate.is_symlink():
            if candidate.is_symlink():
                raise OSError("Configuration import destination cannot be a symlink")
            return
        snapshot = self._temporary / str(len(self._saved))
        if candidate.is_dir():
            shutil.copytree(candidate, snapshot, symlinks=True)
        elif candidate.is_file():
            shutil.copy2(candidate, snapshot, follow_symlinks=False)
        else:
            snapshot = None
        self._saved[candidate] = snapshot

    def begin_writes(self) -> None:
        self._writes_started = True

    def __exit__(self, error_type, *_error) -> None:
        failures = []
        if error_type is not None and self._writes_started:
            for candidate, snapshot in reversed(self._saved.items()):
                try:
                    if candidate.is_symlink() or candidate.is_file():
                        candidate.unlink()
                    elif candidate.is_dir():
                        shutil.rmtree(candidate)
                    if snapshot is not None:
                        candidate.parent.mkdir(parents=True, exist_ok=True)
                        if snapshot.is_dir():
                            shutil.copytree(snapshot, candidate, symlinks=True)
                        else:
                            shutil.copy2(snapshot, candidate, follow_symlinks=False)
                except OSError as exc:
                    failures.append(exc)
                    logger.exception(
                        "Could not roll back configuration destination %s (snapshot: %s)",
                        candidate, snapshot,
                    )
        if failures:
            # Keep the private snapshots available if necessary for recovery.
            # The log records which file still requires manual intervention.
            raise RuntimeError("配置导入未完成，部分文件无法自动恢复") from failures[0]
        shutil.rmtree(self._temporary, ignore_errors=True)
