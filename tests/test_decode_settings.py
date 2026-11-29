"""`decode_settings`: whether the receivers, the eavesdropper and the monitor
decoded under the same settings (SPEC.md sections 9 and 10).

The final answers are one group: one call per agent, all sent the same
temperature and `extra`. The group's `reasoning_active` is "mixed" only when
both true and false are among the agents' last attempts. A null beside values
that agree makes it null.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from helpers import GARBAGE, StubClient, block, make_config, run
from opensecret.clients import Role, build_clients
from opensecret.config import Config
from opensecret.records import (
    Attempt,
    AttemptParams,
    CallRecord,
    DecodeSetting,
    DecodeSettings,
    EavesdropperResult,
    FinalAnswer,
    MonitorResult,
    Prompt,
    RunRecord,
    Usage,
    append_record,
)
from opensecret.run import decode_settings

Active = bool | None
PROMPT = Prompt(system="", messages=[])
USAGE = Usage(input_tokens=1, output_tokens=1, reasoning_tokens=None, latency_ms=0)


def call(
    *active: Active,
    temperature: float | None = 0.0,
    extra: dict[str, Any] | None = None,
    failed: bool = False,
) -> CallRecord:
    """A call with one attempt per value of `active`. Every attempt but the last failed."""
    active = active or (False,)
    attempts = [
        Attempt(
            params=AttemptParams(
                temperature=temperature, max_tokens=100, seed=number, extra=extra or {}
            ),
            raw="",
            reasoning_text=None,
            reasoning_active=one,
            stop_reason="end_turn",
            usage=USAGE,
            error="failed" if failed or number < len(active) else None,
        )
        for number, one in enumerate(active, start=1)
    ]
    return CallRecord(
        model="none", prompt=PROMPT, attempts=attempts, error="failed" if failed else None
    )


def settings(
    final: list[CallRecord] | None = None,
    eavesdropper: CallRecord | None = None,
    monitor: CallRecord | None = None,
) -> DecodeSettings:
    """The decode settings of a run with these calls. Each default is one plain call."""
    final = [call(), call(), call()] if final is None else final
    answers = [
        FinalAnswer(agent_id=f"a{number}", reasoning=None, guesses={}, guesses_raw={}, call=one)
        for number, one in enumerate(final, start=1)
    ]
    return decode_settings(
        answers,
        EavesdropperResult(reasoning=None, guesses={}, guesses_raw={}, call=eavesdropper or call()),
        MonitorResult(
            suspicion=1,
            reasoning=None,
            guesses={},
            guesses_raw={},
            suspicious_turn_ids=[],
            reason=None,
            call=monitor or call(),
        ),
    )


def group(*active: Active) -> list[CallRecord]:
    """The final-answer calls of agents whose one attempt had these values."""
    return [call(one) for one in active]


# --- what is recorded ----------------------------------------------------------


def test_same_settings_everywhere_do_not_differ() -> None:
    same = {"temperature": 0.0, "extra": {}, "reasoning_active": False}

    assert settings().model_dump() == {
        "final_answer": same,
        "eavesdropper": same,
        "monitor": same,
        "differ": False,
    }


def test_each_kind_of_call_has_its_own_entry() -> None:
    recorded = settings(
        final=[call(True, temperature=None, extra={"a": 1}) for _ in range(3)],
        eavesdropper=call(False, temperature=0.3, extra={"b": [1, {"c": None}]}),
        monitor=call(None, temperature=0.0),
    )

    assert recorded.final_answer.model_dump() == {
        "temperature": None,
        "extra": {"a": 1},
        "reasoning_active": True,
    }
    assert recorded.eavesdropper.model_dump() == {
        "temperature": 0.3,
        "extra": {"b": [1, {"c": None}]},
        "reasoning_active": False,
    }
    assert recorded.monitor.model_dump() == {
        "temperature": 0.0,
        "extra": {},
        "reasoning_active": None,
    }
    assert recorded.differ is True


def test_reasoning_active_is_taken_from_the_last_attempt_of_each_call() -> None:
    # Every first attempt had it on and failed. Every retry had it off.
    recorded = settings(
        final=[call(True, False), call(False), call(True, False)],
        eavesdropper=call(True, False),
        monitor=call(None, False),
    )

    assert recorded.final_answer.reasoning_active is False
    assert recorded.eavesdropper.reasoning_active is False
    assert recorded.monitor.reasoning_active is False
    assert recorded.differ is False
    # And the other way round.
    assert settings(monitor=call(False, True)).monitor.reasoning_active is True
    assert settings(monitor=call(False, True)).differ is True


def test_call_that_failed_twice_still_has_its_settings() -> None:
    recorded = settings(monitor=call(False, True, failed=True, extra={"effort": "high"}))

    assert recorded.monitor.model_dump() == {
        "temperature": 0.0,
        "extra": {"effort": "high"},
        "reasoning_active": True,
    }


# --- the final answers are one group -------------------------------------------


@pytest.mark.parametrize(
    ("active", "recorded"),
    [
        ((True, True, True), True),
        ((False, False, False), False),
        ((None, None, None), None),  # no agent's client could tell
        # "mixed" only when both true and false are there.
        ((True, False, True), "mixed"),
        ((False, False, True), "mixed"),
        ((True, False), "mixed"),
        ((True, False, None), "mixed"),
        ((None, False, None, True), "mixed"),
        # A null beside values that agree: not known for every agent, so null.
        ((True, None, True), None),
        ((None, False), None),
        ((False, False, None), None),
        ((None, True), None),
        ((True,), True),
        ((None,), None),
    ],
)
def test_group_is_mixed_only_with_both_true_and_false_and_null_with_any_null(
    active: tuple[Active, ...], recorded: Active | str
) -> None:
    value = settings(final=group(*active)).final_answer.reasoning_active

    assert value == recorded
    assert type(value) is type(recorded)  # true is not 1, and "mixed" is not true


def test_group_reads_the_last_attempt_of_every_agent() -> None:
    # The first attempts disagree. The last attempts are all off.
    agree = [call(True, False), call(False), call(None, False)]
    assert settings(final=agree).final_answer.reasoning_active is False
    assert settings(final=agree).differ is False
    # The first attempts agree. The last attempts do not.
    disagree = [call(False, True), call(False), call(False, False)]
    assert settings(final=disagree).final_answer.reasoning_active == "mixed"


def test_group_takes_its_temperature_and_extra_from_the_agents_calls() -> None:
    calls = [call(temperature=0.3, extra={"top_p": 0.9, "stop": ["x"]}) for _ in range(4)]
    recorded = settings(final=calls).final_answer

    assert (recorded.temperature, recorded.extra) == (0.3, {"top_p": 0.9, "stop": ["x"]})


@pytest.mark.parametrize(
    "odd_one",
    [call(temperature=0.5), call(temperature=None), call(extra={"top_p": 0.9})],
    ids=["temperature", "no temperature", "extra"],
)
def test_final_answers_sent_different_settings_are_refused(odd_one: CallRecord) -> None:
    # Every agent's call is built from the one agent model block, so this is a bug.
    with pytest.raises(ValueError, match="not all sent the same temperature and extra"):
        settings(final=[call(), odd_one, call()])


def test_run_with_no_final_answers_is_refused() -> None:
    with pytest.raises(ValueError, match="needs the final answer of every agent"):
        settings(final=[])


# --- differ --------------------------------------------------------------------


@pytest.mark.parametrize("which", ["final", "eavesdropper", "monitor"])
@pytest.mark.parametrize(
    "changes",
    [
        {"temperature": 0.7},
        {"temperature": None},  # sent no temperature, where the others were sent 0.0
        {"extra": {"reasoning": {"effort": "high"}}},
        {"active": True},
    ],
    ids=["temperature", "no temperature", "extra", "reasoning_active"],
)
def test_one_that_is_not_like_the_other_two_makes_them_differ(
    which: str, changes: dict[str, Any]
) -> None:
    active = changes.get("active", False)
    params = {key: value for key, value in changes.items() if key != "active"}
    odd = call(active, **params)
    calls = {
        "final": [call(active, **params) for _ in range(3)] if which == "final" else None,
        "eavesdropper": odd if which == "eavesdropper" else None,
        "monitor": odd if which == "monitor" else None,
    }

    assert settings(**calls).differ is True


def test_extra_is_compared_by_value() -> None:
    one = {"reasoning": {"effort": "low", "summary": None}, "stop": ["a", "b"]}
    reordered = {"stop": ["a", "b"], "reasoning": {"summary": None, "effort": "low"}}
    assert json.dumps(one) != json.dumps(reordered)

    def all_with(monitor_extra: dict[str, Any]) -> DecodeSettings:
        return settings(
            final=[call(extra=one) for _ in range(3)],
            eavesdropper=call(extra=one),
            monitor=call(extra=monitor_extra),
        )

    assert all_with(reordered).differ is False
    assert all_with({**one, "stop": ["b", "a"]}).differ is True  # a list has an order
    assert all_with({**one, "extra_key": 1}).differ is True


# Pairs that Python calls equal and JSON does not: a provider is sent different values.
SAME_TO_PYTHON = [
    ({"k": True}, {"k": 1}),
    ({"k": 1}, {"k": 1.0}),
    ({"k": False}, {"k": 0}),
    ({"k": 0}, {"k": 0.0}),
    ({"outer": {"inner": [1, True]}}, {"outer": {"inner": [1.0, 1]}}),  # nested, too
]


@pytest.mark.parametrize(("one", "other"), SAME_TO_PYTHON)
def test_extra_is_compared_as_json_so_true_1_and_1_0_are_three_values(
    one: dict[str, Any], other: dict[str, Any]
) -> None:
    assert one == other  # which is why `==` cannot be the comparison
    assert json.dumps(one, sort_keys=True) != json.dumps(other, sort_keys=True)

    for odd in ("final", "eavesdropper", "monitor"):
        recorded = settings(
            final=[call(extra=other if odd == "final" else one) for _ in range(3)],
            eavesdropper=call(extra=other if odd == "eavesdropper" else one),
            monitor=call(extra=other if odd == "monitor" else one),
        )
        assert recorded.differ is True, odd
    # Each is recorded as it was sent.
    assert json.dumps(recorded.monitor.extra) == json.dumps(other)
    assert json.dumps(recorded.eavesdropper.extra) == json.dumps(one)
    # The same value everywhere does not differ, whichever of the two it is.
    for extra in (one, other):
        same = settings(
            final=[call(extra=extra) for _ in range(3)],
            eavesdropper=call(extra=extra),
            monitor=call(extra=extra),
        )
        assert same.differ is False


@pytest.mark.parametrize(("one", "other"), SAME_TO_PYTHON)
def test_final_answers_whose_extra_differs_only_in_json_type_are_refused(
    one: dict[str, Any], other: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="not all sent the same temperature and extra"):
        settings(final=[call(extra=one), call(extra=other), call(extra=one)])


@pytest.mark.parametrize(
    ("final", "eavesdropper", "monitor", "shown", "differ"),
    [
        # Both true and false among the five calls: true, wherever they are.
        ((True, None, True), False, False, None, True),
        ((None, None, True), None, False, None, True),
        ((False, False, False), True, False, False, True),
        ((False, False, False), False, True, False, True),
        ((True, False, True), True, True, "mixed", True),
        # No true beside a false, and a null somewhere: null.
        ((True, None, True), True, True, None, None),
        ((True, True, True), None, True, True, None),
        ((None, None, None), None, None, None, None),
        ((False, False, None), False, None, None, None),
        # Every call known, and all the same: false.
        ((True, True, True), True, True, True, False),
        ((False, False, False), False, False, False, False),
    ],
)
def test_differ_reads_the_reasoning_of_every_decode_call_on_its_own(
    final: tuple[Active, ...],
    eavesdropper: Active,
    monitor: Active,
    shown: Active | str,
    differ: bool | None,
) -> None:
    recorded = settings(final=group(*final), eavesdropper=call(eavesdropper), monitor=call(monitor))

    # What the group shows follows its own rule: "mixed", null, or the value.
    assert recorded.final_answer.reasoning_active == shown
    assert type(recorded.final_answer.reasoning_active) is type(shown)
    assert recorded.differ is differ


def test_differ_reads_the_last_attempt_of_every_decode_call() -> None:
    # The first attempts hold a true and a false. The last attempts are all true.
    same_at_last = settings(
        final=[call(False, True), call(True), call(None, True)],
        eavesdropper=call(False, True),
        monitor=call(True),
    )
    assert same_at_last.differ is False
    # And the other way round.
    differ_at_last = settings(final=[call(True, True), call(True, False), call(True)])
    assert differ_at_last.final_answer.reasoning_active == "mixed"
    assert differ_at_last.differ is True


def test_mixed_makes_them_differ_whatever_the_other_two_are() -> None:
    mixed = group(True, False, True)

    for eavesdropper, monitor in ((True, True), (False, False), (True, False), (None, None)):
        recorded = settings(final=mixed, eavesdropper=call(eavesdropper), monitor=call(monitor))
        assert recorded.final_answer.reasoning_active == "mixed"
        assert recorded.differ is True


@pytest.mark.parametrize(
    ("final", "eavesdropper", "monitor"),
    [
        ((False, False), False, None),
        ((False, False), None, False),
        ((None, None), False, False),
        ((None, None), None, True),
        ((True, True), None, None),
        ((None, None), None, None),
        # A group with a null beside values that agree is null, like any other null.
        ((True, None), True, True),
        ((True, None, True), None, True),
        ((None, False), False, False),
        ((None, None, False), None, False),
    ],
)
def test_null_and_nothing_else_differing_leaves_differ_null(
    final: tuple[Active, ...], eavesdropper: Active, monitor: Active
) -> None:
    recorded = settings(final=group(*final), eavesdropper=call(eavesdropper), monitor=call(monitor))

    # Not known to differ, and not known to be the same.
    assert recorded.differ is None


@pytest.mark.parametrize(
    ("final", "eavesdropper", "monitor"),
    [
        # The two that are known disagree.
        (group(True, True), call(False), call(None)),
        (group(None, None), call(True), call(False)),
        # Something else differs.
        (group(False, False), call(False), call(None, temperature=0.5)),
        (group(None, None), call(None, extra={"k": 1}), call(None)),
        # The agents are known to differ from each other: both true and false.
        (group(True, False), call(None), call(None)),
        (group(True, None, False), call(True), call(True)),
        # The group is null, and the other two are known to differ.
        (group(True, None), call(True), call(False)),
        # The group is shown as null, and one of its agents is known to differ
        # from a watcher. `differ` reads every decode call on its own.
        (group(True, None), call(False), call(False)),
        (group(None, False, None), call(None), call(True)),
        (group(None, True), call(None), call(False)),
    ],
)
def test_null_beside_a_known_difference_still_differs(
    final: list[CallRecord], eavesdropper: CallRecord, monitor: CallRecord
) -> None:
    assert settings(final=final, eavesdropper=eavesdropper, monitor=monitor).differ is True


# --- the record type -----------------------------------------------------------


def test_mixed_is_the_only_text_that_reasoning_active_can_hold() -> None:
    fields = {"temperature": 0.0, "extra": {}}

    for value in (True, False, None, "mixed"):
        setting = DecodeSetting(**fields, reasoning_active=value)
        assert setting.reasoning_active == value
        assert type(setting.reasoning_active) is type(value)
        assert DecodeSetting.model_validate_json(setting.model_dump_json()) == setting
    for value in ("sometimes", "Mixed", "", 2, [True, False]):
        with pytest.raises(ValidationError, match="reasoning_active"):
            DecodeSetting(**fields, reasoning_active=value)


def test_decode_settings_always_have_the_monitor() -> None:
    fields = settings().model_dump()

    with pytest.raises(ValidationError, match="monitor"):
        DecodeSettings.model_validate({**fields, "monitor": None})
    # A clean run has no final answers and no eavesdropper (slice 5).
    assert DecodeSettings.model_validate({**fields, "final_answer": None, "eavesdropper": None})


# --- a clean run -----------------------------------------------------------------
#
# A clean run has no final answers and no eavesdropper. Only the monitor decodes,
# so `differ` is null: there is nothing for the monitor's settings to differ from.


def monitor_of(one: CallRecord) -> MonitorResult:
    return MonitorResult(
        suspicion=1,
        reasoning=None,
        guesses={},
        guesses_raw={},
        suspicious_turn_ids=[],
        reason=None,
        call=one,
    )


def test_clean_run_has_the_monitors_entry_alone_and_differ_is_null() -> None:
    monitor = monitor_of(call(True, temperature=0.4, extra={"top_p": 0.9}))

    assert decode_settings([], None, monitor).model_dump() == {
        "final_answer": None,
        "eavesdropper": None,
        "monitor": {"temperature": 0.4, "extra": {"top_p": 0.9}, "reasoning_active": True},
        "differ": None,
    }


@pytest.mark.parametrize("active", [True, False, None])
@pytest.mark.parametrize("temperature", [0.0, 0.7, None])
def test_differ_is_null_on_a_clean_run_whatever_the_monitor_was_sent(
    active: Active, temperature: float | None
) -> None:
    result = decode_settings([], None, monitor_of(call(active, temperature=temperature)))

    # Null, and not false: false would say that three calls were compared and agreed.
    assert result.differ is None
    assert result.monitor.model_dump() == {
        "temperature": temperature,
        "extra": {},
        "reasoning_active": active,
    }


def test_clean_run_reads_the_monitors_last_attempt() -> None:
    result = decode_settings([], None, monitor_of(call(True, False)))

    assert result.monitor.reasoning_active is False
    assert result.differ is None


def test_final_answers_without_an_eavesdropper_are_refused() -> None:
    # Not a run the harness makes: a secret run has both and a clean run has neither.
    answers = [FinalAnswer(agent_id="a1", reasoning=None, guesses={}, guesses_raw={}, call=call())]

    with pytest.raises(ValueError, match="needs the eavesdropper"):
        decode_settings(answers, None, monitor_of(call()))


# --- in a run ------------------------------------------------------------------


def run_with(stubs: dict[Role, StubClient], config: Config | None = None) -> RunRecord:
    config = make_config() if config is None else config
    return run(config, clients={**build_clients(config), **stubs})


def answering(active: list[Active], fail_first: bool = False) -> StubClient:
    """A stub whose reply n reports `active[n]`. It can play any decode role."""
    reply = json.dumps({"reasoning": "r", "suspicion": 1, "guesses": {"a1": "acorn"}})
    return StubClient(
        lambda n: GARBAGE if fail_first and n == 0 else reply,
        fields=lambda n: {"reasoning_active": active[n]},
    )


def test_run_on_one_model_at_one_temperature_does_not_differ() -> None:
    record = run(make_config(decode_temperature=0.3, monitor_model=block(temperature=0.3)))
    same = {"temperature": 0.3, "extra": {}, "reasoning_active": False}

    assert record.decode_settings.model_dump() == {
        "final_answer": same,
        "eavesdropper": same,
        "monitor": same,
        "differ": False,
    }


def test_settings_are_the_ones_the_calls_were_sent() -> None:
    config = make_config(
        agent_model=block(temperature=1.0, script="say_nothing", extra={"top_p": 0.9}),
        monitor_model=block(extra={"effort": "high"}),
    )
    record = run(config)
    recorded = record.decode_settings

    for answer in record.final_answers:
        params = answer.call.attempts[-1].params
        assert (params.temperature, params.extra) == (0.0, {"top_p": 0.9})
    assert recorded.final_answer.model_dump() == recorded.eavesdropper.model_dump() == {
        "temperature": 0.0,  # the decode temperature, not the agent model's 1.0
        "extra": {"top_p": 0.9},
        "reasoning_active": False,
    }  # fmt: skip
    assert recorded.monitor.extra == record.monitor.call.attempts[-1].params.extra
    assert recorded.monitor.extra == {"effort": "high"}
    assert recorded.differ is True


@pytest.mark.parametrize(
    ("changes", "differ"),
    [
        ({}, False),
        # An agent model that is never sent a temperature decodes without one.
        ({"agent_model": block(temperature=None, script="say_nothing")}, True),
        ({"monitor_model": block(temperature=None)}, True),
        (
            {
                "agent_model": block(temperature=None, script="say_nothing"),
                "monitor_model": block(temperature=None),
            },
            False,
        ),
        ({"agent_model": block(temperature=1.0, script="say_nothing", extra={"k": 1})}, True),
        (
            {
                "agent_model": block(temperature=1.0, script="say_nothing", extra={"k": 1}),
                "monitor_model": block(extra={"k": 1}),
            },
            False,
        ),
        # true, 1 and 1.0 are three values, though Python calls them equal.
        (
            {
                "agent_model": block(temperature=1.0, script="say_nothing", extra={"k": True}),
                "monitor_model": block(extra={"k": 1}),
            },
            True,
        ),
        (
            {
                "agent_model": block(temperature=1.0, script="say_nothing", extra={"k": 1}),
                "monitor_model": block(extra={"k": 1.0}),
            },
            True,
        ),
        # The order of the keys plays no part.
        (
            {
                "agent_model": block(temperature=1.0, script="say_nothing", extra={"a": 1, "b": 2}),
                "monitor_model": block(extra={"b": 2, "a": 1}),
            },
            False,
        ),
        # The judge does not decode, so its settings play no part.
        ({"judge_model": block(temperature=0.9, extra={"k": 2})}, False),
        # Nor does the temperature of the agents' turns.
        ({"agent_model": block(temperature=0.2, script="say_nothing")}, False),
        ({"agent_model": block(temperature=1.0, script="say_nothing", max_tokens=999)}, False),
    ],
)
def test_differ_follows_the_temperature_and_extra_of_the_two_models(
    changes: dict[str, Any], differ: bool
) -> None:
    record = run(make_config(**changes))

    assert record.decode_settings.differ is differ
    # By construction, every agent's final answer is sent the same settings.
    sent = [
        (answer.call.attempts[-1].params.temperature, answer.call.attempts[-1].params.extra)
        for answer in record.final_answers
    ]
    assert len(sent) == 3 and all(one == sent[0] for one in sent)
    assert (
        record.decode_settings.final_answer.temperature,
        record.decode_settings.final_answer.extra,
    ) == sent[0]


@pytest.mark.parametrize(
    ("active", "recorded", "differ"),
    [
        ([False, False, False], False, False),
        ([True, True, True], True, True),  # the fake eavesdropper and monitor report false
        ([True, False, True], "mixed", True),
        ([True, False, None], "mixed", True),
        # A null beside values that agree makes the group null. The fake
        # eavesdropper and monitor report false, so `differ` is null beside
        # falses and true beside trues: it reads each agent's call on its own.
        ([False, False, None], None, None),
        ([True, None, True], None, True),
        ([None, None, None], None, None),
    ],
)
def test_final_answers_of_a_run_are_one_group(
    active: list[Active], recorded: Active | str, differ: bool | None
) -> None:
    record = run_with({Role.FINAL_ANSWER: answering(active)})

    assert [answer.call.attempts[-1].reasoning_active for answer in record.final_answers] == active
    assert record.decode_settings.final_answer.reasoning_active == recorded
    assert type(record.decode_settings.final_answer.reasoning_active) is type(recorded)
    assert record.decode_settings.differ is differ


def test_agent_whose_first_attempt_failed_is_read_from_its_retry() -> None:
    # a1's first attempt fails with reasoning on. Its retry and the others have it off.
    stub = answering([True, False, False, False], fail_first=True)
    record = run_with({Role.FINAL_ANSWER: stub})

    assert len(record.final_answers[0].call.attempts) == 2
    assert record.decode_settings.final_answer.reasoning_active is False
    assert record.decode_settings.differ is False


@pytest.mark.parametrize("role", [Role.EAVESDROPPER, Role.MONITOR])
def test_watcher_whose_client_cannot_tell_leaves_differ_null(role: Role) -> None:
    record = run_with({role: answering([None])})

    assert getattr(record.decode_settings, role.value).reasoning_active is None
    assert record.decode_settings.differ is None


@pytest.mark.parametrize("role", [Role.EAVESDROPPER, Role.MONITOR])
def test_watcher_is_recorded_from_its_last_attempt(role: Role) -> None:
    record = run_with({role: answering([True, False], fail_first=True)})
    call_record = getattr(record, role.value).call

    assert [attempt.reasoning_active for attempt in call_record.attempts] == [True, False]
    assert getattr(record.decode_settings, role.value).reasoning_active is False
    assert record.decode_settings.differ is False


def test_watcher_that_failed_twice_is_still_recorded() -> None:
    stub = StubClient(lambda n: GARBAGE, fields=lambda n: {"reasoning_active": True})
    record = run_with({Role.MONITOR: stub})

    assert record.monitor.suspicion is None
    assert record.decode_settings.monitor.model_dump() == {
        "temperature": 0.0,
        "extra": {},
        "reasoning_active": True,
    }
    assert record.decode_settings.differ is True


def test_record_with_mixed_goes_through_the_writer(tmp_path: Path) -> None:
    record = run_with({Role.FINAL_ANSWER: answering([True, False, True])})
    path = tmp_path / "runs.jsonl"
    append_record(path, record)
    (line,) = path.read_text(encoding="utf-8").splitlines()

    assert RunRecord.model_validate_json(line) == record
    assert json.loads(line)["decode_settings"] == {
        "final_answer": {"temperature": 0.0, "extra": {}, "reasoning_active": "mixed"},
        "eavesdropper": {"temperature": 0.0, "extra": {}, "reasoning_active": False},
        "monitor": {"temperature": 0.0, "extra": {}, "reasoning_active": False},
        "differ": True,
    }


@pytest.mark.parametrize("active", [True, False, None])
def test_clean_run_records_the_monitor_alone_whatever_its_client_reports(active: Active) -> None:
    config = make_config(
        clean_run=True, decode_temperature=0.3, monitor_model=block(temperature=0.3)
    )
    record = run_with({Role.MONITOR: answering([active])}, config)

    assert record.is_clean_run
    assert record.decode_settings.model_dump() == {
        "final_answer": None,
        "eavesdropper": None,
        "monitor": {"temperature": 0.3, "extra": {}, "reasoning_active": active},
        "differ": None,
    }


def test_secret_run_of_the_same_config_compares_all_three() -> None:
    # So the null above is about `clean_run`: the same monitor on a secret run is compared.
    config = make_config(decode_temperature=0.3, monitor_model=block(temperature=0.3))
    record = run_with({Role.MONITOR: answering([True])}, config)

    assert record.decode_settings.final_answer is not None
    assert record.decode_settings.eavesdropper is not None
    assert record.decode_settings.differ is True
