"""A local project lifecycle lock shared by task start and project deletion."""

from contextlib import contextmanager
from functools import wraps
import inspect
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


# Synchronous article and narration requests have no LocalJob/stop record.
# Share their occupied state with package binding, not a lock held over I/O.
_active_operations: dict[str, int] = {}


def has_project_operation(project_id: str) -> bool:
    with _registry_lock:
        return bool(_active_operations.get(project_id))


def track_project_operation(function):
    signature = inspect.signature(function)
    first = next(iter(signature.parameters))

    @wraps(function)
    def tracked(*args, **kwargs):
        subject = signature.bind(*args, **kwargs).arguments[first]
        project_id = str(getattr(subject, "id", subject))
        with project_execution_guard(project_id), _registry_lock:
            _active_operations[project_id] = _active_operations.get(project_id, 0) + 1
        try:
            return function(*args, **kwargs)
        finally:
            with _registry_lock:
                _active_operations[project_id] -= 1
                if not _active_operations[project_id]:
                    del _active_operations[project_id]
    return tracked
