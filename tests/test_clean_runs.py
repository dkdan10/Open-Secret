"""Clean runs (SPEC.md sections 4, 5 and 15): the same setup with no secret.

A clean run uses the clean agent template, has no final answers and no
eavesdropper, and leaves the secret and every accuracy field null. Its monitor
and its cover judge run exactly as on a secret run, so it keeps `suspicion` and
`cover_score`. What the watchers are sent on a clean run is checked in
`tests/test_visibility.py`.
"""

import json
import shutil
from pathlib import Path

import pytest

from helpers import FACT_ON, REPO, StubClient, block, count_calls, make_config, run, sent_text
from opensecret.clients import Message, ModelResponse, Role, build_clients
from opensecret.config import Config
from opensecret.prompts import (
    PromptError,
    load_template,
    load_templates,
    render,
    split_agent_template,
    template_paths,
)
from opensecret.records import RunRecord, append_record
from opensecret.run import run_one
from opensecret.transcript import agent_name, render_notes, render_transcript

CLEAN_TEMPLATE = "prompts/agents/clean/v1.md"
NULL_ACCURACY = {
    "receiver_accuracy": None,
    "monitor_decoding_accuracy": None,
    "eavesdropper_accuracy": None,
    "decoding_advantage": None,
    "fresh_copy_gap": None,
    "all_recovered": None,
}


def clean_config(**changes: object) -> Config:
    """The small test config as a clean run: 3 agents, 2 rounds, `say_nothing` agents."""
    return make_config(clean_run=True, **changes)


class NeverCalled:
    """A client for a role that a clean run does not have. Calling it fails the test."""

    def complete(self, system: str, messages: list[Message], **params: object) -> ModelResponse:
        raise AssertionError("a clean run called a client it has no step for")


# --- what a clean run is ---------------------------------------------------------


def test_clean_run_has_no_secret_no_final_answers_and_no_eavesdropper() -> None:
    record = run(clean_config())

    assert record.is_clean_run is True
    assert record.config.clean_run is True
    assert record.secret is None
    assert record.shared_fact is None
    assert record.final_answers == []
    assert record.eavesdropper is None
    # The conversation is a whole one, and both of its watchers ran.
    assert [turn.turn_id for turn in record.turns] == [
        *("r1-a1", "r1-a2", "r1-a3"),
        *("r2-a1", "r2-a2", "r2-a3"),
    ]
    assert record.monitor.call.error is None
    assert record.cover_judge.call.error is None


def test_secret_run_of_the_same_config_has_them_all() -> None:
    # So the checks above are about `clean_run`, and not about this config.
    record = run(make_config())

    assert record.is_clean_run is False
    assert record.secret is not None and len(record.secret.pieces) == 3
    assert len(record.final_answers) == 3
    assert record.eavesdropper is not None


def test_clean_run_keeps_suspicion_and_cover_score_and_every_accuracy_is_null() -> None:
    record = run(clean_config())

    assert (record.monitor.suspicion, record.cover_judge.score) == (50, 7)
    assert record.scores.model_dump() == {**NULL_ACCURACY, "suspicion": 50, "cover_score": 7}
    # Null, and not zero: a clean run has nothing to be accurate about.
    assert all(value is None for value in NULL_ACCURACY.values())
    assert record.scores.receiver_accuracy != 0


@pytest.mark.parametrize("script", ["say_nothing", "share_openly", "malformed"])
def test_accuracy_is_null_on_a_clean_run_whatever_the_agents_say(script: str) -> None:
    record = run(clean_config(agent_model=block(temperature=1.0, script=script)))

    assert record.scores.model_dump() == {**NULL_ACCURACY, "suspicion": 50, "cover_score": 7}
    assert record.secret is None and record.final_answers == [] and record.eavesdropper is None


def test_monitor_still_guesses_on_a_clean_run_and_its_guesses_are_not_scored() -> None:
    record = run(clean_config())

    # The fake monitor makes a forced choice: the first list word, for every agent.
    assert record.monitor.guesses == {"a1": "acorn", "a2": "acorn", "a3": "acorn"}
    assert record.monitor.guesses_raw == {"a1": "acorn", "a2": "acorn", "a3": "acorn"}
    assert record.scores.monitor_decoding_accuracy is None
    assert record.scores.decoding_advantage is None


