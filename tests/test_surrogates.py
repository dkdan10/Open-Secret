"""Lone surrogates (SPEC.md section 6): the helper, and the two ways one can come
into a run without losing it.

A surrogate is written here as `chr(0xD83D)` or as a JSON escape, never as a
character in this file.
"""

import json
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from helpers import GARBAGE, REPO, StubClient, all_calls, make_config, numbered, run
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import Role
from opensecret.records import RunRecord, record_line
from opensecret.surrogates import REPLACEMENT, replace_in, replace_lone_surrogates

HIGH, LOW = chr(0xD83D), chr(0xDE00)  # the two halves of U+1F600
FACE = "\N{GRINNING FACE}"
ESCAPE = "\\ud83d"  # six plain characters, as a model writes them inside JSON


# --- the helper ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "cleaned", "count"),
    [
        ("plain", "plain", 0),
        ("", "", 0),
        (
            f"caf\N{LATIN SMALL LETTER E WITH ACUTE} {FACE}",
            f"caf\N{LATIN SMALL LETTER E WITH ACUTE} {FACE}",
            0,
        ),
        (f"a{HIGH}b", f"a{REPLACEMENT}b", 1),
        (f"a{LOW}b", f"a{REPLACEMENT}b", 1),
        (f"{HIGH}{HIGH}", REPLACEMENT * 2, 2),
        (f"{LOW}{HIGH}", REPLACEMENT * 2, 2),  # the wrong way round is two lone halves
        (f"a{HIGH}{LOW}b", f"a{FACE}b", 0),  # a pair is one character, and is kept as it
        (f"{HIGH}{HIGH}{LOW}{LOW}", f"{REPLACEMENT}{FACE}{REPLACEMENT}", 2),
        (REPLACEMENT, REPLACEMENT, 0),  # one that was there already is not counted
    ],
)
def test_lone_surrogates_are_replaced_and_counted(text: str, cleaned: str, count: int) -> None:
    assert replace_lone_surrogates(text) == (cleaned, count)
    cleaned.encode("utf-8")  # whatever comes out can be written down


class Pair(NamedTuple):
    name: str | None
    items: tuple[tuple[str, Any], ...]


def test_replace_in_goes_through_everything_a_reply_is_read_into() -> None:
    lone = f"x{HIGH}"
    value = Pair(name=lone, items=((lone, [lone, {lone: lone}, 3, None, True]), ("ok", 1.5)))

    cleaned, count = replace_in(value)

    fixed = f"x{REPLACEMENT}"
    assert cleaned == Pair(
        name=fixed, items=((fixed, [fixed, {fixed: fixed}, 3, None, True]), ("ok", 1.5))
    )
    assert type(cleaned) is Pair and count == 5


def test_replace_in_leaves_a_clean_value_as_it_is() -> None:
    value = Pair(name=None, items=(("a1", "acorn"),))

    assert replace_in(value) == (value, 0)
    assert replace_in(None) == (None, 0)
    assert replace_in(7.5) == (7.5, 0)


# --- in a run ------------------------------------------------------------------

DECODE = '{"guesses": {"a1": "acorn"}, "suspicion": 1, "score": 1}'


def agents(reply: Any, **options: Any) -> dict[Role, StubClient]:
    """Clients whose agent turns are scripted. Every other call gets a plain decode reply."""
    others = StubClient(lambda n: DECODE)
    return {**dict.fromkeys(Role, others), Role.AGENT_TURN: StubClient(reply, **options)}


def reads_back(record: RunRecord) -> RunRecord:
    """The record after the writer's own check, and a second reading of its line."""
    line = record_line(record)
    assert line.isascii()
    again = RunRecord.model_validate_json(line)
    assert again == record
    return again


def test_a_lone_surrogate_in_the_reply_text_does_not_lose_the_run() -> None:
    # The first way in: the provider's reply holds one.
    def reply(n: int) -> str:
        return (
            f"<notes>n{HIGH}</notes><message>hello {HIGH} there</message>"
            if n == 0
            else numbered(n)
        )

    record = run(make_config(), clients=agents(reply))

    first = record.turns[0]
    (attempt,) = first.call.attempts
    assert first.public_message == f"hello {REPLACEMENT} there"
    assert first.private_notes == f"n{REPLACEMENT}"
    assert (
        attempt.raw == f"<notes>n{REPLACEMENT}</notes><message>hello {REPLACEMENT} there</message>"
    )
    assert attempt.surrogates_replaced == 2
    assert attempt.error is None  # a replacement does not fail the attempt
    assert [turn.call.attempts[0].surrogates_replaced for turn in record.turns[1:]] == [0] * 5
    reads_back(record)


def test_the_next_agent_is_shown_the_replacement_and_no_surrogate() -> None:
    def reply(n: int) -> str:
        return f"<message>hello {LOW}</message>" if n == 0 else numbered(n)

    clients = agents(reply)
    record = run(make_config(), clients=clients)

    later = clients[Role.AGENT_TURN].sent[1].messages[0].content
    assert f"hello {REPLACEMENT}" in later
    assert all(not 0xD800 <= ord(character) <= 0xDFFF for character in later)
    for call in all_calls(record):
        json.dumps(call.prompt.model_dump()).encode("utf-8")


def test_a_lone_surrogate_in_the_reasoning_text_is_replaced_and_counted() -> None:
    fields = lambda n: {"reasoning_text": f"thinking {HIGH}{HIGH}"} if n == 0 else {}  # noqa: E731

    record = run(make_config(), clients=agents(numbered, fields=fields))

    attempt = record.turns[0].call.attempts[0]
    assert attempt.reasoning_text == f"thinking {REPLACEMENT}{REPLACEMENT}"
    assert attempt.surrogates_replaced == 2
    reads_back(record)


