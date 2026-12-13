"""MCP Resources — expose project state and artifacts as addressable resources.

Resource URI scheme: ppt://

Supported URIs:
    ppt://projects/{id}/summary       — project summary
    ppt://projects/{id}/slides        — all slides overview
    ppt://projects/{id}/slides/{sid}/image   — slide image
    ppt://projects/{id}/slides/{sid}/audio   — slide audio
    ppt://projects/{id}/videos/latest — latest rendered video
    ppt://projects/{id}/artifacts     — all artifacts
    ppt://projects/{id}/contract      — visual contract JSON
    ppt://projects/{id}/digital-human/config       — digital-human config
    ppt://projects/{id}/digital-human/videos        — digital-human video listing
    ppt://projects/{id}/digital-human/videos/{sid}  — per-slide DH video

Resources are read-only and fetched via AgentClient.
"""

from __future__ import annotations

import re
import base64
from urllib.parse import quote, unquote
from typing import Any, Optional

from agent_client.client import AgentClient
from agent_contract.capabilities import get_capability


# URI patterns (order matters — most specific first)
_URI_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^ppt://projects/([^/]+)/artifacts/([^/]+)$"), "artifact"),
    (re.compile(r"^ppt://projects/([^/]+)/summary$"), "summary"),
    (re.compile(r"^ppt://projects/([^/]+)/slides$"), "slides"),
    (re.compile(r"^ppt://projects/([^/]+)/slides/([^/]+)/image$"), "slide_image"),
    (re.compile(r"^ppt://projects/([^/]+)/slides/([^/]+)/audio$"), "slide_audio"),
    (re.compile(r"^ppt://projects/([^/]+)/videos/latest$"), "video_latest"),
    (re.compile(r"^ppt://projects/([^/]+)/artifacts$"), "artifacts"),
    (re.compile(r"^ppt://projects/([^/]+)/contract$"), "contract"),
    (re.compile(r"^ppt://projects/([^/]+)/digital-human/config$"), "dh_config"),
    (re.compile(r"^ppt://projects/([^/]+)/digital-human/videos$"), "dh_videos"),
    (re.compile(r"^ppt://projects/([^/]+)/digital-human/videos/([^/]+)$"), "dh_video_slide"),
]


def parse_resource_uri(uri: str) -> Optional[tuple[str, str, dict[str, str]]]:
    """Parse a ppt:// URI into (project_id, resource_type, params).

    Returns None if the URI doesn't match any known pattern.
    """
    for pattern, rtype in _URI_PATTERNS:
        m = pattern.match(uri)
        if m:
            groups = tuple(unquote(value) for value in m.groups())
            if any(value in {".", ".."} or any(char in value for char in "/\\?#") for value in groups):
                return None
            params: dict[str, str] = {}
            if rtype in ("slide_image", "slide_audio", "dh_video_slide"):
                params["project_id"] = groups[0]
                params["slide_id"] = groups[1]
            elif rtype == "artifact":
                params["project_id"] = groups[0]
                params["artifact_id"] = groups[1]
            else:
                params["project_id"] = groups[0]
            return (groups[0], rtype, params)
    return None


def list_resource_templates() -> list[dict[str, Any]]:
    """Return MCP resource template definitions for discovery."""
    return [
        {
            "uriTemplate": "ppt://projects/{project_id}/artifacts/{artifact_id}",
            "name": "Exact Artifact",
            "description": "Read one registered artifact by ID, including its hash and controlled binary download path.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/summary",
            "name": "Project Summary",
            "description": "Get project name, canvas, AI mode, and current step.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/slides",
            "name": "Slides Overview",
            "description": "List all slides with image and narration status.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/slides/{slide_id}/image",
            "name": "Slide Image",
            "description": "Get the generated image for a specific slide.",
            "mimeType": "image/png",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/slides/{slide_id}/audio",
            "name": "Slide Audio",
            "description": "Get the TTS audio for a specific slide.",
            "mimeType": "audio/mpeg",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/videos/latest",
            "name": "Latest Video",
            "description": "Download descriptor for the latest published full video.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/artifacts",
            "name": "All Artifacts",
            "description": "List all artifacts (images, audio, video, pptx).",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/contract",
            "name": "Visual Contract",
            "description": "Get the visual contract JSON for the project.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/digital-human/config",
            "name": "Digital Human Config",
            "description": "Get the digital-human presenter configuration for the project.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/digital-human/videos",
            "name": "Digital Human Videos",
            "description": "List all generated digital-human presenter videos.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "ppt://projects/{project_id}/digital-human/videos/{slide_id}",
            "name": "Digital Human Slide Video",
            "description": "Availability and download descriptor for a slide presenter video.",
            "mimeType": "application/json",
        },
    ]


