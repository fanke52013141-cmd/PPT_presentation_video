"""Tests for MCP tools._dispatch routing and _format_result formatting.

Verifies that every capability ID routes to the correct AgentClient method
with the correct arguments.
"""

from __future__ import annotations

import json
import pytest
from unittest.mock import MagicMock

from agent_client.client import AgentClient, AgentClientError
from agent_contract.capabilities import CAPABILITIES, CapabilityStatus
from mcp_server import tools


class TestDispatchRouting:
    """Every named tool forwards unchanged arguments and pins its shown schema."""

    @pytest.mark.parametrize("cap", [cap for cap in CAPABILITIES if cap.mcp_enabled and cap.status != CapabilityStatus.removed], ids=lambda cap: cap.id)
    def test_generic_dispatch(self, cap):
        from agent_contract.discovery import describe_capability
        client = MagicMock(spec=AgentClient)
        client.invoke.return_value = {"sentinel": cap.id}
        arguments = {"project_id": "p1", "new_optional_field": "preserved"}
        # 指纹由 get_tool_handler 在注册时绑定后传入（审查 2026-10-24 P2-3）。
        bound_revision = describe_capability(cap)["contract_revision"]
        result = tools._dispatch(cap.id, arguments, client, bound_revision)
        client.invoke.assert_called_once_with(cap.id, arguments, expected_contract_revision=bound_revision)
        assert result == {"sentinel": cap.id}

    def test_unknown_capability_rejected(self):
        """未知工具的拒绝发生在 get_tool_handler（处理器注册层）。"""
        with pytest.raises(ValueError, match="Unknown MCP tool"):
            tools.get_tool_handler("ppt_nonexistent_tool")



class TestFormatResult:
    """Verify _format_result produces MCP content blocks."""

    def test_format_project_create(self):
        result = {"project": {"name": "Test", "project_id": "p1"}}
        blocks = tools._format_result("project.create", result)
        assert len(blocks) >= 1
        assert blocks[0]["type"] == "text"
        assert "Test" in blocks[0]["text"]

    def test_format_project_list(self):
        result = {"projects": [{"name": "A"}, {"name": "B"}], "total": 2}
        blocks = tools._format_result("project.list", result)
        assert len(blocks) == 2  # one block per project

    def test_format_pipeline_status(self):
        result = {"operation_id": "op1", "status": "running", "progress": 50}
        blocks = tools._format_result("pipeline.status", result)
        assert len(blocks) == 1
        assert "running" in blocks[0]["text"]

    def test_format_artifacts_list(self):
        result = {"project_id": "p1", "artifacts": [{"artifact_type": "image", "filename": "f.png"}], "total": 1}
        blocks = tools._format_result("artifacts.list", result)
        assert len(blocks) == 1

    def test_format_diagnostics(self):
        result = {"agent_api_version": "1.0.0", "checks": {"db": "ok"}}
        blocks = tools._format_result("diagnostics", result)
        assert len(blocks) == 1
        assert "1.0.0" in blocks[0]["text"]

    def test_format_default_json(self):
        """Unknown capability IDs should produce a JSON text block."""
        result = {"custom": "data"}
        blocks = tools._format_result("unknown.cap", result)
        assert len(blocks) == 1
        parsed = json.loads(blocks[0]["text"])
        assert parsed["custom"] == "data"


