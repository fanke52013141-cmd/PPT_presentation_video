"""Prepare the one locked development environment used by all local launchers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def ensure_development_environment(root: Path, *, run=subprocess.run) -> bool:
    """Return True only when this run installed the locked dependencies."""
    lock = root / "requirements.lock"
    target_version = (root / ".python-version").read_text(encoding="ascii").strip()
    expected_prefix = ".".join(target_version.split(".")[:2]) + "."
    venv_root = root / ".venv"
    interpreter = venv_root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not interpreter.is_file():
        run([sys.executable, "-m", "venv", str(venv_root)], cwd=root, check=True)
    info = run(
        [str(interpreter), "-c", "import platform; print(platform.python_version())"],
        cwd=root, capture_output=True, text=True, check=True,
    )
    installed_version = info.stdout.strip()
    if not installed_version.startswith(expected_prefix):
        raise ValueError(f"项目需要 Python {expected_prefix[:-1]}；当前 .venv 使用 {installed_version}。请另建匹配的虚拟环境。")
    marker = venv_root / ".ppt-studio-dependencies.json"
    signature = {"python": installed_version, "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest()}
    try:
        previous = json.loads(marker.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        previous = None
    if previous == signature:
        return False
    run([str(interpreter), "-m", "pip", "install", "-r", str(lock)], cwd=root, check=True)
    run([str(interpreter), "-m", "pip", "check"], cwd=root, check=True)
    partial = marker.with_suffix(".tmp")
    partial.write_text(json.dumps(signature, sort_keys=True) + "\n", encoding="utf-8")
    partial.replace(marker)
    return True


def main() -> int:
    sys.path.insert(0, str(ROOT))
    from studio_instance import _lock_file

    try:
        with _lock_file(ROOT / ".venv-setup.ppt-studio.lock"):
            installed = ensure_development_environment(ROOT)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"启动环境未就绪：{exc}", file=sys.stderr)
        return 1
    print("锁定依赖已安装并验证。" if installed else "锁定依赖未变化。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
