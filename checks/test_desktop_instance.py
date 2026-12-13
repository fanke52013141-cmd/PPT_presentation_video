"""Exercise the actual launcher with disposable storage and loopback only."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener

import pytest

from scripts.check_isolation import isolated_subprocess_env
from studio_instance import StudioAlreadyRunning, StudioLease, StudioPaths, active_registration, request_stop


ROOT = Path(__file__).resolve().parents[1]


def _paths(root: Path, database: str = "projects.db", runs: str = "runs", data: str = "data") -> StudioPaths:
    return StudioPaths(ROOT, root / database, root / runs, root / data)


def _env(paths: StudioPaths) -> dict[str, str]:
    env = isolated_subprocess_env(dict(os.environ), paths.data.parent)
    return {**env, "PPT_STUDIO_DB_PATH": str(paths.database),
            "PPT_STUDIO_RUNS_DIR": str(paths.runs),
            "PPT_STUDIO_DATA_DIR": str(paths.data)}


def _command(paths, *args, port=18817):
    return subprocess.run(
        [sys.executable, *args], cwd=ROOT,
        env={**_env(paths), "PPT_STUDIO_PORT": str(port)},
        capture_output=True, text=True, timeout=50, check=False,
    )


def test_import_does_not_create_or_migrate_database_and_paths(tmp_path):
    paths = _paths(tmp_path)
    imported = _command(paths, "-c", "import server; assert server.app is not None")
    assert imported.returncode == 0, imported.stderr
    assert not paths.database.exists()
    assert not paths.runs.exists()
    assert not paths.data.exists()
    assert not (tmp_path / "agent_rate_limit.db").exists()


def test_legacy_and_current_launchers_refuse_shared_database_before_recovery(tmp_path):
    paths = _paths(tmp_path)
    with sqlite3.connect(paths.database) as conn:
        conn.execute("CREATE TABLE fake_jobs (state TEXT)")
        conn.executemany("INSERT INTO fake_jobs VALUES (?)", [("running",), ("queued",)])
    before = paths.database.read_bytes()
    with StudioLease(paths):
        for entry in ("start_server.py", "server.py"):
            other = _paths(tmp_path, runs="other-runs", data="other-data")
            result = _command(other, entry)
            assert result.returncode != 0
            assert "单实例" in result.stderr, result.stderr
    assert paths.database.read_bytes() == before
    assert not (tmp_path / "other-runs").exists()
    assert not (tmp_path / "other-data").exists()


def test_separate_installation_stop_and_stale_pid_cannot_request_shutdown(tmp_path):
    paths = _paths(tmp_path)
    other = _paths(tmp_path, database="other.db", runs="other-runs", data="other-data")
    duplicate_runs = _paths(tmp_path, database="third.db", data="third-data")
    with StudioLease(paths) as first, StudioLease(other) as second:
        first.publish("http://127.0.0.1:8800", ready=True)
        second.publish("http://127.0.0.1:8801", ready=True)
        with pytest.raises(StudioAlreadyRunning):
            with StudioLease(duplicate_runs):
                pytest.fail("two instances must not share the run root")
        assert active_registration(paths)["url"].endswith(":8800")
        assert request_stop(paths)
        assert first.stop_requested() and not second.stop_requested()
        stale = json.loads(paths.registration.read_text(encoding="utf-8"))
    assert not request_stop(paths)
    stale["pid"] = os.getpid()  # simulate PID reuse: this test process is alive
    paths.registration.write_text(json.dumps(stale), encoding="utf-8")
    assert not request_stop(paths)
    with StudioLease(paths) as successor:
        successor.publish("http://127.0.0.1:8802", ready=True)
        assert not successor.stop_requested()
        assert request_stop(paths)
        assert successor.stop_requested()


def test_public_launcher_serves_and_stops_on_actual_port(tmp_path):
    paths = _paths(tmp_path)
    with closing(socket.socket()) as socket_probe:
        socket_probe.bind(("127.0.0.1", 0))
        port = socket_probe.getsockname()[1]
    log = tmp_path / "desktop.log"
    with log.open("w", encoding="utf-8") as handle:
        child = subprocess.Popen(
            [sys.executable, "start_server.py"], cwd=ROOT,
            env={**_env(paths), "PPT_STUDIO_PORT": str(port)},
            stdout=handle, stderr=subprocess.STDOUT,
        )
        try:
            end = time.monotonic() + 35
            while time.monotonic() < end:
                registration = active_registration(paths)
                if registration and registration.get("ready"):
                    break
                if child.poll() is not None:
                    pytest.fail(log.read_text(encoding="utf-8"))
                time.sleep(0.1)
            else:
                pytest.fail(log.read_text(encoding="utf-8"))
            url = f"http://127.0.0.1:{port}"
            assert registration["url"] == url
            with build_opener(ProxyHandler({})).open(url + "/", timeout=4) as response:
                assert response.status == 200
                assert b"PPT" in response.read(8000)
            assert paths.database.is_file()
            duplicate = _command(paths, "server.py", port=port + 1 if port < 65535 else port - 1)
            assert duplicate.returncode == 0 and url in duplicate.stdout, duplicate.stderr
            stopped = _command(paths, "start_server.py", "--stop")
            assert stopped.returncode == 0, stopped.stderr
            assert child.wait(timeout=15) == 0, log.read_text(encoding="utf-8")
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)
    assert active_registration(paths) is None
    with StudioLease(paths):
        assert paths.database.is_file()
