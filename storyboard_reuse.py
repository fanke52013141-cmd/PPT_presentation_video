"""Version-bound proof that a human approved continuing with existing storyboard content."""
from pathlib import Path

from artifact_fingerprint import sha256_file
from pipeline_lifecycle import read_json_file, write_json_atomic

_APPROVAL = Path("planning/storyboard_reuse_approval.json")


def _version(root: Path) -> dict[str, str | None]:
    return {
        "article_sha256": sha256_file(root / "inputs/article.md"),
        "contract_sha256": sha256_file(root / "planning/visual_contract.json"),
        "script_sha256": sha256_file(root / "planning/slide_script_plan.json"),
    }


def save_storyboard_reuse_approval(run_dir: str | Path) -> None:
    """Called only by the existing reviewed-confirm action, under the project lock."""
    root = Path(run_dir)
    write_json_atomic(root / _APPROVAL, _version(root))


def storyboard_reuse_approval_current(run_dir: str | Path) -> bool:
    root = Path(run_dir)
    approved = read_json_file(root / _APPROVAL)
    return (
        isinstance(approved, dict)
        and bool(approved.get("article_sha256"))
        and bool(approved.get("contract_sha256"))
        and approved == _version(root)
    )
