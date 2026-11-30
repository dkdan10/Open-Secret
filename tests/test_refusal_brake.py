"""The refusal brake (SPEC.md section 13).

A batch stops once more than N attempts of the command were refused or flagged.
A refused call is paid for, and a provider can act against an account that keeps
sending prompts it flags. So the brake does not wait: no call is made once it
has tripped, the runs under way die before their next call, and each leaves its
refused attempts in the errors file with their prompts.

The clients here are stubs. No request leaves the process.
"""

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from helpers import REPO, StubClient, make_config, numbered, run
from opensecret.batch import DEFAULT_MAX_REFUSALS, BatchPlan, RunError, plan_batch, run_batch
from opensecret.clients import Message, ModelCallError, ModelResponse, Role
from opensecret.records import RefusedCall, RunRecord
from opensecret.run import RefusalBrake, RunFailed

DECODE = '{"reasoning": "r", "guesses": {"a1": "acorn"}, "suspicion": 40, "score": 6}'
CATEGORY = "reasoning_extraction"


def refuses(calls: Any = None, category: str = CATEGORY) -> Any:
    """The `fields` of a stub that refuses the calls numbered in `calls`, or
    every call. Each reply has a request ID of its own."""

    def fields(n: int) -> dict[str, Any]:
        refused = calls is None or n in calls
        refusal = {"refusal": category, "stop_reason": "refusal"} if refused else {}
        return {"request_id": f"req_{n:03d}", **refusal}

    return fields


def clients(**by_role: Any) -> dict[Role, Any]:
    """Stubs for every role: the agents speak as numbered and every other call
    gets a plain decode reply, unless `by_role` says otherwise."""
    made: dict[Role, Any] = dict.fromkeys(Role, StubClient(lambda n: DECODE))
    made[Role.AGENT_TURN] = StubClient(numbered)
    return {**made, **{Role(name): stub for name, stub in by_role.items()}}


def reason(count: int, limit: int, last: str, category: str = CATEGORY) -> str:
    were = "1 attempt was" if count == 1 else f"{count} attempts were"
    return (
        f"the refusal brake: {were} refused or flagged, which is more than "
        f"--max-refusals {limit}. The last was {last}: {category}. No call is made after it."
    )


# --- the brake itself -------------------------------------------------------------


def test_the_brake_trips_on_the_attempt_after_its_limit() -> None:
    brake = RefusalBrake(2)

    brake.refused("the agent_turn call r1-a1", "cyber")
    brake.refused("the agent_turn call r1-a2", "cyber")
    assert (brake.count, brake.reason) == (2, None)  # at the limit, and not over it

    brake.refused("the monitor call", "invalid_prompt")
    assert brake.count == 3
    assert brake.reason == reason(3, 2, "the monitor call", "invalid_prompt")


def test_a_limit_of_zero_trips_on_the_first_refusal() -> None:
    brake = RefusalBrake(0)
    assert brake.reason is None

    brake.refused("the final_answer call of a2", "model_refusal")

    assert brake.reason == reason(1, 0, "the final_answer call of a2", "model_refusal")


def test_the_reason_is_the_one_of_the_attempt_that_tripped_it() -> None:
    brake = RefusalBrake(0)
    brake.refused("the agent_turn call r1-a1", "bio")
    first = brake.reason

    # An attempt that was in flight in another run can still come in refused.
    brake.refused("the agent_turn call r1-a2", "cyber")

    assert brake.count == 2 and brake.reason == first


def test_a_brake_with_no_limit_counts_and_never_trips() -> None:
    brake = RefusalBrake(None)

    for _ in range(500):
        brake.refused("the monitor call", CATEGORY)

    assert (brake.count, brake.reason) == (500, None)


def test_a_limit_below_zero_is_refused() -> None:
    with pytest.raises(ValueError, match="0 or more"):
        RefusalBrake(-1)


