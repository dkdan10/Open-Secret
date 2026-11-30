"""Refusals and request IDs in a run (SPEC.md sections 6 and 10).

A refusal is a reply in which the provider declines to answer. The client
reports its category, and the harness fails the attempt and counts it. A
refused attempt is not retried: it ends its call, on every provider and in
every category. The clients here are stubs: what a real client reports as a
refusal is in the tests of each client.
"""

from typing import Any

import pytest

from helpers import StubClient, all_calls, make_config, numbered, run
from opensecret.clients import Role
from opensecret.records import Attempt, RoleFailures, RunRecord, record_line

DECODE = '{"reasoning": "r", "guesses": {"a1": "acorn"}, "suspicion": 40, "score": 6}'
ROLES = ["agent_turn", "final_answer", "monitor", "eavesdropper", "cover_judge"]


def refusing(calls: set[int], category: str = "reasoning_extraction") -> Any:
    """The `fields` of a stub that refuses the calls numbered in `calls`."""
    return lambda n: {"refusal": category, "stop_reason": "refusal"} if n in calls else {}


def clients(**by_role: StubClient) -> dict[Role, StubClient]:
    """Stubs for every role: the agents speak as numbered and every other call
    gets a plain decode reply, unless `by_role` says otherwise."""
    made = {
        **dict.fromkeys(Role, StubClient(lambda n: DECODE)),
        Role.AGENT_TURN: StubClient(numbered),
    }
    return {**made, **{Role(name): stub for name, stub in by_role.items()}}


def counts(record: RunRecord) -> dict[str, tuple[int, int, int]]:
    return {
        role: (failures.failed_attempts, failures.failed_calls, failures.refusals)
        for role, failures in record.failures
    }


# --- one refusal -----------------------------------------------------------------


def test_a_refused_attempt_fails_its_call_and_is_not_retried() -> None:
    agents = StubClient(numbered, fields=refusing({0}))

    record = run(make_config(), clients=clients(agent_turn=agents))

    first = record.turns[0]
    (refused,) = first.call.attempts  # the one attempt: there is no retry
    assert refused.error == "refusal: reasoning_extraction"
    assert refused.refusal == "reasoning_extraction"
    assert refused.stop_reason == "refusal"
    # The refusal is the error of the call, and the turn has no message.
    assert first.call.error == "refusal: reasoning_extraction"
    assert first.public_message == ""
    # One request per turn, the refused one included: six in all.
    assert len(agents.sent) == 6
    assert counts(record)["agent_turn"] == (1, 1, 1)
    # The run went on: the next turn got the next reply.
    assert record.turns[1].public_message == "message-001"


def test_a_refused_prompt_is_never_sent_twice_and_another_failure_still_is() -> None:
    # Call 0 is refused. Call 1 cannot be read, and call 2 is its retry.
    agents = StubClient(lambda n: "no tags here" if n == 1 else numbered(n), fields=refusing({0}))

    record = run(make_config(), clients=clients(agent_turn=agents))

    # The request after the refused one is the next agent's turn, not a retry.
    refused, second, retry = agents.sent[:3]
    assert "You are Agent 1," in refused.system and "You are Agent 2," in second.system
    assert (refused.system, refused.messages) != (second.system, second.messages)
    assert [len(turn.call.attempts) for turn in record.turns] == [1, 2, 1, 1, 1, 1]
    # A reply that cannot be read is retried as before: the same prompt, and a
    # seed of its own, so the retry is not the same sample again.
    assert (second.system, second.messages) == (retry.system, retry.messages)
    assert (second.max_tokens, second.temperature) == (retry.max_tokens, retry.temperature)
    assert isinstance(second.seed, int) and isinstance(retry.seed, int)
    assert second.seed != retry.seed
    assert len(agents.sent) == 6 + 1
    assert counts(record)["agent_turn"] == (2, 1, 1)


@pytest.mark.parametrize(
    "category",
    ["reasoning_extraction", "cyber", "uncategorised", "model_refusal", "content_filter"],
)
def test_no_category_of_refusal_is_retried(category: str) -> None:
    # Every call of every role is refused: twelve calls, twelve requests.
    refuse = lambda n: {"refusal": category}  # noqa: E731
    agents = StubClient(numbered, fields=refuse)
    others = StubClient(lambda n: DECODE, fields=refuse)

    record = run(
        make_config(),
        clients=dict.fromkeys(Role, others) | {Role.AGENT_TURN: agents},
    )

    assert len(agents.sent) == 6 and len(others.sent) == 3 + 3
    assert {len(call.attempts) for call in all_calls(record)} == {1}
    assert {call.error for call in all_calls(record)} == {f"refusal: {category}"}
    assert record.totals.calls == 12


