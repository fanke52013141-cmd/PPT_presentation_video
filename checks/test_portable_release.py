"""Run the production portable staging code against a synthetic Git checkout."""

from pathlib import Path
import json
import sqlite3
import subprocess

import pytest

from creation_config_service import content_hash
from scripts.portable_html import transform_for_portable
from scripts.portable_release import (
    RUNTIME_REQUIRED, configure_embedded_python, create_private_database,
    missing_runtime_files, stage_release,
)


ROOT = Path(__file__).resolve().parents[1]


def _file(root, name, value="fixture"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


def _database(path, *, current=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE projects (id TEXT)")
        db.execute("INSERT INTO projects VALUES ('FAKE_HISTORIC_PROJECT')")
        db.execute("CREATE TABLE settings (key TEXT, value TEXT)")
        db.execute("INSERT INTO settings VALUES ('tts_provider', 'comfyui_tts')")
        db.execute("INSERT INTO settings VALUES ('image_api_key', 'SYNTHETIC_KEY_FOR_TEST')")
        if current:
            db.execute("CREATE TABLE schema_migrations (version INTEGER)")
            db.execute("INSERT INTO schema_migrations VALUES (14)")


def test_transform_tracks_current_production_roles_not_checkbox_syntax():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    transformed = transform_for_portable(html)
    assert 'data-ppt-edition="portable"' in transformed
    assert '进入作品输出' in transformed
    assert "数字人" not in transformed and "ComfyUI" not in transformed
    assert 'id="step-panel-8"' in transformed
    assert 'value="minimax"' in transformed
    assert transform_for_portable(transformed) == transformed
    assert "数字人" in html
    broken = html.replace('data-portable-remove="presenter-readiness"', '')
    with pytest.raises(ValueError, match="presenter-readiness"):
        transform_for_portable(broken)


def test_public_and_opted_in_private_staging_use_separate_data_policies(tmp_path):
    source = tmp_path / "repo"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    _file(source, "static/index.html", (ROOT / "static/index.html").read_text(encoding="utf-8"))
    _file(source, "server.py")
    _file(source, "README.md")
    subprocess.run(["git", "add", "server.py", "README.md", "static/index.html"], cwd=source, check=True)
    for required in RUNTIME_REQUIRED:
        _file(source, required)
    _file(source, "runtime/python/python313._pth", "python313.zip\n.\n#import site\n")
    _file(source, "static/fonts/portable/fake-test-font.ttf")
    _file(source, "runtime/_download/large-cache.zip")
    _file(source, "outside-allowlist.txt", "SYNTHETIC_SECRET")
    _file(source, "data/credentials.json", '{"key":"SYNTHETIC_API_KEY"}')
    template_payload = {"digital_human": {"enabled": True},
                        "automation": {"manual_pause_steps": ["digital_human", "annotation"]}}
    template_file = _file(source, "data/creation_configs.json", json.dumps({
        "packages": {"package-a": {"versions": {"1": {
            "payload": template_payload, "content_hash": content_hash(template_payload),
        }}}},
    }))
    original_template = template_file.read_bytes()
    _file(source, "data/model_voice_references/demo.wav", "fake voice")
    _database(source / "data" / "projects.db")
    assert missing_runtime_files(source) == []
    original_db = (source / "data/projects.db").read_bytes()

    public = tmp_path / "public-release"
    stage_release(source, public)
    assert set((public / "data").iterdir()) == {public / "data/.portable_root"}
    assert (public / "server.py").exists()
    for unapproved in ("outside-allowlist.txt", "README.md", "runtime/_download", "data/credentials.json"):
        assert not (public / unapproved).exists()
    pth = configure_embedded_python(public)
    assert pth.read_text(encoding="ascii").splitlines().count(r"..\..") == 1
    assert pth.read_text(encoding="ascii").splitlines().count("import site") == 1

    private = tmp_path / "private-release"
    stage_release(source, private, private=True)
    assert (private / "data/credentials.json").is_file()
    assert (private / "data/model_voice_references/demo.wav").is_file()
    assert not (private / "outside-allowlist.txt").exists()
    assert template_file.read_bytes() == original_template
    stored = json.loads((private / "data/creation_configs.json").read_text(encoding="utf-8"))
    copied = stored["packages"]["package-a"]["versions"]["1"]
    assert copied["payload"] == {"automation": {"manual_pause_steps": ["annotation"]}}
    assert copied["content_hash"] == content_hash(copied["payload"])
    with sqlite3.connect(private / "data/projects.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM projects").fetchone() == (0,)
        assert conn.execute("SELECT value FROM settings WHERE key='image_api_key'").fetchone() == ("SYNTHETIC_KEY_FOR_TEST",)
        assert conn.execute("SELECT value FROM settings WHERE key='tts_provider'").fetchone() == ("minimax",)
    assert (source / "data/projects.db").read_bytes() == original_db


def test_private_snapshot_rejects_unexpected_missing_migrated_tables(tmp_path):
    source = tmp_path / "original.db"
    target = tmp_path / "out.db"
    _database(source, current=True)
    before = source.read_bytes()
    with pytest.raises(ValueError, match="agent_idempotency_records"):
        create_private_database(source, target)
    assert not target.exists()
    assert source.read_bytes() == before


def test_prerequisite_report_names_missing_font_renderer_and_embedded_executables(tmp_path):
    missing = missing_runtime_files(tmp_path)
    assert any("chrome-headless-shell.exe" in item for item in missing)
    assert any("fonts" in item for item in missing)
    assert "runtime/python/python.exe" in missing
    assert "tools/ffmpeg/bin/ffmpeg.exe" in missing