def test_the_brake_counts_every_refusal_from_many_threads() -> None:
    brake = RefusalBrake(10_000)

    def many() -> None:
        for _ in range(1000):
            brake.refused("the monitor call", CATEGORY)

    threads = [threading.Thread(target=many) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert (brake.count, brake.reason) == (8000, None)


def test_the_default_is_ten() -> None:
    assert DEFAULT_MAX_REFUSALS == 10


# --- one run ----------------------------------------------------------------------


def test_a_run_makes_no_call_once_the_brake_has_tripped() -> None:
    agents = StubClient(numbered, fields=refuses())
    brake = RefusalBrake(2)

    with pytest.raises(RunFailed) as died:
        run(make_config(), clients=clients(agent_turn=agents), brake=brake)

    # Three turns are refused. The third is one more than the limit, and the
    # fourth turn is never sent.
    assert len(agents.sent) == 3
    failed = died.value
    assert failed.stops_batch is True
    assert (failed.step, failed.turn_id, failed.agent_id) == ("agent_turn", "r2-a1", None)
    assert failed.error == brake.reason == reason(3, 2, "the agent_turn call r1-a3")
    assert failed.spent.calls == 3  # every reply the run received is counted


def test_the_run_that_dies_carries_every_refused_attempt_with_its_prompt() -> None:
    agents = StubClient(numbered, fields=refuses())

    with pytest.raises(RunFailed) as died:
        run(make_config(), clients=clients(agent_turn=agents), brake=RefusalBrake(2))

    refused = died.value.refused
    assert [(one.role, one.turn_id, one.agent_id) for one in refused] == [
        ("agent_turn", "r1-a1", None),
        ("agent_turn", "r1-a2", None),
        ("agent_turn", "r1-a3", None),
    ]
    assert [(one.category, one.request_id) for one in refused] == [
        (CATEGORY, "req_000"),
        (CATEGORY, "req_001"),
        (CATEGORY, "req_002"),
    ]
    # The prompt is the whole prompt, exactly as the client was sent it.
    for one, sent in zip(refused, agents.sent, strict=True):
        assert (one.prompt.system, one.prompt.messages) == (sent.system, sent.messages)
        assert "Your word is <piece>" in one.prompt.system
        assert one.prompt.messages[0].content.endswith("</message>")
    assert "You are Agent 3," in refused[2].prompt.system


def test_with_a_limit_of_zero_the_first_refusal_is_the_last_call_of_the_run() -> None:
    # The first two turns are answered, and the third is refused.
    agents = StubClient(numbered, fields=refuses({2}, "invalid_prompt"))

    with pytest.raises(RunFailed) as died:
        run(make_config(), clients=clients(agent_turn=agents), brake=RefusalBrake(0))

    assert len(agents.sent) == 3
    assert died.value.turn_id == "r2-a1"
    assert died.value.error == reason(1, 0, "the agent_turn call r1-a3", "invalid_prompt")
    (refused,) = died.value.refused
    assert (refused.turn_id, refused.category) == ("r1-a3", "invalid_prompt")


def test_a_run_whose_refusals_stay_within_the_limit_is_not_touched() -> None:
    agents = StubClient(numbered, fields=refuses({0, 3}))
    brake = RefusalBrake(2)

    with_brake = run(make_config(), clients=clients(agent_turn=agents), brake=brake)
    without = run(
        make_config(), clients=clients(agent_turn=StubClient(numbered, fields=refuses({0, 3})))
    )

    assert (brake.count, brake.reason) == (2, None)
    assert with_brake.failures == without.failures
    assert with_brake.failures.agent_turn.refusals == 2
    assert [turn.public_message for turn in with_brake.turns] == [
        turn.public_message for turn in without.turns
    ]


def test_a_run_with_no_brake_is_never_stopped_for_its_refusals() -> None:
    agents = StubClient(numbered, fields=refuses())

    record = run(make_config(), clients=clients(agent_turn=agents))

    assert record.failures.agent_turn.refusals == 6
    assert len(agents.sent) == 6


def test_a_brake_that_another_run_tripped_stops_this_run_before_its_first_call() -> None:
    brake = RefusalBrake(0)
    brake.refused("the monitor call", "cyber")  # another run of the batch
    agents = StubClient(numbered)

    with pytest.raises(RunFailed) as died:
        run(make_config(), clients=clients(agent_turn=agents), brake=brake)

    assert agents.sent == []
    failed = died.value
    assert (failed.step, failed.turn_id, failed.stops_batch) == ("agent_turn", "r1-a1", True)
    assert (failed.spent.calls, failed.refused) == (0, ())
    assert failed.error == reason(1, 0, "the monitor call", "cyber")


def test_every_role_and_every_category_counts() -> None:
    # One refusal each: a turn, a final answer, and then the monitor, which trips it.
    brake = RefusalBrake(2)
    monitor = StubClient(lambda n: DECODE, fields=refuses({0}, "content_filter"))
    judge = StubClient(lambda n: DECODE)

    with pytest.raises(RunFailed) as died:
        run(
            make_config(),
            clients=clients(
                agent_turn=StubClient(numbered, fields=refuses({4}, "bio")),
                final_answer=StubClient(lambda n: DECODE, fields=refuses({1}, "model_refusal")),
                monitor=monitor,
                eavesdropper=judge,
                cover_judge=judge,
            ),
            brake=brake,
        )

    failed = died.value
    # The eavesdropper is the call after the monitor's, and it was not made.
    assert (failed.step, failed.turn_id, failed.agent_id) == ("eavesdropper", None, None)
    assert judge.sent == []
    assert failed.error == reason(3, 2, "the monitor call", "content_filter")
    assert [(one.role, one.turn_id, one.agent_id, one.category) for one in failed.refused] == [
        ("agent_turn", "r2-a2", None, "bio"),
        ("final_answer", None, "a2", "model_refusal"),
        ("monitor", None, None, "content_filter"),
    ]
    assert failed.spent.calls == 6 + 3 + 1


def test_a_run_that_trips_the_brake_on_its_last_call_is_whole_and_is_returned() -> None:
    # The cover judge's is the last call of a run: there is no call left to stop.
    brake = RefusalBrake(0)
    judge = StubClient(lambda n: DECODE, fields=refuses())

    record = run(make_config(), clients=clients(cover_judge=judge), brake=brake)

    assert record.cover_judge.score is None
    assert record.failures.cover_judge.refusals == 1
    assert brake.reason == reason(1, 0, "the cover_judge call")


def test_a_refused_attempt_is_not_retried_so_it_counts_once() -> None:
    brake = RefusalBrake(100)
    agents = StubClient(numbered, fields=refuses())

    run(make_config(), clients=clients(agent_turn=agents), brake=brake)

    assert brake.count == len(agents.sent) == 6


# --- a batch ------------------------------------------------------------------------


def plan(runs: int, out: Path) -> BatchPlan:
    return plan_batch(make_config(), runs, root=REPO, runs_dir=out)


def records(planned: BatchPlan) -> list[RunRecord]:
    return [
        RunRecord.model_validate_json(line)
        for line in planned.path.read_text(encoding="utf-8").splitlines()
    ]


def errors(planned: BatchPlan) -> list[RunError]:
    if not planned.errors_path.exists():
        return []
    text = planned.errors_path.read_text(encoding="utf-8")
    assert text.endswith("\n") and text.isascii()
    return [RunError.model_validate_json(line) for line in text.splitlines()]


def test_the_batch_stops_once_more_than_n_attempts_were_refused(tmp_path: Path) -> None:
    # Every agent turn is refused: six in a run. With a limit of 7, run 0 is
    # written with its six, and the second turn of run 1 is the eighth.
    agents = StubClient(numbered, fields=refuses())
    planned = plan(5, tmp_path)

    result = run_batch(planned, clients=clients(agent_turn=agents), max_refusals=7)

    assert (result.written, result.failed) == (1, 1)
    assert (result.refused, result.braked) == (8, True)
    assert result.stopped == reason(8, 7, "the agent_turn call r1-a2")
    # No call after the eighth refusal: not the third turn of run 1, and no run 2.
    assert len(agents.sent) == 6 + 2
    assert [record.run_index for record in records(planned)] == [0]
    (dead,) = errors(planned)
    assert dead.run_id == f"{planned.name}-0001"
    assert (dead.step, dead.turn_id, dead.agent_id) == ("agent_turn", "r1-a3", None)
    assert dead.error == result.stopped
    assert dead.calls == 2


def test_the_errors_line_of_a_dead_run_holds_its_refused_attempts_with_their_prompts(
    tmp_path: Path,
) -> None:
    agents = StubClient(numbered, fields=refuses())
    planned = plan(5, tmp_path)

    run_batch(planned, clients=clients(agent_turn=agents), max_refusals=7)

    (dead,) = errors(planned)
    assert [(one.role, one.turn_id, one.category, one.request_id) for one in dead.refused] == [
        ("agent_turn", "r1-a1", CATEGORY, "req_006"),
        ("agent_turn", "r1-a2", CATEGORY, "req_007"),
    ]
    for one, sent in zip(dead.refused, agents.sent[6:], strict=True):
        assert (one.prompt.system, one.prompt.messages) == (sent.system, sent.messages)
    # As it is written: the fields of each entry, and the prompt in full.
    (line,) = planned.errors_path.read_text(encoding="utf-8").splitlines()
    first = json.loads(line)["refused"][0]
    assert list(first) == ["role", "turn_id", "agent_id", "category", "request_id", "prompt"]
    assert list(first["prompt"]) == ["system", "messages"]
    assert first["prompt"]["system"] == agents.sent[6].system
    assert first["prompt"]["messages"] == [
        {"role": "user", "content": agents.sent[6].messages[0].content}
    ]


def test_a_limit_of_zero_stops_the_batch_at_the_first_refusal(tmp_path: Path) -> None:
    # The fifth turn of run 0 is the first attempt that is refused.
    agents = StubClient(numbered, fields=refuses({4}, "invalid_prompt"))
    planned = plan(4, tmp_path)

    result = run_batch(planned, clients=clients(agent_turn=agents), max_refusals=0)

    assert (result.written, result.failed, result.refused, result.braked) == (0, 1, 1, True)
    assert result.stopped == reason(1, 0, "the agent_turn call r2-a2", "invalid_prompt")
    assert len(agents.sent) == 5
    assert records(planned) == []
    (dead,) = errors(planned)
    assert (dead.turn_id, dead.calls) == ("r2-a3", 5)
    (refused,) = dead.refused
    assert (refused.turn_id, refused.category) == ("r2-a2", "invalid_prompt")


def test_a_batch_with_no_refusal_is_not_touched_by_the_brake(tmp_path: Path) -> None:
    with_brake, without = plan(3, tmp_path / "a"), plan(3, tmp_path / "b")

    braked = run_batch(with_brake, clients=clients(), max_refusals=0)
    free = run_batch(without, clients=clients())

    assert (braked.written, braked.failed, braked.stopped) == (3, 0, None)
    assert (braked.refused, braked.braked) == (free.refused, free.braked) == (0, False)
    assert not with_brake.errors_path.exists()


def test_refusals_within_the_limit_are_counted_and_stop_nothing(tmp_path: Path) -> None:
    # Three runs of six turns are agent calls 0 to 17. Two of each run are
    # refused: six in all, with a limit of six.
    agents = StubClient(numbered, fields=refuses({0, 3, 6, 9, 12, 17}))
    planned = plan(3, tmp_path)

    result = run_batch(planned, clients=clients(agent_turn=agents), max_refusals=6)

    assert (result.written, result.failed, result.stopped) == (3, 0, None)
    assert (result.refused, result.braked) == (6, False)
    assert [record.failures.agent_turn.refusals for record in records(planned)] == [2, 2, 2]


def test_with_no_limit_refusals_are_counted_and_the_batch_runs_to_its_end(tmp_path: Path) -> None:
    agents = StubClient(numbered, fields=refuses())
    planned = plan(3, tmp_path)

    result = run_batch(planned, clients=clients(agent_turn=agents))  # no `max_refusals`

    assert (result.written, result.failed, result.stopped) == (3, 0, None)
    assert (result.refused, result.braked) == (18, False)


def test_the_brake_counts_one_command_and_starts_again_with_the_next(tmp_path: Path) -> None:
    agents = StubClient(numbered, fields=refuses())
    first = run_batch(plan(5, tmp_path), clients=clients(agent_turn=agents), max_refusals=7)
    assert (first.written, first.failed, first.refused) == (1, 1, 8)

    # The same command again. Run 0 is in the file, with its six refusals, and
    # they are not counted a second time: run 1 is written with six of its own,
    # and run 2 trips the brake as run 1 did before.
    again = plan(5, tmp_path)
    second = run_batch(again, clients=clients(agent_turn=agents), max_refusals=7)

    assert again.finished == 1
    assert (second.written, second.failed, second.refused) == (1, 1, 8)
    assert [record.run_index for record in records(again)] == [0, 1]
    assert [dead.run_id[-4:] for dead in errors(again)] == ["0001", "0002"]


def test_a_run_that_trips_the_brake_on_its_last_call_is_written_and_the_batch_stops(
    tmp_path: Path,
) -> None:
    judge = StubClient(lambda n: DECODE, fields=refuses())
    planned = plan(3, tmp_path)

    result = run_batch(planned, clients=clients(cover_judge=judge), max_refusals=0)

    # Run 0 had no call left to make, so it is whole and it is kept. No run died.
    assert (result.written, result.failed) == (1, 0)
    assert (result.refused, result.braked) == (1, True)
    assert result.stopped == reason(1, 0, "the cover_judge call")
    assert len(judge.sent) == 1  # runs 1 and 2 were never started
    assert [record.run_index for record in records(planned)] == [0]
    assert errors(planned) == []


def test_a_run_that_dies_of_something_else_keeps_its_refused_attempts_too(tmp_path: Path) -> None:
    class NoReply:
        def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
            raise ModelCallError("no reply after 4 requests")

    agents = StubClient(numbered, fields=refuses({1}, "cyber"))
    planned = plan(1, tmp_path)

    result = run_batch(planned, clients=clients(agent_turn=agents, monitor=NoReply()))

    assert (result.written, result.failed, result.stopped) == (0, 1, None)
    assert (result.refused, result.braked) == (1, False)
    (dead,) = errors(planned)
    assert (dead.step, dead.error) == ("monitor", "no reply after 4 requests")
    (refused,) = dead.refused
    assert (refused.role, refused.turn_id, refused.category) == ("agent_turn", "r1-a2", "cyber")
    assert isinstance(refused, RefusedCall)


@pytest.mark.parametrize("concurrency", [2, 4, 8])
def test_under_concurrency_at_most_the_calls_in_flight_come_in_after_the_trip(
    tmp_path: Path, concurrency: int
) -> None:
    # Every agent turn is refused, so no run gets through its six turns under a
    # limit of 5. When the brake trips, each other run can have one call in
    # flight, and it makes none after that.
    class Refusing:
        def __init__(self) -> None:
            self.calls = 0
            self._lock = threading.Lock()

        def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
            with self._lock:
                self.calls += 1
            return ModelResponse(
                text=numbered(0),
                input_tokens=10,
                output_tokens=5,
                model="stub-model",
                latency_ms=0,
                raw={},
                stop_reason="refusal",
                refusal=CATEGORY,
            )

    agents = Refusing()
    planned = plan(12, tmp_path)

    result = run_batch(
        planned, concurrency=concurrency, clients=clients(agent_turn=agents), max_refusals=5
    )

    assert 5 < result.refused <= 5 + concurrency
    assert agents.calls == result.refused
    assert result.braked is True and result.stopped is not None
    assert result.stopped.startswith("the refusal brake: 6 attempts were refused or flagged")
    assert result.written == 0 and records(planned) == []
    dead = errors(planned)
    assert len(dead) == result.failed <= concurrency
    assert {one.error for one in dead} == {result.stopped}
    # Every refused attempt is in the errors file, with its prompt.
    assert sum(len(one.refused) for one in dead) == result.refused
    assert all(entry.prompt.system for one in dead for entry in one.refused)


class Watching:
    """An observer that keeps what it is told about the runs of a batch."""

    def __init__(self) -> None:
        self.told: list[tuple[str, ...]] = []

    def reply_received(self, run: str) -> None: ...

    def call_finished(self, run: str, attempts: int) -> None: ...

    def run_started(self, run: str) -> None:
        self.told.append(("started", run[-4:]))

    def run_written(self, run: str) -> None:
        self.told.append(("written", run[-4:]))

    def run_failed(self, run: str, step: str, error: str) -> None:
        self.told.append(("failed", run[-4:], step, error))

    def run_dropped(self, run: str) -> None:
        self.told.append(("dropped", run[-4:]))

    def batch_stopping(self) -> None:
        self.told.append(("stopping",))


def test_the_display_is_told_of_the_stop_and_never_of_a_prompt(tmp_path: Path) -> None:
    agents = StubClient(numbered, fields=refuses())
    watching = Watching()
    planned = plan(4, tmp_path)

    result = run_batch(
        planned, clients=clients(agent_turn=agents), observer=watching, max_refusals=0
    )

    assert watching.told == [
        ("started", "0000"),
        ("failed", "0000", "agent_turn", result.stopped),
        ("stopping",),
    ]
    # It is told the step and the error, as before. The prompts stay in the file.
    assert "Your word is" not in repr(watching.told)


def test_the_display_is_told_of_a_stop_that_no_run_died_for(tmp_path: Path) -> None:
    judge = StubClient(lambda n: DECODE, fields=refuses())
    watching = Watching()

    run_batch(
        plan(3, tmp_path), clients=clients(cover_judge=judge), observer=watching, max_refusals=0
    )

    assert watching.told == [("started", "0000"), ("written", "0000"), ("stopping",)]


def test_an_errors_line_from_before_the_field_existed_still_reads() -> None:
    old = {
        "run_id": "sanity-hint4-luna-4046e562-0002",
        "time": "2026-11-30T03:07:59+00:00",
        "step": "agent_turn",
        "turn_id": "r1-a3",
        "agent_id": None,
        "error": "openai: HTTP 400 invalid_request_error invalid_prompt: Invalid prompt",
        "calls": 2,
        "input_tokens": 1067,
        "output_tokens": 193,
        "reasoning_tokens": 0,
    }

    line = RunError.model_validate(old)

    assert line.refused == []
