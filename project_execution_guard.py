"""A local project lifecycle lock shared by task start and project deletion."""

from contextlib import contextmanager
import threading

_registry_lock = threading.Lock()
_project_locks: dict[str, tuple[threading.RLock, int]] = {}


@contextmanager
def project_execution_guard(project_id: str):
    """Serialize start/claim/delete for the same project, without blocking others."""
    with _registry_lock:
        lock, users = _project_locks.get(project_id, (threading.RLock(), 0))
        _project_locks[project_id] = (lock, users + 1)
    try:
        with lock:
            yield
    finally:
        with _registry_lock:
            _, users = _project_locks[project_id]
            if users == 1:
                del _project_locks[project_id]
            else:
                _project_locks[project_id] = (lock, users - 1)
