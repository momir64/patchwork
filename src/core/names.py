"""Helpers for turning titles into file names and into comparable keys."""
import hashlib
import re
import unicodedata
from functools import lru_cache

_BAD_CHARS = re.compile(r'[<>"/\\|?*\x00-\x1f]')           # includes the backslash, which would otherwise start a sub-folder


def safe_filename(label: str) -> str:
    """File-system safe name. ':' becomes ' -' (same convention as the old scripts)."""
    s = label.replace(":", " -")
    s = _BAD_CHARS.sub("-", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s) > 110:                                           # Windows refuses very long paths: shorten, keep it unique
        s = s[:100].rstrip(" .") + "~" + hashlib.md5(label.encode("utf-8")).hexdigest()[:8]
    return s or "_"


_SYMBOLS = "+×÷=−"


def symbols_of(part: str) -> str:
    """The symbols a title starts with when its first word is nothing but them: '÷ (Deluxe)' -> '÷'."""
    words = part.split()
    if not words or any(c.isalnum() for c in words[0]):
        return ""
    return "".join(c for c in words[0] if c in _SYMBOLS)


def old_key(label: str) -> str:
    s = unicodedata.normalize("NFKD", label.casefold())
    return "".join(c for c in s if c.isalnum())


@lru_cache(maxsize=None)
def norm_key(label: str) -> str:
    """Loose comparison key: 'Avatar: The Last Airbender' == 'Avatar - The Last Airbender'. A title made only of symbols
    keeps them, so 'Ed Sheeran - +' and 'Ed Sheeran - ×' stay two albums."""
    s = unicodedata.normalize("NFKD", label.casefold())
    out = ""
    for part in s.split(" - "):
        plain = "".join(c for c in part if c.isalnum())
        out += symbols_of(part) + plain if plain else "".join(part.replace("|", "").split())
    return out


def fold(text: str) -> str:
    """For searching: lower case, without accents (š c ć č ž = s c c c z) and with đ written as dj."""
    s = unicodedata.normalize("NFKD", str(text).casefold().replace("đ", "dj"))
    return "".join(c for c in s if not unicodedata.combining(c))


def sort_key(label: str):
    return (label.casefold(), label)