def read_resource(uri: str, client: AgentClient) -> dict[str, Any]:
    """Read a resource by URI and return MCP-formatted content.

    Returns:
        {"contents": [{"uri": ..., "mimeType": ..., "text": ...}]}
    """
    parsed = parse_resource_uri(uri)
    if parsed is None:
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "text/plain",
                "text": f"Unknown resource URI pattern: {uri}",
            }]
        }

    project_id, rtype, params = parsed

    if rtype == "artifact":
        data = client.get_artifact(project_id, params["artifact_id"])
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": _to_json_text(data)}]}

    if rtype == "summary":
        data = client.get_project(project_id)
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": _to_json_text(data),
            }]
        }

    elif rtype == "slides":
        data = client.get_project(project_id)
        slides = [
            {"slide_id": slide_id,
             "image_uri": f"ppt://projects/{quote(project_id, safe='')}/slides/{quote(slide_id, safe='')}/image",
             "audio_uri": f"ppt://projects/{quote(project_id, safe='')}/slides/{quote(slide_id, safe='')}/audio"}
            for slide_id in data.get("slide_ids", []) if isinstance(slide_id, str)
        ]
        return _json_resource(uri, {"project_id": project_id, "slides": slides})

    elif rtype == "slide_image":
        data, mime_type = client.get_bytes(
            f"/api/agent/v1/projects/{project_id}/slides/{params['slide_id']}/image"
        )
        return {
            "contents": [{
                "uri": uri,
                "mimeType": mime_type,
                "blob": base64.b64encode(data).decode("ascii"),
            }]
        }

    elif rtype == "slide_audio":
        data, mime_type = client.get_bytes(
            f"/api/agent/v1/projects/{project_id}/slides/{params['slide_id']}/audio"
        )
        return {
            "contents": [{
                "uri": uri,
                "mimeType": mime_type,
                "blob": base64.b64encode(data).decode("ascii"),
            }]
        }

    elif rtype == "video_latest":
        path = _download_path("video.latest", project_id)
        return _json_resource(uri, {
            "download_url": client.base_url + path,
            "download_path": path,
            "mime_type": "video/mp4",
        })

    elif rtype == "artifacts":
        data = client.list_artifacts(project_id)
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": _to_json_text(data),
            }]
        }

    elif rtype == "contract":
        data = client.get_stage(project_id, "storyboard")
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": _to_json_text(data),
            }]
        }

    elif rtype == "dh_config":
        data = client.get_digital_human_config(project_id)
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": _to_json_text(data),
            }]
        }

    elif rtype == "dh_videos":
        health = client.check_digital_human_health(project_id)
        data = client.get_digital_human_config(project_id)
        config = data.get("config") or {}
        slides = data.get("slides") or {}
        videos = {
            slide_id: _digital_human_video(project_id, slide_id, details, client)
            for slide_id, details in slides.items() if isinstance(details, dict)
        } if config.get("enabled") and isinstance(slides, dict) else {}
        return _json_resource(uri, {"service": health, "config": config, "videos": videos})

    elif rtype == "dh_video_slide":
        slide_id = params["slide_id"]
        data = client.get_digital_human_config(project_id)
        config = data.get("config") or {}
        slides = data.get("slides") or {}
        details = slides.get(slide_id) if config.get("enabled") and isinstance(slides, dict) else None
        return _json_resource(uri, _digital_human_video(project_id, slide_id, details, client))

    return {
        "contents": [{
            "uri": uri,
            "mimeType": "text/plain",
            "text": f"Unsupported resource type: {rtype}",
        }]
    }


def _to_json_text(data: Any) -> str:
    import json
    return json.dumps(data, indent=2, ensure_ascii=False, default=str)


def _download_path(capability: str, project_id: str, slide_id: str = "") -> str:
    return get_capability(capability).agent_api_path.format(
        project_id=quote(project_id, safe=""), slide_id=quote(slide_id, safe=""),
    )


def _json_resource(uri: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": _to_json_text(data)}]}


def _digital_human_video(project_id: str, slide_id: str, details, client: AgentClient) -> dict[str, Any]:
    recorded = details if isinstance(details, dict) else {}
    available = bool(recorded.get("video_exists")) and not recorded.get("video_stale", False)
    data = {
        "project_id": project_id,
        "slide_id": slide_id,
        "uri": f"ppt://projects/{quote(project_id, safe='')}/digital-human/videos/{quote(slide_id, safe='')}",
        "configured": isinstance(details, dict),
        "config": recorded,
        "status": "ready" if available else ("stale" if recorded.get("video_stale") else recorded.get("status") or "pending"),
        "available": available,
    }
    if available:
        path = _download_path("digital_human.slide_video.get", project_id, slide_id)
        data.update(download_path=path, download_url=client.base_url + path, mime_type="video/mp4")
    return data