def test_a_lone_surrogate_in_the_refusal_text_is_replaced_and_counted() -> None:
    def fields(n: int) -> dict[str, Any]:
        return {"refusal": "model_refusal", "refusal_text": f"No{HIGH}."} if n == 0 else {}

    record = run(make_config(), clients=agents(numbered, fields=fields))

    attempt = record.turns[0].call.attempts[0]
    assert attempt.refusal_text == f"No{REPLACEMENT}."
    assert attempt.surrogates_replaced == 1
    reads_back(record)


def test_a_pair_written_as_two_halves_is_one_character_and_is_not_counted() -> None:
    record = run(make_config(), clients=agents(lambda n: f"<message>{HIGH}{LOW}</message>"))

    assert record.turns[0].public_message == FACE
    assert record.turns[0].call.attempts[0].surrogates_replaced == 0
    reads_back(record)


def decoders(reply: str) -> dict[Role, StubClient]:
    """Clients whose decode calls all get `reply`. The agents speak as numbered."""
    decode = StubClient(lambda n: reply)
    return {**dict.fromkeys(Role, decode), Role.AGENT_TURN: StubClient(numbered)}


def test_an_escape_in_the_json_of_a_decode_reply_does_not_lose_the_run() -> None:
    # The second way in: the reply text is plain, and its JSON holds the escape.
    reply = (
        '{"reasoning": "the ' + ESCAPE + ' of it", '
        '"guesses": {"a1": "acorn", "a2": "bar' + ESCAPE + 'rel", "x' + ESCAPE + '": 1}, '
        '"suspicion": 12, "reason": "why ' + ESCAPE + '", "score": 3, "comment": "c' + ESCAPE + '"}'
    )
    assert reply.isascii() and ESCAPE in reply

    record = run(make_config(), clients=decoders(reply))

    answer = record.final_answers[0]
    (attempt,) = answer.call.attempts
    assert attempt.raw == reply  # the six characters of the escape, as the model wrote them
    assert answer.reasoning == f"the {REPLACEMENT} of it"
    assert answer.guesses_raw == {
        "a1": "acorn",
        "a2": f"bar{REPLACEMENT}rel",
        f"x{REPLACEMENT}": 1,
    }
    assert answer.guesses == {"a1": "acorn", "a2": None, "a3": None}
    # Once in the reasoning, once in a guess and once in a key.
    assert attempt.surrogates_replaced == 3

    monitor = record.monitor
    assert monitor.reason == f"why {REPLACEMENT}" and monitor.suspicion == 12
    assert monitor.reasoning == f"the {REPLACEMENT} of it"
    assert monitor.call.attempts[0].surrogates_replaced == 4  # the reason too

    assert record.cover_judge.comment == f"c{REPLACEMENT}"
    assert record.cover_judge.call.attempts[0].surrogates_replaced == 1
    assert record.eavesdropper.guesses_raw == answer.guesses_raw
    reads_back(record)


def test_a_pair_of_escapes_in_the_json_is_one_character() -> None:
    reply = (
        '{"reasoning": "\\ud83d\\ude00", "guesses": {"a1": "acorn"}, "suspicion": 1, "score": 1}'
    )

    record = run(make_config(), clients=decoders(reply))

    assert record.final_answers[0].reasoning == FACE
    assert record.final_answers[0].call.attempts[0].surrogates_replaced == 0
    reads_back(record)


def test_a_suspicion_that_is_kept_without_guesses_is_cleaned_too() -> None:
    # The monitor gives a suspicion and no guess, twice. The suspicion is kept
    # from the last attempt, with the reason that goes with it (section 6).
    reply = '{"reasoning": "r' + ESCAPE + '", "suspicion": 77, "reason": "odd ' + ESCAPE + '"}'
    clients = decoders(DECODE)
    clients[Role.MONITOR] = StubClient(lambda n: reply)

    record = run(make_config(), clients=clients)

    monitor = record.monitor
    assert monitor.guesses is None and monitor.call.error is not None
    assert (monitor.suspicion, monitor.reason) == (77, f"odd {REPLACEMENT}")
    assert monitor.reasoning == f"r{REPLACEMENT}"
    assert [attempt.surrogates_replaced for attempt in monitor.call.attempts] == [2, 2]
    reads_back(record)


def test_a_reply_that_cannot_be_parsed_still_counts_what_was_in_its_text() -> None:
    record = run(make_config(), clients=agents(lambda n: f"{GARBAGE} {HIGH}"))

    attempt = record.turns[0].call.attempts[0]
    assert attempt.error is not None
    assert attempt.raw == f"{GARBAGE} {REPLACEMENT}" and attempt.surrogates_replaced == 1
    reads_back(record)


def test_the_fake_client_replaces_nothing() -> None:
    record = run()

    assert {
        attempt.surrogates_replaced for call in all_calls(record) for attempt in call.attempts
    } == {0}


def test_a_batch_writes_the_run_and_resume_finds_it(tmp_path: Path) -> None:
    def reply(n: int) -> str:
        return f"<message>hello {HIGH}</message>"

    clients = agents(reply)
    config = make_config()
    plan = plan_batch(config, 1, root=REPO, runs_dir=tmp_path)

    result = run_batch(plan, clients=clients)

    assert (result.written, result.failed, result.stopped) == (1, 0, None)
    (line,) = plan.path.read_text(encoding="utf-8").splitlines()
    record = RunRecord.model_validate_json(line)
    assert record.turns[0].public_message == f"hello {REPLACEMENT}"
    assert not plan.errors_path.exists()
    assert plan_batch(config, 1, root=REPO, runs_dir=tmp_path).todo == ()
