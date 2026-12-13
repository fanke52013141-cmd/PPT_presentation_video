"""Apply the supported portable edition to the source HTML, without regexing tags."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path


_DROP_ROLES = {
    "presenter-rail", "presenter-panel", "presenter-audio",
    "presenter-readiness", "presenter-pause", "presenter-script",
    "local-tts-setting-option", "local-tts-setting-fields",
    "local-tts-model-option", "local-tts-model-fields",
}
_REPLACEMENTS = {
    "after-annotation": "进入作品输出",
    "manual-mode-copy": "创建后进入第 1 步；图片、AI Mask、旁白与勾画标注等环节由你逐项完成。",
}


@dataclass
class _Element:
    tag: str
    role: str
    start: int
    content: int
    depth: int = 1


class _EditionParser(HTMLParser):
    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self.source = source
        self.offsets = [0]
        for row in source.splitlines(keepends=True):
            self.offsets.append(self.offsets[-1] + len(row))
        self.edits: list[tuple[int, int, str]] = []
        self.marked: list[_Element] = []
        self.roles: set[str] = set()
        self.edition = False

    def _index(self) -> int:
        row, col = self.getpos()
        return self.offsets[row - 1] + col

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        for el in self.marked:
            if tag == el.tag:
                el.depth += 1
        start = self._index()
        end = start + len(self.get_starttag_text() or "")
        if tag == "html":
            if values.get("data-ppt-edition") == "portable":
                self.edition = True
            elif "data-ppt-edition" not in values:
                self.edits.append((end - 1, end - 1, ' data-ppt-edition="portable"'))
            else:
                raise ValueError("Unexpected source edition")
        role = values.get("data-portable-remove") or values.get("data-portable-text")
        if role:
            if role in self.roles:
                raise ValueError(f"Portable role repeated: {role}")
            self.roles.add(role)
            self.marked.append(_Element(tag, role, start, end))

    def handle_endtag(self, tag: str) -> None:
        for element in self.marked[::-1]:
            if tag != element.tag:
                continue
            element.depth -= 1
            if element.depth:
                continue
            self.marked.remove(element)
            end = self._index()
            if element.role in _DROP_ROLES:
                after = self.source.find(">", end) + 1
                self.edits.append((element.start, after, ""))
            elif element.role in _REPLACEMENTS:
                self.edits.append((element.content, end, _REPLACEMENTS[element.role]))
            else:
                raise ValueError(f"Unknown portable role: {element.role}")

    def handle_comment(self, data: str) -> None:
        if "数字人" in data or "ComfyUI" in data:
            start = self._index()
            self.edits.append((start, self.source.index("-->", start) + 3, ""))


def transform_for_portable(source: str) -> str:
    parser = _EditionParser(source)
    parser.feed(source)
    parser.close()
    if parser.edition:
        return source
    if parser.marked or parser.roles != _DROP_ROLES | _REPLACEMENTS.keys():
        raise ValueError(f"Missing/malformed portable feature roles: {sorted((_DROP_ROLES | _REPLACEMENTS.keys()) - parser.roles)}")
    edits = []
    for start, end, text in sorted(parser.edits, key=lambda edit: (edit[0], -edit[1])):
        if edits and start < edits[-1][1]:
            if end > edits[-1][1]:
                raise ValueError("Portable feature ranges overlap without nesting")
            continue
        edits.append((start, end, text))
    for start, end, text in reversed(edits):
        source = source[:start] + text + source[end:]
    for marker in ('id="step-panel-9"', "digital_human_panel.js", 'value="comfyui_tts"',
                   'id="step8-digital-human-status"', "数字人"):
        if marker in source:
            raise ValueError(f"Unsupported feature remains in the portable page: {marker}")
    return source


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index_html", type=Path)
    args = parser.parse_args()
    source = args.index_html.read_text(encoding="utf-8")
    args.index_html.write_text(transform_for_portable(source), encoding="utf-8")
    print("Portable index: optional presenter and local TTS components removed")


if __name__ == "__main__":
    main()
