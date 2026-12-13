"""The check entrypoints may not touch the calling installation."""

from __future__ import annotations

import itertools
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from scripts.check_isolation import isolated_subprocess_env
from scripts import run_checks


ROOT = Path(__file__).resolve().parents[1]
PATH_FIELDS = (
    "PPT_STUDIO_DB_PATH", "PPT_STUDIO_RUNS_DIR", "PPT_STUDIO_DATA_DIR",
    "PPT_DIGITAL_HUMAN_DATA_DIR", "PPT_STUDIO_AGENT_RATE_LIMIT_DB_PATH",
    "PPT_STUDIO_LOGS_DIR",
)


@pytest.mark.parametrize("preset", tuple(itertools.product((False, True), repeat=3)))
def test_isolated_paths_replace_partial_and_complete_user_environment(tmp_path, preset):
    inherited = {
        name: str(tmp_path / "never-touch" / name) if present else ""
        for name, present in zip(PATH_FIELDS[:3], preset, strict=True)
    }
    inherited.update({
        "OPENAI_API_KEY": "synthetic",
        "PPT_AGENT_API_URL": "http://127.0.0.1:9999",
        "PPT_STUDIO_MASK_SETTINGS_SECRETS": "1",
    })
    actual = isolated_subprocess_env(inherited, tmp_path / "sandbox")
    for name in PATH_FIELDS:
        assert Path(actual[name]).is_relative_to(tmp_path / "sandbox")
    assert "OPENAI_API_KEY" not in actual
    assert "PPT_AGENT_API_URL" not in actual
    assert actual["PPT_STUDIO_MASK_SETTINGS_SECRETS"] == "1"
    assert not (tmp_path / "never-touch").exists()


def test_canonical_runner_allocates_distinct_disposable_child_environments(tmp_path, monkeypatch):
    delivered = []

    def capture(command, *, cwd, env, check):
        assert cwd == ROOT and check is True
        assert command == ["demo"]
        assert "MINIMAX_API_KEY" not in env
        parent = Path(env["PPT_STUDIO_DB_PATH"]).parent
        assert parent.is_dir()
        assert Path(env["PPT_STUDIO_DATA_DIR"]).parent == parent
        delivered.append(parent)

    monkeypatch.setattr(run_checks.subprocess, "run", capture)
    for _ in range(2):
        run_checks.run(["demo"], env={
            "PPT_STUDIO_DB_PATH": str(tmp_path / "unused.db"),
            "MINIMAX_API_KEY": "synthetic",
        })
    assert delivered[0] != delivered[1]
    assert all(not parent.exists() for parent in delivered)
    assert not (tmp_path / "unused.db").exists()


@pytest.mark.parametrize("command, success", [
    (["scripts/check_runtime_hotfixes.py"], "source safeguard self-check passed"),
    (["scripts/check_runtime_settings_mask.py"], "production settings mask self-check passed"),
    (["checks/test_generalized_settings.py"], "generalized settings checks passed"),
    (["-m", "pytest", "-q", "checks/test_ai_mask_benchmark_runner.py::test_importing_the_runner_stays_side_effect_free"], "1 passed"),
])
def test_real_check_entrypoints_leave_caller_paths_and_jobs_untouched(tmp_path, command, success):
    caller_db = tmp_path / "caller.db"
    with sqlite3.connect(caller_db) as conn:
        conn.execute("CREATE TABLE fake_jobs(state TEXT)")
        conn.executemany("INSERT INTO fake_jobs VALUES (?)", [("running",), ("queued",)])
    before = caller_db.read_bytes()
    env = {**dict(os.environ), **{
        name: str(caller_db if name == "PPT_STUDIO_DB_PATH" else tmp_path / name)
        for name in PATH_FIELDS
    }, "MINIMAX_API_KEY": "synthetic-credential"}
    child = subprocess.run(
        [sys.executable, *command], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert child.returncode == 0, child.stdout + child.stderr
    assert success in child.stdout
    assert caller_db.read_bytes() == before
    assert set(tmp_path.iterdir()) == {caller_db}


def test_external_dns_is_denied_before_network():
    import socket

    assert socket.getaddrinfo("localhost", 80)
    with pytest.raises(PermissionError, match="Offline checks"):
        socket.getaddrinfo("vendor.invalid", 443)


def test_build_version_matches_lock_generation_and_ci():
    version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    first_line = (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()[0]
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f"Python {version}" in first_line
    assert "python-version-file: .python-version" in ci
    assert "python -m pip check" in ci
