"""Storage initialization and persisted recovery run only under an instance lease."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from studio_instance import StudioLease, StudioPaths


def run_configured_recovery(configure, dependencies, setting, workers_field):
    """Reconfigure worker limits with the migrated settings table ready."""
    from config_store import get_bounded_int_setting

    key, maximum = setting
    workers = get_bounded_int_setting(key, default=1, min_value=1, max_value=maximum)
    return configure(replace(dependencies, **{workers_field: workers}), recover_jobs=True)


def install_lifecycle(app, startup_steps) -> None:
    existing_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(active_app):
        paths = StudioPaths.from_environment()
        desktop_lease = getattr(active_app.state, "desktop_lease", None)
        # Desktop holds its OS handles until process shutdown, even while
        # generation threads finish. Plain ASGI still takes the same locks.
        context = nullcontext(desktop_lease) if desktop_lease is not None else StudioLease(paths)
        with context:
            Path(paths.data).mkdir(parents=True, exist_ok=True)
            Path(paths.runs).mkdir(parents=True, exist_ok=True)
            for step in startup_steps:
                step()
            # Preserve existing routers' startup/shutdown/lifespan hooks.
            async with existing_lifespan(active_app) as state:
                yield state

    app.router.lifespan_context = lifespan
