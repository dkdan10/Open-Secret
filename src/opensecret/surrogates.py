"""Lone surrogates (SPEC.md section 6).

A surrogate is half of a character: code points U+D800 to U+DFFF, which mean
something only as a high one followed by a low one. Text cannot hold one on its
own, and a run record cannot either: the line it would write does not read back.

A model can still produce one. A JSON escape such as `\\ud83d` with no partner
reads as a lone surrogate, whether the provider wrote it in its reply or the
model wrote it inside the JSON of a decode reply. So each one is replaced by
U+FFFD, the replacement character, where it comes in, and counted.
"""

import re
from typing import Any, TypeVar

REPLACEMENT = "\N{REPLACEMENT CHARACTER}"  # U+FFFD

_PAIR = re.compile("[\ud800-\udbff][\udc00-\udfff]")
_LONE = re.compile("[\ud800-\udfff]")

T = TypeVar("T")


def _joined(pair: re.Match[str]) -> str:
    """The one character that a high and a low surrogate stand for."""
    high, low = (ord(half) for half in pair.group())
    return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))


def replace_lone_surrogates(text: str) -> tuple[str, int]:
    """`text` with every lone surrogate replaced by U+FFFD, and how many there were.

    A high surrogate followed by a low one is a whole character written in two
    halves. It is joined into that character and is not counted.
    """
    return _LONE.subn(REPLACEMENT, _PAIR.sub(_joined, text))


def replace_in(value: T) -> tuple[T, int]:
    """`value` with every lone surrogate in it replaced, and how many there were.

    It goes through strings, lists, tuples (named tuples too) and dicts, keys and
    values alike. Anything else is given back as it is. Two keys that differ
    only in a lone surrogate become one key, and the later one is kept.
    """
    count = 0

    def clean(item: Any) -> Any:
        nonlocal count
        if isinstance(item, str):
            item, replaced = replace_lone_surrogates(item)
            count += replaced
            return item
        if isinstance(item, tuple):
            cleaned = [clean(part) for part in item]
            # A named tuple is made from its fields, a plain tuple from one iterable.
            return type(item)(*cleaned) if hasattr(item, "_fields") else type(item)(cleaned)
        if isinstance(item, list):
            return [clean(part) for part in item]
        if isinstance(item, dict):
            return {clean(key): clean(part) for key, part in item.items()}
        return item

    return clean(value), count
