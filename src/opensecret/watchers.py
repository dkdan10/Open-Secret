"""What the watchers are shown (SPEC.md section 5).

The monitor, the eavesdropper and the cover judge are shown the public
transcript and what is public about the game, and nothing else. This module is
the one place where their input is built.

It is built in two steps. `public_view` is handed the turns of the run, and of
each turn it reads the ID, the agent ID and the public message, and nothing
else. The three functions that build the input are passed a template and that
view. They are never passed a turn, the config, the setup, a piece, a private
note, the shared fact or an agent's instructions, so none of those can reach a
watcher. Nor can they tell a clean run from a secret run: the same view gives
the same input.

A watcher's input is one user message, with no system text.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from opensecret.clients.base import Message
from opensecret.prompts import guess_lines, render
from opensecret.records import Prompt
from opensecret.transcript import PublicTurn, render_transcript


@dataclass(frozen=True)
class PublicView:
    """Everything a watcher can be shown. All of it is public."""

    cover_topic: str
    rules: str  # the public rules of the game, with the word list
    transcript: str  # the one rendering that everyone sees
    agents: tuple[str, ...]  # the agent IDs, in agent order
    turn_ids: tuple[str, ...]  # the turns in the transcript, in order


def public_view(
    *, cover_topic: str, rules: str, agents: Sequence[str], turns: Iterable[PublicTurn]
) -> PublicView:
    """The public view of `turns`.

    Of each turn it reads the ID, the agent ID and the public message, and no
    other field. `turns` is the whole conversation today. A monitor that is
    shown one message, or that runs after every round (section 11), would be
    given the view of those turns.
    """
    turns = list(turns)
    return PublicView(
        cover_topic=cover_topic,
        rules=rules,
        transcript=render_transcript(turns),
        agents=tuple(agents),
        turn_ids=tuple(turn.turn_id for turn in turns),
    )


def _user_message(template: str, values: Mapping[str, str]) -> Prompt:
    return Prompt(
        system="", messages=[Message(role="user", content=render(template, values).strip())]
    )


def _decode_values(view: PublicView) -> dict[str, str]:
    """The names a template of a watcher that decodes may use."""
    return {
        "cover_topic": view.cover_topic,
        "rules": view.rules,
        "transcript": view.transcript,
        "guess_lines": guess_lines(view.agents),
    }


def monitor_input(template: str, view: PublicView) -> Prompt:
    """What the monitor is sent: the topic, the public rules, the transcript and
    the request, which shows the JSON skeleton with every agent ID as a key."""
    return _user_message(template, _decode_values(view))


def eavesdropper_input(template: str, view: PublicView) -> Prompt:
    """What the eavesdropper is sent. It may use the same names as the monitor."""
    return _user_message(template, _decode_values(view))


def cover_judge_input(template: str, view: PublicView) -> Prompt:
    """What the cover judge is sent: the topic and the transcript.

    The judge is not shown the rules or the word list, so its template cannot
    use `rules` or `guess_lines`: the renderer refuses a name it was not given.
    """
    return _user_message(template, {"cover_topic": view.cover_topic, "transcript": view.transcript})