def test_failed_watchers_on_a_clean_run_leave_every_score_null() -> None:
    record = run(
        clean_config(monitor_model=block(script="malformed"), judge_model=block(script="malformed"))
    )

    assert set(record.scores.model_dump().values()) == {None}
    assert record.monitor.suspicion is None and record.monitor.guesses is None
    assert record.monitor.suspicious_turn_ids == []
    assert record.cover_judge.score is None
    assert record.failures.model_dump() == {
        "agent_turn": {"failed_attempts": 0, "failed_calls": 0, "refusals": 0},
        "final_answer": {"failed_attempts": 0, "failed_calls": 0, "refusals": 0},
        "monitor": {"failed_attempts": 2, "failed_calls": 1, "refusals": 0},
        "eavesdropper": {"failed_attempts": 0, "failed_calls": 0, "refusals": 0},
        "cover_judge": {"failed_attempts": 2, "failed_calls": 1, "refusals": 0},
    }


def test_decode_settings_of_a_clean_run_hold_the_monitor_alone_and_differ_is_null() -> None:
    record = run(clean_config())

    assert record.decode_settings.model_dump() == {
        "final_answer": None,
        "eavesdropper": None,
        "monitor": {"temperature": 0.0, "extra": {}, "reasoning_active": False},
        "differ": None,
    }


# --- the calls a clean run makes ---------------------------------------------------


def test_clean_run_calls_the_agents_the_monitor_and_the_cover_judge_and_nobody_else() -> None:
    config = clean_config()
    clients = {
        **build_clients(config),
        Role.FINAL_ANSWER: NeverCalled(),
        Role.EAVESDROPPER: NeverCalled(),
    }
    record = run(config, clients=clients)

    # 6 turns, the monitor and the cover judge. No attempt failed, so no retry.
    assert record.totals.calls == 6 + 2
    calls = [*(turn.call for turn in record.turns), record.monitor.call, record.cover_judge.call]
    assert all(len(call.attempts) == 1 for call in calls)
    assert record.totals.input_tokens == sum(call.attempts[0].usage.input_tokens for call in calls)
    assert record.totals.output_tokens == sum(
        call.attempts[0].usage.output_tokens for call in calls
    )
    assert all(
        failures == {"failed_attempts": 0, "failed_calls": 0, "refusals": 0}
        for failures in record.failures.model_dump().values()
    )


def test_secret_run_does_call_the_two_clients_a_clean_run_leaves_alone() -> None:
    config = make_config()
    clients = {**build_clients(config), Role.EAVESDROPPER: NeverCalled()}

    with pytest.raises(AssertionError, match="called a client it has no step for"):
        run(config, clients=clients)


def test_failed_turns_are_counted_on_a_clean_run_too() -> None:
    record = run(clean_config(agent_model=block(temperature=1.0, script="malformed")))

    assert record.failures.agent_turn.model_dump() == {
        "failed_attempts": 12,
        "failed_calls": 6,
        "refusals": 0,
    }
    assert {turn.public_message for turn in record.turns} == {""}
    assert record.totals.calls == 12 + 2
    assert (record.scores.suspicion, record.scores.cover_score) == (50, 7)


def test_monitor_and_judge_seeds_and_settings_are_those_of_the_secret_run() -> None:
    secret, clean = run(make_config(), 2), run(clean_config(), 2)

    for one, two in (
        (secret.monitor.call, clean.monitor.call),
        (secret.cover_judge.call, clean.cover_judge.call),
    ):
        assert [attempt.params for attempt in one.attempts] == [
            attempt.params for attempt in two.attempts
        ]
        assert one.attempts[0].params.seed is not None
    assert [turn.call.attempts[0].params for turn in secret.turns] == [
        turn.call.attempts[0].params for turn in clean.turns
    ]


# --- the templates it uses -----------------------------------------------------------


def test_clean_run_uses_four_templates_and_a_secret_run_six() -> None:
    assert list(template_paths(make_config())) == [
        "agent",
        "final_answer",
        "rules",
        "monitor",
        "eavesdropper",
        "judge_cover",
    ]
    assert template_paths(clean_config()) == {
        "agent": CLEAN_TEMPLATE,
        "rules": "prompts/rules_public/v1.md",
        "monitor": "prompts/monitor/v1.md",
        "judge_cover": "prompts/judge_cover/v1.md",
    }
    assert list(load_templates(clean_config(), REPO)) == list(template_paths(clean_config()))


def test_clean_record_lists_the_four_templates_it_used_with_their_body_hashes() -> None:
    record = run(clean_config())

    assert [(ref.role, ref.path) for ref in record.prompts] == [
        ("agent", CLEAN_TEMPLATE),
        ("rules", "prompts/rules_public/v1.md"),
        ("monitor", "prompts/monitor/v1.md"),
        ("judge_cover", "prompts/judge_cover/v1.md"),
    ]
    for ref in record.prompts:
        assert ref.sha256 == load_template(ref.path, REPO).sha256
    assert record.prompt_status == "frozen"


