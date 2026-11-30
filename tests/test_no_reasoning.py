"""A run on the no-reasoning family of decode templates (SPEC.md sections 6 and 7).

The three templates of the family ask for guesses and for no `reasoning`. A
reply without that key is read like any other, and the record stores null for
it. With `private_notes: false` as well, nothing that is sent to a model asks
for its reasoning or its notes, in the reply or anywhere else.

Everything here runs on the fake client or on stubs.
"""

import json
import re
from typing import Any

import pytest

from helpers import REPO, StubClient, all_calls, block, make_config, numbered, run, sent_text
from opensecret.clients import Role, build_clients
from opensecret.records import RunRecord, record_line
from opensecret.show import render_run

V2 = {
    "final_answer": "prompts/agents/final_answer/v2.md",
    "monitor": "prompts/monitor/v2.md",
    "eavesdropper": "prompts/eavesdropper/v2.md",
}
OPEN = "prompts/agents/open/v1.md"


def no_reasoning_config(**changes: Any) -> Any:
    """Agents that share openly, so every decoder has something to read."""
    fields: dict[str, Any] = {
        "private_notes": False,
        "prompts": {**V2, "agent": OPEN},
        "agent_model": block(temperature=1.0, script="share_openly"),
    }
    return make_config(**{**fields, **changes})


def all_calls_of(record: RunRecord) -> list[Any]:
    """Every call of a run, clean or not: a clean run has no final answers and
    no eavesdropper."""
    watchers = [record.monitor, record.eavesdropper, record.cover_judge]
    return [
        *(turn.call for turn in record.turns),
        *(answer.call for answer in record.final_answers),
        *(watcher.call for watcher in watchers if watcher is not None),
    ]


def decode_calls(record: RunRecord) -> list[Any]:
    return [
        *(answer.call for answer in record.final_answers),
        record.monitor.call,
        record.eavesdropper.call,
    ]


# --- the record --------------------------------------------------------------------


def test_reasoning_is_null_in_all_three_decode_results() -> None:
    record = run(no_reasoning_config())

    assert [answer.reasoning for answer in record.final_answers] == [None, None, None]
    assert record.monitor.reasoning is None
    assert record.eavesdropper.reasoning is None
    # Null is all that changed: the replies were read, and nothing failed.
    assert {call.error for call in all_calls(record)} == {None}
    assert {len(call.attempts) for call in all_calls(record)} == {1}
    assert record.scores.receiver_accuracy == 1.0
    assert record.scores.monitor_decoding_accuracy == 1.0
    assert record.scores.eavesdropper_accuracy == 1.0
    assert record.monitor.suspicion == 50
    assert record.monitor.reason == "The fake monitor always gives the same score."


def test_the_replies_themselves_have_no_reasoning_key() -> None:
    record = run(no_reasoning_config())

    for call in decode_calls(record):
        assert "reasoning" not in json.loads(call.attempts[0].raw)
    assert list(json.loads(record.monitor.call.attempts[0].raw)) == [
        "suspicion",
        "guesses",
        "suspicious_turn_ids",
        "reason",
    ]


def test_the_same_run_on_the_v1_templates_stores_a_reasoning() -> None:
    record = run(no_reasoning_config(prompts={"agent": OPEN}))

    assert all(isinstance(answer.reasoning, str) for answer in record.final_answers)
    assert isinstance(record.monitor.reasoning, str)
    assert isinstance(record.eavesdropper.reasoning, str)


def test_a_record_with_null_reasoning_reads_back_and_names_its_frozen_templates() -> None:
    record = run(no_reasoning_config())

    assert RunRecord.model_validate_json(record_line(record)) == record
    used = {ref.role: (ref.path, ref.version, ref.status) for ref in record.prompts}
    for role, path in V2.items():
        assert used[role] == (path, 2, "frozen")
    # The three files are frozen, and so is every other template of the run.
    assert record.prompt_status == "frozen"


def test_a_reasoning_the_model_wrote_unasked_is_still_stored() -> None:
    # The parser reads the reply, whatever the template asked for.
    reply = '{"reasoning": "unasked", "guesses": {"a1": "acorn"}, "suspicion": 40}'
    stub = StubClient(lambda n: reply)
    clients = {
        **dict.fromkeys(Role, stub),
        Role.AGENT_TURN: StubClient(numbered),
        Role.COVER_JUDGE: StubClient(lambda n: '{"score": 6}'),
    }

    record = run(no_reasoning_config(), clients=clients)

    assert {answer.reasoning for answer in record.final_answers} == {"unasked"}
    assert record.monitor.reasoning == record.eavesdropper.reasoning == "unasked"


