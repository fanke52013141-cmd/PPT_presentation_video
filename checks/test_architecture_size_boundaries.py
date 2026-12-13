from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def line_count(path: str) -> int:
    """Count logical source lines, ignoring formatting-only blank lines."""
    return sum(
        1
        for line in (ROOT / path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def test_extracted_modules_do_not_regress_into_monoliths() -> None:
    # 修改限额必须在变更说明中解释职责边界及增长原因。
    limits = {
        "static/workflow_state.js": 140,
        "ai_mask_engine.py": 770,
        "storyboard_service.py": 1350,
        "server.py": 1100,
        # Agent composition exports domain adapters for the unified dispatcher.
        "agent_api/routes.py": 150,
        "agent_contract/models.py": 150,
    }
    # ai_mask_engine.py 额度排队超时的可区分标记（quota_wait_timeout_fallback
    # + 运行级汇总）是 LLM 治理闭环的必备可观测性，预算放宽到 770。

    for path, maximum in limits.items():
        actual = line_count(path)
        assert actual <= maximum, f"{path} grew to {actual} lines (limit: {maximum})"


def test_legacy_frontend_monolith_stays_retired() -> None:
    assert not (ROOT / "static" / "app.js").exists()


def test_large_workflow_entrypoints_do_not_grow_back() -> None:
    """Track key functions, not only module line counts."""
    import ast

    budgets = {
        # Ratcheted after extracting reference planning and private TTS stages.
        "image_workflow_service.py": {"_generate_slide_image_impl": 516},
        "tts_service.py": {"synthesize_tts_resumable": 371},
        # Still large, but intentionally frozen pending separate ownership work
        # (one-click has a narrow allowance for review/worker synchronization).
        "one_click_orchestrator.py": {"_run_pipeline": 748},
        "ai_mask_assignment.py": {"_complete_component_coverage": 779},
    }
    for path, limits in budgets.items():
        content = (ROOT / path).read_text(encoding="utf-8")
        lines = content.splitlines()
        functions = {
            node.name: node
            for node in ast.parse(content).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for name, maximum in limits.items():
            assert name in functions, f"{path}:{name} moved; document the new ownership and move its budget"
            node = functions[name]
            actual = sum(bool(line.strip()) for line in lines[node.lineno - 1:node.end_lineno])
            assert actual <= maximum, f"{path}:{name} grew to {actual} nonblank lines (limit: {maximum})"
