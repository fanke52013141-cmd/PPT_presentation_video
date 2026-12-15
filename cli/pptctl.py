#!/usr/bin/env python3
"""pptctl — PPT Studio CLI for Agent API operations.

This CLI is a thin wrapper around AgentClient. It does NOT access the
database or project files directly. Use it for:
- Local debugging and troubleshooting
- Batch automation scripts
- CI/CD integration
- Manual API testing

Examples:
    pptctl project create --name "测试" --canvas portrait_9_16
    pptctl project list --status active
    pptctl project show abc123_143022
    pptctl source set --project abc123 --file article.md
    pptctl source set --project abc123 --topic "人工智能的未来"
    pptctl run start --project abc123 --stop-at image_review
    pptctl run status --project abc123
    pptctl run resume --project abc123
    pptctl approve --project abc123 --checkpoint image_review --operation-id pipeline:run123 --review-revision 5
    pptctl stage get --project abc123 --stage storyboard
    pptctl image regenerate --project abc123 --slide slide_001 --instruction "更有冲击力"
    pptctl narration update --project abc123 --slide slide_001 --text "新旁白内容"
    pptctl tts synthesize --project abc123
    pptctl video render --project abc123
    pptctl artifacts list --project abc123 --type image
    pptctl artifact get --project abc123 --artifact artifact_id
    pptctl diagnostics
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Optional
from urllib.parse import urlencode

# Add repo root to path for agent_client import
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from agent_client.client import AgentClient, AgentClientError, DEFAULT_BASE_URL
from agent_contract.capabilities import CAPABILITIES, CapabilityStatus


# Capability commands are derived from the contract registry so CI cannot
# silently accept a stale hand-maintained command list.  Batch commands are
# local CLI composites rather than Agent capabilities.
CLI_COMPOSITE_COMMANDS = frozenset({
    "operation wait",
    "batch status",
    "batch render",
    "batch cleanup",
})
CLI_COMMANDS = frozenset(
    cap.cli_command
    for cap in CAPABILITIES
    if cap.status != CapabilityStatus.removed
) | CLI_COMPOSITE_COMMANDS


def _print_json(data: Any) -> None:
    """Pretty-print JSON output."""
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_error(msg: str) -> None:
    """Print error message to stderr."""
    print(f"Error: {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Project commands
# ---------------------------------------------------------------------------

def cmd_project_create(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.create_project(
            name=args.name,
            description=args.description or "",
            canvas_profile=args.canvas,
            automation_mode=args.mode,
            review_policy=args.review_policy,
            mask_enabled=args.mask_enabled,
            presentation_mode=args.presentation_mode,
            config_package_id=args.config_package_id,
            config_package_version=args.config_package_version,
            config_overrides=json.loads(args.config_overrides) if args.config_overrides else None,
            course_id=args.course_id,
            chapter_id=args.chapter_id,
            idempotency_key=args.idempotency_key,
        )
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_project_list(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.list_projects(status=args.status, limit=args.limit)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_project_show(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.get_project(args.project)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_project_state(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        _print_json(client.get_project_state(args.project))
    except AgentClientError as exc:
        _print_error(str(exc))
        sys.exit(1)


def cmd_project_update(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.update_project(
            args.project,
            config_package_id=args.config_package_id,
            expected_config_hash=args.expected_config_hash,
            name=args.name,
            description=args.description,
            ai_mode=args.ai_mode,
            expected_revision=args.expected_revision,
            idempotency_key=args.idempotency_key,
        )
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Source commands
# ---------------------------------------------------------------------------

def cmd_source_set(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    content = None
    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            content = f.read()
    elif args.content:
        content = args.content

    supplied = sum(bool(value) for value in (content, args.topic))
    if supplied != 1:
        _print_error("Provide exactly one of --file/--content or --topic")
        sys.exit(2)

    try:
        result = client.set_source(args.project, content=content, topic=args.topic, idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Pipeline run commands
# ---------------------------------------------------------------------------

def cmd_run_start(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.start_pipeline(
            args.project,
            start_from=args.start_from,
            stop_at=args.stop_at,
            mode=args.mode,
            idempotency_key=args.idempotency_key,
        )
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_run_status(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.get_pipeline_status(args.project)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_run_stream(args: argparse.Namespace) -> None:
    """Poll pipeline status until terminal, printing each state change."""
    import time

    terminal_states = frozenset({
        "completed", "failed", "waiting_for_review", "waiting_for_user", "idle", "paused",
    })
    interval = getattr(args, "interval", 1.0)
    max_polls = getattr(args, "max_polls", 1800)
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    last_fingerprint: Optional[str] = None
    try:
        for _ in range(max_polls):
            result = client.get_pipeline_status(args.project)
            status = result.get("status", "unknown")
            stage = result.get("current_stage", "")
            run_id = result.get("run_id", "")
            fingerprint = f"{status}|{stage}|{run_id}"
            if fingerprint != last_fingerprint:
                _print_json(result)
                last_fingerprint = fingerprint
            if status in terminal_states:
                break
            time.sleep(interval)
        else:
            _print_error("Max polls reached; pipeline still running")
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_run_resume(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.resume_pipeline(args.project, stop_at=args.stop_at, idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Checkpoint commands
# ---------------------------------------------------------------------------

def cmd_approve(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.approve_checkpoint(
            args.project, args.checkpoint, approved=not args.reject, notes=args.notes,
            idempotency_key=args.idempotency_key, operation_id=args.operation_id,
            review_revision=args.review_revision,
        )
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Stage commands
# ---------------------------------------------------------------------------

def cmd_stage_get(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.get_stage(args.project, args.stage)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Image commands
# ---------------------------------------------------------------------------

def cmd_image_regenerate(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.regenerate_image(args.project, args.slide, args.instruction, idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Narration commands
# ---------------------------------------------------------------------------

def cmd_narration_update(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.update_narration(args.project, args.slide, args.text, expected_revision=args.expected_revision, idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# TTS commands
# ---------------------------------------------------------------------------

def cmd_tts_synthesize(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.synthesize_tts(args.project, idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Video commands
# ---------------------------------------------------------------------------

def cmd_video_render(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.render_video(args.project, idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Artifacts commands
# ---------------------------------------------------------------------------

def cmd_artifacts_list(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.list_artifacts(args.project, artifact_type=args.type, slide_id=args.slide)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_artifact_get(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.get_artifact(args.project, args.artifact)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Diagnostics commands
# ---------------------------------------------------------------------------

def cmd_project_delete(args: argparse.Namespace) -> None:
    if not args.confirm_delete:
        _print_error("project delete is destructive; pass --confirm-delete to proceed")
        sys.exit(1)
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.delete_project(args.project, expected_revision=args.expected_revision,
                                       idempotency_key=args.idempotency_key)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def _save_agent_bytes(client: AgentClient, path: str, out: str, *, expected_sha256: str | None = None,
                      max_bytes: int = 1024 * 1024 * 1024) -> None:
    try:
        result = client.download_file(path, out, expected_sha256=expected_sha256, max_bytes=max_bytes)
    except (AgentClientError, ValueError) as e:
        _print_error(str(e))
        sys.exit(1)
    _print_json(result)


def cmd_checkpoint_list(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.list_checkpoints(args.project)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_image_get(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    path = f"/api/agent/v1/projects/{args.project}/slides/{args.slide}/image"
    query = {}
    if args.variant != "working":
        query["variant"] = args.variant
    if args.archive_id:
        query["archive_id"] = args.archive_id
    _save_agent_bytes(client, path + ("?" + urlencode(query) if query else ""), args.out)


def cmd_audio_get(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    _save_agent_bytes(
        client,
        f"/api/agent/v1/projects/{args.project}/slides/{args.slide}/audio",
        args.out,
    )


def cmd_video_latest(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    _save_agent_bytes(
        client,
        f"/api/agent/v1/projects/{args.project}/videos/latest",
        args.out,
    )


def cmd_artifact_download(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        metadata = client.get_artifact(args.project, args.artifact)
        digest = args.sha256 or metadata["artifact"].get("sha256")
        if not digest:
            raise AgentClientError("Artifact file is unavailable for verified download", code="ARTIFACT_UNAVAILABLE")
    except AgentClientError as exc:
        _print_error(str(exc))
        sys.exit(1)
    _save_agent_bytes(
        client,
        f"/api/agent/v1/projects/{args.project}/artifacts/{args.artifact}/content",
        args.out,
        expected_sha256=digest,
        max_bytes=args.max_bytes,
    )

def cmd_image_upload(args: argparse.Namespace) -> None:
    from agent_client.transfers import upload_file

    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = upload_file(
            client,
            f"/api/agent/v1/projects/{args.project}/images/upload",
            args.file,
            field="file",
            form_fields={
                "slide_id": args.slide,
                "disposition": args.disposition,
                "expected_version": args.expected_version or "",
            },
            content_type=args.content_type,
            max_bytes=args.max_bytes,
        )
    except (AgentClientError, ValueError) as e:
        _print_error(str(e))
        sys.exit(1)
    _print_json(result)



def cmd_diagnostics(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.get_diagnostics()
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Digital Human commands
# ---------------------------------------------------------------------------

def cmd_digital_human_config(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        if getattr(args, "set", None):
            body = json.loads(args.set)
            result = client.update_digital_human_config(args.project, body)
        else:
            result = client.get_digital_human_config(args.project)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_digital_human_health(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.check_digital_human_health(args.project)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_digital_human_generate(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.generate_digital_human(args.project)
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)




# ---------------------------------------------------------------------------
# Batch commands
# ---------------------------------------------------------------------------

def cmd_batch_status(args: argparse.Namespace) -> None:
    """Get pipeline status for all (or filtered) projects in one call."""
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        projects = client.list_projects(status=args.status)
        project_list = projects.get("projects", projects) if isinstance(projects, dict) else projects
        results = []
        errors = []
        for proj in project_list:
            pid = proj.get("project_id", proj.get("id", "")) if isinstance(proj, dict) else str(proj)
            if not pid:
                continue
            try:
                status = client.get_pipeline_status(pid)
                results.append({"project_id": pid, "status": status})
            except AgentClientError as e:
                errors.append({"project_id": pid, "error": str(e)})
        _print_json({"results": results, "errors": errors, "total": len(results)})
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_batch_render(args: argparse.Namespace) -> None:
    """Submit video render jobs for all ready projects."""
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        projects = client.list_projects()
        project_list = projects.get("projects", projects) if isinstance(projects, dict) else projects
        results = []
        errors = []
        for proj in project_list:
            pid = proj.get("project_id", proj.get("id", "")) if isinstance(proj, dict) else str(proj)
            if not pid:
                continue
            try:
                result = client.render_video(pid)
                results.append({"project_id": pid, "result": result})
            except AgentClientError as e:
                errors.append({"project_id": pid, "error": str(e)})
        _print_json({"results": results, "errors": errors, "total": len(results)})
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_batch_cleanup(args: argparse.Namespace) -> None:
    """Delete completed or all projects (destructive)."""
    if not getattr(args, "confirm_delete", False):
        _print_error("Batch cleanup is destructive. Re-run with --confirm-delete.")
        sys.exit(2)
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        projects = client.list_projects(status=args.status)
        project_list = projects.get("projects", projects) if isinstance(projects, dict) else projects
        results = []
        errors = []
        for proj in project_list:
            pid = proj.get("project_id", proj.get("id", "")) if isinstance(proj, dict) else str(proj)
            if not pid:
                continue
            try:
                client.delete_project(pid)
                results.append({"project_id": pid, "deleted": True})
            except AgentClientError as e:
                errors.append({"project_id": pid, "error": str(e)})
        _print_json({"deleted": results, "errors": errors, "total": len(results)})
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_meta(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.get_meta()
        _print_json(result)
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


def cmd_identity(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        _print_json(client.get_identity())
    except AgentClientError as e:
        _print_error(str(e))
        sys.exit(1)


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def cmd_generation_control(args: argparse.Namespace) -> None:
    client = AgentClient(base_url=args.base_url, agent_token=args.token, app_token=getattr(args, "app_token", None))
    try:
        result = client.stop_generation(args.project, args.stage, args.operation_id) if args.subcommand == 'stop' else client.get_generation_status(args.project, args.stage)
        _print_json(result)
    except AgentClientError as error:
        _print_error(str(error))
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pptctl",
        description="PPT Studio CLI — Agent API operations",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Agent API base URL")
    parser.add_argument(
        "--token",
        default=os.environ.get("PPT_AGENT_API_KEY", ""),
        help="Agent API key (defaults to PPT_AGENT_API_KEY)",
    )

    parser.add_argument(
        "--app-token", default=os.environ.get("PPT_STUDIO_ACCESS_TOKEN") or os.environ.get("PPT_APP_TOKEN"),
        help="Independent application access token (PPT_STUDIO_ACCESS_TOKEN or PPT_APP_TOKEN)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    from cli.discovery import add_commands
    add_commands(subparsers)
    from cli.operations import add_commands as add_operation_commands
    add_operation_commands(subparsers)
    generation_capabilities = [cap for cap in CAPABILITIES if cap.id.startswith('generation.')]
    generation_parser = subparsers.add_parser(generation_capabilities[0].cli_command.split()[0], help='Generation safe-stop controls')
    generation_sub = generation_parser.add_subparsers(dest='subcommand', required=True)
    for capability in generation_capabilities:
        control_parser = generation_sub.add_parser(capability.cli_command.split()[1], help=capability.description)
        control_parser.add_argument('--project', required=True)
        control_parser.add_argument('--stage', required=True, choices=['storyboard_script', 'storyboard_visual', 'mask', 'tts', 'video'])
        if capability.id == 'generation.stop':
            control_parser.add_argument('--operation-id', required=True)
        control_parser.set_defaults(func=cmd_generation_control)

    # project
    proj_parser = subparsers.add_parser("project", help="Project management")
    proj_sub = proj_parser.add_subparsers(dest="subcommand", required=True)

    p_create = proj_sub.add_parser("create", help="Create a new project")
    p_create.add_argument("--name", required=True)
    p_create.add_argument("--description", default="")
    p_create.add_argument("--canvas", default="landscape_16_9", choices=["landscape_16_9", "portrait_9_16"])
    p_create.add_argument("--mode", choices=["auto", "manual"], help="Defaults to the creation package automation mode")
    p_create.add_argument("--review-policy", default="none", choices=["none", "images_and_video", "all_stages"], help="Review policy for checkpoint approval")
    p_create.add_argument("--mask-enabled", action=argparse.BooleanOptionalAction, default=False,
                          help="Legacy shorthand for --presentation-mode reveal")
    p_create.add_argument("--presentation-mode", choices=["full_frame", "reveal"], help="Defaults to full-frame presentation")
    p_create.add_argument("--config-package-id", default=None, help="Creation configuration package ID")
    p_create.add_argument("--config-package-version", type=int, default=None, help="Pinned creation configuration version")
    p_create.add_argument("--config-overrides", default=None, help="JSON object with project-only configuration overrides")
    p_create.add_argument("--course-id", default=None, help="Create under this course")
    p_create.add_argument("--chapter-id", default=None, help="Create under this chapter (also validates its course/account)")
    p_create.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate creation")
    p_create.set_defaults(func=cmd_project_create)

    p_list = proj_sub.add_parser("list", help="List projects")
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.set_defaults(func=cmd_project_list)

    p_show = proj_sub.add_parser("show", help="Show project details")
    p_show.add_argument("--project", required=True)
    p_show.set_defaults(func=cmd_project_show)
    p_state = proj_sub.add_parser("state", help="Inspect workflow state, blockers and candidate actions")
    p_state.add_argument("--project", required=True)
    p_state.set_defaults(func=cmd_project_state)

    p_update = proj_sub.add_parser("update", help="Update project")
    p_update.add_argument("--project", required=True)
    p_update.add_argument("--name", default=None)
    p_update.add_argument("--config-package-id", help="Apply this saved package separately, without generating")
    p_update.add_argument("--expected-config-hash", help="Source package content_hash; also supply --expected-revision")
    p_update.add_argument("--description", default=None)
    p_update.add_argument("--ai-mode", default=None)
    p_update.add_argument("--expected-revision", type=int, default=None, help="Optimistic lock: expected project revision")
    p_update.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate updates")
    p_update.set_defaults(func=cmd_project_update)

    p_delete = proj_sub.add_parser("delete", help="Delete a project (destructive)")
    p_delete.add_argument("--project", required=True)
    p_delete.add_argument("--expected-revision", type=int, default=None)
    p_delete.add_argument("--idempotency-key", default=None)
    p_delete.add_argument(
        "--confirm-delete",
        action="store_true",
        help="Confirm the destructive deletion",
    )
    p_delete.set_defaults(func=cmd_project_delete)

    # source
    src_parser = subparsers.add_parser("source", help="Set project source")
    src_sub = src_parser.add_subparsers(dest="subcommand", required=True)

    s_set = src_sub.add_parser("set", help="Set article content or topic")
    s_set.add_argument("--project", required=True)
    s_set.add_argument("--file", default=None, help="Path to article file (Markdown)")
    s_set.add_argument("--content", default=None, help="Direct article text")
    s_set.add_argument("--topic", default=None, help="Topic for AI generation")
    s_set.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate operations")
    s_set.set_defaults(func=cmd_source_set)

    # run
    run_parser = subparsers.add_parser("run", help="Pipeline operations")
    run_sub = run_parser.add_subparsers(dest="subcommand", required=True)

    r_start = run_sub.add_parser("start", help="Start pipeline")
    r_start.add_argument("--project", required=True)
    r_start.add_argument("--start-from", default=None)
    r_start.add_argument("--stop-at", default=None)
    r_start.add_argument("--mode", default="resume")
    r_start.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate pipeline starts")
    r_start.set_defaults(func=cmd_run_start)

    r_status = run_sub.add_parser("status", help="Get pipeline status")
    r_status.add_argument("--project", required=True)
    r_status.set_defaults(func=cmd_run_status)

    r_stream = run_sub.add_parser("stream", help="Stream pipeline progress via polling")
    r_stream.add_argument("--project", required=True)
    r_stream.add_argument("--interval", type=float, default=1.0, help="Polling interval in seconds")
    r_stream.add_argument("--max-polls", type=int, default=1800, help="Maximum number of polling iterations")
    r_stream.set_defaults(func=cmd_run_stream)

    r_resume = run_sub.add_parser("resume", help="Resume pipeline")
    r_resume.add_argument("--project", required=True)
    r_resume.add_argument("--stop-at", default=None)
    r_resume.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate resumes")
    r_resume.set_defaults(func=cmd_run_resume)

    # approve
    ap_parser = subparsers.add_parser("approve", help="Approve/reject checkpoint")
    ap_parser.add_argument("--project", required=True)
    ap_parser.add_argument("--checkpoint", required=True)
    ap_parser.add_argument("--operation-id", required=True, help="Exact operation ID from pipeline status")
    ap_parser.add_argument("--review-revision", type=int, required=True, help="Revision shown for the pending review")
    ap_parser.add_argument("--reject", action="store_true")
    ap_parser.add_argument("--notes", default="", help="Notes for rejection")
    ap_parser.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate approvals")
    ap_parser.set_defaults(func=cmd_approve)

    # stage
    st_parser = subparsers.add_parser("stage", help="Get stage data")
    st_sub = st_parser.add_subparsers(dest="subcommand", required=True)

    st_get = st_sub.add_parser("get", help="Get stage details")
    st_get.add_argument("--project", required=True)
    st_get.add_argument("--stage", required=True)
    st_get.set_defaults(func=cmd_stage_get)

    # image
    img_parser = subparsers.add_parser("image", help="Image operations")
    img_sub = img_parser.add_subparsers(dest="subcommand", required=True)

    i_regen = img_sub.add_parser("regenerate", help="Regenerate slide image")
    i_regen.add_argument("--project", required=True)
    i_regen.add_argument("--slide", required=True)
    i_regen.add_argument("--instruction", default="")
    i_regen.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate regeneration")
    i_regen.set_defaults(func=cmd_image_regenerate)

    i_get = img_sub.add_parser("get", help="Download the current slide image")
    i_get.add_argument("--project", required=True)
    i_get.add_argument("--slide", required=True)
    i_get.add_argument("--variant", choices=["working", "original"], default="working")
    i_get.add_argument("--archive-id", default="", help="Archive from image.recovery.list; default current slide")
    i_get.add_argument("--out", required=True, help="Output file path")
    i_get.set_defaults(func=cmd_image_get)
    i_upload = img_sub.add_parser("upload", help="Upload one slide image (multipart transport)")
    i_upload.add_argument("--project", required=True)
    i_upload.add_argument("--slide", required=True)
    i_upload.add_argument("--file", required=True, help="Image file to upload")
    i_upload.add_argument("--disposition", default="keep", choices=["keep", "cleanup", "reconfirm"])
    i_upload.add_argument("--expected-version", default="", help="Preview version; required with reconfirm and the unchanged working PNG")
    i_upload.add_argument("--content-type", default=None, help="MIME type; default application/octet-stream")
    i_upload.add_argument("--max-bytes", type=int, default=1024 * 1024 * 1024)
    i_upload.set_defaults(func=cmd_image_upload)

    # narration
    nar_parser = subparsers.add_parser("narration", help="Narration operations")
    nar_sub = nar_parser.add_subparsers(dest="subcommand", required=True)

    n_update = nar_sub.add_parser("update", help="Update narration text")
    n_update.add_argument("--project", required=True)
    n_update.add_argument("--slide", required=True)
    n_update.add_argument("--text", required=True)
    n_update.add_argument("--expected-revision", type=int, default=None, help="Optimistic lock: expected project revision")
    n_update.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate updates")
    n_update.set_defaults(func=cmd_narration_update)

    # tts
    tts_parser = subparsers.add_parser("tts", help="TTS operations")
    tts_sub = tts_parser.add_subparsers(dest="subcommand", required=True)

    t_synth = tts_sub.add_parser("synthesize", help="Synthesize audio")
    t_synth.add_argument("--project", required=True)
    t_synth.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate synthesis")
    t_synth.set_defaults(func=cmd_tts_synthesize)

    # video
    vid_parser = subparsers.add_parser("video", help="Video operations")
    vid_sub = vid_parser.add_subparsers(dest="subcommand", required=True)

    v_render = vid_sub.add_parser("render", help="Render video")
    v_render.add_argument("--project", required=True)
    v_render.add_argument("--idempotency-key", default=None, help="Idempotency key to prevent duplicate renders")
    v_render.set_defaults(func=cmd_video_render)

    v_latest = vid_sub.add_parser("latest", help="Download the latest final video")
    v_latest.add_argument("--project", required=True)
    v_latest.add_argument("--out", required=True, help="Output file path")
    v_latest.set_defaults(func=cmd_video_latest)

    # audio
    audio_parser = subparsers.add_parser("audio", help="Audio operations")
    audio_sub = audio_parser.add_subparsers(dest="subcommand", required=True)

    a_get = audio_sub.add_parser("get", help="Download the current slide audio")
    a_get.add_argument("--project", required=True)
    a_get.add_argument("--slide", required=True)
    a_get.add_argument("--out", required=True, help="Output file path")
    a_get.set_defaults(func=cmd_audio_get)

    # checkpoint
    ckpt_parser = subparsers.add_parser("checkpoint", help="Checkpoint operations")
    ckpt_sub = ckpt_parser.add_subparsers(dest="subcommand", required=True)

    c_list = ckpt_sub.add_parser("list", help="List available checkpoints")
    c_list.add_argument("--project", required=True)
    c_list.set_defaults(func=cmd_checkpoint_list)

    # artifacts
    art_parser = subparsers.add_parser("artifacts", help="Artifact operations")
    art_sub = art_parser.add_subparsers(dest="subcommand", required=True)

    a_list = art_sub.add_parser("list", help="List artifacts")
    a_list.add_argument("--project", required=True)
    a_list.add_argument("--type", default=None)
    a_list.add_argument("--slide", default=None)
    a_list.set_defaults(func=cmd_artifacts_list)

    artifact_parser = subparsers.add_parser("artifact", help="Get a single artifact")
    artifact_sub = artifact_parser.add_subparsers(dest="subcommand", required=True)
    a_get = artifact_sub.add_parser("get", help="Get artifact details and download URL")
    a_get.add_argument("--project", required=True)
    a_get.add_argument("--artifact", required=True)
    a_get.set_defaults(func=cmd_artifact_get)

    a_download = artifact_sub.add_parser("download", help="Download artifact binary content")
    a_download.add_argument("--project", required=True)
    a_download.add_argument("--artifact", required=True)
    a_download.add_argument("--out", required=True, help="Output file path")
    a_download.add_argument("--sha256", default=None, help="Expected hash; otherwise use artifact.get")
    a_download.add_argument("--max-bytes", type=int, default=1024 * 1024 * 1024)
    a_download.set_defaults(func=cmd_artifact_download)


    # diagnostics
    diag_parser = subparsers.add_parser("diagnostics", help="System diagnostics")
    diag_parser.set_defaults(func=cmd_diagnostics)

    # digital-human
    dh_parser = subparsers.add_parser("digital-human", help="Digital human operations")
    dh_sub = dh_parser.add_subparsers(dest="dh_action")

    dh_config = dh_sub.add_parser("config", help="Get or update digital-human config")
    dh_config.add_argument("--project", required=True)
    dh_config.add_argument("--set", default=None, help="JSON string to update config (PATCH)")
    dh_config.set_defaults(func=cmd_digital_human_config)

    dh_health = dh_sub.add_parser("health", help="Check digital-human service health")
    dh_health.add_argument("--project", required=True)
    dh_health.set_defaults(func=cmd_digital_human_health)

    dh_gen = dh_sub.add_parser("generate", help="Generate digital-human videos for all slides")
    dh_gen.add_argument("--project", required=True)
    dh_gen.set_defaults(func=cmd_digital_human_generate)


    # batch
    batch_parser = subparsers.add_parser("batch", help="Batch operations across multiple projects")
    batch_sub = batch_parser.add_subparsers(dest="batch_action", required=True)

    b_status = batch_sub.add_parser("status", help="Get pipeline status for all projects")
    b_status.add_argument("--status", default=None, help="Filter by project status")
    b_status.set_defaults(func=cmd_batch_status)

    b_render = batch_sub.add_parser("render", help="Submit video render for all projects")
    b_render.set_defaults(func=cmd_batch_render)

    b_cleanup = batch_sub.add_parser("cleanup", help="Delete projects (destructive)")
    b_cleanup.add_argument("--status", default="completed", help="Filter projects to delete by status")
    b_cleanup.add_argument(
        "--confirm-delete",
        action="store_true",
        help="Confirm deletion of every project selected by --status",
    )
    b_cleanup.set_defaults(func=cmd_batch_cleanup)

    # meta
    identity_parser = subparsers.add_parser("identity", help="Show the Agent creative account identity")
    identity_parser.set_defaults(func=cmd_identity)

    # meta
    meta_parser = subparsers.add_parser("meta", help="Agent API metadata")
    meta_parser.set_defaults(func=cmd_meta)

    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (AgentClientError, ValueError, OSError) as exc:
        print(json.dumps({"error": {
            "code": getattr(exc, "code", "CLIENT_INPUT_ERROR"), "message": str(exc),
            "details": getattr(exc, "details", {}),
        }}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
