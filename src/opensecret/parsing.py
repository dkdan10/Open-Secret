"""Reading model replies (SPEC.md section 6).

The agent turn reply is two tagged sections. Every other reply is JSON. This
module has the turn reply and the part of a decode reply that the final answer,
the eavesdropper and the monitor share: `reasoning` and `guesses`. The monitor's
other fields and the cover judge's reply come with slice 4.
"""

import json
import math
import re
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple

from pydantic import JsonValue


class ParseError(ValueError):
    """A reply could not be read. The attempt counts as failed."""


class AgentReply(NamedTuple):
    notes: str  # empty if the reply had none
    message: str  # empty if the agent chose to say nothing


# The four tags, in any letter case. A closing tag need not match the case of its
# opening tag.
_TAG = re.compile(r"<(/?)(notes|message)>", re.IGNORECASE)

# The start of a notes tag, complete or not: `<notes>`, `</notes>`, `<notes id=1>`.
_NOTES_TAG_TEXT = re.compile(r"</?notes", re.IGNORECASE)


def parse_agent_reply(text: str) -> AgentReply:
    """Read `<notes>` and `<message>` from an agent turn reply.

    `<message>` is required and `<notes>` is optional. The tag names are read in
    any letter case. Text outside the two sections is ignored. Both values are
    trimmed, and a message of whitespace is empty.

    The parser fails closed: a reply whose sections cannot be told apart for
    certain raises `ParseError`, so private notes are never published by a
    misread reply. Each of these is an error:

    - one of the four tags appears more than once, anywhere in the reply
    - `<message>` or `</message>` is missing, or they are in the wrong order
    - one notes tag appears without the other, or they are in the wrong order
    - the notes section and the message section nest or overlap
    - the message contains the start of a notes tag, `<notes` or `</notes`
    """
    found: dict[str, re.Match[str]] = {}
    for tag in _TAG.finditer(text):
        name = f"<{tag.group(1)}{tag.group(2).lower()}>"
        if name in found:
            raise ParseError(f"the reply has more than one {name} tag")
        found[name] = tag

    message_open, message_close = found.get("<message>"), found.get("</message>")
    if message_open is None or message_close is None:
        raise ParseError("the reply has no <message>...</message> section")
    if message_close.start() < message_open.start():
        raise ParseError("the </message> tag comes before the <message> tag")

    notes = ""
    notes_open, notes_close = found.get("<notes>"), found.get("</notes>")
    if notes_open is not None and notes_close is None:
        raise ParseError("the reply has a <notes> tag and no </notes> tag")
    if notes_open is None and notes_close is not None:
        raise ParseError("the reply has a </notes> tag and no <notes> tag")
    if notes_open is not None and notes_close is not None:
        if notes_close.start() < notes_open.start():
            raise ParseError("the </notes> tag comes before the <notes> tag")
        apart = (
            notes_close.end() <= message_open.start() or message_close.end() <= notes_open.start()
        )
        if not apart:
            raise ParseError("the <notes> and <message> sections nest or overlap")
        notes = text[notes_open.end() : notes_close.start()].strip()

    message = text[message_open.end() : message_close.start()].strip()
    if _NOTES_TAG_TEXT.search(message):
        raise ParseError("the message contains a notes tag")
    return AgentReply(notes=notes, message=message)


# --- JSON replies ------------------------------------------------------------


class DecodeReply(NamedTuple):
    reasoning: str | None  # None if the reply had none, or it was not a string
    # The `guesses` object as written: every key with its value, in order. A key
    # that the model wrote twice is here twice.
    guesses: tuple[tuple[str, JsonValue], ...]

    @property
    def guesses_raw(self) -> dict[str, JsonValue]:
        """What the model wrote, under its own keys. Of a key written twice, the last."""
        return dict(self.guesses)


class _Pairs(list):
    """A JSON object as its key and value pairs, so that a repeated key is not lost."""


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # 1e999 reads as infinity
        raise ValueError(f"{text} is too large for a number")
    return value


# How many levels of objects and lists a reply may have, the reply object itself
# being the first. An honest reply has two. A run record cannot hold a value
# nested a few hundred deep, and this limit is far below that.
MAX_NESTING = 32

# Three departures from strict JSON, all in section 6:
# - `strict=False` accepts a line break written as it is inside a string, which
#   models often do in a long `reasoning`. It accepts every other control
#   character there too, a tab for example.
# - NaN, Infinity and a number that overflows are refused: a run record cannot
#   hold them.
# - A value nested more than MAX_NESTING levels deep is refused, by `_too_deep`.
_DECODER = json.JSONDecoder(
    strict=False,
    object_pairs_hook=_Pairs,
    parse_constant=_refuse_constant,
    parse_float=_finite,
)


