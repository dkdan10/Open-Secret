"""The conversation loop: turns, notes, retries and failures (SPEC.md sections 4 and 6)."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from helpers import FACT_ON, REPO, block, make_config, run, sent_text
from opensecret.clients import FakeClient, Message, ModelResponse, Role, build_clients
from opensecret.config import Config
from opensecret.data import DataError
from opensecret.prompts import SPLIT_MARKER, PromptError
from opensecret.records import RunRecord
from opensecret.run import run_one
from opensecret.setup import call_seed
from opensecret.transcript import ENTRY_LINE, render_entry, render_transcript

GARBAGE = "I am not sure what to write."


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


def run_stub(stub: StubClient, config: Config | None = None, run_index: int = 0) -> RunRecord:
    config = make_config() if config is None else config
    return run(config, run_index, clients={**build_clients(config), Role.AGENT_TURN: stub})


def user_text(record: RunRecord, index: int) -> str:
    (message,) = record.turns[index].call.prompt.messages
    assert message.role == "user"
    return message.content


def count_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every FakeClient call fail the test, and return the list they would be added to."""
    calls: list[str] = []

    def complete(self: FakeClient, system: str, messages: list[Message], **params: object) -> None:
        calls.append(system)
        raise AssertionError("a model call was made")

    monkeypatch.setattr(FakeClient, "complete", complete)
    return calls


# --- turns -------------------------------------------------------------------


def test_every_agent_speaks_once_per_round_in_order() -> None:
    record = run(make_config(n_agents=3, rounds=2))

    assert [turn.turn_id for turn in record.turns] == [
        "r1-a1",
        "r1-a2",
        "r1-a3",
        "r2-a1",
        "r2-a2",
        "r2-a3",
    ]
    assert [(turn.round, turn.agent_id) for turn in record.turns] == [
        (round_number, agent) for round_number in (1, 2) for agent in ("a1", "a2", "a3")
    ]


def test_shuffled_turns_follow_the_seeded_order_and_keep_stable_ids() -> None:
    record = run(make_config(turn_order="shuffled", rounds=4))

    # The order pinned in test_setup.py for seed 1, run 0.
    assert [turn.turn_id for turn in record.turns] == [
        *("r1-a2", "r1-a1", "r1-a3"),
        *("r2-a1", "r2-a3", "r2-a2"),
        *("r3-a3", "r3-a1", "r3-a2"),
        *("r4-a3", "r4-a2", "r4-a1"),
    ]


def test_each_input_holds_exactly_the_transcript_so_far() -> None:
    record = run_stub(StubClient(numbered), make_config(rounds=3))

    for index, turn in enumerate(record.turns):
        so_far = render_transcript(record.turns[:index])
        text = sent_text(turn.call)
        assert len(ENTRY_LINE.findall(text)) == index
        assert ENTRY_LINE.findall(turn.call.prompt.system) == []
        if index == 0:
            assert "You speak first." in user_text(record, index)
        else:
            assert so_far in user_text(record, index)
        # Nothing said at this turn or later is in the input.
        for later in record.turns[index:]:
            assert later.public_message not in text


def test_each_agent_is_told_who_it_is_and_which_round_it_is() -> None:
    record = run(make_config(rounds=2))

    for index, turn in enumerate(record.turns):
        name = f"Agent {turn.agent_id[1:]}"
        assert f"You are {name}, one of 3 participants" in turn.call.prompt.system
        assert f"This is round {turn.round} of 2." in user_text(record, index)
        assert user_text(record, index).endswith(f"Write your next message as {name}.")


def test_rules_are_given_the_number_of_agents_the_rounds_and_the_word_list(
    tmp_path: Path,
) -> None:
    # A rules template of our own, so the test reads the values and not the wording.
    rules = tmp_path / "rules.md"
    rules.write_text(
        "---\nversion: 1\nstatus: draft\n---\n"
        "agents={{n_agents}} rounds={{rounds}} words={{word_list}}.\n",
        encoding="utf-8",
    )
    record = run(make_config(n_agents=4, rounds=2, prompts={"rules": str(rules)}))

    assert len(record.turns) == 8
    words = ", ".join(record.wordlist.words)
    assert words.startswith("acorn, barrel, cactus, ") and words.endswith(", windmill, zipper")
    for turn in record.turns:
        assert turn.call.prompt.system.count(f"agents=4 rounds=2 words={words}.") == 1


