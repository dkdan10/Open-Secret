"""Reading model replies (SPEC.md section 6).

Slice 2 has the agent turn reply only. The JSON replies come with the calls that
use them.
"""

import re
from typing import NamedTuple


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
