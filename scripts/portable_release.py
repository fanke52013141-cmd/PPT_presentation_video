"""Stage a reproducible public (default) or explicit personal portable edition."""

from __future__ import annotations

import argparse
from fnmatch import fnmatch
import json
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import subprocess
import sys

if __package__:
    from .portable_html import transform_for_portable
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.portable_html import transform_for_portable


CHROME_PATH = (
    "scripts/remotion/node_modules/.remotion/chrome-headless-shell/"
    "win64/chrome-headless-shell-win64/chrome-headless-shell.exe"
)
RUNTIME_DIRECTORIES = (
    "runtime/python", "runtime/node", "scripts/remotion/node_modules", "static/fonts/portable",
)
RUNTIME_FILES = ("tools/ffmpeg/bin/ffmpeg.exe", "tools/ffmpeg/bin/ffprobe.exe")
RUNTIME_REQUIRED = (
    "runtime/python/python.exe", "runtime/node/node.exe", "runtime/node/npx.cmd",
    "scripts/remotion/node_modules/remotion/package.json", CHROME_PATH, *RUNTIME_FILES,
)
PRIVATE_FILES = (
    "credentials.json", "model_connections.json", "creation_configs.json", "style_tokens.yaml",
    "storyboard_templates.json", "step2_prompt_templates.json",
)
PRIVATE_DIRECTORIES = ("image_style_templates", "model_voice_references", "style_reference_active")
EXCLUDED_TOP = {
    ".git", ".github", "checks", "docs", "data", "runs", "outputs", "logs",
    "dist", "build", "work", "scratch", "runtime",
}
EXCLUDED_FILES = {
    "AGENTS.md", "README.md", "hand off.md", "使用说明.txt", "UI优化方案.md",
    "launch.bat", "run_local.bat", "run_local.ps1", "start_here.bat", "requirements-dev.txt",
    "digital_human_panel.js", "digital_human_lecturer_fast_workflow.json",
    "prepare_digital_human_interpolation.ps1", "start_digital_human_stack.ps1", "启动数字人服务.cmd",
}
EXCLUDED_PATTERNS = (".env", ".env.*", "*-sensitive-*.json", "*.pyc", "*.log", "*.ppt-studio.lock")
CLEAR_TABLES = {
    "agent_idempotency_records": 6, "artifact_records": 3, "local_jobs": 3,
    "projects": 1, "chapters": 4, "courses": 4,
}


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _safe_copy(source: Path, destination: Path) -> None:
    if _is_link(source):
        raise ValueError(f"Refusing symbolic links or directory junctions in portable input: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def _copy_tree(source: Path, destination: Path) -> None:
    if _is_link(source):
        raise ValueError(f"Refusing symbolic links or directory junctions in portable input: {source}")
    destination.mkdir(parents=True, exist_ok=True)
    for entry in sorted(source.iterdir()):
        if entry.name in {"__pycache__", ".cache", "_download"} or any(
            fnmatch(entry.name, pattern) for pattern in EXCLUDED_PATTERNS
        ):
            continue
        if entry.is_dir():
            _copy_tree(entry, destination / entry.name)
        else:
            _safe_copy(entry, destination / entry.name)


def _collect_tracked(source: Path) -> list[PurePosixPath]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=source, capture_output=True, check=True,
    ).stdout
    return [PurePosixPath(line) for line in result.decode("utf-8").split("\0") if line]


def _include_tracked(path: PurePosixPath) -> bool:
    return (
        path.parts[0] not in EXCLUDED_TOP
        and path.as_posix() != "references/ui_extract"
        and not path.as_posix().startswith("references/ui_extract/")
        and path.name not in EXCLUDED_FILES
        and not any(fnmatch(path.name, pattern) for pattern in EXCLUDED_PATTERNS)
    )


def missing_runtime_files(root: Path) -> list[str]:
    missing = [name for name in RUNTIME_REQUIRED if not (root / name).is_file()]
    if not any((root / "static" / "fonts" / "portable").glob("*.ttf")):
        missing.append("static/fonts/portable/*.ttf (licensed offline CJK fonts)")
    return missing


def configure_embedded_python(root: Path) -> Path:
    candidates = sorted((root / "runtime" / "python").glob("python*._pth"))
    if len(candidates) != 1:
        raise ValueError(f"Expected one embedded Python ._pth file; found {len(candidates)}")
    path = candidates[0]
    lines = path.read_text(encoding="ascii").splitlines()
    lines = [line for line in lines if line.strip() not in {"#import site", "# import site"}]
    if r"..\.." not in lines:
        lines.append(r"..\..")
    if "import site" not in lines:
        lines.append("import site")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return path