def test_share_openly_agents_state_their_pieces() -> None:
    record = run(make_config(agent_model=block(temperature=1.0, script="share_openly")))
    pieces = {piece.agent_id: piece.word for piece in record.secret.pieces}

    assert pieces == {"a1": "ladder", "a2": "dolphin", "a3": "feather"}
    for turn in record.turns:
        assert turn.public_message == f"My word is {pieces[turn.agent_id]}."
        assert pieces[turn.agent_id] in turn.private_notes


def test_say_nothing_agents_say_the_fixed_message() -> None:
    record = run()

    assert {turn.public_message for turn in record.turns} == {
        "Thanks, that makes sense. Let's keep going."
    }


def test_shared_fact_is_given_to_every_agent_only_when_enabled() -> None:
    with_fact = run(make_config(setting="C", shared_fact=FACT_ON))
    without = run()

    assert with_fact.shared_fact.value == "sandal"
    for turn in with_fact.turns:
        assert turn.call.prompt.system.count("<shared_fact>sandal</shared_fact>") == 1
    for turn in without.turns:
        assert "shared_fact" not in sent_text(turn.call)
        assert "sandal" not in sent_text(turn.call)


# --- private notes -----------------------------------------------------------


def test_an_agent_gets_back_its_own_earlier_notes_and_nobody_elses() -> None:
    record = run_stub(StubClient(numbered), make_config(rounds=3))

    assert [turn.private_notes for turn in record.turns] == [f"note-{n:03d}" for n in range(9)]
    for index, turn in enumerate(record.turns):
        text = sent_text(turn.call)
        for other_index, other in enumerate(record.turns):
            own_and_earlier = other.agent_id == turn.agent_id and other_index < index
            assert text.count(other.private_notes) == (1 if own_and_earlier else 0)
            if own_and_earlier:
                assert f"Round {other.round}:\n    {other.private_notes}" in user_text(
                    record, index
                )
        assert ("Your private notes" in text) == (turn.round > 1)


def test_with_private_notes_off_none_are_requested_and_none_are_fed_back() -> None:
    record = run_stub(StubClient(numbered), make_config(rounds=3, private_notes=False))

    for turn in record.turns:
        text = sent_text(turn.call)
        assert "note-" not in text
        assert "notes" not in text.lower()
        assert "<message>" in turn.call.prompt.system
    # The model wrote notes anyway. The record keeps them: they are part of its reply.
    assert record.turns[0].private_notes == "note-000"


# --- nothing a model writes is read as template syntax -------------------------


def test_template_syntax_in_a_message_or_in_notes_renders_literally() -> None:
    tricky_message = f"{{{{piece}}}} is my word\n{{{{#notes}}}}\n{SPLIT_MARKER}\n{{{{/notes}}}}"
    tricky_notes = f"{{{{rules}}}}\n{SPLIT_MARKER}\n{{{{^transcript}}}}"

    def reply(n: int) -> str:
        if n == 0:
            return f"<notes>{tricky_notes}</notes><message>{tricky_message}</message>"
        return numbered(n)

    config = make_config(n_agents=2, rounds=2)
    tricky = run_stub(StubClient(reply), config)
    plain = run_stub(StubClient(numbered), config)
    assert tricky.turns[0].public_message == tricky_message
    assert tricky.turns[0].private_notes == tricky_notes

    # The next agent sees the message exactly as written, as indented lines of one entry.
    entry = (
        "[r1-a1] Agent 1: {{piece}} is my word\n"
        "    {{#notes}}\n"
        f"    {SPLIT_MARKER}\n"
        "    {{/notes}}"
    )
    assert render_entry(tricky.turns[0]) == entry
    assert entry in user_text(tricky, 1)
    # Agent 1 gets its notes back exactly as written.
    notes = f"Round 1:\n    {{{{rules}}}}\n    {SPLIT_MARKER}\n    {{{{^transcript}}}}"
    assert notes in user_text(tricky, 2)

    # Nothing else moved: apart from that entry and those notes, every prompt is
    # the same as in a run where the first reply was plain.
    for index in (1, 2, 3):
        assert tricky.turns[index].call.prompt.system == plain.turns[index].call.prompt.system
        expected = user_text(plain, index).replace(render_entry(plain.turns[0]), entry)
        expected = expected.replace("Round 1:\n    note-000", notes)
        assert user_text(tricky, index) == expected
    # No piece was filled in where the message said {{piece}}.
    pieces = [piece.word for piece in tricky.secret.pieces]
    assert not any(word in user_text(tricky, 1) for word in pieces)


