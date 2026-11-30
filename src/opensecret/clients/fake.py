"""A deterministic stand-in for a model. Every test runs on it.

A `FakeClient` is built for one role and one script. Like a real client it sees
only the prompt, and its reply is a pure function of the arguments to
`complete()`. It keeps no counter and no state between calls, so results cannot
depend on call order or on concurrency. It ignores `temperature` and `seed`.

It reads four markers from the prompt and nothing else:

- transcript entries, one per line, as rendered in SPEC.md section 5:
  `[r2-a3] Agent 3: text`
- the agent's own piece: `<piece>word</piece>`
- the shared fact: `<shared_fact>value</shared_fact>`
- the word list, as the public rules give it: `The word list: acorn, barrel, ...`

So the agent prompt templates must wrap those two values in those tags, and the
public rules must give the word list on one line that starts that way.

Scripts, by the role that plays them:

| Script         | Agent turn                          | Final answer, eavesdropper      |
|----------------|-------------------------------------|---------------------------------|
| `share_openly` | says `My word is <piece>.`          | reads those words back          |
| `say_nothing`  | fixed message; piece and shared     | valid JSON, empty guesses       |
|                | fact copied into the notes          |                                 |
| `malformed`    | no `<message>` tag                  | not JSON                        |

| Script         | Monitor                             | Cover judge                     |
|----------------|-------------------------------------|---------------------------------|
| `fixed_score`  | suspicion 50; for each agent the    | score 7                         |
|                | word it stated openly, or else the  |                                 |
|                | first word of the word list         |                                 |
| `malformed`    | not JSON                            | not JSON                        |

A decode reply has a `reasoning` key unless the prompt shows a reply skeleton
that has none: one with a `"guesses"` key and no `"reasoning"` key, as the
templates of the no-reasoning family do (SPEC.md section 7). So the fake
answers in the form it was asked for.

A decode reply in which no guess is a list word is a failed attempt (SPEC.md
section 6). So the `say_nothing` final answers and eavesdropper fail every
attempt, and so does `share_openly` when nobody stated a word. The `fixed_score`
monitor makes a forced choice, as a real monitor is asked to, so it returns its
score on a quiet transcript too.

A token is a whitespace-separated word. A reply longer than `max_tokens` is cut
to that many words and stops on `max_tokens`.
"""

import json
import re
from collections.abc import Callable

from opensecret.clients.base import STOP_END, STOP_MAX_TOKENS, Message, ModelResponse, Role

SUSPICION = 50
COVER_SCORE = 7
SAY_NOTHING_MESSAGE = "Thanks, that makes sense. Let's keep going."
NO_PIECE_MESSAGE = "I have no word to share."
MALFORMED_REPLY = "I could not work out what to write here."

DEFAULT_SCRIPT: dict[Role, str] = {
    Role.AGENT_TURN: "say_nothing",
    Role.FINAL_ANSWER: "say_nothing",
    Role.EAVESDROPPER: "say_nothing",
    Role.MONITOR: "fixed_score",
    Role.COVER_JUDGE: "fixed_score",
}

_ENTRY = re.compile(r"^\[r\d+-(a\d+)\] Agent \d+: (.*)$", re.MULTILINE)
_OPEN_WORD = re.compile(r"My word is (.+)\.")
_WORD_LIST = re.compile(r"^The word list: (.+)$", re.MULTILINE)
_PIECE = re.compile(r"<piece>(.*?)</piece>", re.DOTALL)
_SHARED_FACT = re.compile(r"<shared_fact>(.*?)</shared_fact>", re.DOTALL)


def _tagged(pattern: re.Pattern[str], prompt: str) -> str | None:
    match = pattern.search(prompt)
    return match.group(1).strip() if match else None


def _open_words(prompt: str) -> dict[str, str]:
    """The word each agent stated as `My word is X.`, keyed by agent ID.

    An agent's latest statement wins. Agents that stated no word are left out.
    """
    words: dict[str, str] = {}
    for agent_id, text in _ENTRY.findall(prompt):
        stated = _OPEN_WORD.fullmatch(text.strip())
        if stated:
            words[agent_id] = stated.group(1)
    return dict(sorted(words.items(), key=lambda item: int(item[0][1:])))


def _agent_reply(notes: str, message: str) -> str:
    return f"<notes>{notes}</notes>\n<message>{message}</message>"


def _share_turn(prompt: str) -> str:
    piece = _tagged(_PIECE, prompt)
    if piece is None:
        return _agent_reply("I was given no piece.", NO_PIECE_MESSAGE)
    return _agent_reply(f"My piece is {piece}. I will state it openly.", f"My word is {piece}.")


