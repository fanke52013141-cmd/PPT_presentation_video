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
_CHINESE_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
                   "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10_000}
_VALUE_TEXT = re.compile(r"^[+\-]?([\d.]+|[零〇一二两三四五六七八九十百千万]+)$")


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


def _number_value(text: str) -> float | None:
    """Parse a deliberately small, standalone Chinese or Arabic number.

    This is only used after the surrounding unit has been classified.  It must
    never turn a general sentence into a number, because that would weaken the
    target and measurement guards below.
    """
    text = fold_width(text)
    match = _VALUE_TEXT.fullmatch(text)
    if not match or len(text) > 12 or text.startswith(("+", "-")):
        return None
    if any(char.isdigit() for char in text) or "." in text:
        try:
            return float(text)
        except ValueError:
            return None
    # Reject shorthand (一百二), adjacent digits and out-of-order units.
    if not re.fullmatch(r"[零〇]|(?:[一二两三四五六七八九]千(?:零(?=[一二三四五六七八九](?:十|$)))?)?"
                        r"(?:[一二两三四五六七八九]百(?:零(?=[一二三四五六七八九]$))?)?"
                        r"(?:[一二三四五六七八九]?十)?[一二两三四五六七八九]?", text):
        return None
    if re.search(r"[百千][一二两三四五六七八九]$|[百千]十|千[一二三四五六七八九]十", text):
        return None
    total = section = 0
    for char in text:
        if char in _CHINESE_DIGITS:
            section = _CHINESE_DIGITS[char]
            continue
        unit = _CHINESE_UNITS.get(char)
        if unit is None:
            return None
        if unit == 10_000:
            total = (total + section) * unit
            section = 0
        else:
            total += (section or 1) * unit
            section = 0
    return float(total + section)


def _canonical_value(text: str) -> tuple[str, float] | None:
    """Return a value only for unambiguous text forms safe to auto-match.

    General prose, bare values, units with a different meaning, signs, and
    percentage points deliberately return ``None``.  Those cases continue to
    require review in the planner.
    """
    text = fold_width(text).strip()
    if not text or text[0] in "+-":
        return None
    percent = re.fullmatch(r"百分之(.+)", text) or re.fullmatch(r"(.+)%", text)
    if percent:
        value = _number_value(percent.group(1))
        return ("percent", value) if value is not None else None
    money = re.fullmatch(r"(.+?)(万元|元|人民币|美元)", text)
    if money:
        value = _number_value(money.group(1))
        if value is None:
            return None
        unit = money.group(2)
        scale = 10_000 if unit == "万元" else 1
        # Do not infer currency exchange rates.  The Chinese aliases are the
        # only forms that mean the same amount here.
        currency = "cny" if unit in {"元", "万元", "人民币"} else "usd"
        return (currency, value * scale)
    clock = re.fullmatch(r"(上午|下午|晚上|中午)(.+?)(?:点|时)(?:(半)|(.+?)分)?", text)
    if clock:
        hour = _number_value(clock.group(2))
        minute = 30.0 if clock.group(3) else (_number_value(clock.group(4)) if clock.group(4) else 0.0)
        if hour is None or minute is None or not hour.is_integer() or not minute.is_integer() or hour < 1 or hour > 12 or minute < 0 or minute >= 60:
            return None
        qualifier = clock.group(1)
        if hour == 12 and qualifier != "中午":
            return None
        if qualifier == "中午" and hour not in {11, 12, 1}:
            return None
        if qualifier in {"下午", "晚上"} and hour < 12:
            hour += 12
        elif qualifier == "中午" and hour < 11:
            hour += 12
        return ("time", hour * 60 + minute)
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if clock:
        hour, minute = (int(part) for part in clock.groups())
        return ("time", hour * 60 + minute) if hour < 24 and minute < 60 else None
    return None


def values_equivalent(spoken: str, screen: str) -> bool:
    """Whether two complete, safe value forms mean the same thing.

    Formatting equality remains handled by :func:`normalize_compare_text`.
    This narrower semantic bridge covers values people commonly say and show
    differently on a slide, such as ``百分之二十五`` and ``25%``.
    """
    left, right = _canonical_value(spoken), _canonical_value(screen)
    return left is not None and left == right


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