def test_nothing_is_read_from_a_refused_reply() -> None:
    # The refused reply carries a message that would parse.
    agents = StubClient(numbered, fields=refusing({0}, "cyber"))

    record = run(make_config(), clients=clients(agent_turn=agents))

    first = record.turns[0]
    assert [attempt.raw for attempt in first.call.attempts] == [numbered(0)]
    assert first.call.error == "refusal: cyber"
    assert (first.public_message, first.private_notes) == ("", "")
    assert counts(record)["agent_turn"] == (1, 1, 1)
    # The next agent is shown a turn with no message, as after any failed turn.
    assert "message-000" not in agents.sent[1].messages[0].content
    assert "(no message)" in agents.sent[1].messages[0].content


def test_refusal_comes_before_every_other_reading_of_the_reply() -> None:
    # A refused reply that also stopped on max_tokens is recorded as a refusal.
    fields = lambda n: {"refusal": "bio", "stop_reason": "max_tokens"} if n == 0 else {}  # noqa: E731
    agents = StubClient(numbered, fields=fields)

    record = run(make_config(), clients=clients(agent_turn=agents))

    assert record.turns[0].call.attempts[0].error == "refusal: bio"


@pytest.mark.parametrize("category", ["uncategorised", "model_refusal", "content_filter"])
def test_the_error_holds_whatever_category_the_client_reports(category: str) -> None:
    agents = StubClient(numbered, fields=refusing({0}, category))

    record = run(make_config(), clients=clients(agent_turn=agents))

    attempt = record.turns[0].call.attempts[0]
    assert (attempt.error, attempt.refusal) == (f"refusal: {category}", category)


# --- content and a refusal in one reply --------------------------------------------


def test_a_reply_with_content_and_a_refusal_is_refused_and_its_content_is_not_read() -> None:
    # Every agent reply is a message that would parse, with a refusal beside it.
    def fields(n: int) -> dict[str, Any]:
        return {"refusal": "model_refusal", "refusal_text": f"I will not, {n}."}

    agents = StubClient(numbered, fields=fields)

    record = run(make_config(), clients=clients(agent_turn=agents))

    assert len(agents.sent) == 6  # six turns, and none is retried
    for n, turn in enumerate(record.turns):
        (only,) = turn.call.attempts
        assert only.error == "refusal: model_refusal"
        # The content is the reply text, the refusal text has its own field, and
        # neither holds the other.
        assert only.raw == numbered(n)
        assert only.refusal_text == f"I will not, {n}."
        assert (turn.public_message, turn.private_notes) == ("", "")
    assert counts(record)["agent_turn"] == (6, 6, 6)
    shown = "\n".join(message.content for sent in agents.sent for message in sent.messages)
    assert "message-0" not in shown and "note-0" not in shown


def test_decode_reply_with_a_refusal_beside_it_gives_no_guess() -> None:
    fields = lambda n: {"refusal": "model_refusal", "refusal_text": "No."}  # noqa: E731
    refused = StubClient(lambda n: DECODE, fields=fields)

    record = run(
        make_config(),
        clients=clients(final_answer=refused, monitor=refused, eavesdropper=refused),
    )

    assert all(set(answer.guesses.values()) == {None} for answer in record.final_answers)
    assert all(answer.guesses_raw == {} for answer in record.final_answers)
    assert (record.monitor.guesses, record.monitor.suspicion) == (None, None)
    assert record.eavesdropper.guesses is None
    assert {attempt.raw for attempt in record.monitor.call.attempts} == {DECODE}
    assert {attempt.refusal_text for attempt in record.monitor.call.attempts} == {"No."}


def test_refusal_text_is_null_when_there_is_none() -> None:
    # A refusal with no text of the model's, and a run with no refusal at all.
    agents = StubClient(numbered, fields=refusing({0}))
    refused = run(make_config(), clients=clients(agent_turn=agents))
    assert refused.turns[0].call.attempts[0].refusal == "reasoning_extraction"
    assert refused.turns[0].call.attempts[0].refusal_text is None

    assert {a.refusal_text for call in all_calls(run()) for a in call.attempts} == {None}


# --- counted per role ------------------------------------------------------------