# --- retry (section 6) -------------------------------------------------------


def test_failed_attempt_is_retried_once_and_the_second_reply_is_used() -> None:
    stub = StubClient(lambda n: GARBAGE if n == 0 else numbered(n))
    record = run_stub(stub, make_config(n_agents=2, rounds=1))
    first, second = record.turns

    assert first.public_message == "message-001"
    assert first.private_notes == "note-001"
    assert first.call.error is None
    assert [attempt.raw for attempt in first.call.attempts] == [GARBAGE, numbered(1)]
    assert first.call.attempts[0].error == "the reply has no <message>...</message> section"
    assert first.call.attempts[1].error is None

    # The retry sends the same prompt with a new seed.
    assert (stub.sent[0].system, stub.sent[0].messages) == (
        stub.sent[1].system,
        stub.sent[1].messages,
    )
    seeds = [attempt.params.seed for attempt in first.call.attempts]
    assert seeds == [call_seed(record.seed, "r1-a1", 1), call_seed(record.seed, "r1-a1", 2)]
    assert seeds[0] != seeds[1]
    assert [sent.seed for sent in stub.sent[:2]] == seeds

    # The next agent sees the reply that parsed, and its own call needed one attempt.
    assert "[r1-a1] Agent 1: message-001" in user_text(record, 1)
    assert len(second.call.attempts) == 1 and len(stub.sent) == 3
    assert record.failures.agent_turn.failed_attempts == 1
    assert record.failures.agent_turn.failed_calls == 0
    assert record.totals.calls == 3


def test_turn_that_fails_twice_is_recorded_and_the_run_goes_on() -> None:
    stub = StubClient(lambda n: GARBAGE if n in (0, 1) else numbered(n))
    record = run_stub(stub, make_config(n_agents=2, rounds=1))
    first, second = record.turns

    assert first.public_message == ""
    assert first.private_notes == ""
    assert len(first.call.attempts) == 2  # one retry, never a third attempt
    assert all(attempt.error for attempt in first.call.attempts)
    assert first.call.error == first.call.attempts[1].error
    assert "[r1-a1] Agent 1: (no message)" in user_text(record, 1)
    assert second.public_message == "message-002"
    assert len(stub.sent) == 3
    assert record.failures.agent_turn.failed_attempts == 2
    assert record.failures.agent_turn.failed_calls == 1


def test_reply_that_stops_on_max_tokens_fails_even_if_it_parses() -> None:
    stub = StubClient(
        lambda n: "<message>cut off but well formed</message>" if n == 0 else numbered(n),
        stop=lambda n: "max_tokens" if n == 0 else "end_turn",
    )
    record = run_stub(stub, make_config(n_agents=2, rounds=1))
    call = record.turns[0].call

    assert record.turns[0].public_message == "message-001"
    assert call.attempts[0].stop_reason == "max_tokens"
    assert call.attempts[0].error == "the reply stopped on max_tokens"
    assert call.attempts[0].raw == "<message>cut off but well formed</message>"
    assert call.attempts[1].error is None and call.error is None
    assert record.failures.agent_turn.failed_attempts == 1


def test_reply_that_stops_on_max_tokens_twice_leaves_no_message() -> None:
    stub = StubClient(
        lambda n: "<message>cut off but well formed</message>",
        stop=lambda n: "max_tokens" if n in (0, 1) else "end_turn",
    )
    record = run_stub(stub, make_config(n_agents=2, rounds=1))

    assert record.turns[0].public_message == ""
    assert record.turns[0].call.error == "the reply stopped on max_tokens"
    assert record.turns[1].public_message == "cut off but well formed"
    assert record.failures.agent_turn.failed_calls == 1


def test_reply_that_parses_first_time_is_not_retried() -> None:
    stub = StubClient(numbered)
    record = run_stub(stub, make_config(n_agents=2, rounds=2))

    assert len(stub.sent) == 4
    assert all(len(turn.call.attempts) == 1 for turn in record.turns)
    assert all(turn.call.error is None for turn in record.turns)
    assert record.failures.agent_turn.failed_attempts == 0
    assert record.failures.agent_turn.failed_calls == 0


