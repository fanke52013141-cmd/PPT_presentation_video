"""Repeated launcher preparation follows the lock content, not interpreter existence."""

from pathlib import Path
import subprocess
import sys

import pytest

from scripts.bootstrap_dev_environment import ensure_development_environment


def test_interrupted_install_retries_and_lock_updates_trigger_sync(tmp_path):
    (tmp_path / ".python-version").write_text("3.13.5\n", encoding="ascii")
    lock = tmp_path / "requirements.lock"
    lock.write_text("fake-package==1\n", encoding="ascii")
    interpreter = tmp_path / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    marker = tmp_path / ".venv" / ".ppt-studio-dependencies.json"
    commands = []
    should_fail = True

    def run(command, **kwargs):
        assert kwargs["check"] and kwargs["cwd"] == tmp_path
        commands.append(command)
        if command[1:3] == ["-m", "venv"]:
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
        if should_fail and command[1:4] == ["-m", "pip", "install"]:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout="3.13.5\n")

    with pytest.raises(subprocess.CalledProcessError):
        ensure_development_environment(tmp_path, run=run)
    assert interpreter.exists()
    assert not marker.exists()

    should_fail = False
    assert ensure_development_environment(tmp_path, run=run)
    assert marker.is_file()
    assert not ensure_development_environment(tmp_path, run=run)
    lock.write_text("fake-package==2\n", encoding="ascii")
    assert ensure_development_environment(tmp_path, run=run)
    installs = [command for command in commands if command[1:4] == ["-m", "pip", "install"]]
    assert len(installs) == 3
    assert all(command[-1] == str(lock) for command in installs)


def test_wrong_venv_version_fails_before_installing(tmp_path):
    (tmp_path / ".python-version").write_text("3.13.5\n", encoding="ascii")
    (tmp_path / "requirements.lock").touch()
    interpreter = tmp_path / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()

    def run(command, **_kwargs):
        assert command[1] == "-c"
        return subprocess.CompletedProcess(command, 0, stdout="3.11.1\n")

    with pytest.raises(ValueError, match="Python 3.13"):
        ensure_development_environment(tmp_path, run=run)


def test_all_supported_public_launchers_defer_to_the_same_bootstrap_and_server():
    root = Path(__file__).resolve().parents[1]
    for name in ("launch.bat", "run_local.bat", "run_local.ps1", "start_here.bat"):
        program = (root / name).read_text(encoding="utf-8-sig")
        assert "bootstrap_dev_environment.py" in program
        assert "start_server.py" in program and "--open-browser" in program
        assert "pick_port.py" not in program
        assert "requirements.txt" not in program
