"""Exercise the direct binary/multipart Agent handlers, not a JSON mock."""

from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_api.domain_routes import artifacts, images_ext
from agent_contract.capabilities import CAPABILITIES
from agent_contract.discovery import describe_capability
from checks.test_image_originals import SLIDE, png, set_title, slide  # noqa: F401
from cli import pptctl
from database import get_db


def test_agent_recovery_download_and_review_are_version_bound(slide):
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: None
    app.include_router(artifacts.router, prefix="/api/agent/v1")
    app.include_router(images_ext.router, prefix="/api/agent/v1")
    api = TestClient(app)
    base = "/api/agent/v1/projects/p"
    download = f"{base}/slides/{SLIDE}/image"
    preview = f"{base}/images/{SLIDE}/change-preview"

    def upload(data, disposition="keep", version=""):
        return api.post(f"{base}/images/upload", data={
            "slide_id": SLIDE, "disposition": disposition, "expected_version": version,
        }, files={"file": ("slide.png", data, "image/png")})

    red, blue = png("red"), png("blue")
    assert upload(red).json()["fitted_for_subtitles"]
    assert api.get(download).content != red
    assert api.get(download, params={"variant": "original"}).content == red
    assert upload(blue).status_code == 200
    recovery = api.get(f"{base}/images/{SLIDE}/recovery").json()
    archive = recovery["items"][0]
    assert archive["original"]["extension"] == "png"
    archived = {"variant": "original", "archive_id": archive["archive_id"]}
    assert api.get(download, params=archived).content == red
    assert api.get(download, params={"variant": "original"}).content == blue
    assert api.get(download, params={"variant": "unknown"}).status_code == 422
    assert api.get(download, params={"archive_id": "../bad"}).status_code == 400

    working = api.get(download).content
    old_version = api.get(preview).json()["version"]
    set_title(slide.root, "雨落到哪里？")
    review = api.get(preview).json()
    assert review["review_title"] == "雨落到哪里？"
    assert upload(working, "reconfirm").status_code == 428
    assert upload(working, "reconfirm", old_version).status_code == 409
    assert upload(red, "reconfirm", review["version"]).status_code == 409
    accepted = upload(working, "reconfirm", review["version"])
    assert accepted.status_code == 200 and accepted.json()["unchanged"]
    assert api.get(download).content == working
    assert api.get(download, params={"variant": "original"}).content == blue
    assert slide.changed == [SLIDE, SLIDE]


def test_agent_image_discovery_exposes_correct_transport_and_parameters():
    caps = {c.id: describe_capability(c) for c in CAPABILITIES if c.id in {"image.get", "image.upload"}}
    download, upload = caps["image.get"], caps["image.upload"]
    assert download["response_kind"] == "binary" and not download["invocable"]
    assert download["bindings"]["variant"] == download["bindings"]["archive_id"] == "query"
    assert download["input_schema"]["properties"]["variant"]["enum"] == ["working", "original"]
    assert upload["response_kind"] == "file_upload" and not upload["invocable"]
    schema = upload["input_schema"]
    assert set(schema["required"]) == {"project_id", "slide_id", "file"}
    assert schema["properties"]["file"]["format"] == "binary"
    assert "reconfirm" in schema["properties"]["disposition"]["enum"]


def test_image_cli_defaults_and_explicit_source_options(monkeypatch):
    paths = []
    monkeypatch.setattr(pptctl, "AgentClient", lambda **_kwargs: object())
    monkeypatch.setattr(pptctl, "_save_agent_bytes", lambda _client, url, _out: paths.append(url))
    parser = pptctl.build_parser()
    base = ["--project", "p", "--slide", SLIDE]
    args = ["image", "get", *base, "--out", "example.png"]
    for options in ([], ["--variant", "original", "--archive-id", "one&id"]):
        parsed = parser.parse_args(args + options)
        parsed.func(parsed)
    assert paths[0] == f"/api/agent/v1/projects/p/slides/{SLIDE}/image"
    assert parse_qs(urlsplit(paths[1]).query) == {"variant": ["original"], "archive_id": ["one&id"]}
    upload = parser.parse_args(["image", "upload", *base, "--file", "viewed.png",
                                "--disposition", "reconfirm", "--expected-version", "reviewed"])
    assert upload.disposition == "reconfirm" and upload.expected_version == "reviewed"