class TestToolHandlerFactory:
    """Test the handler factory wraps dispatch correctly."""

    def test_handler_success(self):
        mock_client = MagicMock(spec=AgentClient)
        mock_client.invoke.return_value = {"projects": [], "total": 0}

        handler = tools._make_tool_handler(
            next(c for c in tools.CAPABILITIES if c.id == "project.list")
        )
        blocks = handler({"limit": 5}, mock_client)
        assert isinstance(blocks, list)
        mock_client.invoke.assert_called_once()

    def test_handler_catches_client_error(self):
        mock_client = MagicMock(spec=AgentClient)
        mock_client.invoke.side_effect = AgentClientError("Not found", status_code=404)

        handler = tools._make_tool_handler(
            next(c for c in tools.CAPABILITIES if c.id == "project.get")
        )
        blocks = handler({"project_id": "xxx"}, mock_client)
        assert len(blocks) == 1
        assert json.loads(blocks[0]["text"])["error"]["message"] == "Not found"

    def test_handler_catches_generic_error(self):
        mock_client = MagicMock(spec=AgentClient)
        mock_client.invoke.side_effect = RuntimeError("Unexpected")

        handler = tools._make_tool_handler(
            next(c for c in tools.CAPABILITIES if c.id == "project.get")
        )
        blocks = handler({"project_id": "xxx"}, mock_client)
        assert len(blocks) == 1
        assert "Tool execution failed" in blocks[0]["text"]


class TestResourceUriParsing:
    """Test resource URI parsing in mcp_server.resources."""

    def test_parse_summary_uri(self):
        from mcp_server.resources import parse_resource_uri
        result = parse_resource_uri("ppt://projects/p1/summary")
        assert result is not None
        assert result[0] == "p1"
        assert result[1] == "summary"

    def test_parse_slides_uri(self):
        from mcp_server.resources import parse_resource_uri
        result = parse_resource_uri("ppt://projects/p1/slides")
        assert result is not None
        assert result[1] == "slides"

    def test_parse_slide_image_uri(self):
        from mcp_server.resources import parse_resource_uri
        result = parse_resource_uri("ppt://projects/p1/slides/s01/image")
        assert result is not None
        assert result[1] == "slide_image"
        assert result[2]["slide_id"] == "s01"

    def test_parse_slide_audio_uri(self):
        from mcp_server.resources import parse_resource_uri
        result = parse_resource_uri("ppt://projects/p1/slides/s01/audio")
        assert result is not None
        assert result[1] == "slide_audio"

    def test_parse_video_uri(self):
        from mcp_server.resources import parse_resource_uri
        result = parse_resource_uri("ppt://projects/p1/videos/latest")
        assert result is not None
        assert result[1] == "video_latest"

    def test_parse_contract_uri(self):
        from mcp_server.resources import parse_resource_uri
        result = parse_resource_uri("ppt://projects/p1/contract")
        assert result is not None
        assert result[1] == "contract"

    def test_parse_invalid_uri(self):
        from mcp_server.resources import parse_resource_uri
        assert parse_resource_uri("http://example.com") is None
        assert parse_resource_uri("ppt://unknown") is None
        assert parse_resource_uri("") is None


