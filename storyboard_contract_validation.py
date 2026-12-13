"""Execute the visual contract validator and record its result."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict

from fastapi import HTTPException

from pipeline_lifecycle import write_json_atomic
from storyboard_profiles import storyboard_profile_path
from storyboard_planning import PlanningError


def visual_contract_validation_path(project: Any) -> str:
    return os.path.join(project.run_dir, "planning", "visual_contract.validation.json")


def validate_visual_contract_file(
    project: Any,
    contract_path: str,
    *,
    source: str,
    write_json: Callable[..., None] = write_json_atomic,
    trace_id: str = "",
    persist_report: bool = True,
) -> Dict[str, Any]:
    validate_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "scripts", "validate_visual_contract.py"))
    # The subprocess and the report must describe the same immutable bytes.
    contract_bytes = Path(contract_path).read_bytes()
    profile_path = Path(storyboard_profile_path(project))
    with tempfile.TemporaryDirectory(prefix="ppt-storyboard-check-") as scratch:
        frozen = Path(scratch) / "visual_contract.json"
        frozen.write_bytes(contract_bytes)
        validation_args = [sys.executable, validate_script, "--contract", str(frozen)]
        if not bool(getattr(project, "mask_enabled", 1) or 0):
            # Without Mask, connectedness/atomic reveal boundaries are not an invariant.
            validation_args.append("--allow-combined-visual-groups")
        if profile_path.is_file():
            profile = Path(scratch) / "profile.yaml"
            profile.write_bytes(profile_path.read_bytes())
            validation_args.extend(["--profile", str(profile)])
        try:
            result = subprocess.run(
                validation_args, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90,
            )
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(
                validation_args, 124, "", "visual contract validation timed out"
            )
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
    if persist_report:
        write_json(visual_contract_validation_path(project), validation)
    return validation


def read_plan_json(path: str, missing_message: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=missing_message)
    with open(path, "r", encoding="utf-8-sig") as f:
        value = json.load(f)
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="规划文件格式无效")
    return value


def validation_has_repairable_atomicity_failure(validation: Dict[str, Any]) -> bool:
    """True only for the quality-gate conflict that has a safe LLM repair path."""
    return "describes multiple independent visual islands" in str(validation.get("stderr") or "")


def validate_staged_contract(
    project: Any, contract: Dict[str, Any], *, source: str, trace_id: str,
    validate: Callable[..., Dict[str, Any]], write_json: Callable[..., None],
) -> Dict[str, Any]:
    """Validate a private candidate without saving a public validation report."""
    with tempfile.TemporaryDirectory(prefix="ppt-storyboard-candidate-") as temporary:
        candidate = Path(temporary) / "visual_contract.json"
        write_json(candidate, contract)
        return validate(
            project, str(candidate), source=source, trace_id=trace_id, persist_report=False,
        )


def planning_http_error(exc: PlanningError, fallback_status: int) -> HTTPException:
    """把纯层 PlanningError 映射为 HTTP 语义（审查 M-08）。

    手动编辑路径 fallback 400；LLM 输出路径 fallback 502；
    PlanningError 自带 status_code=400 的结构错误保持 400。
    """
    return HTTPException(
        status_code=exc.status_code or fallback_status,
        detail=exc.detail,
    )
