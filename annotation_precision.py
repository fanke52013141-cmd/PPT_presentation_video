"""Pure text guards for suggested annotations. Never invent OCR or audio offsets."""
from __future__ import annotations

import re


# One code point in, one code point out. NFKC would also change m² to m2
# and can change the length of the OCR range, e.g. a single Unicode fraction.
_WIDTH = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
_WIDTH.update(str.maketrans({"−": "-", "　": " ", "￥": "¥"}))
_PROSE_PUNCT = re.compile(r"""[\s。、,.!?:;()\[\]【】「」『』“”"'·—\-~/\\|]+""")
_NUMBER = re.compile(
    r"(?:[+¥$£€±-]\s*){0,2}(?:\d+(?:\s*[.,:/]\s*\d+)*|\.\d+)(?:[eE][+-]?\d+)?"
    r"(?:\s*(?:[%‰‱℃℉]|°[CF]?|[A-Za-zμµ]+[²³]?(?:/[A-Za-zμµ]+)?"
    r"|分钟|小时|公里|公斤|千克|毫秒|厘米|毫米|个百分点"
    r"|[万亿千百]?(?:美元|元|人|件|次|分|名|场|题|套|个|户|吨)|[万亿千百年月日时秒米克倍折]))?"
)


def fold_width(text: str) -> str:
    return text.translate(_WIDTH)


def _layout_key(text: str) -> tuple[str, list[int]]:
    """Keep indexes so comparisons never replace original OCR token offsets."""
    chars, offsets = [], []
    for i, char in enumerate(fold_width(text)):
        if char.isspace():
            continue
        if chars and i > offsets[-1] + 1 and chars[-1].isdigit() and char.isdigit():
            chars.append(" ")
            offsets.append(i - 1)
        chars.append(char)
        offsets.append(i)
    return "".join(chars), offsets


def normalize_compare_text(text: str) -> str:
    if not any(c.isdigit() for c in text):
        return _PROSE_PUNCT.sub("", fold_width(text)).lower()
    # For measurements, case in units matters (e.g. MW/mW). Keep separators,
    # percentages and signs. Allow layout spaces, but never join two digits.
    return _layout_key(text)[0]


def cuts_measurement(text: str, start: int, end: int) -> bool:
    """Detect a model selecting e.g. just '12' inside '−12' or '12%'."""
    if not any(c.isdigit() for c in text[start:end]):
        return False
    return any(m.start() < start < m.end() or m.start() < end < m.end()
               for m in _NUMBER.finditer(fold_width(text)))


def occurrences(text: str, phrase: str) -> list[tuple[int, int]]:
    """All matching raw OCR spans, including overlaps and layout variants."""
    text, offsets = _layout_key(text)
    phrase = _layout_key(phrase)[0]
    positions = []
    start = 0
    while phrase and (pos := text.find(phrase, start)) >= 0:
        positions.append((offsets[pos], offsets[pos + len(phrase) - 1] + 1))
        start = pos + 1
    return positions


def label_key(prefix: str) -> str:
    """Use adjacent label text, not a number elsewhere in the sentence."""
    prefix = re.sub(r"[\s:]+$", "", fold_width(prefix))
    prefix = re.sub(r"(?:为|是|达到|等于)$", "", prefix)
    label = re.search(r"[^\W\d_]{2,}$", prefix.strip())
    return label.group() if label else ""


def label_matches(spoken_prefix: str, screen_prefix: str) -> bool:
    spoken, screen = label_key(spoken_prefix), label_key(screen_prefix)
    return bool(spoken and screen and (spoken.endswith(screen) or screen.endswith(spoken)))
