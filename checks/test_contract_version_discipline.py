"""A previously committed capability change is still checked against the PR base."""

from pathlib import Path
import json
import subprocess

import pytest

from scripts.check_contract_version_discipline import SNAPSHOT_RELPATH, check_base


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=offline regression", "-c", "user.email=local@example.invalid", *args],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _commit_snapshot(root, *, version, contract_hash):
    target = root / SNAPSHOT_RELPATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"agent_api_version": version, "contract_hash": contract_hash}), encoding="utf-8")
    _git(root, "add", SNAPSHOT_RELPATH)
    _git(root, "commit", "-m", "local snapshot")
    return _git(root, "rev-parse", "HEAD")


def test_historical_base_catches_unbumped_committed_contract(tmp_path):
    _git(tmp_path, "init", "-q")
    base = _commit_snapshot(tmp_path, version="4.5.0", contract_hash="old")
    _commit_snapshot(tmp_path, version="4.5.0", contract_hash="changed")

    assert "unchanged" in check_base("HEAD", version="4.5.0", contract_hash="changed", root=tmp_path)
    with pytest.raises(ValueError, match="without a version bump"):
        check_base(base, version="4.5.0", contract_hash="changed", root=tmp_path)
    assert "4.5.0 -> 4.6.0" in check_base(base, version="4.6.0", contract_hash="changed", root=tmp_path)
    assert "unchanged" in check_base(base, version="4.5.0", contract_hash="old", root=tmp_path)
    with pytest.raises(ValueError, match="regressed"):
        check_base(base, version="4.4.9", contract_hash="old", root=tmp_path)
    with pytest.raises(subprocess.CalledProcessError):
        check_base("no-commit-here", version="4.6.0", contract_hash="changed", root=tmp_path)