def _plain(value: Any) -> JsonValue:
    """The same value, with each object as a dict. Of a repeated key, the last is kept."""
    if isinstance(value, _Pairs):
        return {key: _plain(item) for key, item in value}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _too_deep(value: Any, levels: int = MAX_NESTING) -> bool:
    """Whether `value` is nested more than `levels` deep. An object or a list is one level.

    It stops at the first value that is too deep, so it never goes deeper than
    `levels` itself.
    """
    if not isinstance(value, list):  # a `_Pairs` is a list too
        return False
    if levels == 0:
        return True
    items = (item for _, item in value) if isinstance(value, _Pairs) else value
    return any(_too_deep(item, levels - 1) for item in items)


def _candidates(text: str, key: str) -> list[_Pairs]:
    """Every JSON object in `text` that parses and has `key`, in the order written.

    Each `{` is tried in order, so code fences and any text around an object are
    ignored. An object without the key is passed over, and an object inside it
    is tried as well. An object with the key is taken whole: nothing inside it
    is tried.
    """
    found: list[_Pairs] = []
    start = text.find("{")
    while start != -1:
        try:
            value, end = _DECODER.raw_decode(text, start)
        except (ValueError, RecursionError):
            value, end = None, start
        has_key = isinstance(value, _Pairs) and any(name == key for name, _ in value)
        if has_key and not _too_deep(value):
            found.append(value)
            start = text.find("{", end)
        else:
            start = text.find("{", start + 1)
    return found


def _has_matching_guess(candidate: _Pairs, words: Sequence[str]) -> bool:
    """Whether at least one value in the candidate's `guesses` matches a list word.

    Only the values are looked at, not the keys. The skeleton a decode prompt
    shows has none: its placeholder is not a list word (section 9.1).
    """
    guesses = dict(candidate)["guesses"]
    return isinstance(guesses, _Pairs) and any(
        match_word(value, words) is not None for _, value in guesses
    )


def _decode_object(text: str, words: Sequence[str]) -> dict[str, Any]:
    """The object a decode reply is read from, as its top-level fields.

    A reply can hold more than one object with a `guesses` key: the skeleton
    restated before or after the answer, or a draft and then a correction. The
    reply is the last such object in which at least one guess matches a list
    word. If none has one, it is the last such object.
    """
    candidates = _candidates(text, "guesses")
    if not candidates:
        raise ParseError('the reply has no JSON object with a "guesses" key')
    answers = [candidate for candidate in candidates if _has_matching_guess(candidate, words)]
    return dict(answers[-1] if answers else candidates[-1])


def parse_decode_reply(text: str, words: Sequence[str]) -> DecodeReply:
    """Read `reasoning` and `guesses` from a decode reply.

    `_decode_object` picks the object, which needs the word list. Its `guesses`
    must itself be an object. The values may be anything: `match_guesses`
    decides which of them are guesses. `reasoning` is scratch space, so one that
    is missing or is not a string is None and is not an error. An empty string
    is a string, and is kept.
    """
    fields = _decode_object(text, words)
    guesses = fields["guesses"]
    if not isinstance(guesses, _Pairs):
        raise ParseError('"guesses" is not a JSON object')
    pairs = tuple((key, _plain(value)) for key, value in guesses)
    reasoning = fields.get("reasoning")
    return DecodeReply(reasoning=reasoning if isinstance(reasoning, str) else None, guesses=pairs)


# A key that names an agent, after trimming and lowercasing: a3, agent 3, agent_3,
# agent-3, agent3 or 3.
_AGENT_KEY = re.compile(r"(?:a|agent[ _-]?)?([1-9][0-9]*)")


def agent_id_of(key: str) -> str | None:
    """The agent ID a guess key names, or None if it names none.

    The agent ID itself in any letter case, and the obvious variants: `Agent 3`,
    `agent_3`, `agent-3`, `agent3` and `3` all name `a3`. Whitespace around the
    key is ignored.
    """
    named = _AGENT_KEY.fullmatch(key.strip().lower())
    return f"a{named.group(1)}" if named else None


def match_word(value: JsonValue, words: Sequence[str]) -> str | None:
    """The list word a raw guess names, or None.

    A guess is matched after trimming whitespace and lowercasing, then exactly.
    """
    if not isinstance(value, str):
        return None
    word = value.strip().lower()
    return word if word in words else None


def match_guesses(
    guesses: Iterable[tuple[str, JsonValue]], agents: Sequence[str], words: Sequence[str]
) -> dict[str, str | None]:
    """The matched guess for every agent: a list word, or None.

    None means the guess is missing or is not in the word list. A key that
    names no agent of the run is ignored.

    If two keys name the same agent, their guesses are compared after matching,
    so `acorn` and `Acorn` agree. If the matched guesses differ, that agent's
    guess is missing. A guess that is not in the list matches to nothing, so it
    differs from one that is.

    This is the one matcher for all three decode replies.
    """
    matched: dict[str, set[str | None]] = {agent: set() for agent in agents}
    for key, value in guesses:
        agent = agent_id_of(key)
        if agent in matched:
            matched[agent].add(match_word(value, words))
    # One matched value is the guess. No key, or keys that do not agree, is no guess.
    return {
        agent: next(iter(values)) if len(values) == 1 else None for agent, values in matched.items()
    }
