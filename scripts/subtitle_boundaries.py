"""Keep numeric expressions intact in both subtitle splitters."""
import re

_NUMBER = re.compile(r"[+\-−]?\d+(?:[.,:：/\-]\d+)*(?:[%％‰℃]|万元|亿元|厘米|毫米|千米|kg|cm|mm|km|°C)?")


def safe_cut_index(text: str, index: int, limit: int) -> int:
    for match in _NUMBER.finditer(text, 0, limit * 2 + 1):
        if match.start() > index:
            break
        if 0 < match.start() <= index < match.end() - 1 and len(match[0]) <= limit:
            return match.start() - 1
    return index