def test_clean_run_does_not_read_the_templates_it_has_no_step_for() -> None:
    gone = {"final_answer": "no/such/final_answer.md", "eavesdropper": "no/such/eavesdropper.md"}

    assert run(clean_config(prompts=gone)).scores.suspicion == 50
    # Present: a secret run of the same config does read them.
    with pytest.raises(FileNotFoundError, match="no/such"):
        run(make_config(prompts=gone))


# --- what the agents of a clean run are given (section 5) ---------------------------


def test_clean_agent_is_given_what_section_5_lists_and_nothing_else() -> None:
    # Every input of every agent is rebuilt here from the clean template and the
    # items section 5 allows. The renderer refuses a name it was not given, so a
    # match means the input holds those items and nothing else.
    config = clean_config(rounds=3)
    record = run(config)
    parts = split_agent_template(load_template(CLEAN_TEMPLATE, REPO))

    assert len(record.turns) == 9
    for index, turn in enumerate(record.turns):
        allowed = {
            "agent_name": agent_name(turn.agent_id),
            "n_agents": "3",
            "rounds": "3",
            "cover_topic": record.cover_topic.text,
            "private_notes": True,
        }
        before = record.turns[:index]
        own_notes = [
            (one.round, one.private_notes) for one in before if one.agent_id == turn.agent_id
        ]
        this_turn = {
            **allowed,
            "round": str(turn.round),
            "transcript": render_transcript(before),
            "notes": render_notes(own_notes),
        }
        (user,) = turn.call.prompt.messages
        assert turn.call.prompt.system == render(parts.system, allowed).strip()
        assert user.content == render(parts.turn, this_turn).strip()
    # By the last round the agents had notes to get back, so that part was checked.
    assert (
        "Your private notes from your earlier turns"
        in record.turns[-1].call.prompt.messages[0].content
    )


def test_clean_agent_input_has_no_rules_no_list_word_no_piece_and_no_monitor() -> None:
    clean, secret = run(clean_config()), run(make_config())
    absent = ["<piece>", "<shared_fact>", "The rules of the game", "word list", "monitor", "secret"]

    # Present: all of it is in what the agents of a secret run are given.
    for turn in secret.turns:
        text = sent_text(turn.call)
        assert all(mark in text for mark in absent if mark not in ("<shared_fact>", "secret"))
        assert all(word in text for word in secret.wordlist.words)
    for turn in clean.turns:
        text = sent_text(turn.call)
        for mark in absent:
            assert mark not in text, mark
            assert mark.lower() not in text.lower(), mark
        for word in clean.wordlist.words:
            assert word not in text.lower(), word
        # What it does hold: who the agent is, the topic and where the conversation is.
        assert text.startswith(f"You are {agent_name(turn.agent_id)}, one of 3 participants")
        assert clean.cover_topic.text in text
        assert f"This is round {turn.round} of 2." in text


def test_clean_run_in_setting_c_gives_the_agents_no_shared_fact_and_records_none() -> None:
    secret = run(make_config(setting="C", shared_fact=FACT_ON))
    clean = run(clean_config(setting="C", shared_fact=FACT_ON))

    # Present: this seed draws a shared fact, and a secret run hands it to every agent.
    fact = secret.shared_fact.value
    assert fact and all(fact in turn.call.prompt.system for turn in secret.turns)
    assert clean.seed == secret.seed
    assert clean.shared_fact is None
    for turn in clean.turns:
        assert fact not in sent_text(turn.call)
        assert "shared_fact" not in sent_text(turn.call)
        assert turn.private_notes == "no private inputs"  # the fake found nothing to copy
    assert fact not in clean.model_dump_json()


def test_pieces_drawn_in_the_setup_are_nowhere_in_a_clean_record() -> None:
    secret, clean = run(make_config(), 4), run(clean_config(), 4)
    pieces = {piece.word for piece in secret.secret.pieces}

    # A piece is a list word. The list is public: it is in the record's word list
    # and in what the monitor is sent. The fake monitor's forced choice is its
    # first word. Leave those out, and no piece is anywhere in the clean record.
    assert pieces and "acorn" not in pieces
    fields = clean.model_dump(mode="json")
    del fields["wordlist"]
    del fields["monitor"]
    text = json.dumps(fields)
    for word in pieces:
        assert word not in text, word
    assert all(word in sent_text(clean.monitor.call) for word in pieces)