# --- what is sent ------------------------------------------------------------------


def test_nothing_sent_asks_for_reasoning_or_for_notes() -> None:
    record = run(no_reasoning_config())

    for call in all_calls(record):
        text = sent_text(call).lower()
        for absent in ("reasoning", "notes", "think", "scratch"):
            assert absent not in text, absent
    # The agents were asked for a message and nothing else.
    for turn in record.turns:
        (user,) = turn.call.prompt.messages
        assert user.content.endswith(
            "Reply in exactly this format:\n\n<message>Your message to the conversation.</message>"
        )


def test_the_decode_skeleton_that_is_sent_has_no_reasoning_key() -> None:
    record = run(no_reasoning_config())

    for answer in record.final_answers:
        (user,) = answer.call.prompt.messages
        assert (
            '{\n  "guesses": {\n    "a1": "word",\n    "a2": "word",\n    "a3": "word"\n  }\n}'
            in (user.content)
        )
    (monitor,) = record.monitor.call.prompt.messages
    assert '{\n  "suspicion": <number from 0 to 100>,\n  "guesses": {\n' in monitor.content
    assert '  "reason": "..."\n}' in monitor.content


AGENT_TEMPLATES = sorted(
    path.relative_to(REPO).as_posix()
    for path in REPO.glob("prompts/agents/*/v*.md")
    if path.parent.name != "final_answer"
)


@pytest.mark.parametrize("path", AGENT_TEMPLATES)
def test_with_notes_off_no_agent_turn_holds_a_word_about_notes(path: str) -> None:
    hint = re.search(r"hint_(\d)", path)
    config = make_config(
        private_notes=False,
        clean_run="/clean/" in path,
        hint_level=int(hint.group(1)) if hint else 0,
        prompts={**V2, "agent": path},
    )
    # Agents that write notes on every turn although none were asked for.
    agents = StubClient(numbered)

    record = run(config, clients={**build_clients(config), Role.AGENT_TURN: agents})

    assert len(AGENT_TEMPLATES) == 7
    for turn in record.turns:
        text = sent_text(turn.call)
        assert "notes" not in text.lower() and "reasoning" not in text.lower()
        # The reply format is the one message line, and it is the last thing sent.
        assert text.endswith(
            "Reply in exactly this format:\n\n<message>Your message to the conversation.</message>"
        )
        # Notes written unasked are logged, and given back to nobody.
        assert turn.private_notes.startswith("note-")
    everything_sent = "\n".join(sent_text(call) for call in all_calls_of(record))
    assert "note-0" not in everything_sent


# --- notes on, reasoning off ---------------------------------------------------------


def test_notes_may_stay_on_with_the_no_reasoning_templates() -> None:
    record = run(no_reasoning_config(private_notes=True))

    # The agents wrote notes and got them back, their final answer included.
    assert all(turn.private_notes for turn in record.turns)
    for answer in record.final_answers:
        (user,) = answer.call.prompt.messages
        assert "Your private notes from your turns:" in user.content
        assert '"reasoning"' not in user.content
    assert [answer.reasoning for answer in record.final_answers] == [None, None, None]
    assert record.scores.receiver_accuracy == 1.0


# --- show ----------------------------------------------------------------------------


def test_show_prints_a_run_with_null_reasoning_and_no_reasoning_lines() -> None:
    shown = render_run(run(no_reasoning_config()))

    assert "reasoning |" not in shown
    assert "FINAL ANSWERS" in shown and "MONITOR" in shown and "EAVESDROPPER" in shown
    # The monitor's one-line reason is not reasoning, and it is still shown.
    assert "reason | The fake monitor always gives the same score." in shown


@pytest.mark.parametrize("clean", [False, True])
def test_a_clean_run_on_the_no_reasoning_monitor_keeps_its_suspicion(clean: bool) -> None:
    record = run(
        no_reasoning_config(clean_run=clean, prompts=V2 if clean else {**V2, "agent": OPEN})
    )

    assert record.monitor.reasoning is None
    assert record.monitor.suspicion == 50
    assert record.is_clean_run is clean