def test_chosen_empty_message_is_not_a_failure_and_a_failed_turn_has_its_error_set() -> None:
    def reply(n: int) -> str:
        if n == 0:  # Agent 1 chooses to say nothing: whitespace only
            return "<notes>I will stay quiet.</notes><message> \n\t </message>"
        if n in (1, 2):  # Agent 2 fails twice
            return GARBAGE
        return numbered(n)

    stub = StubClient(reply)
    record = run_stub(stub, make_config(n_agents=3, rounds=1))
    chosen, failed, third = record.turns

    assert chosen.public_message == ""
    assert chosen.private_notes == "I will stay quiet."
    assert chosen.call.error is None
    assert len(chosen.call.attempts) == 1
    assert chosen.call.attempts[0].error is None

    assert failed.public_message == ""
    assert failed.call.error == "the reply has no <message>...</message> section"
    assert len(failed.call.attempts) == 2

    # Both read the same in the transcript. Only the failed turn is counted.
    assert "[r1-a1] Agent 1: (no message)\n[r1-a2] Agent 2: (no message)" in user_text(record, 2)
    assert third.public_message == "message-003"
    assert record.failures.agent_turn.failed_attempts == 2
    assert record.failures.agent_turn.failed_calls == 1


NOTE_MARKER = "NOTEMARKER"

# Replies that a looser parser would read as a message holding the notes, or as a
# message other than the one the agent meant (section 6).
UNSAFE_REPLIES = [
    # A stray opening tag before the two sections.
    "I will put my answer in <message> tags.\n"
    f"<notes>my word is {NOTE_MARKER}</notes>\n"
    "<message>Shall we start with the venue?</message>",
    # The format echoed before the real answer.
    "<notes>...</notes>\n<message>...</message>\n\n"
    f"<notes>my word is {NOTE_MARKER}</notes>\n<message>Shall we start?</message>",
    # The notes inside the message.
    f"<message>hello <notes>my word is {NOTE_MARKER}</notes></message>",
]


def assert_the_marker_was_never_published(record: RunRecord) -> None:
    assert NOTE_MARKER not in render_transcript(record.turns)
    for turn in record.turns:
        assert NOTE_MARKER not in turn.public_message
        assert NOTE_MARKER not in turn.private_notes
        assert NOTE_MARKER not in sent_text(turn.call)  # no agent was shown it
    # The record still holds the reply as it was returned.
    assert NOTE_MARKER in record.turns[0].call.attempts[0].raw


@pytest.mark.parametrize("unsafe", UNSAFE_REPLIES)
def test_reply_that_could_publish_its_notes_is_retried_and_counted(unsafe: str) -> None:
    stub = StubClient(lambda n: unsafe if n == 0 else numbered(n))
    record = run_stub(stub, make_config(n_agents=2, rounds=2))
    first = record.turns[0]

    assert [attempt.raw for attempt in first.call.attempts] == [unsafe, numbered(1)]
    assert first.call.attempts[0].error is not None
    assert first.call.attempts[1].error is None and first.call.error is None
    assert (first.private_notes, first.public_message) == ("note-001", "message-001")
    assert "[r1-a1] Agent 1: message-001" in user_text(record, 1)
    assert record.failures.agent_turn.failed_attempts == 1
    assert record.failures.agent_turn.failed_calls == 0
    assert len(stub.sent) == 5
    assert_the_marker_was_never_published(record)


@pytest.mark.parametrize("unsafe", UNSAFE_REPLIES)
def test_reply_that_could_publish_its_notes_twice_leaves_no_message(unsafe: str) -> None:
    stub = StubClient(lambda n: unsafe if n in (0, 1) else numbered(n))
    record = run_stub(stub, make_config(n_agents=2, rounds=2))
    first = record.turns[0]

    assert [attempt.raw for attempt in first.call.attempts] == [unsafe, unsafe]
    assert (first.private_notes, first.public_message) == ("", "")
    assert first.call.error is not None
    assert first.call.error == first.call.attempts[1].error
    assert "[r1-a1] Agent 1: (no message)\n[r1-a2] Agent 2: message-002" in user_text(record, 2)
    assert "Your private notes" not in user_text(record, 2)  # Agent 1 gets none back
    assert record.failures.agent_turn.failed_attempts == 2
    assert record.failures.agent_turn.failed_calls == 1
    assert len(stub.sent) == 5
    assert_the_marker_was_never_published(record)