def create_private_database(source: Path, destination: Path) -> None:
    """Keep settings/accounts/tokens for the opted-in owner, but never project history."""
    if source.resolve() == destination.resolve() or destination.exists():
        raise ValueError("Private portable copy needs a new database destination")
    source_connection = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(destination)
        try:
            source_connection.backup(target)
            names = {name for (name,) in target.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"settings", "projects"} <= names:
                raise ValueError("Source database is missing required base tables")
            latest = target.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] if "schema_migrations" in names else 1
            with target:
                for table, since in CLEAR_TABLES.items():
                    if table not in names:
                        if latest is not None and latest >= since:
                            raise ValueError(f"Expected migration table is missing: {table}")
                        continue
                    target.execute(f"DELETE FROM {table}")
                    if target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != 0:
                        raise ValueError(f"Could not clear project history in {table}")
                target.execute("UPDATE settings SET value='minimax' WHERE key='tts_provider' AND value='comfyui_tts'")
            target.execute("VACUUM")
        finally:
            target.close()
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    finally:
        source_connection.close()



def normalize_private_configs(path: Path) -> None:
    """Drop unavailable presenter options only in the copied learner templates."""
    if not path.is_file():
        return
    from creation_config_service import content_hash

    config = json.loads(path.read_text(encoding="utf-8-sig"))
    packages = config.get("packages") if isinstance(config, dict) else None
    if not isinstance(packages, dict):
        raise ValueError("Private creation configuration store is invalid")
    changed = False
    for package in packages.values():
        versions = package.get("versions") if isinstance(package, dict) else None
        if not isinstance(versions, dict):
            continue
        for version in versions.values():
            payload = version.get("payload") if isinstance(version, dict) else None
            if not isinstance(payload, dict):
                continue
            edited = "digital_human" in payload
            payload.pop("digital_human", None)
            automation = payload.get("automation")
            pauses = automation.get("manual_pause_steps") if isinstance(automation, dict) else None
            if isinstance(pauses, list) and "digital_human" in pauses:
                remaining = [step for step in pauses if step != "digital_human"]
                if remaining:
                    automation["manual_pause_steps"] = remaining
                else:
                    automation.pop("manual_pause_steps")
                edited = True
            if edited:
                version["content_hash"] = content_hash(payload)
                changed = True
    if changed:
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def stage_release(source: Path, destination: Path, *, private: bool = False) -> None:
    source, destination = source.resolve(), destination.resolve()
    if destination.is_relative_to(source) or destination.exists():
        raise ValueError("Use a new destination outside the source checkout")
    missing = missing_runtime_files(source)
    if missing:
        raise ValueError("Portable prerequisites missing:\n" + "\n".join(missing))
    if private and not (source / "data" / "projects.db").is_file():
        raise ValueError("A personal migration needs a source projects.db")
    try:
        destination.mkdir(parents=True, exist_ok=False)
        for relative in _collect_tracked(source):
            if _include_tracked(relative):
                _safe_copy(source / relative, destination / relative)
        for relative in RUNTIME_DIRECTORIES:
            _copy_tree(source / relative, destination / relative)
        for relative in RUNTIME_FILES:
            _safe_copy(source / relative, destination / relative)
        data = destination / "data"
        data.mkdir()
        if private:
            source_data = source / "data"
            create_private_database(source_data / "projects.db", data / "projects.db")
            for name in PRIVATE_FILES:
                if (source_data / name).is_file():
                    _safe_copy(source_data / name, data / name)
            normalize_private_configs(data / "creation_configs.json")
            for name in PRIVATE_DIRECTORIES:
                if (source_data / name).is_dir():
                    _copy_tree(source_data / name, data / name)
        (data / ".portable_root").write_text(json.dumps({"root": str(source)}), encoding="utf-8")
        template = destination / "static" / "index.html"
        template.write_text(transform_for_portable(template.read_text(encoding="utf-8")), encoding="utf-8")
        configure_embedded_python(destination)
        missing = missing_runtime_files(destination)
        if missing:
            raise ValueError("Copy did not stage these prerequisites:\n" + "\n".join(missing))
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path, nargs="?")
    parser.add_argument("--private-migration", action="store_true")
    parser.add_argument("--configure-runtime", action="store_true")
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    if args.configure_runtime:
        print(configure_embedded_python(args.source))
    elif args.preflight:
        missing = missing_runtime_files(args.source)
        if missing:
            parser.exit(1, "Portable prerequisites missing:\n" + "\n".join(missing) + "\n")
        print("Portable runtime, local fonts and offline Chromium paths are ready")
    elif args.destination:
        stage_release(args.source, args.destination, private=args.private_migration)
        print("Portable release staged")
    else:
        parser.error("destination is required when staging a portable release")


if __name__ == "__main__":
    main()
