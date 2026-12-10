"""Execute the visual contract validator and record its result."""

from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Dict

from pipeline_lifecycle import write_json_atomic
from storyboard_profiles import storyboard_profile_path


def visual_contract_validation_path(project: Any) -> str:
    return os.path.join(project.run_dir, "planning", "visual_contract.validation.json")


def validate_visual_contract_file(
    project: Any,
    contract_path: str,
    *,
    source: str,
    write_json: Callable[..., None] = write_json_atomic,
    trace_id: str = "",
) -> Dict[str, Any]:
    validate_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "scripts", "validate_visual_contract.py"))
    validation_args = [sys.executable, validate_script, "--contract", contract_path]
    if not bool(getattr(project, "mask_enabled", 1) or 0):
        # Without the Mask stage, connectedness/atomic reveal boundaries are
        # not a production invariant.  Keep every other contract check active.
        validation_args.append("--allow-combined-visual-groups")
    project_profile_path = storyboard_profile_path(project)
    if os.path.exists(project_profile_path):
        validation_args.extend(["--profile", project_profile_path])
    try:
        result = subprocess.run(
            validation_args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        result = subprocess.CompletedProcess(
            validation_args, 124, "", "visual contract validation timed out"
        )
    contract_bytes = Path(contract_path).read_bytes()
    validation = {
        "valid": result.returncode == 0,
        "contract_sha256": hashlib.sha256(contract_bytes).hexdigest(),
        "validated_at": datetime.now().isoformat(timespec="seconds"),
        "returncode": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
        "source": source,
        "trace_id": trace_id,
    }
    write_json(visual_contract_validation_path(project), validation)
    return validation