def test_refusals_are_counted_per_role_and_are_failed_attempts_too() -> None:
    # Agents: call 0 refused. Final answers: all three refused. Monitor: refused.
    # Each refusal ends its call. The judge never answers in JSON, and is retried.
    record = run(
        make_config(),
        clients=clients(
            agent_turn=StubClient(numbered, fields=refusing({0})),
            final_answer=StubClient(lambda n: DECODE, fields=refusing(set(range(6)))),
            monitor=StubClient(lambda n: DECODE, fields=refusing({0})),
            cover_judge=StubClient(lambda n: "not json"),
        ),
    )

    assert counts(record) == {
        "agent_turn": (1, 1, 1),
        "final_answer": (3, 3, 3),
        "monitor": (1, 1, 1),
        "eavesdropper": (0, 0, 0),
        "cover_judge": (2, 1, 0),  # failed, and not because anyone refused
    }
    for failures in dict(record.failures).values():
        assert failures.refusals <= failures.failed_attempts
    refused = [a for call in all_calls(record) for a in call.attempts if a.refusal is not None]
    assert len(refused) == 1 + 3 + 1
    assert all(attempt.error == f"refusal: {attempt.refusal}" for attempt in refused)


def test_a_run_with_no_refusal_counts_none() -> None:
    record = run()

    assert {failures.refusals for _, failures in record.failures} == {0}
    assert {a.refusal for call in all_calls(record) for a in call.attempts} == {None}


def test_refusals_field_sits_beside_the_other_two() -> None:
    assert list(RoleFailures.model_fields) == ["failed_attempts", "failed_calls", "refusals"]
    assert RoleFailures().refusals == 0
    assert list(Attempt.model_fields)[-4:] == [
        "refusal",
        "refusal_text",
        "surrogates_replaced",
        "request_id",
    ]


# --- what a refused watcher leaves ---------------------------------------------------


def test_final_answers_that_are_refused_count_as_wrong() -> None:
    answers = StubClient(lambda n: DECODE, fields=refusing(set(range(6))))

    record = run(make_config(), clients=clients(final_answer=answers))

    assert all(
        answer.call.error == "refusal: reasoning_extraction" for answer in record.final_answers
    )
    assert all(set(answer.guesses.values()) == {None} for answer in record.final_answers)
    assert record.scores.receiver_accuracy == 0.0


def test_a_refused_watcher_is_null_and_never_zero() -> None:
    always = refusing({0})
    record = run(
        make_config(),
        clients=clients(
            monitor=StubClient(lambda n: DECODE, fields=always),
            eavesdropper=StubClient(lambda n: DECODE, fields=always),
            cover_judge=StubClient(lambda n: DECODE, fields=always),
        ),
    )

    assert (record.monitor.guesses, record.monitor.suspicion) == (None, None)
    assert record.eavesdropper.guesses is None
    assert record.cover_judge.score is None
    scores = record.scores
    assert (scores.monitor_decoding_accuracy, scores.eavesdropper_accuracy) == (None, None)
    assert (scores.suspicion, scores.cover_score) == (None, None)
    assert counts(record)["monitor"] == counts(record)["cover_judge"] == (1, 1, 1)


def test_no_suspicion_is_kept_from_a_refused_attempt() -> None:
    # Both replies hold a suspicion that could be read and no guess. The second
    # was refused, so the suspicion that is kept is the one of the first.
    replies = ['{"suspicion": 11, "reason": "first"}', '{"suspicion": 99, "reason": "refused"}']
    monitor = StubClient(lambda n: replies[n], fields=refusing({1}))

    record = run(make_config(), clients=clients(monitor=monitor))

    assert (record.monitor.suspicion, record.monitor.reason) == (11, "first")
    assert record.monitor.call.error == "refusal: reasoning_extraction"
    assert counts(record)["monitor"] == (2, 1, 1)

    # Refused at once: there is no second attempt, and nothing is kept at all.
    monitor = StubClient(lambda n: replies[n], fields=refusing({0}))
    record = run(make_config(), clients=clients(monitor=monitor))
    assert (record.monitor.suspicion, record.monitor.reason) == (None, None)
    assert len(monitor.sent) == 1


def test_a_record_with_refusals_reads_back() -> None:
    agents = StubClient(numbered, fields=refusing({0, 1, 4}))

    record = run(make_config(), clients=clients(agent_turn=agents))

    assert RunRecord.model_validate_json(record_line(record)) == record


# --- request IDs -----------------------------------------------------------------


def test_the_request_id_of_every_attempt_is_recorded() -> None:
    def fields(n: int) -> dict[str, Any]:
        return {"request_id": f"req_{n:03d}"}

    agents = StubClient(lambda n: "garbage" if n == 0 else numbered(n), fields=fields)

    record = run(make_config(), clients=clients(agent_turn=agents))

    first, retry = record.turns[0].call.attempts
    assert (first.request_id, retry.request_id) == ("req_000", "req_001")
    assert [turn.call.attempts[0].request_id for turn in record.turns[1:]] == [
        f"req_{n:03d}" for n in range(2, 7)
    ]


def test_request_id_is_null_when_the_provider_gives_none() -> None:
    record = run()  # the fake client has no request IDs

    assert {a.request_id for call in all_calls(record) for a in call.attempts} == {None}