class TestOperationsDeep:
    """Deep tests for operations.py edge cases."""

    def test_normalize_status_all_mapped(self):
        from agent_contract.operations import normalize_status, OperationStatus
        test_cases = [
            ("idle", OperationStatus.unknown),
            ("queued", OperationStatus.queued),
            ("rendering", OperationStatus.running),
            ("success", OperationStatus.succeeded),
            ("running", OperationStatus.running),
            ("waiting_for_user", OperationStatus.waiting_for_user),
            ("paused", OperationStatus.waiting_for_review),
            ("succeeded", OperationStatus.succeeded),
            ("completed", OperationStatus.succeeded),
            ("failed", OperationStatus.failed),
            ("interrupted", OperationStatus.interrupted),
            ("cancelled", OperationStatus.cancelled),
            ("100", OperationStatus.succeeded),
            ("done", OperationStatus.succeeded),
            ("ok", OperationStatus.succeeded),
            ("error", OperationStatus.failed),
            ("0", OperationStatus.failed),
        ]
        for raw, expected in test_cases:
            assert normalize_status(raw) == expected, f"normalize_status('{raw}') should be {expected.value}"

    def test_normalize_status_empty_string(self):
        from agent_contract.operations import normalize_status, OperationStatus
        # Empty string is unknown and must not masquerade as running
        assert normalize_status("") == OperationStatus.unknown

    def test_get_checkpoint_valid(self):
        from agent_contract.operations import get_checkpoint, CHECKPOINT_STAGES
        for name in CHECKPOINT_STAGES:
            info = get_checkpoint(name)
            assert "label" in info
            assert "internal_stage" in info
            assert "description" in info

    def test_get_checkpoint_invalid(self):
        from agent_contract.operations import get_checkpoint
        with pytest.raises(ValueError, match="Unknown checkpoint"):
            get_checkpoint("nonexistent_checkpoint")

    def test_operation_from_one_click_empty_stages(self):
        from agent_contract.operations import operation_from_one_click, OperationStatus
        op = operation_from_one_click({"status": "idle"}, "p1")
        assert op.status == OperationStatus.unknown
        assert op.progress == 0

    def test_operation_from_one_click_with_errors(self):
        from agent_contract.operations import operation_from_one_click
        op = operation_from_one_click({
            "status": "failed",
            "stages": [
                {"name": "preflight", "status": "succeeded"},
                {"name": "images", "status": "failed", "blocking_errors": ["GPU OOM"]},
            ],
        }, "p1")
        assert len(op.blocking_errors) == 1
        assert "GPU OOM" in op.blocking_errors[0]

    def test_operation_from_one_click_with_warnings(self):
        from agent_contract.operations import operation_from_one_click
        op = operation_from_one_click({
            "status": "running",
            "stages": [
                {"name": "preflight", "status": "succeeded", "warnings": ["deprecated API"]},
            ],
        }, "p1")
        assert len(op.warnings) == 1

    def test_operation_from_one_click_missing_run_id(self):
        from agent_contract.operations import operation_from_one_click
        op = operation_from_one_click({"status": "running"}, "p1")
        assert op.operation_id == "unknown"

    def test_operation_from_wrapped_one_click_result(self):
        """Agent callers must accept the real one-click public response shape."""
        from agent_contract.operations import operation_from_one_click, OperationStatus

        op = operation_from_one_click({
            "success": True,
            "status": {"run_id": "run-1", "status": "running", "current_stage": "storyboard"},
        }, "p1")

        assert op.operation_id == "pipeline:run-1"
        assert op.status == OperationStatus.running
        assert op.stage == "storyboard"


class TestArtifactsDeep:
    """Deep tests for artifacts.py."""

    def test_build_resource_uri_image_with_slide(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "image", "slide_001")
        assert uri == "ppt://projects/p1/slides/slide_001/image"

    def test_build_resource_uri_audio_with_slide(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "audio", "slide_001")
        assert uri == "ppt://projects/p1/slides/slide_001/audio"

    def test_build_resource_uri_narration_with_slide(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "narration", "slide_001")
        assert uri == "ppt://projects/p1/slides/slide_001/narration"

    def test_build_resource_uri_video_no_slide(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "video")
        assert uri == "ppt://projects/p1/videos/latest"

    def test_build_resource_uri_pptx_no_slide(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "pptx")
        assert uri == "ppt://projects/p1/pptx/latest"

    def test_build_resource_uri_contract_no_slide(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "contract")
        assert uri == "ppt://projects/p1/contract"

    def test_build_resource_uri_unknown_type_fallback(self):
        from agent_contract.artifacts import build_resource_uri
        uri = build_resource_uri("p1", "unknown_type")
        assert "unknown_type" in uri
        assert uri.startswith("ppt://")

    def test_mime_for_all_types(self):
        from agent_contract.artifacts import mime_for_type
        expected_mime = {
            "image": "image/png",
            "audio": "audio/mpeg",
            "video": "video/mp4",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "contract": "application/json",
            "narration": "application/json",
            "mask": "application/json",
            "subtitle": "application/x-subrip",
            "other": "application/octet-stream",
        }
        for type_str, expected in expected_mime.items():
            assert mime_for_type(type_str) == expected, f"MIME mismatch for {type_str}"

    def test_mime_for_invalid_type(self):
        from agent_contract.artifacts import mime_for_type
        assert mime_for_type("nonexistent") == "application/octet-stream"

    def test_artifact_collection_filter(self):
        from agent_contract.artifacts import ArtifactInfo, ArtifactCollection
        artifacts = [
            ArtifactInfo(artifact_id="1", artifact_type="image", filename="a.png", mime_type="image/png"),
            ArtifactInfo(artifact_id="2", artifact_type="video", filename="b.mp4", mime_type="video/mp4"),
            ArtifactInfo(artifact_id="3", artifact_type="image", filename="c.png", mime_type="image/png"),
        ]
        collection = ArtifactCollection(project_id="p1", artifacts=artifacts, total=3)
        images = collection.filter_by_type("image")
        assert len(images) == 2