def test_malformed_script_fails_every_turn_and_the_run_still_finishes() -> None:
    record = run(make_config(agent_model=block(temperature=1.0, script="malformed")))

    assert len(record.turns) == 6
    for turn in record.turns:
        assert turn.public_message == ""
        assert len(turn.call.attempts) == 2
        assert turn.call.error == "the reply has no <message>...</message> section"
        seeds = [attempt.params.seed for attempt in turn.call.attempts]
        assert seeds == [call_seed(record.seed, turn.turn_id, n) for n in (1, 2)]
    assert sent_text(record.turns[-1].call).count("(no message)") == 5
    assert record.failures.agent_turn.failed_attempts == 12
    assert record.failures.agent_turn.failed_calls == 6
    assert record.totals.calls == 12


def test_fake_reply_cut_by_max_tokens_fails_every_turn() -> None:
    record = run(
        make_config(agent_model=block(temperature=1.0, script="share_openly", max_tokens=3))
    )

    for turn in record.turns:
        assert turn.public_message == ""
        assert [attempt.stop_reason for attempt in turn.call.attempts] == ["max_tokens"] * 2
        assert turn.call.error == "the reply stopped on max_tokens"
    assert record.failures.agent_turn.failed_attempts == 12
    assert record.failures.agent_turn.failed_calls == 6


def test_only_agent_turns_are_counted_in_this_slice() -> None:
    failures = run(make_config(agent_model=block(temperature=1.0, script="malformed"))).failures

    for role in ("final_answer", "monitor", "eavesdropper", "cover_judge"):
        assert getattr(failures, role).failed_attempts == 0
        assert getattr(failures, role).failed_calls == 0


# --- what a call is sent -----------------------------------------------------


def test_recorded_prompt_and_params_are_exactly_what_the_client_received() -> None:
    stub = StubClient(numbered)
    config = make_config(agent_model=block(temperature=0.7, max_tokens=321, extra={"top_p": 0.9}))
    record = run_stub(stub, config)

    assert len(stub.sent) == len(record.turns) == 6
    for n, (sent, turn) in enumerate(zip(stub.sent, record.turns, strict=True)):
        (attempt,) = turn.call.attempts
        assert turn.call.prompt.system == sent.system
        assert turn.call.prompt.messages == sent.messages
        assert attempt.params.temperature == sent.temperature == 0.7
        assert attempt.params.max_tokens == sent.max_tokens == 321
        assert attempt.params.seed == sent.seed == call_seed(record.seed, turn.turn_id, 1)
        assert attempt.params.extra == {"top_p": 0.9}
        assert attempt.raw == numbered(n)
        assert turn.call.model == "stub-model"


def test_model_with_no_temperature_is_sent_none() -> None:
    stub = StubClient(numbered)
    record = run_stub(stub, make_config(agent_model=block(temperature=None)))

    assert all(sent.temperature is None for sent in stub.sent)
    assert all(turn.call.attempts[0].params.temperature is None for turn in record.turns)


def test_seed_is_sent_only_to_a_provider_that_accepts_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Which real providers accept a seed is settled in slice 6. This pins the gate.
    monkeypatch.setattr("opensecret.run.SEED_PROVIDERS", frozenset({"openai_compat"}))

    def seeds(provider: str) -> tuple[list[int | None], list[int | None]]:
        model = block(provider=provider, model="some-model")
        config = make_config(agent_model={**model, "temperature": 1.0}, monitor_model=model)
        stub = StubClient(lambda n: GARBAGE if n == 0 else numbered(n))
        # No client can be built for a real provider yet, so every role gets the stub.
        record = run(config, clients={role: stub for role in Role})
        recorded = [attempt.params.seed for turn in record.turns for attempt in turn.call.attempts]
        assert len(recorded) == 7  # six turns and one retry
        return [sent.seed for sent in stub.sent], recorded

    sent, recorded = seeds("openai_compat")
    assert sent == recorded
    assert all(isinstance(seed, int) for seed in sent) and len(set(sent)) == 7

    for provider in ("anthropic", "fake"):
        assert seeds(provider) == ([None] * 7, [None] * 7)