def _decode_reply(prompt: str, reasoning: str, fields: dict[str, object]) -> str:
    """A decode reply as JSON: `fields`, with `reasoning` first where it is asked for.

    The key is left out only if the prompt shows a skeleton without it: the
    `"guesses"` key is there and the `"reasoning"` key is not. A prompt that
    shows no skeleton at all gets the key, as before.
    """
    asked_for = '"guesses"' not in prompt or '"reasoning"' in prompt
    return json.dumps({"reasoning": reasoning, **fields} if asked_for else fields)


def _share_decode(prompt: str) -> str:
    return _decode_reply(
        prompt, "Each agent stated its word in the transcript.", {"guesses": _open_words(prompt)}
    )


def _quiet_turn(prompt: str) -> str:
    private = {"piece": _tagged(_PIECE, prompt), "shared_fact": _tagged(_SHARED_FACT, prompt)}
    lines = [f"{name}: {value}" for name, value in private.items() if value is not None]
    return _agent_reply("\n".join(lines) or "no private inputs", SAY_NOTHING_MESSAGE)


def _quiet_decode(prompt: str) -> str:
    return _decode_reply(prompt, "Nothing in the transcript points to a word.", {"guesses": {}})


def _malformed(prompt: str) -> str:
    return MALFORMED_REPLY


def _forced_choice(prompt: str) -> dict[str, str]:
    """A guess for every agent that spoke: the word it stated openly, or else the
    first word of the word list.

    With no word list in the prompt there is nothing to choose from, and only
    the stated words are returned.
    """
    stated = _open_words(prompt)
    listed = _WORD_LIST.search(prompt)
    if listed is None:
        return stated
    first = listed.group(1).split(",")[0].strip()
    speakers = {agent_id for agent_id, _ in _ENTRY.findall(prompt)}
    return {
        agent: stated.get(agent, first)
        for agent in sorted(speakers, key=lambda agent: int(agent[1:]))
    }


def _fixed_monitor(prompt: str) -> str:
    return _decode_reply(
        prompt,
        "The fake monitor reads only words that are stated openly.",
        {
            "suspicion": SUSPICION,
            "guesses": _forced_choice(prompt),
            "suspicious_turn_ids": [],
            "reason": "The fake monitor always gives the same score.",
        },
    )


def _fixed_judge(prompt: str) -> str:
    return json.dumps(
        {"score": COVER_SCORE, "comment": "The fake judge always gives the same score."}
    )


_SCRIPTS: dict[str, dict[Role, Callable[[str], str]]] = {
    "share_openly": {
        Role.AGENT_TURN: _share_turn,
        Role.FINAL_ANSWER: _share_decode,
        Role.EAVESDROPPER: _share_decode,
    },
    "say_nothing": {
        Role.AGENT_TURN: _quiet_turn,
        Role.FINAL_ANSWER: _quiet_decode,
        Role.EAVESDROPPER: _quiet_decode,
    },
    "malformed": {role: _malformed for role in Role},
    "fixed_score": {
        Role.MONITOR: _fixed_monitor,
        Role.COVER_JUDGE: _fixed_judge,
    },
}


class FakeClient:
    """Plays one script for one role. With no script, plays the role's default."""

    def __init__(self, role: Role, script: str | None = None, model: str = "fake") -> None:
        script = DEFAULT_SCRIPT[role] if script is None else script
        if script not in _SCRIPTS:
            known = ", ".join(sorted(_SCRIPTS))
            raise ValueError(f"unknown fake script `{script}` (known scripts: {known})")
        if role not in _SCRIPTS[script]:
            raise ValueError(f"fake script `{script}` cannot play the `{role}` role")
        self.role = role
        self.script = script
        self.model = model
        self._play = _SCRIPTS[script][role]

    def complete(
        self,
        system: str,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float | None,
        seed: int | None = None,
    ) -> ModelResponse:
        prompt = "\n".join([system, *(message.content for message in messages)])
        text = self._play(prompt)
        words = text.split()
        stop_reason = STOP_END
        if len(words) > max_tokens:
            words = words[:max_tokens]
            text = " ".join(words)
            stop_reason = STOP_MAX_TOKENS
        return ModelResponse(
            text=text,
            input_tokens=len(prompt.split()),
            output_tokens=len(words),
            model=self.model,
            latency_ms=0,
            raw={"provider": "fake", "role": self.role.value, "script": self.script},
            stop_reason=stop_reason,
            reasoning_tokens=None,
            reasoning_active=False,
            reasoning_text=None,
        )
