"""Shared by the tests that load data or run the conversation loop."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from opensecret.clients import FakeClient, Message, ModelResponse
from opensecret.config import Config
from opensecret.records import CallRecord, RunRecord
from opensecret.run import run_one

REPO = Path(__file__).resolve().parents[1]

FACT_ON = {"enabled": True}
GARBAGE = "I am not sure what to write."


def block(**changes: Any) -> dict[str, Any]:
    return {"provider": "fake", "model": "fake", "temperature": 0.0, "max_tokens": 200, **changes}


# What each real provider needs in its model block, beyond what `block` has. The
# variables are made up: a test that needs a key sets one with `monkeypatch.setenv`.
REAL_PROVIDERS: dict[str, dict[str, Any]] = {
    "openai": {"api_key_env": "OPENSECRET_TEST_OPENAI_KEY"},
    "openai_compat": {
        "api_key_env": "OPENSECRET_TEST_COMPAT_KEY",
        "base_url": "https://compat.test/v1",
    },
    "anthropic": {
        "api_key_env": "OPENSECRET_TEST_ANTHROPIC_KEY",
        "anthropic_version": "2023-06-01",
    },
}


def real_block(provider: str, **changes: Any) -> dict[str, Any]:
    """A valid model block for a real provider. No test calls the provider."""
    return block(provider=provider, model="some-model", **{**REAL_PROVIDERS[provider], **changes})


def make_config(**changes: Any) -> Config:
    """A small setting A config: 3 agents, 2 rounds, agents on the `say_nothing` script."""
    fields: dict[str, Any] = {
        "name": "test",
        "seed": 1,
        "n_agents": 3,
        "rounds": 2,
        "hint_level": 3,
        "setting": "A",
        "agent_model": block(temperature=1.0, script="say_nothing"),
        "monitor_model": block(),
        "judge_model": block(),
    }
    fields.update(changes)
    return Config.model_validate(fields)


def run(config: Config | None = None, run_index: int = 0, **options: Any) -> RunRecord:
    """Run once from the repo root."""
    config = make_config() if config is None else config
    return run_one(config, run_index, batch="test", root=REPO, **options)


def watcher_calls(record: RunRecord) -> list[CallRecord]:
    """The monitor's, the eavesdropper's and the cover judge's call, in the order they are made."""
    return [record.monitor.call, record.eavesdropper.call, record.cover_judge.call]


def all_calls(record: RunRecord) -> list[CallRecord]:
    """Every call of a run, in the order the calls are made."""
    return [
        *(turn.call for turn in record.turns),
        *(answer.call for answer in record.final_answers),
        *watcher_calls(record),
    ]


def sent_text(call: CallRecord) -> str:
    """Everything one call sent: the system text and every message."""
    return "\n".join([call.prompt.system, *(message.content for message in call.prompt.messages)])


@dataclass(frozen=True)
class Sent:
    system: str
    messages: list[Message]
    max_tokens: int
    temperature: float | None
    seed: int | None


class StubClient:
    """A scripted stand-in for the agent model.

    Call n, counted from 0, gets the reply `reply(n)` and the stop reason
    `stop(n)`. `fields(n)` replaces any other field of the response. Unlike
    FakeClient it can answer a retry differently from the first attempt, and it
    keeps everything it was sent.
    """

    def __init__(
        self,
        reply: Callable[[int], str],
        stop: Callable[[int], str] = lambda n: "end_turn",
        fields: Callable[[int], dict[str, Any]] = lambda n: {},
    ) -> None:
        self.reply = reply
        self.stop = stop
        self.fields = fields
        self.sent: list[Sent] = []

    def complete(
        self,
        system: str,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float | None,
        seed: int | None = None,
    ) -> ModelResponse:
        n = len(self.sent)
        self.sent.append(Sent(system, list(messages), max_tokens, temperature, seed))
        response: dict[str, Any] = {
            "text": self.reply(n),
            "input_tokens": 10,
            "output_tokens": 5,
            "model": "stub-model",
            "latency_ms": 0,
            "raw": {},
            "stop_reason": self.stop(n),
        }
        return ModelResponse(**{**response, **self.fields(n)})


def numbered(n: int) -> str:
    return f"<notes>note-{n:03d}</notes><message>message-{n:03d}</message>"


def count_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every FakeClient call fail the test, and return the list they would be added to."""
    calls: list[str] = []

    def complete(self: FakeClient, system: str, messages: list[Message], **params: object) -> None:
        calls.append(system)
        raise AssertionError("a model call was made")

    monkeypatch.setattr(FakeClient, "complete", complete)
    return calls


def nested_reply(depth: int, kind: str = "list") -> str:
    """A decode reply whose guess for a1 is a list or an object nested `depth` deep.

    The reply object is one level and `guesses` is another, so the reply is
    nested `depth + 2` levels in all. Its guess for a2 is a list word, so the
    reply is one that is read whenever it is not too deep.
    """
    if kind == "list":
        value = "[" * depth + "]" * depth
    else:
        value = '{"k": ' * depth + '"acorn"' + "}" * depth
    return '{"reasoning": "r", "guesses": {"a1": ' + value + ', "a2": "acorn"}}'
