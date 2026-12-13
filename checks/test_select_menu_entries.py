"""D04: page entries must not opt out of the shared menu renderer.

Include script-generated controls: a hidden source enhanced by mistake creates
a second, visible selector even when the intended UI consists of cards.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest


STATIC = Path(__file__).resolve().parents[1] / "static"


class _Selects(HTMLParser):
    def __init__(self, path: Path):
        super().__init__()
        self.selects = []
        text = path.read_text(encoding="utf-8")
        # JS files contain HTML template fragments, not complete documents.
        for tag in re.findall(r"<select\b[^>]*>", text, flags=re.IGNORECASE):
            self.feed(tag)

    def handle_starttag(self, tag, attrs):
        if tag == "select":
            self.selects.append(dict(attrs))


def test_all_application_selects_use_shared_menus():
    bypasses = []
    for path in [*STATIC.glob("*.html"), *STATIC.glob("*.js")]:
        for attrs in _Selects(path).selects:
            if "data-select-menu-native" in attrs:
                bypasses.append((path.name, attrs))
    assert not bypasses, bypasses


@pytest.mark.parametrize(
    ("entry", "source_id"),
    [
        ("index.html", "current-account-select"),
        ("index.html", "creation-config-image-style-template"),
        ("style_reference_manager_extension.js", "style-panel-template-select"),
    ],
)
def test_card_and_account_pickers_have_no_second_visible_entry(entry, source_id):
    sources = [s for s in _Selects(STATIC / entry).selects if s.get("id") == source_id]
    assert len(sources) == 1
    assert "hidden" in sources[0]


@pytest.mark.parametrize(
    ("entry", "labels"),
    [
        ("video_controls.js", ["播放倍速", "音量增强"]),
        ("output_render.js", ["导出语速"]),
    ],
)
def test_playback_and_export_keep_distinct_accessible_names(entry, labels):
    controls = _Selects(STATIC / entry).selects
    for label in labels:
        matches = [s for s in controls if s.get("aria-label") == label]
        assert len(matches) == 1
        assert "hidden" not in matches[0]
