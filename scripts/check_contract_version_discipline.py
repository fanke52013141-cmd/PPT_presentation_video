#!/usr/bin/env python3
"""Verify that an Agent capability change advances the API version."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SNAPSHOT_RELPATH = "docs/agent/contract-snapshot.json"


def _committed_snapshot(base: str, *, root: Path = REPO_ROOT) -> dict:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True,
            cwd=root, encoding="utf-8",
        ).stdout.strip()

    commit = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
    data = json.loads(git("show", f"{commit}:{SNAPSHOT_RELPATH}"))
    if not isinstance(data, dict) or not data.get("contract_hash") or not data.get("agent_api_version"):
        raise ValueError("baseline contract snapshot has no hash/version")
    return data


def _number(version: str) -> tuple[int, ...]:
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"invalid Agent API version {version!r}; expected MAJOR.MINOR.PATCH")
    return tuple(int(part) for part in version.split("."))


def check_base(base: str, *, version: str, contract_hash: str, root: Path = REPO_ROOT) -> str:
    before = _committed_snapshot(base, root=root)
    previous = before["agent_api_version"]
    if _number(version) < _number(previous):
        raise ValueError(f"Agent API version regressed: {previous} -> {version}")
    if before["contract_hash"] != contract_hash:
        if _number(version) <= _number(previous):
            raise ValueError(f"Agent contract changed since {base} without a version bump ({version}). "
                             "Advance AGENT_API_VERSION and regenerate the contract snapshot.")
        return f"Agent contract changed since {base}; version {previous} -> {version}."
    return f"Agent contract unchanged since {base}; version discipline OK."


def main() -> int:
    from agent_contract.versions import AGENT_API_VERSION, get_contract_hash

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("AGENT_CONTRACT_BASE_REF") or "HEAD",
                        help="base commit (CI passes the PR target or last pushed commit; local default: HEAD)")
    args = parser.parse_args()
    try:
        print(check_base(args.base, version=AGENT_API_VERSION, contract_hash=get_contract_hash()))
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"ERROR: Cannot establish Agent contract version discipline: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