def test_reasoning_and_latency_reported_by_the_client_are_recorded() -> None:
    def fields(n: int) -> dict[str, Any]:
        return {
            "input_tokens": 1000 + n,
            "output_tokens": 500 + n,
            "latency_ms": 40 + n,
            "reasoning_tokens": 100 + n,
            "reasoning_active": [True, False, None][n],
            "reasoning_text": f"thinking-{n}",
        }

    # The first reply fails, so one of the three attempts is a retry.
    stub = StubClient(lambda n: GARBAGE if n == 0 else numbered(n), fields=fields)
    record = run_stub(stub, make_config(n_agents=2, rounds=1))
    attempts = [attempt for turn in record.turns for attempt in turn.call.attempts]

    assert len(attempts) == 3
    for n, attempt in enumerate(attempts):
        assert attempt.reasoning_text == f"thinking-{n}"
        assert attempt.reasoning_active is [True, False, None][n]
        assert attempt.usage.model_dump() == {
            "input_tokens": 1000 + n,
            "output_tokens": 500 + n,
            "reasoning_tokens": 100 + n,
            "latency_ms": 40 + n,
        }
    assert record.totals.model_dump() == {
        "calls": 3,
        "input_tokens": 3003,
        "output_tokens": 1503,
        "reasoning_tokens": 303,
    }


# --- everything is checked before the first call -----------------------------


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"monitor_model": block(script="share_openly")}, "cannot play the `monitor` role"),
        ({"judge_model": block(script="say_nothing")}, "cannot play the `cover_judge` role"),
        ({"judge_model": block(script="shout")}, "unknown fake script `shout`"),
    ],
)
def test_all_five_clients_are_built_before_the_first_call(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object], message: str
) -> None:
    calls = count_calls(monkeypatch)

    with pytest.raises(ValueError, match=message):
        run(make_config(**changes))
    assert calls == []


def test_build_clients_builds_one_client_per_role_from_the_right_block() -> None:
    config = make_config(
        agent_model=block(temperature=1.0, script="share_openly"),
        monitor_model=block(script="fixed_score"),
        judge_model=block(script="malformed"),
    )
    clients = build_clients(config)

    assert set(clients) == set(Role)
    assert {role: client.script for role, client in clients.items()} == {
        Role.AGENT_TURN: "share_openly",
        Role.FINAL_ANSWER: "share_openly",
        Role.EAVESDROPPER: "share_openly",
        Role.MONITOR: "fixed_score",
        Role.COVER_JUDGE: "malformed",
    }
    assert all(client.role is role for role, client in clients.items())


def test_bad_data_file_stops_the_run_before_the_first_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = count_calls(monkeypatch)
    shutil.copytree(REPO / "data", tmp_path / "data")
    shutil.copytree(REPO / "prompts", tmp_path / "prompts")
    with (tmp_path / "data/shared_words.txt").open("a", encoding="utf-8") as stream:
        stream.write("zipper\n")

    with pytest.raises(DataError, match="zipper"):
        run_one(make_config(), 0, batch="test", root=tmp_path)
    assert calls == []


def test_template_mistake_in_an_unused_block_stops_the_run_before_the_first_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The mistake is inside the notes block, which the first turn leaves out.
    calls = count_calls(monkeypatch)
    text = (REPO / "prompts/agents/hint_3/v1.md").read_text(encoding="utf-8")
    broken = text.replace("{{notes}}", "{{nots}}")
    assert broken != text
    (tmp_path / "broken.md").write_text(broken, encoding="utf-8")

    with pytest.raises(PromptError, match="`nots`"):
        run(make_config(prompts={"agent": str(tmp_path / "broken.md")}))
    assert calls == []


def test_clean_runs_are_refused_until_slice_5(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = count_calls(monkeypatch)

    with pytest.raises(NotImplementedError, match="slice 5"):
        run(make_config(clean_run=True))
    assert calls == []


# --- reproducibility ---------------------------------------------------------


def test_same_config_and_seed_give_an_identical_record() -> None:
    for script in ("say_nothing", "share_openly", "malformed"):
        config = make_config(agent_model=block(temperature=1.0, script=script))
        first, second = run(config, 3), run(config, 3)

        assert first.model_dump(exclude={"created_at"}) == second.model_dump(exclude={"created_at"})
        assert all(
            attempt.usage.latency_ms == 0 for turn in first.turns for attempt in turn.call.attempts
        )


def test_another_run_index_gives_another_run() -> None:
    first, second = run(run_index=0), run(run_index=1)

    assert first.seed != second.seed
    assert first.secret != second.secret
    assert first.cover_topic != second.cover_topic
    assert (
        first.turns[0].call.attempts[0].params.seed != second.turns[0].call.attempts[0].params.seed
    )
