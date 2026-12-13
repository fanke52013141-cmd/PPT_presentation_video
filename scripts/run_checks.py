#!/usr/bin/env python3
"""Run the repository's canonical local and CI checks."""

from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

if __package__:
    from .check_isolation import isolated_subprocess_env
else:
    from check_isolation import isolated_subprocess_env


ROOT = Path(__file__).resolve().parents[1]
REMOTION = ROOT / "scripts" / "remotion"
QUICK_JAVASCRIPT_CHECKS = {
    "test_ai_mode_project_scope.js", "test_visible_flow.js",
    "test_frontend_quality.js", "test_image_region_repair_ui.js",
    "test_subtitle_paging.js", "test_annotation_workspace.js",
    "test_annotation_save_flow.js", "test_annotation_edit_recovery.js",
    "test_annotation_job_progress.js", "test_annotation_playback.js",
    "test_annotation_video_calibration.js",
    "test_narration_project_scope.js", "test_transport_contract.js",
    "test_middle_mask_workflow.js", "test_output_project_scope.js",
    "test_image_revision_ui.js", "test_storyboard_revision_ui.js", "test_article_draft_ui.js",
}
QUICK_PYTHON_CHECKS = (
    ROOT / "checks" / "test_step_ownership_contract.py",
    ROOT / "checks" / "test_source_hardening.py",
    ROOT / "checks" / "test_generalized_settings.py",
    ROOT / "checks" / "test_subtitle_style.py",
)


def run(command: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    display = " ".join(command)
    print(f"\n==> {display}", flush=True)
    base_env = dict(os.environ if env is None else env)
    # Do not share databases even between consecutive checks: startup should
    # never recover jobs left behind by a previous regression test.
    with TemporaryDirectory(prefix="pptstudio-check-", ignore_cleanup_errors=True) as directory:
        process_env = isolated_subprocess_env(base_env, Path(directory))
        process_env["PYTHONPATH"] = str(ROOT)
        subprocess.run(command, cwd=cwd, env=process_env, check=True)


def python_check(path: Path) -> None:
    run([sys.executable, str(path.relative_to(ROOT))])


def standalone_python_checks() -> list[Path]:
    """Return script-style checks that pytest cannot discover."""
    result: list[Path] = []
    for path in sorted((ROOT / "checks").glob("test_*.py")):
        module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        has_pytest_tests = any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
            for node in module.body
        )
        if not has_pytest_tests:
            result.append(path)
    return result


def frontend_checks(*, complete: bool) -> None:
    candidates = sorted(path for suffix in ("*.js", "*.cjs")
                        for path in (ROOT / "checks").glob("test_" + suffix))
    selected = candidates if complete else [path for path in candidates if path.name in QUICK_JAVASCRIPT_CHECKS]
    print(f"Frontend regression cases: {len(selected)}/{len(candidates)} "
          f"({'all' if complete else 'quick subset'})", flush=True)
    failures = []
    for path in selected:
        try:
            run(["node", str(path.relative_to(ROOT))])
        except subprocess.CalledProcessError:
            failures.append(path.name)
    if failures:
        raise SystemExit(f"Frontend regression: {len(selected) - len(failures)}/{len(selected)} passed; "
                         f"failed: {', '.join(failures)}")
    print(f"Frontend regression: {len(selected)}/{len(selected)} passed.", flush=True)