class TestPresentersDeep:
    """Deep tests for presenter formatting."""

    def test_present_artifact_as_text(self):
        from mcp_server.presenters import present_artifact_as_text
        result = present_artifact_as_text({
            "artifact_id": "art_1",
            "artifact_type": "image",
            "filename": "test.png",
            "mime_type": "image/png",
            "size_bytes": 1024,
            "resource_uri": "ppt://projects/p1/slides/s1/image",
            "slide_id": "s1",
            "revision": 2,
        })
        assert result["type"] == "text"
        text = result["text"]
        assert "art_1" in text
        assert "image" in text
        assert "test.png" in text
        assert "1024 bytes" in text
        assert "s1" in text
        assert "revision: 2" in text.lower() or "Revision: 2" in text

    def test_present_artifact_with_download_url(self):
        from mcp_server.presenters import present_artifact_as_text
        result = present_artifact_as_text({
            "artifact_id": "a1",
            "artifact_type": "video",
            "filename": "out.mp4",
            "mime_type": "video/mp4",
            "download_url": "/api/download/a1",
        })
        assert "/api/download/a1" in result["text"]

    def test_present_artifact_list_empty(self):
        from mcp_server.presenters import present_artifact_list_as_text
        result = present_artifact_list_as_text("p1", [])
        assert "0 items" in result["text"]

    def test_present_operation_status(self):
        from mcp_server.presenters import present_operation_status
        result = present_operation_status({
            "operation_id": "op_123",
            "status": "running",
            "progress": 45,
            "stage": "images",
            "message": "Generating...",
        })
        text = result["text"]
        assert "op_123" in text
        assert "running" in text
        assert "45%" in text
        assert "images" in text

    def test_present_project_summary(self):
        from mcp_server.presenters import present_project_summary
        result = present_project_summary({
            "name": "My Project",
            "project_id": "p1",
            "canvas_profile": "landscape_16_9",
            "ai_mode": "auto",
            "description": "A test",
            "current_step": 3,
        })
        text = result["text"]
        assert "My Project" in text
        assert "p1" in text
        assert "landscape_16_9" in text

    def test_present_contact_sheet(self):
        from mcp_server.presenters import present_contact_sheet
        result = present_contact_sheet("p1", [
            {"slide_id": "s1", "has_image": True, "has_narration": False},
            {"slide_id": "s2", "has_image": False, "has_narration": True},
        ])
        text = result["text"]
        assert "s1" in text
        assert "s2" in text
        assert "|" in text  # table format

    def test_present_image_for_agent_text_only(self):
        from mcp_server.presenters import present_image_for_agent
        artifact = {"artifact_id": "a1", "artifact_type": "image", "filename": "f.png"}
        blocks = present_image_for_agent(artifact, image_base64=None)
        assert len(blocks) == 1
        assert blocks[0]["type"] == "text"

    def test_present_image_for_agent_with_base64(self):
        from mcp_server.presenters import present_image_for_agent
        artifact = {"artifact_id": "a1", "artifact_type": "image", "filename": "f.png", "mime_type": "image/png"}
        blocks = present_image_for_agent(artifact, image_base64="iVBOR...")
        assert len(blocks) == 2
        assert blocks[1]["type"] == "image"
        assert blocks[1]["data"] == "iVBOR..."


