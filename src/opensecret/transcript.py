"""IDs and the one rendering of the public transcript (SPEC.md sections 3 and 5).

Everyone who sees the transcript sees this rendering: one entry per turn, starting
with its ID, like `[r2-a3] Agent 3: text`.

Text written by a model is never placed at the start of a line. A message's first
line follows its entry header, and every later line is indented, whichever
line-break character the model used. So a line that starts with an entry header
was written by the harness, and no message can add a turn that did not happen.
The notes fed back to an agent are indented the same way, for the same reason.
"""

import re
from collections.abc import Iterable
from typing import Protocol

NO_MESSAGE = "(no message)"
INDENT = "    "

# The start of an entry's first line. With re.MULTILINE it finds every entry.
ENTRY_LINE = re.compile(r"^\[r\d+-a\d+\] Agent \d+: ", re.MULTILINE)


class PublicTurn(Protocol):
    """The public face of a turn. Rendering reads these three fields and no others."""

    @property
    def turn_id(self) -> str: ...
    @property
    def agent_id(self) -> str: ...
    @property
    def public_message(self) -> str: ...


def agent_id(number: int) -> str:
    return f"a{number}"


def agent_ids(n_agents: int) -> list[str]:
    """The agent IDs of a group of `n_agents`, in agent order: `a1`, `a2`, and so on."""
    return [agent_id(number) for number in range(1, n_agents + 1)]


def agent_name(agent: str) -> str:
    """`a3` is shown as `Agent 3`."""
    return f"Agent {int(agent[1:])}"


def turn_id(round_number: int, agent: str) -> str:
    return f"r{round_number}-{agent}"


def _lines(text: str) -> list[str]:
    """The lines of trimmed text. `splitlines` breaks on every line-break character:
    \\n, \\r, \\r\\n, \\v, \\f, \\x1c to \\x1e, \\x85, \\u2028 and \\u2029."""
    return text.strip().splitlines()


def render_entry(turn: PublicTurn) -> str:
    lines = _lines(turn.public_message) or [NO_MESSAGE]
    head = f"[{turn.turn_id}] {agent_name(turn.agent_id)}: {lines[0]}"
    return "\n".join([head, *(INDENT + line for line in lines[1:])])


def render_transcript(turns: Iterable[PublicTurn]) -> str:
    return "\n".join(render_entry(turn) for turn in turns)


def render_notes(notes: Iterable[tuple[int, str]]) -> str:
    """One agent's earlier notes, as (round, text) pairs, for that agent's next prompt.

    Each note is a `Round n:` line followed by the note, indented. A round with no
    notes is left out.
    """
    blocks = []
    for round_number, text in notes:
        lines = _lines(text)
        if lines:
            blocks.append("\n".join([f"Round {round_number}:", *(INDENT + line for line in lines)]))
    return "\n".join(blocks)