def quick_checks(*, check_frontend: bool = True) -> None:
    run([sys.executable, "scripts/check_agent_coverage.py"])
    run([sys.executable, "-m", "pytest", "checks/agent/test_feature_coverage.py",
         "checks/agent/test_dynamic_invocation.py", "checks/agent/test_operation_lifecycle.py",
         "checks/agent/test_idempotency_service.py", "checks/agent/test_transport_contract_sync.py", "-q"])
    run([sys.executable, "scripts/generate_agent_contracts.py", "--check"])
    run([sys.executable, "scripts/check_contract_version_discipline.py"])
    run([sys.executable, "-m", "ruff", "check", "."])
    root_python = sorted(path.name for path in ROOT.glob("*.py"))
    run([
        sys.executable, "-m", "compileall", "-q", "-x", r"[/\\](node_modules|\.venv|runtime)[/\\]", *root_python,
        "scripts", "checks", "agent_api", "agent_contract", "agent_client", "mcp_server", "cli",
    ])
    for source in sorted((ROOT / "static").glob("*.js")):
        run(["node", "--check", str(source.relative_to(ROOT))])
    run([sys.executable, "-m", "pytest", "-q", *(str(path.relative_to(ROOT)) for path in QUICK_PYTHON_CHECKS)])
    if check_frontend:
        frontend_checks(complete=False)
    python_check(ROOT / "scripts" / "check_source_registration_contract.py")
    python_check(ROOT / "scripts" / "check_static_extension_references.py")
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_runtime_support.py",
        "checks/test_project_runtime_service.py",
        "checks/test_repository_paths.py",
        "checks/test_server_composition_boundaries.py",
        "checks/test_architecture_size_boundaries.py",
        "checks/test_route_inventory.py",
        "checks/test_tts_provider_service.py",
        "checks/test_tts_secret_transport.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_ai_provider_service.py",
        "checks/test_image_upload_limits.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_settings_services.py",
        "checks/test_config_export_security.py",
        "checks/test_config_import_limits.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_video_render_components.py",
        "checks/test_persistent_video_jobs.py",
        "checks/test_e2e_entrypoints.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_storyboard_routes.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_article_service.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_ai_mask_registration.py",
        "checks/test_ai_mask_services.py",
        "checks/test_ai_mask_automation.py",
        "checks/test_ai_mask_doclayout.py",
        "checks/test_ai_mask_doclayout_devices.py",
        "checks/test_ai_mask_object_graph.py",
        "checks/test_ai_mask_semantic_batches.py",
        "checks/test_ai_mask_provenance.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_ai_mask_benchmark_metrics.py",
        "checks/test_ai_mask_benchmark_runner.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_mask_editor_services.py",
        "checks/test_step3_service_boundaries.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_narration_audio_service.py",
        "checks/test_visual_contract_service.py",
        "checks/test_narration_tts_routes.py",
        "-q",
    ])
    run([
        sys.executable,
        "-m",
        "pytest",
        "checks/test_project_service.py",
        "checks/test_project_routes.py",
        "-q",
    ])
    python_check(ROOT / "scripts" / "check_python_startup_hooks.py")
    python_check(ROOT / "scripts" / "check_runtime_hotfixes.py")
    masked_env = os.environ.copy()
    masked_env["PPT_STUDIO_MASK_SETTINGS_SECRETS"] = "1"
    run([sys.executable, "scripts/check_runtime_settings_mask.py"], env=masked_env)


def full_checks() -> None:
    quick_checks(check_frontend=False)
    frontend_checks(complete=True)
    preview_bundle_check()
    quick_check_set = set(QUICK_PYTHON_CHECKS)
    for path in standalone_python_checks():
        if path not in quick_check_set:
            python_check(path)
    run([sys.executable, "-m", "pytest", "-q"])


def preview_bundle_check() -> None:
    run(["node", "build_annotation_preview.cjs", "--check"], cwd=REMOTION)


def remotion_check() -> None:
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise SystemExit("Install Node and run npm ci in scripts/remotion before --with-remotion")
    run([npx, "--no-install", "tsc", "--noEmit", "-p", "tsconfig.json"], cwd=REMOTION)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--level", choices=("quick", "full"), default="quick")
    parser.add_argument("--with-remotion", action="store_true")
    parser.add_argument("--frontend-only", action="store_true",
                        help="Run all Node, browser and preview checks without Python application tests")
    parser.add_argument(
        "--require-complete", action="store_true",
        help="Require complete Agent acceptance for a full-openness release (full level only)",
    )
    args = parser.parse_args()
    if args.frontend_only:
        if args.require_complete:
            parser.error("--frontend-only cannot validate complete Agent acceptance")
        frontend_checks(complete=True)
        preview_bundle_check()
        if args.with_remotion:
            remotion_check()
        return 0
    if args.require_complete and args.level != "full":
        parser.error("--require-complete requires --level full")
    if args.require_complete:
        run([sys.executable, "scripts/check_agent_coverage.py", "--require-complete"])
    quick_checks() if args.level == "quick" else full_checks()
    if args.with_remotion:
        remotion_check()
    print("\nAll requested checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