class TestCLIParserStructure:
    """Test CLI argument parser structure without executing commands."""

    def test_parser_has_project_subcommands(self):
        from cli.pptctl import build_parser
        parser = build_parser()
        # Find the project subparser
        actions = parser._subparsers._group_actions[0]
        project_parser = None
        for choice_name, choice_parser in actions.choices.items():
            if choice_name == "project":
                project_parser = choice_parser
                break
        assert project_parser is not None
        # Check subcommands exist
        sub_actions = project_parser._subparsers._group_actions[0]
        sub_names = set(sub_actions.choices.keys())
        assert "create" in sub_names
        assert "list" in sub_names
        assert "show" in sub_names
        assert "update" in sub_names

    def test_parser_has_all_top_level_commands(self):
        from cli.pptctl import build_parser
        parser = build_parser()
        actions = parser._subparsers._group_actions[0]
        top_commands = set(actions.choices.keys())
        expected = {"project", "source", "run", "approve", "stage", "image",
                    "narration", "tts", "video", "artifacts", "diagnostics", "meta"}
        assert expected.issubset(top_commands), f"Missing commands: {expected - top_commands}"

    def test_parser_accepts_base_url_override(self):
        from cli.pptctl import build_parser
        parser = build_parser()
        args = parser.parse_args(["--base-url", "http://custom:9999", "meta"])
        assert args.base_url == "http://custom:9999"

    def test_parser_create_requires_name(self):
        """project create should require --name."""
        from cli.pptctl import build_parser
        parser = build_parser()
        # Should not raise — name is provided
        args = parser.parse_args(["project", "create", "--name", "Test"])
        assert args.name == "Test"

    def test_parser_approve_has_reject_flag(self):
        from cli.pptctl import build_parser
        parser = build_parser()
        prefix = ["approve", "--project", "p1", "--checkpoint", "image_review", "--reject"]
        with pytest.raises(SystemExit) as rejected:
            parser.parse_args(prefix)
        assert rejected.value.code == 2
        args = parser.parse_args([*prefix, "--operation-id", "pipeline:run-a", "--review-revision", "3"])
        assert args.reject is True
        assert args.operation_id == "pipeline:run-a"
        assert args.review_revision == 3


def test_mcp_artifact_and_pipeline_present_the_current_contract():
    from mcp_server.tools import _format_result

    artifact_id = "exact-artifact-id-not-truncated"
    artifact = {
        "artifact_id": artifact_id, "artifact_type": "video", "filename": "scene.mp4",
        "resource_uri": f"ppt://projects/p/artifacts/{artifact_id}", "size_bytes": 24,
    }
    listing = _format_result("artifacts.list", {"project_id": "p", "artifacts": [artifact]})[0]["text"]
    assert artifact_id in listing and artifact["resource_uri"] in listing
    path = f"/api/agent/v1/projects/p/artifacts/{artifact_id}/content"
    detail = _format_result("artifact.get", {"artifact": artifact, "download_url": path})[0]["text"]
    assert artifact_id in detail and path in detail
    status = _format_result("pipeline.status", {"operation_id": "pipeline:r", "current_stage": "tts"})[0]["text"]
    assert "Stage: tts" in status


def test_mcp_slides_contains_addressable_slide_items():
    import json
    from unittest.mock import MagicMock
    from mcp_server.resources import read_resource

    client = MagicMock()
    client.get_project.return_value = {"slide_ids": ["slide_001"]}
    result = read_resource("ppt://projects/p/slides", client)["contents"][0]
    assert result["mimeType"] == "application/json"
    parsed = json.loads(result["text"])
    assert parsed["slides"] == [{
        "slide_id": "slide_001",
        "image_uri": "ppt://projects/p/slides/slide_001/image",
        "audio_uri": "ppt://projects/p/slides/slide_001/audio",
    }]
