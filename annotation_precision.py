"""Pure text guards for suggested annotations. Never invent OCR or audio offsets."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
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
_CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000}
_VALUE_TEXT = re.compile(r"^[+\-]?([\d.]+|[零〇一二两三四五六七八九十百千万]+)$")
_ARABIC_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")
_CN_UNDER_10K = re.compile(
    r"(?:[一二两三四五六七八九]千(?:零(?=[一二三四五六七八九](?:十|$)))?)?"
    r"(?:[一二两三四五六七八九]百(?:零(?=[一二三四五六七八九]$))?)?"
    r"(?:[一二三四五六七八九]?十)?[一二两三四五六七八九]?"
)
_CN_SHORTHAND = re.compile(r"[百千][一二两三四五六七八九]$|[百千]十|千[一二三四五六七八九]十")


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


def _parse_chinese_section(text: str) -> int | None:
    if not text:
        return None
    if text in ("零", "〇"):
        return 0
    # Reject shorthand (一百二), adjacent digits, and out-of-order units.
    if not _CN_UNDER_10K.fullmatch(text) or _CN_SHORTHAND.search(text):
        return None
    total = section = 0
    for char in text:
        if char in _CHINESE_DIGITS:
            section = _CHINESE_DIGITS[char]
            continue
        unit = _CHINESE_UNITS.get(char)
        if unit is None:
            return None
        total += (section or 1) * unit
        section = 0
    return total + section


def _number_value(text: str) -> Decimal | None:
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
        if not _ARABIC_NUMBER.fullmatch(text):
            return None
        try:
            return Decimal(text)
        except InvalidOperation:
            return None
    if "万" in text:
        if text.count("万") > 1:
            return None
        high_text, low_text = text.split("万", 1)
        high = _parse_chinese_section(high_text)
        if high is None or high <= 0:
            return None
        if not low_text:
            return Decimal(high * 10_000)
        if low_text.startswith(("零", "〇")):
            rest = low_text[1:]
            if not rest or "千" in rest or rest.startswith(("零", "〇")):
                return None
            low = _parse_chinese_section(rest)
            if low is None or low <= 0 or low >= 1000:
                return None
            return Decimal(high * 10_000 + low)
        # Without a bridging 零, the low section must explicitly specify 千
        # so shorthand like 一万五 (ambiguous 15000 vs 10005) stays in review.
        if "千" not in low_text:
            return None
        low = _parse_chinese_section(low_text)
        if low is None or low < 1000:
            return None
        return Decimal(high * 10_000 + low)
    parsed = _parse_chinese_section(text)
    return Decimal(parsed) if parsed is not None else None


def _minute_value(text: str) -> Decimal | None:
    text = fold_width(text)
    if (len(text) == 2 and text[0] in ("零", "〇")
            and text[1] in _CHINESE_DIGITS and text[1] not in ("零", "〇", "两")):
        return Decimal(_CHINESE_DIGITS[text[1]])
    return _number_value(text)


def _whole_int(value: Decimal | None) -> int | None:
    if value is None or value != value.to_integral_value():
        return None
    return int(value)


def _canonical_value(text: str) -> tuple[str, Decimal] | None:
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
        unit = money.group(2)
        if unit == "万元" and "万" in money.group(1):
            return None
        value = _number_value(money.group(1))
        if value is None:
            return None
        scale = Decimal(10_000) if unit == "万元" else Decimal(1)
        # Do not infer currency exchange rates.  The Chinese aliases are the
        # only forms that mean the same amount here.
        currency = "cny" if unit in {"元", "万元", "人民币"} else "usd"
        return (currency, value * scale)
    clock = re.fullmatch(r"(上午|下午|晚上|中午)(.+?)(?:点|时)(?:(半)|(.+?)分)?", text)
    if clock:
        hour = _whole_int(_number_value(clock.group(2)))
        minute = 30 if clock.group(3) else (_whole_int(_minute_value(clock.group(4))) if clock.group(4) else 0)
        if hour is None or minute is None or hour < 1 or hour > 12 or minute < 0 or minute >= 60:
            return None
        qualifier = clock.group(1)
        if qualifier == "上午":
            if hour == 12:
                return None
        elif qualifier == "中午":
            if hour not in {11, 12, 1}:
                return None
            if hour == 1:
                hour = 13
        elif qualifier == "下午":
            if hour < 1 or hour > 6:
                return None
            hour += 12
        elif qualifier == "晚上":
            if hour < 6 or hour > 11:
                return None
            hour += 12
        return ("time", Decimal(hour * 60 + minute))
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if clock:
        hour, minute = (int(part) for part in clock.groups())
        return ("time", Decimal(hour * 60 + minute)) if hour < 24 and minute < 60 else None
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
