"""Initialize a fresh application database before any test is collected."""

from __future__ import annotations

import pytest

from scripts.check_isolation import isolate_test_process

# Always allocate fresh paths, even if a caller points every variable at
# another running installation. Keep the directory alive for the session.
_TEMP_DIRECTORY = isolate_test_process()

import database  # noqa: E402
from global_image_style_service import ensure_active_image_style_storage  # noqa: E402

database.init_db()
ensure_active_image_style_storage()


@pytest.fixture(autouse=True)
def isolated_generation_controls():
    # Tests emulate separate application lifetimes and frequently leave
    # mocked executors queued. Keep process-local stop signals isolated.
    import generation_control

    with generation_control._lock:
        generation_control._active.clear()
    yield
    with generation_control._lock:
        generation_control._active.clear()
