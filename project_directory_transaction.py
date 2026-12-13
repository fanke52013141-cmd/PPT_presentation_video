"""Recoverable, same-volume filesystem changes for the project lifecycle."""

from __future__ import annotations

import logging
from pathlib import Path
import shutil

from project_storage import project_run_dir, safe_identifier

logger = logging.getLogger("PPTStudio.Projects")
_JOURNAL_NAME = ".project-transactions"


def _journal(runs_root: Path, kind: str) -> Path:
    root = runs_root.resolve()
    journal = root / _JOURNAL_NAME
    subdir = journal / kind
    if journal.is_symlink() or subdir.is_symlink():
        raise OSError("Project transaction journal cannot be a symlink")
    return subdir


def begin_creation(runs_root: Path, run_dir: Path) -> Path:
    """Write a marker before opening the final path to project writers."""
    if run_dir.exists() or run_dir.is_symlink():
        raise FileExistsError("Project run directory already exists")
    journal = _journal(runs_root, "creating")
    journal.mkdir(parents=True, exist_ok=True)
    marker = journal / run_dir.name
    marker.touch(exist_ok=False)
    return marker


def stage_deletion(runs_root: Path, run_dir: Path) -> Path:
    """Atomically detach the directory without losing its original content."""
    journal = _journal(runs_root, "deleting")
    journal.mkdir(parents=True, exist_ok=True)
    staged = journal / run_dir.name
    if staged.exists() or staged.is_symlink():
        raise FileExistsError("A prior deletion is pending recovery")
    run_dir.rename(staged)
    return staged


def restore_staged_directory(staged: Path, run_dir: Path) -> None:
    if staged.is_symlink() or run_dir.exists() or run_dir.is_symlink():
        raise OSError("Refusing to overwrite a project directory during recovery")
    staged.rename(run_dir)


def discard(path: Path) -> bool:
    """Best-effort physical cleanup; a failed cleanup remains recoverable."""
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
        return True
    except OSError:
        logger.warning("Project transaction cleanup for %s could not finish", path, exc_info=True)
        return False


def reconcile(runs_root: Path, project_exists) -> None:
    """Recover an interrupted commit, under the caller's database writer lock."""
    root = runs_root.resolve()
    for kind in ("creating", "deleting"):
        journal = _journal(root, kind)
        if not journal.is_dir():
            continue
        for entry in journal.iterdir():
            try:
                project_id = safe_identifier(entry.name, label="project_id")
                run_dir = project_run_dir(root, root / project_id, project_id)
                if entry.is_symlink():
                    continue
                exists = project_exists(project_id, run_dir)
                if kind == "creating":
                    if entry.is_file() and (exists or discard(run_dir)):
                        discard(entry)
                elif entry.is_dir():
                    if exists:
                        restore_staged_directory(entry, run_dir)
                    else:
                        discard(entry)
            except (OSError, ValueError):
                logger.warning("Project transaction %s requires manual recovery", entry, exc_info=True)
