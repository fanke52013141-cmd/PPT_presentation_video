"""Fail closed before checks import storage or recover application tasks."""

from __future__ import annotations

import ipaddress
import os
from contextlib import contextmanager
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory

_PATHS = {
    "PPT_STUDIO_DB_PATH": "projects.db",
    "PPT_STUDIO_RUNS_DIR": "runs",
    "PPT_STUDIO_DATA_DIR": "data",
    "PPT_DIGITAL_HUMAN_DATA_DIR": "data/digital_human",
    "PPT_STUDIO_AGENT_RATE_LIMIT_DB_PATH": "agent_rate_limit.db",
    "PPT_STUDIO_LOGS_DIR": "logs",
}

# Never inherit credentials, vendor endpoints, or machine-specific runtime
# paths from a user's local deployment. Keep OS/tool and pytest settings.
_PROVIDER_PREFIXES = (
    "PPT_STUDIO_", "PPT_DIGITAL_HUMAN_", "PPT_ANNOTATION_", "PPT_PORTRAIT_",
    "PPT_AGENT_", "PPT_APP_", "PPT_COMFYUI_", "OPENAI_", "AZURE_OPENAI_", "MINIMAX_",
    "TENCENTCLOUD_", "VOLCENGINE_", "ANTHROPIC_", "GEMINI_", "GOOGLE_APPLICATION_CREDENTIALS",
)


def isolated_subprocess_env(base: dict[str, str], root: Path) -> dict[str, str]:
    """Build a disposable environment; never trust pre-set data paths."""
    overrides = {key: str(root / suffix) for key, suffix in _PATHS.items()}
    allowed = {"PPT_STUDIO_MASK_SETTINGS_SECRETS", "PPT_STUDIO_TEST_BROWSER"}
    return {
        **{key: value for key, value in base.items()
           if key in allowed or not key.startswith(_PROVIDER_PREFIXES)},
        **overrides,
        # Some native libraries create optional caches without using Python
        # sockets or repository_paths; keep those files in the disposable root.
        "XDG_CACHE_HOME": str(root / "cache"),
    }


def _is_local_host(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="replace")
    if host in ("localhost", "ip6-localhost", None):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


def _offline_check_hook(event: str, args: tuple) -> None:
    """Mock/in-process HTTP and local listeners work; provider egress does not."""
    if event in ("socket.connect", "socket.sendto"):
        sock, address = args
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_local_host(address[0]):
            raise PermissionError("Offline checks disallow non-loopback connections; mock the provider")
    elif event in ("socket.getaddrinfo", "socket.gethostbyname") and not _is_local_host(args[0]):
        raise PermissionError("Offline checks disallow non-loopback DNS; mock the provider")


def isolate_test_process() -> TemporaryDirectory:
    """Set test-only paths before application imports, even for direct pytest."""
    imported = {"database", "repository_paths", "server"} & sys.modules.keys()
    if imported:
        raise RuntimeError(f"Run checks in a fresh process; storage modules already loaded: {sorted(imported)}")
    directory = TemporaryDirectory(prefix="pptstudio-tests-", ignore_cleanup_errors=True)
    env = isolated_subprocess_env(dict(os.environ), Path(directory.name))
    for key in os.environ.keys() - env.keys():
        del os.environ[key]
    os.environ.update(env)
    sys.addaudithook(_offline_check_hook)
    try:
        from onnxruntime import disable_telemetry_events
    except (ImportError, OSError):
        pass  # The local layout backend is an optional dependency.
    else:
        disable_telemetry_events()
    return directory


@contextmanager
def standalone_test_process():
    """Direct script entrypoint with its own paths and provider guard."""
    with isolate_test_process():
        yield