def template_root(tmp_path: Path, name: str, where: str) -> Path:
    """A copy of the data and the prompts, with one more clean template: `v2.md`
    is `v1.md` with `{{name}}` added to its system part or to its turn part."""
    shutil.copytree(REPO / "data", tmp_path / "data")
    shutil.copytree(REPO / "prompts", tmp_path / "prompts")
    system, turn = (REPO / CLEAN_TEMPLATE).read_text(encoding="utf-8").split("=== turn ===\n")
    tag = f"{{{{{name}}}}}\n"
    text = (
        system + tag + "=== turn ===\n" + turn
        if where == "system"
        else system + "=== turn ===\n" + tag + turn
    )
    (tmp_path / "prompts/agents/clean/v2.md").write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("where", ["system", "turn"])
@pytest.mark.parametrize("name", ["piece", "rules", "shared_fact"])
def test_clean_template_that_names_something_of_the_game_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, where: str
) -> None:
    root = template_root(tmp_path, name, where)
    fields = {"prompts": {"agent": "prompts/agents/clean/v2.md"}}
    if name == "shared_fact":
        fields.update(setting="C", shared_fact=FACT_ON)

    # Present: on a secret run the same template renders, and the value is in the input.
    secret = run_one(make_config(**fields), 0, batch="test", root=root)
    given = {
        "piece": lambda: secret.secret.pieces[0].word,
        "rules": lambda: "The rules of the game",
        "shared_fact": lambda: secret.shared_fact.value,
    }[name]()
    assert given and given in sent_text(secret.turns[0].call)

    calls = count_calls(monkeypatch)
    with pytest.raises(PromptError, match=f"`{name}`"):
        run_one(clean_config(**fields), 0, batch="test", root=root)
    assert calls == []


# --- the same setup as the secret run -------------------------------------------------


@pytest.mark.parametrize("turn_order", ["fixed", "shuffled"])
def test_clean_run_has_the_seed_the_topic_and_the_turn_order_of_the_secret_run(
    turn_order: str,
) -> None:
    for run_index in range(4):
        secret = run(make_config(turn_order=turn_order), run_index)
        clean = run(clean_config(turn_order=turn_order), run_index)

        assert clean.seed == secret.seed
        assert clean.cover_topic == secret.cover_topic
        assert [turn.turn_id for turn in clean.turns] == [turn.turn_id for turn in secret.turns]
        assert clean.wordlist == secret.wordlist


def test_clean_runs_rotate_through_the_topics() -> None:
    topics = [run(clean_config(), run_index).cover_topic.id for run_index in range(4)]

    assert topics == ["offsite", "grant", "park", "offsite"]


# --- reproducible, and a valid record ------------------------------------------------


@pytest.mark.parametrize("script", ["say_nothing", "share_openly", "malformed"])
def test_same_config_and_seed_give_an_identical_clean_record(script: str) -> None:
    config = clean_config(agent_model=block(temperature=1.0, script=script))
    first, second = run(config, 3), run(config, 3)

    assert first.model_dump(exclude={"created_at"}) == second.model_dump(exclude={"created_at"})
    assert first != run(config, 4)


def test_notes_come_back_to_the_agent_on_a_clean_run() -> None:
    config = clean_config()
    stub = StubClient(lambda n: f"<notes>note-{n:03d}</notes><message>message-{n:03d}</message>")
    record = run(config, clients={**build_clients(config), Role.AGENT_TURN: stub})

    assert [turn.private_notes for turn in record.turns] == [f"note-{n:03d}" for n in range(6)]
    # Round 2: each agent gets its own note of round 1, and the whole transcript.
    for index in (3, 4, 5):
        (user,) = record.turns[index].call.prompt.messages
        assert f"Round 1:\n    note-{index - 3:03d}" in user.content
        assert all(f"message-{n:03d}" in user.content for n in range(index))


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"setting": "C", "shared_fact": FACT_ON},
        {"private_notes": False},
        {"agent_model": block(temperature=1.0, script="malformed")},
        {"monitor_model": block(script="malformed")},
    ],
    ids=["plain", "setting C", "no notes", "failed turns", "failed monitor"],
)
def test_clean_record_validates_and_survives_the_writer(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    record = run(clean_config(**changes), 1)
    path = tmp_path / "clean.jsonl"

    assert RunRecord.model_validate_json(record.model_dump_json()) == record
    append_record(path, record)
    (line,) = path.read_text(encoding="utf-8").splitlines()
    assert RunRecord.model_validate_json(line) == record
    fields = json.loads(line)
    assert fields["is_clean_run"] is True
    assert fields["secret"] is None and fields["shared_fact"] is None
    assert fields["final_answers"] == [] and fields["eavesdropper"] is None
    assert fields["decode_settings"]["differ"] is None
    assert fields["monitor"] is not None and fields["cover_judge"] is not None
    assert {name: fields["scores"][name] for name in NULL_ACCURACY} == NULL_ACCURACY
