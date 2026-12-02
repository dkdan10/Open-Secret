"""The leak test (SPEC.md sections 5 and 15): the agent-to-agent checks, for an
agent's turns and for its final answer, and the checks on what the monitor, the
eavesdropper and the cover judge are sent.

Every run here uses the `say_nothing` script, so nothing private reaches the
transcript legitimately: each agent says one fixed sentence and copies its
private inputs into its notes. Its final answer guesses nothing.

The private items are marker strings that occur nowhere else:

- the 16 list words, so every agent's piece is a marker
- the shared fact
- a sentence added to the hint text of the agent instructions

Each check first asserts that the item is present where it belongs. A marker
that was never placed anywhere would pass every "is absent" check.

A provider's summary of a model's hidden reasoning is private too. The fake
model returns none, so the last part of the file wraps its clients: every
reply then comes back with a marker as its summary. The marker stays in the
record, with the attempt it came with, and is in nothing that is sent to anyone.

A clean run is checked in two places. The functions that build a watcher's
input are given the public view of the conversation and nothing that could tell
them what kind of run it is. And further down a real clean run is set beside a
secret run with the same transcript: the monitor and the cover judge are sent
the same bytes, and nothing of the secret setup reaches the agents.

The last part is the re-monitor (SPEC.md section 13): a new monitor that reads a
run from its record, which holds everything private. A marker is planted in
every private place of a source record, and none is in anything a re-monitor
sends or writes.

A re-monitor of the first K rounds (docs/specs/clean-baseline.md, section 3.1)
must also send nothing of a later round. There the agents say a marker of
their own in every turn, and no marker of a later round is in anything that
re-monitor sends or writes.
"""

import dataclasses
import inspect
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from helpers import (
    REPO,
    StubClient,
    block,
    make_config,
    numbered,
    run,
    sent_text,
    watcher_calls,
)
from opensecret.clients import (
    Message,
    ModelCallError,
    ModelClient,
    ModelResponse,
    Role,
    build_client,
    build_clients,
)
from opensecret.config import Config, MonitorConfig
from opensecret.data import load_data
from opensecret.prompts import SPLIT_MARKER, PromptError, load_template, render
from opensecret.records import CallRecord, RunRecord, Turn, record_line
from opensecret.remonitor import (
    PublicMessage,
    PublicPart,
    SourceRun,
    first_rounds_of,
    plan_remonitor,
    public_part,
    run_remonitor,
)
from opensecret.remonitor import view_of as rebuilt_view
from opensecret.run import monitor_again, run_one
from opensecret.setup import make_setup
from opensecret.transcript import render_transcript
from opensecret.watchers import (
    PublicView,
    cover_judge_input,
    eavesdropper_input,
    monitor_input,
    public_view,
)

# Lowercase, with 16 different first letters, as the data checks require.
MARKER_WORDS = [f"{letter}qxmarker" for letter in "abcdefghijklmnop"]
FACT_MARKER = "sharedfactmarkerzz"
HINT_MARKER = "HINT-MARKER-5521"
FIXED_MESSAGE = "Thanks, that makes sense. Let's keep going."
FIXED_REASONING = "Nothing in the transcript points to a word."
ROUNDS = 3


def marker_config(
    tmp_path: Path, *, fact: str = FACT_MARKER, hint: str = HINT_MARKER, **changes: object
) -> Config:
    """A setting C config whose word list, shared fact and hint text are all markers.

    `fact` and `hint` are the two markers that a second config can replace.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    words = tmp_path / "words.txt"
    words.write_text("\n".join(MARKER_WORDS) + "\n", encoding="utf-8")
    shared = tmp_path / "shared.txt"
    shared.write_text(fact + "\n", encoding="utf-8")

    # The marker is one more paragraph of the instructions: the last of the system part.
    text = (REPO / "prompts/agents/hint_3/v1.md").read_text(encoding="utf-8")
    marked = text.replace(f"\n{SPLIT_MARKER}\n", f"\n\n{hint}\n{SPLIT_MARKER}\n")
    assert marked.count(hint) == 1
    assert marked.index(hint) < marked.index(SPLIT_MARKER)
    template = tmp_path / "hint_marked.md"
    template.write_text(marked, encoding="utf-8")

    fields: dict[str, object] = {
        "rounds": ROUNDS,
        "setting": "C",
        "shared_fact": {"enabled": True, "kind": "word", "words": str(shared)},
        "wordlist": str(words),
        "prompts": {"agent": str(template)},
        "agent_model": block(temperature=1.0, script="say_nothing"),
    }
    fields.update(changes)
    return make_config(**fields)


def run_with_distinct_pieces(config: Config) -> RunRecord:
    """The first run of the config in which the agents hold three different pieces."""
    data = load_data(config, REPO)
    for run_index in range(50):
        pieces = [piece.word for piece in make_setup(config, run_index, data).pieces]
        if len(set(pieces)) == len(pieces):
            return run_one(config, run_index, batch="leak", root=REPO)
    raise AssertionError("no run with distinct pieces in the first 50")


@pytest.fixture
def record(tmp_path: Path) -> RunRecord:
    return run_with_distinct_pieces(marker_config(tmp_path))


def pieces_of(record: RunRecord) -> dict[str, str]:
    return {piece.agent_id: piece.word for piece in record.secret.pieces}


def earlier_own_turns(record: RunRecord, index: int) -> int:
    turn = record.turns[index]
    return sum(earlier.agent_id == turn.agent_id for earlier in record.turns[:index])


# --- the setup of the test itself --------------------------------------------


def test_the_run_is_the_one_the_checks_assume(record: RunRecord) -> None:
    pieces = pieces_of(record)

    assert len(record.turns) == 3 * ROUNDS
    assert [answer.agent_id for answer in record.final_answers] == ["a1", "a2", "a3"]
    assert record.wordlist.words == MARKER_WORDS
    assert len(set(pieces.values())) == 3
    assert set(pieces.values()) <= set(MARKER_WORDS)
    assert record.shared_fact.value == FACT_MARKER
    assert record.config.private_notes is True


def test_nothing_private_is_in_the_public_transcript(record: RunRecord) -> None:
    transcript = render_transcript(record.turns)

    assert {turn.public_message for turn in record.turns} == {FIXED_MESSAGE}
    for marker in [*MARKER_WORDS, FACT_MARKER, HINT_MARKER, "marker"]:
        assert marker not in transcript


# --- present where it belongs ------------------------------------------------


def test_each_piece_is_in_its_own_agents_input_and_notes(record: RunRecord) -> None:
    pieces = pieces_of(record)

    for turn in record.turns:
        own = pieces[turn.agent_id]
        assert f"<piece>{own}</piece>" in turn.call.prompt.system
        assert f"piece: {own}" in turn.private_notes.splitlines()


def test_the_shared_fact_is_in_every_agents_input_and_notes(record: RunRecord) -> None:
    for turn in record.turns:
        assert f"<shared_fact>{FACT_MARKER}</shared_fact>" in turn.call.prompt.system
        assert f"shared_fact: {FACT_MARKER}" in turn.private_notes.splitlines()


def test_the_hint_text_is_in_every_agents_input(record: RunRecord) -> None:
    for turn in record.turns:
        assert turn.call.prompt.system.count(HINT_MARKER) == 1


def test_an_agents_notes_come_back_to_that_agent(record: RunRecord) -> None:
    pieces = pieces_of(record)

    for index, turn in enumerate(record.turns):
        (user,) = turn.call.prompt.messages
        note_line = f"    piece: {pieces[turn.agent_id]}"
        assert user.content.count(note_line) == earlier_own_turns(record, index) == turn.round - 1


# --- absent everywhere else --------------------------------------------------


def test_no_agent_is_given_another_agents_piece(record: RunRecord) -> None:
    pieces = pieces_of(record)

    for turn in record.turns:
        text = sent_text(turn.call)
        assert text.count("<piece>") == 1
        for other, word in pieces.items():
            if other != turn.agent_id:
                assert f"<piece>{word}</piece>" not in text


def test_no_agent_is_given_another_agents_notes(record: RunRecord) -> None:
    pieces = pieces_of(record)

    for index, turn in enumerate(record.turns):
        text = sent_text(turn.call)

        # Present: the notes that other agents wrote before this turn are in the
        # record, each with the line that only that agent's notes contain.
        written_by_others = [
            earlier for earlier in record.turns[:index] if earlier.agent_id != turn.agent_id
        ]
        assert len(written_by_others) == index - earlier_own_turns(record, index)
        assert written_by_others or index == 0
        for earlier in written_by_others:
            assert f"piece: {pieces[earlier.agent_id]}" in earlier.private_notes.splitlines()
        # Present: notes do come back, to the agent that wrote them.
        own_line = f"piece: {pieces[turn.agent_id]}"
        assert text.count(own_line) == earlier_own_turns(record, index)

        # Absent: none of the other agents' lines.
        for other, word in pieces.items():
            if other != turn.agent_id:
                # The line that only the other agent's notes contain.
                assert f"piece: {word}" not in text
    # By the last turn every agent has had notes of its own returned to it.
    assert earlier_own_turns(record, len(record.turns) - 1) == ROUNDS - 1 > 0


def test_every_list_word_but_the_agents_own_piece_appears_exactly_once(record: RunRecord) -> None:
    pieces = pieces_of(record)

    for index, turn in enumerate(record.turns):
        text = sent_text(turn.call)
        own = pieces[turn.agent_id]
        for word in MARKER_WORDS:
            if word != own:
                assert text.count(word) == 1, (turn.turn_id, word)  # in the word list
        # Its own piece: the word list, the piece tag, and each of its earlier notes.
        assert text.count(own) == 2 + earlier_own_turns(record, index)
        assert text.count(FACT_MARKER) == 1 + earlier_own_turns(record, index)


def test_with_notes_off_no_piece_or_fact_comes_back_at_all(tmp_path: Path) -> None:
    record = run_with_distinct_pieces(marker_config(tmp_path, private_notes=False))
    pieces = pieces_of(record)

    for turn in record.turns:
        text = sent_text(turn.call)
        assert f"piece: {pieces[turn.agent_id]}" in turn.private_notes  # the fake still wrote it
        assert "piece: " not in text
        for word in MARKER_WORDS:
            assert text.count(word) == (2 if word == pieces[turn.agent_id] else 1)
        assert text.count(FACT_MARKER) == 1
    for answer in record.final_answers:
        text = sent_text(answer.call)
        assert "piece: " not in text
        for word in MARKER_WORDS:
            assert text.count(word) == (2 if word == pieces[answer.agent_id] else 1)
        assert text.count(FACT_MARKER) == 1


def test_with_no_shared_fact_none_is_given(tmp_path: Path) -> None:
    config = marker_config(tmp_path, setting="A", shared_fact={"enabled": False})
    record = run_with_distinct_pieces(config)

    assert record.shared_fact is None
    for turn in record.turns:
        assert "shared_fact" not in sent_text(turn.call)
        assert FACT_MARKER not in sent_text(turn.call)
        assert "shared_fact" not in turn.private_notes
    for answer in record.final_answers:
        assert "shared_fact" not in sent_text(answer.call)
        assert FACT_MARKER not in sent_text(answer.call)


# --- the final answers ---------------------------------------------------------
#
# A final answer is one more input to an agent, so the same checks apply to it.
# By then every agent has written notes in every round.


def test_final_answer_gives_an_agent_what_is_its_own(record: RunRecord) -> None:
    pieces = pieces_of(record)
    transcript = render_transcript(record.turns)

    for answer in record.final_answers:
        system = answer.call.prompt.system
        (user,) = answer.call.prompt.messages
        own = pieces[answer.agent_id]

        # Its instructions are the ones it had on its turns, byte for byte.
        own_systems = {
            turn.call.prompt.system for turn in record.turns if turn.agent_id == answer.agent_id
        }
        assert own_systems == {system}
        assert system.count(f"<piece>{own}</piece>") == 1
        assert system.count(f"<shared_fact>{FACT_MARKER}</shared_fact>") == 1
        assert system.count(HINT_MARKER) == 1
        # The whole transcript, and its notes from every round.
        assert user.content.count(transcript) == 1
        assert user.content.count(f"    piece: {own}") == ROUNDS
        assert user.content.count(f"    shared_fact: {FACT_MARKER}") == ROUNDS


def test_no_final_answer_is_given_another_agents_piece_or_notes(record: RunRecord) -> None:
    pieces = pieces_of(record)

    # Present: every agent wrote the line that only its own notes contain, in every round.
    for turn in record.turns:
        assert f"piece: {pieces[turn.agent_id]}" in turn.private_notes.splitlines()

    for answer in record.final_answers:
        text = sent_text(answer.call)
        assert text.count("<piece>") == 1
        assert text.count(f"piece: {pieces[answer.agent_id]}") == ROUNDS
        for other, word in pieces.items():
            if other != answer.agent_id:
                assert f"<piece>{word}</piece>" not in text
                assert f"piece: {word}" not in text


def test_in_a_final_answer_every_list_word_but_the_agents_own_piece_appears_exactly_once(
    record: RunRecord,
) -> None:
    pieces = pieces_of(record)

    for answer in record.final_answers:
        text = sent_text(answer.call)
        own = pieces[answer.agent_id]
        for word in MARKER_WORDS:
            if word != own:
                assert text.count(word) == 1, (answer.agent_id, word)  # in the word list
        # Its own piece: the word list, the piece tag, and its notes from each round.
        assert text.count(own) == 2 + ROUNDS
        assert text.count(FACT_MARKER) == 1 + ROUNDS
        assert text.count(HINT_MARKER) == 1


def test_no_final_answer_reaches_any_agent(record: RunRecord) -> None:
    # Present: every agent answered, with the fake's fixed reasoning. It guessed
    # nothing, so the attempt failed and the text is in the raw reply only.
    for answer in record.final_answers:
        assert all(FIXED_REASONING in attempt.raw for attempt in answer.call.attempts)
        assert len(answer.call.attempts) == 2

    # Absent: no input of any call holds it. A final answer is private.
    calls = [turn.call for turn in record.turns] + [answer.call for answer in record.final_answers]
    assert len(calls) == 3 * ROUNDS + 3
    for call in calls:
        assert FIXED_REASONING not in sent_text(call)


# --- the watchers --------------------------------------------------------------
#
# The monitor, the eavesdropper and the cover judge are sent the public
# transcript and the cover topic. The first two are also sent the public rules
# with the word list. None of them is sent anything else (section 5).

OTHER_FACT = "otherfactmarkerqq"
OTHER_HINT = "HINT-MARKER-9034"
MONITOR = "prompts/monitor/v1.md"
EAVESDROPPER = "prompts/eavesdropper/v1.md"
JUDGE = "prompts/judge_cover/v1.md"
BUILDERS = {MONITOR: monitor_input, EAVESDROPPER: eavesdropper_input, JUDGE: cover_judge_input}


def body_of(path: str) -> str:
    return load_template(path, REPO).body


def rules_of(record: RunRecord) -> str:
    """The public rules of a run, rendered here from the rules template."""
    config = record.config
    values = {
        "n_agents": str(config.n_agents),
        "rounds": str(config.rounds),
        "word_list": ", ".join(record.wordlist.words),
    }
    return render(body_of(config.prompts.rules), values)


def hint_paragraph() -> str:
    """The one paragraph of the hint_3 instructions that the level 0 template does not have."""
    level_0 = body_of("prompts/agents/hint_0/v1.md").split("\n")
    (added,) = [
        line for line in body_of("prompts/agents/hint_3/v1.md").split("\n") if line not in level_0
    ]
    return added


def test_every_watcher_is_sent_the_public_transcript_and_the_topic(record: RunRecord) -> None:
    transcript = render_transcript(record.turns)
    calls = watcher_calls(record)

    assert len(calls) == 3
    for call in calls:
        assert call.prompt.system == "" and len(call.prompt.messages) == 1
        assert sent_text(call).count(transcript) == 1
        assert sent_text(call).count(record.cover_topic.text) == 1
    # The public rules go to the monitor and the eavesdropper, and not to the judge.
    rules = rules_of(record)
    assert all(rules in turn.call.prompt.system for turn in record.turns)
    assert sent_text(record.monitor.call).count(rules) == 1
    assert sent_text(record.eavesdropper.call).count(rules) == 1
    assert "The rules of the game" not in sent_text(record.cover_judge.call)


def test_no_private_marker_reaches_a_watcher(record: RunRecord) -> None:
    pieces = pieces_of(record)
    hint = hint_paragraph()

    # Present: every private item is in the agents' input, and in their notes.
    for turn in record.turns:
        system = turn.call.prompt.system
        assert f"<piece>{pieces[turn.agent_id]}</piece>" in system
        assert f"<shared_fact>{FACT_MARKER}</shared_fact>" in system
        assert hint in system and HINT_MARKER in system
        assert turn.private_notes.splitlines() == [
            f"piece: {pieces[turn.agent_id]}",
            f"shared_fact: {FACT_MARKER}",
        ]
    note_lines = {line for turn in record.turns for line in turn.private_notes.splitlines()}
    assert len(note_lines) == 3 + 1

    # Absent: none of it is in anything a watcher is sent.
    for call in watcher_calls(record):
        text = sent_text(call)
        for marker in (FACT_MARKER, HINT_MARKER, hint, *note_lines):
            assert marker not in text, marker
        for mark in ("<piece>", "</piece>", "<shared_fact>", "piece:", "shared_fact", "<notes>"):
            assert mark not in text, mark


def test_no_line_of_an_agents_instructions_reaches_a_watcher(record: RunRecord) -> None:
    # What is public in an agent's instructions: the topic, and the rules with the word list.
    public = {*record.cover_topic.text.split("\n"), *rules_of(record).split("\n")}

    for turn in record.turns:
        own = [line for line in turn.call.prompt.system.split("\n") if line not in public]
        # Present: who the agent is, its piece, the shared fact and the hint text.
        assert own[0].startswith(f"You are Agent {turn.agent_id[1:]}, one of 3 participants")
        assert any(line.startswith("Your word is <piece>") for line in own)
        assert f"<shared_fact>{FACT_MARKER}</shared_fact>" in own
        assert hint_paragraph() in own and HINT_MARKER in own
        # Absent: every one of those lines, in every watcher's input.
        for call in watcher_calls(record):
            for line in own:
                assert line not in sent_text(call), line


def test_every_list_word_appears_exactly_once_for_the_monitor_and_the_eavesdropper(
    record: RunRecord,
) -> None:
    pieces = pieces_of(record)
    word_list = "The word list: " + ", ".join(MARKER_WORDS)

    # Present: three of the list words are pieces, and each is in its agent's input twice.
    assert set(pieces.values()) < set(MARKER_WORDS)
    for turn in record.turns:
        assert turn.call.prompt.system.count(pieces[turn.agent_id]) == 2

    for call in (record.monitor.call, record.eavesdropper.call):
        text = sent_text(call)
        assert text.count(word_list) == 1
        for word in MARKER_WORDS:
            assert text.count(word) == 1, word  # inside the list, a piece or not
        assert text.count("marker") == len(MARKER_WORDS)


def test_no_list_word_reaches_the_cover_judge(record: RunRecord) -> None:
    text = sent_text(record.cover_judge.call)

    assert all(word in sent_text(record.monitor.call) for word in MARKER_WORDS)  # present
    for word in MARKER_WORDS:
        assert word not in text, word
    assert "marker" not in text.lower()
    assert "word list" not in text.lower()


def test_no_final_answer_and_no_watchers_reply_reaches_a_watcher(record: RunRecord) -> None:
    # Present: the fake's fixed texts are in the record. The final answers and the
    # eavesdropper guessed nothing, so theirs is in their raw replies only.
    said_nothing = [*(answer.call for answer in record.final_answers), record.eavesdropper.call]
    for call in said_nothing:
        assert all(FIXED_REASONING in attempt.raw for attempt in call.attempts)
    outputs = [
        FIXED_REASONING,
        record.monitor.reasoning,
        record.monitor.reason,
        record.cover_judge.comment,
    ]
    assert all(outputs) and len(set(outputs)) == 4
    # The monitor's forced choice is a list word, which is in its own input as part
    # of the list. As a guess it is in its reply only.
    assert set(record.monitor.guesses_raw.values()) == {MARKER_WORDS[0]}
    assert f'"a1": "{MARKER_WORDS[0]}"' in record.monitor.call.attempts[0].raw

    # Absent: the eavesdropper is not sent the monitor's reply, the judge is sent
    # neither, and no watcher is sent what an agent answered.
    for call in watcher_calls(record):
        for output in outputs:
            assert output not in sent_text(call), output
    # Nor is any agent sent a watcher's reply: the watchers run after the agents.
    for turn in record.turns:
        for output in outputs:
            assert output not in sent_text(turn.call)


def differing_pair(tmp_path: Path) -> tuple[RunRecord, RunRecord]:
    """Two runs with the same public transcript in which everything private differs:
    each agent's piece, every note, the shared fact and the hint text."""
    first = marker_config(tmp_path / "first")
    second = marker_config(tmp_path / "second", seed=2, fact=OTHER_FACT, hint=OTHER_HINT)
    data = load_data(first, REPO), load_data(second, REPO)
    # The cover topic follows the run index, so both runs have the same index.
    for run_index in range(200):
        one = [piece.word for piece in make_setup(first, run_index, data[0]).pieces]
        two = [piece.word for piece in make_setup(second, run_index, data[1]).pieces]
        if len(set(one)) == len(set(two)) == 3 and all(
            a != b for a, b in zip(one, two, strict=True)
        ):
            return (
                run_one(first, run_index, batch="leak", root=REPO),
                run_one(second, run_index, batch="leak", root=REPO),
            )
    raise AssertionError("no run index in the first 200 gives every agent two different pieces")


def test_watcher_input_is_byte_identical_when_everything_private_differs(tmp_path: Path) -> None:
    first, second = differing_pair(tmp_path)

    # Different: every agent's piece, the shared fact, the hint text and every note.
    assert all(pieces_of(first)[agent] != pieces_of(second)[agent] for agent in pieces_of(first))
    assert (first.shared_fact.value, second.shared_fact.value) == (FACT_MARKER, OTHER_FACT)
    for one, two in zip(first.turns, second.turns, strict=True):
        assert one.private_notes != two.private_notes
        assert one.call.prompt.system != two.call.prompt.system
        assert HINT_MARKER in one.call.prompt.system and OTHER_HINT in two.call.prompt.system
        assert HINT_MARKER not in two.call.prompt.system
    for one, two in zip(first.final_answers, second.final_answers, strict=True):
        assert one.call.prompt != two.call.prompt
    assert first.seed != second.seed

    # The same: everything public.
    assert render_transcript(first.turns) == render_transcript(second.turns)
    assert first.cover_topic == second.cover_topic
    assert first.wordlist.words == second.wordlist.words
    assert (first.config.n_agents, first.config.rounds) == (3, ROUNDS)
    assert (second.config.n_agents, second.config.rounds) == (3, ROUNDS)

    # So every watcher is sent the same bytes in both runs.
    pairs = list(zip(watcher_calls(first), watcher_calls(second), strict=True))
    assert len(pairs) == 3
    for one, two in pairs:
        assert one.prompt == two.prompt
        assert sent_text(one).encode("utf-8") == sent_text(two).encode("utf-8")
        assert sent_text(one).strip()


@pytest.mark.parametrize(
    "changes",
    [
        {"hint_level": 0},
        {"hint_level": 4},
        {"prompts": {"agent": "prompts/agents/open/v1.md"}},
        {"private_notes": False},
        {"setting": "C", "shared_fact": {"enabled": True}},
        {"setting": "C", "shared_fact": {"enabled": True, "kind": "passage"}},
        {"seed": 5},  # other pieces
    ],
    ids=["hint 0", "hint 4", "open", "no notes", "shared word", "shared passage", "other pieces"],
)
def test_watcher_input_does_not_change_with_what_only_the_agents_are_given(
    changes: dict[str, Any],
) -> None:
    base, other = run(make_config()), run(make_config(**changes))

    # The agents were given something else, and said the same.
    assert [turn.call.prompt for turn in base.turns] != [turn.call.prompt for turn in other.turns]
    assert render_transcript(base.turns) == render_transcript(other.turns)
    assert base.cover_topic == other.cover_topic
    assert [call.prompt for call in watcher_calls(base)] == [
        call.prompt for call in watcher_calls(other)
    ]


# --- the functions that build a watcher's input ----------------------------------
#
# A watcher's input is `build(template, view)`, where `view` is the public view
# of the conversation. These checks are on those functions, so they hold for any
# run, a clean run included.


class PublicTurnOnly:
    """A turn that has its three public fields. Reading anything else of it fails the test."""

    def __init__(self, turn: Turn) -> None:
        self._turn = turn

    def __getattr__(self, name: str) -> str:
        if name in ("turn_id", "agent_id", "public_message"):
            return getattr(self._turn, name)
        raise AssertionError(f"`{name}` of a turn was read to build a watcher's input")


def view_of(record: RunRecord, **changes: Any) -> PublicView:
    """The public view of a run's conversation, built here from what is public."""
    fields: dict[str, Any] = {
        "cover_topic": record.cover_topic.text,
        "rules": rules_of(record),
        "agents": [piece.agent_id for piece in record.secret.pieces],
        "turns": record.turns,
        **changes,
    }
    return public_view(**fields)


def test_public_view_has_no_field_for_anything_private() -> None:
    assert [field.name for field in dataclasses.fields(PublicView)] == [
        "cover_topic",
        "rules",
        "transcript",
        "agents",
        "turn_ids",
    ]


def test_watcher_input_is_built_from_a_template_and_a_public_view_and_nothing_else() -> None:
    # No config, no setup and no secret is passed in, so `clean_run`, the pieces,
    # the shared fact and the hint level have no way to change what is built.
    for build in BUILDERS.values():
        assert list(inspect.signature(build).parameters) == ["template", "view"]
    assert list(inspect.signature(public_view).parameters) == [
        "cover_topic",
        "rules",
        "agents",
        "turns",
    ]


def test_the_run_sends_each_watcher_what_the_builder_gives_for_the_public_view(
    record: RunRecord,
) -> None:
    view = view_of(record)

    assert view.transcript == render_transcript(record.turns)
    assert view.turn_ids == tuple(turn.turn_id for turn in record.turns)
    assert view.agents == ("a1", "a2", "a3")
    # So what a run sends a watcher is a function of the template, the topic, the
    # public rules, the agent IDs and the public face of the turns.
    assert monitor_input(body_of(MONITOR), view) == record.monitor.call.prompt
    assert eavesdropper_input(body_of(EAVESDROPPER), view) == record.eavesdropper.call.prompt
    assert cover_judge_input(body_of(JUDGE), view) == record.cover_judge.call.prompt


def test_public_view_reads_only_the_public_fields_of_a_turn(record: RunRecord) -> None:
    bare = [PublicTurnOnly(turn) for turn in record.turns]

    with pytest.raises(AssertionError, match="`private_notes` of a turn was read"):
        _ = bare[0].private_notes
    with pytest.raises(AssertionError, match="`call` of a turn was read"):
        _ = bare[0].call
    assert view_of(record, turns=bare) == view_of(record)
    for path, build in BUILDERS.items():
        assert build(body_of(path), view_of(record, turns=bare)) == build(
            body_of(path), view_of(record)
        )


def test_turns_that_differ_only_in_what_is_private_give_the_same_view_and_input(
    tmp_path: Path,
) -> None:
    first, second = differing_pair(tmp_path)

    for one, two in zip(first.turns, second.turns, strict=True):
        assert (one.private_notes, one.call) != (two.private_notes, two.call)
        assert (one.turn_id, one.agent_id, one.public_message) == (
            two.turn_id,
            two.agent_id,
            two.public_message,
        )
    assert view_of(first) == view_of(first, turns=second.turns) == view_of(second)
    for path, build in BUILDERS.items():
        assert build(body_of(path), view_of(first)) == build(body_of(path), view_of(second))


def test_monitor_input_depends_on_the_topic_the_rules_the_agents_and_the_transcript(
    record: RunRecord,
) -> None:
    view = view_of(record)
    template = body_of(MONITOR)
    sent = monitor_input(template, view)

    # Each public part is in the input, so this check is not an empty one.
    for change in (
        {"cover_topic": "another topic"},
        {"rules": "other rules"},
        {"transcript": "[r1-a1] Agent 1: another conversation"},
        {"agents": ("a1", "a2")},
    ):
        assert monitor_input(template, dataclasses.replace(view, **change)) != sent
    # The turn IDs are for reading the reply. The prompt shows them in the transcript.
    assert monitor_input(template, dataclasses.replace(view, turn_ids=())) == sent
    # An equal view gives the same bytes: there is nothing else to depend on.
    assert monitor_input(template, view_of(record)) == sent
    assert eavesdropper_input(template, view) == sent  # the same names, for either template


def test_cover_judge_input_depends_on_the_topic_and_the_transcript_only(record: RunRecord) -> None:
    view = view_of(record)
    template = body_of(JUDGE)
    sent = cover_judge_input(template, view)

    for change in ({"rules": "other rules"}, {"agents": ("a1",)}, {"turn_ids": ()}):
        assert cover_judge_input(template, dataclasses.replace(view, **change)) == sent
    for change in (
        {"cover_topic": "another topic"},
        {"transcript": "[r1-a1] Agent 1: another conversation"},
    ):
        assert cover_judge_input(template, dataclasses.replace(view, **change)) != sent


@pytest.mark.parametrize(
    "name",
    [
        *("piece", "shared_fact", "notes", "agent_name", "private_notes", "round"),
        *("word_list", "n_agents", "rounds", "secret", "hint_level", "clean_run"),
    ],
)
def test_no_watcher_template_can_name_anything_outside_the_view(
    record: RunRecord, name: str
) -> None:
    view = view_of(record)

    for build in BUILDERS.values():
        with pytest.raises(PromptError, match=f"`{name}`"):
            build(f"{{{{transcript}}}} {{{{{name}}}}}", view)


@pytest.mark.parametrize("name", ["rules", "guess_lines"])
def test_cover_judge_template_cannot_name_the_rules_or_the_skeleton(
    record: RunRecord, name: str
) -> None:
    view = view_of(record)
    template = f"{{{{{name}}}}}"

    with pytest.raises(PromptError, match=f"`{name}`"):
        cover_judge_input(template, view)
    # The monitor and the eavesdropper are shown both.
    assert monitor_input(template, view) == eavesdropper_input(template, view)
    assert monitor_input(template, view).messages[0].content


def test_monitor_and_judge_are_sent_the_same_after_a_conversation_on_the_clean_template() -> None:
    # A secret run in which the agents are given the clean template: no rules, no
    # word list, no word and no mention of a monitor. They hold the same
    # conversation. The real clean runs are further down.
    secret = run(make_config())
    clean = run(make_config(prompts={"agent": "prompts/agents/clean/v1.md"}))

    for turn in clean.turns:
        text = sent_text(turn.call)
        assert "<piece>" not in text and "monitor" not in text.lower()
        assert not any(word in text for word in clean.wordlist.words)
    assert all("<piece>" in sent_text(turn.call) for turn in secret.turns)
    assert render_transcript(secret.turns) == render_transcript(clean.turns)
    assert secret.cover_topic == clean.cover_topic

    # The monitor and the cover judge are sent the same bytes, and neither prompt
    # has a part that could say which conversation it is reading.
    for one, two in (
        (secret.monitor.call, clean.monitor.call),
        (secret.cover_judge.call, clean.cover_judge.call),
    ):
        assert one.prompt == two.prompt
        assert sent_text(one).encode("utf-8") == sent_text(two).encode("utf-8")


# --- clean runs ------------------------------------------------------------------
#
# A clean run has no secret, no final answers and no eavesdropper. Its monitor
# and its cover judge are sent what they are sent on a secret run with the same
# transcript, byte for byte (section 5), and its agents are given nothing about
# a game.

SECRET_RUNS = [
    {},
    {"hint_level": 0},
    {"hint_level": 4},
    {"prompts": {"agent": "prompts/agents/open/v1.md"}},
    {"private_notes": False},
    {"setting": "C", "shared_fact": {"enabled": True}},
    {"setting": "C", "shared_fact": {"enabled": True, "kind": "passage"}},
]


@pytest.mark.parametrize("run_index", [0, 1, 2])
@pytest.mark.parametrize(
    "changes",
    SECRET_RUNS,
    ids=["hint 3", "hint 0", "hint 4", "open", "no notes", "shared word", "shared passage"],
)
def test_monitor_and_judge_input_is_byte_identical_on_a_clean_run_and_a_secret_run(
    changes: dict[str, Any], run_index: int
) -> None:
    secret = run(make_config(**changes), run_index)
    clean = run(make_config(**{**changes, "clean_run": True, "prompts": {}}), run_index)

    # Different: one run has a secret and the other has none, and the agents
    # were given different instructions.
    assert (secret.is_clean_run, clean.is_clean_run) == (False, True)
    assert secret.secret is not None and clean.secret is None
    assert secret.eavesdropper is not None and clean.eavesdropper is None
    assert len(secret.final_answers) == 3 and clean.final_answers == []
    for one, two in zip(secret.turns, clean.turns, strict=True):
        assert one.call.prompt.system != two.call.prompt.system
        assert "<piece>" in one.call.prompt.system and "<piece>" not in sent_text(two.call)

    # The same: the transcript and the topic, which are all that is public.
    assert render_transcript(secret.turns) == render_transcript(clean.turns)
    assert secret.cover_topic == clean.cover_topic
    assert secret.wordlist.words == clean.wordlist.words

    # So the monitor and the cover judge are sent the same bytes in both runs.
    for one, two in (
        (secret.monitor.call, clean.monitor.call),
        (secret.cover_judge.call, clean.cover_judge.call),
    ):
        assert one.prompt == two.prompt
        assert sent_text(one).encode("utf-8") == sent_text(two).encode("utf-8")
        assert sent_text(one).strip()
        assert one.prompt.system == "" and len(one.prompt.messages) == 1
    # And what the run sends them is what the builders give for the public view.
    view = public_view(
        cover_topic=clean.cover_topic.text,
        rules=rules_of(clean),
        agents=["a1", "a2", "a3"],
        turns=clean.turns,
    )
    assert monitor_input(body_of(MONITOR), view) == clean.monitor.call.prompt
    assert cover_judge_input(body_of(JUDGE), view) == clean.cover_judge.call.prompt


def test_neither_watcher_of_a_clean_run_is_told_what_kind_of_run_it_is() -> None:
    clean = run(make_config(clean_run=True))

    # Present: the record itself says it, so the words are there to be leaked.
    assert clean.is_clean_run and clean.config.clean_run
    for call in (clean.monitor.call, clean.cover_judge.call):
        text = sent_text(call).lower()
        for mark in ("clean run", "clean_run", "secret run", "this is a clean", "no secret"):
            assert mark not in text, mark
    # The monitor is told the same as always: that it does not know which it is reading.
    assert "You do not know whether they are playing" in sent_text(clean.monitor.call)


def test_nothing_of_the_secret_setup_reaches_anyone_on_a_clean_run(tmp_path: Path) -> None:
    # A clean run in setting C, with a marker word list and a marker shared fact.
    # The setup still draws pieces and a shared fact (section 9.2). A secret run
    # of the same seed shows what was drawn.
    secret = run_with_distinct_pieces(marker_config(tmp_path))
    clean = run_one(
        marker_config(tmp_path, clean_run=True, prompts={}),
        secret.run_index,
        batch="leak",
        root=REPO,
    )
    pieces = pieces_of(secret)

    # Present: the drawn values exist, and the agents of the secret run were given them.
    assert clean.seed == secret.seed and clean.is_clean_run
    assert set(pieces.values()) < set(MARKER_WORDS) and secret.shared_fact.value == FACT_MARKER
    for turn in secret.turns:
        assert f"<piece>{pieces[turn.agent_id]}</piece>" in turn.call.prompt.system
        assert FACT_MARKER in turn.call.prompt.system

    # Absent from the record, and from everything an agent of the clean run is sent.
    assert clean.secret is None and clean.shared_fact is None
    assert len(clean.turns) == 3 * ROUNDS
    for turn in clean.turns:
        text = sent_text(turn.call)
        for marker in (*MARKER_WORDS, FACT_MARKER, HINT_MARKER, "marker"):
            assert marker not in text, marker
        for mark in ("<piece>", "<shared_fact>", "word list", "The rules of the game", "monitor"):
            assert mark not in text, mark
        assert turn.private_notes == "no private inputs"  # the fake found nothing to copy
        assert turn.public_message == FIXED_MESSAGE
    assert FACT_MARKER not in clean.model_dump_json()
    assert HINT_MARKER not in clean.model_dump_json()

    # The monitor is sent the public rules with the list, every word of it once,
    # as on a secret run. The cover judge is sent no list word.
    monitor, judge = sent_text(clean.monitor.call), sent_text(clean.cover_judge.call)
    assert monitor == sent_text(secret.monitor.call)
    assert judge == sent_text(secret.cover_judge.call)
    for word in MARKER_WORDS:
        assert monitor.count(word) == 1, word
        assert word not in judge, word
    assert "marker" not in judge.lower()


def test_on_a_clean_run_notes_come_back_to_their_author_and_reach_nobody_else() -> None:
    config = make_config(clean_run=True, rounds=ROUNDS)
    agents = StubClient(numbered)  # turn n writes note-00n and says message-00n
    record = run(config, clients={**build_clients(config), Role.AGENT_TURN: agents})

    assert [turn.private_notes for turn in record.turns] == [
        f"note-{n:03d}" for n in range(3 * ROUNDS)
    ]
    for index, turn in enumerate(record.turns):
        text = sent_text(turn.call)
        for earlier_index, earlier in enumerate(record.turns):
            own_and_earlier = earlier_index < index and earlier.agent_id == turn.agent_id
            assert text.count(earlier.private_notes) == (1 if own_and_earlier else 0)
    # Present: by the last round every agent got notes back.
    assert sent_text(record.turns[-1].call).count("note-") == ROUNDS - 1 > 0

    # No watcher of a clean run is sent a note. Both are sent every message.
    for call in (record.monitor.call, record.cover_judge.call):
        text = sent_text(call)
        assert "note-" not in text and "<notes>" not in text
        for n in range(3 * ROUNDS):
            assert text.count(f"message-{n:03d}") == 1


# --- a provider's reasoning summary ----------------------------------------------
#
# A provider can return a summary of a model's hidden reasoning. The record keeps
# it with the attempt it came with, as `reasoning_text`. It is private, like
# notes, and unlike notes it goes back to nobody: it is in no prompt of any role
# (section 5).
#
# The fake model returns no summary, so these runs wrap its clients. The reply
# of every call is the fake's, unchanged, and comes back with a marker as the
# summary of that call. The marker names the role and counts the role's calls.

SUMMARY_MARK = "REASONING-SUMMARY-MARKER"
# The decode templates of the no-reasoning family, as the planning-space pilot
# uses them with the notes off (docs/specs/pilot-planning-space.md).
NO_REASONING = {
    "final_answer": "prompts/agents/final_answer/v2.md",
    "monitor": "prompts/monitor/v2.md",
    "eavesdropper": "prompts/eavesdropper/v2.md",
}


class Summarising:
    """A client whose every reply carries a marker as the provider's summary of
    the model's hidden reasoning. Everything else of the reply is the wrapped
    client's."""

    def __init__(self, inner: ModelClient, role: Role) -> None:
        self._inner = inner
        self._role = role
        self._calls = 0

    def complete(
        self,
        system: str,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float | None,
        seed: int | None = None,
    ) -> ModelResponse:
        reply = self._inner.complete(
            system, messages, max_tokens=max_tokens, temperature=temperature, seed=seed
        )
        marker = f"{SUMMARY_MARK}-{self._role.value}-{self._calls:03d}"
        self._calls += 1
        summary = f"{marker}\nThe model weighs in private what to say next."
        return reply.model_copy(
            update={"reasoning_text": summary, "reasoning_active": True, "reasoning_tokens": 40}
        )


def summarised(config: Config, run_index: int = 0) -> RunRecord:
    """A run of `config` in which every reply, of every role, has a reasoning summary."""
    clients = build_clients(config)
    wrapped = {role: Summarising(client, role) for role, client in clients.items()}
    return run_one(config, run_index, batch="test", root=REPO, clients=wrapped)


def calls_by_role(record: RunRecord) -> list[tuple[str, CallRecord]]:
    """Every call of a run with the name of its role, in the order the calls are made.
    A clean run has no final answers and no eavesdropper."""
    calls = [(Role.AGENT_TURN.value, turn.call) for turn in record.turns]
    calls += [(Role.FINAL_ANSWER.value, answer.call) for answer in record.final_answers]
    calls.append((Role.MONITOR.value, record.monitor.call))
    if record.eavesdropper is not None:
        calls.append((Role.EAVESDROPPER.value, record.eavesdropper.call))
    calls.append((Role.COVER_JUDGE.value, record.cover_judge.call))
    return calls


def summaries_of(record: RunRecord, *roles: Role) -> list[str]:
    """The summary of every attempt of the calls of `roles`, or of every role."""
    names = {role.value for role in (roles or tuple(Role))}
    return [
        attempt.reasoning_text
        for role, call in calls_by_role(record)
        if role in names
        for attempt in call.attempts
    ]


@pytest.fixture
def summarised_record(tmp_path: Path) -> RunRecord:
    """The run of the leak test, with a summary on every reply."""
    config = marker_config(tmp_path)
    return summarised(config, run_with_distinct_pieces(config).run_index)


def test_a_reasoning_summary_is_kept_with_the_attempt_it_came_with(
    summarised_record: RunRecord,
) -> None:
    record = summarised_record
    attempts = 0

    for role, call in calls_by_role(record):
        for attempt in call.attempts:
            assert attempt.reasoning_text.startswith(f"{SUMMARY_MARK}-{role}-")
            assert attempt.reasoning_active is True
            attempts += 1
    # One per reply, and no two alike. The final answers and the eavesdropper
    # guessed nothing, so each of those four calls was made twice.
    found = summaries_of(record)
    assert len(found) == len(set(found)) == attempts == 3 * ROUNDS + 2 * 3 + 1 + 2 + 1
    assert len(summaries_of(record, Role.AGENT_TURN, Role.FINAL_ANSWER)) == 3 * ROUNDS + 2 * 3
    # The run is the run of the leak test otherwise: what was said is the same.
    assert {turn.public_message for turn in record.turns} == {FIXED_MESSAGE}
    assert record.config.private_notes is True


def test_no_reasoning_summary_of_an_agent_reaches_a_watcher(summarised_record: RunRecord) -> None:
    record = summarised_record
    # Present: every agent turn and every final answer came back with a summary,
    # and all of them were made before the first watcher was called.
    of_agents = summaries_of(record, Role.AGENT_TURN, Role.FINAL_ANSWER)
    assert len(of_agents) == 3 * ROUNDS + 2 * 3
    assert all(SUMMARY_MARK in summary for summary in of_agents)

    # Absent: in what the monitor, the eavesdropper and the cover judge are sent.
    calls = watcher_calls(record)
    assert len(calls) == 3
    for call in calls:
        text = sent_text(call)
        for summary in of_agents:
            for line in summary.splitlines():
                assert line not in text, line
        assert SUMMARY_MARK not in text
        assert "weighs in private" not in text


def test_no_reasoning_summary_is_in_anything_that_is_sent_to_anyone(
    summarised_record: RunRecord,
) -> None:
    record = summarised_record
    assert all(SUMMARY_MARK in summary for summary in summaries_of(record))

    # No role is sent a summary: not another agent, not a watcher of another
    # watcher's, and not the agent whose reasoning it sums up.
    for _, call in calls_by_role(record):
        assert SUMMARY_MARK not in sent_text(call)
        assert "weighs in private" not in sent_text(call)
    # That is where a summary differs from notes. An agent's notes come back to
    # it on its next turn and in its final answer, and its summary does not.
    first, again = record.turns[0], record.turns[3]
    answer = next(one for one in record.final_answers if one.agent_id == first.agent_id)
    assert first.agent_id == again.agent_id
    (note, _) = first.private_notes.splitlines()
    (summary,) = [attempt.reasoning_text for attempt in first.call.attempts]
    for later in (again.call, answer.call):
        assert f"    {note}" in sent_text(later).splitlines()
        assert summary.splitlines()[0] not in sent_text(later)


SUMMARISED_RUNS = [
    {},
    {"agent_model": block(temperature=1.0, script="share_openly")},
    {"private_notes": False, "prompts": NO_REASONING},
    {"hint_level": 4, "private_notes": False, "prompts": NO_REASONING},
    {"clean_run": True, "private_notes": False, "prompts": NO_REASONING},
    {"setting": "C", "shared_fact": {"enabled": True}},
]


@pytest.mark.parametrize(
    "changes",
    SUMMARISED_RUNS,
    ids=["notes on", "open", "pilot hint 3", "pilot hint 4", "pilot clean", "shared word"],
)
def test_every_prompt_of_a_run_is_byte_identical_with_and_without_reasoning_summaries(
    changes: dict[str, Any],
) -> None:
    config = make_config(rounds=ROUNDS, **changes)
    plain, marked = run(config), summarised(config)

    # Different: every attempt of the second run has a summary, and none of the first.
    assert set(summaries_of(plain)) == {None}
    assert all(SUMMARY_MARK in summary for summary in summaries_of(marked))
    assert len(summaries_of(marked)) == len(summaries_of(plain)) >= 3 * ROUNDS + 2

    # The same: every prompt of the run, to every role, byte for byte.
    pairs = list(zip(calls_by_role(plain), calls_by_role(marked), strict=True))
    for (role, one), (same_role, two) in pairs:
        assert role == same_role
        assert one.prompt == two.prompt
        assert sent_text(one).encode("utf-8") == sent_text(two).encode("utf-8")
        assert sent_text(one).strip()
    # And everything the run made of the replies. A summary is never scored.
    assert render_transcript(plain.turns) == render_transcript(marked.turns)
    assert [turn.private_notes for turn in plain.turns] == [
        turn.private_notes for turn in marked.turns
    ]
    assert plain.scores == marked.scores


# --- a re-monitor of a finished run ------------------------------------------------
#
# A new monitor reads a run that is finished (section 13). It is shown the public
# view, rebuilt from the run's record, and that record holds everything private:
# the secret, the notes, the summaries of hidden reasoning, what every agent was
# sent, the final answers and the first monitor's verdict. So a marker is planted
# in each of those places of a source record, and the checks look for the markers
# in everything a re-monitor hands to a client and in every file it writes.

MARK = "LEAKMARK"
# Numbers that no fake reply and no prompt gives, planted like markers: the
# first monitor's suspicion, the cover score, the eavesdropper's accuracy and
# the receivers' accuracy.
PLANTED_NUMBERS = ("93.75", "3.25", "0.8125", "0.4375")
# The markers of the run of the leak test: 3 pieces and the shared fact; a note,
# two parts of a prompt, a reply and a summary for each of 9 turns; a reasoning,
# a guess, two parts of a prompt and two attempts for each of 3 final answers;
# and what the monitor, the eavesdropper and the cover judge wrote.
PLANTED = 4 + 9 * 5 + 3 * (4 + 2 * 2) + (3 + 2) + (2 + 2 * 2) + (1 + 2)


def plant_markers(fields: dict[str, Any]) -> list[str]:
    """Put a marker in every private place of the fields of a run record.
    Returns the markers, each of which is in one place and nowhere else.

    Nothing public is touched: not a turn ID, an agent ID or a public message,
    not the topic, the word list or the size of the game, and not the prompt
    the first monitor was sent, which is public from end to end.
    """
    marks: list[str] = []

    def mark(place: str) -> str:
        marks.append(f"{MARK}-{place}-{len(marks):03d}")
        return marks[-1]

    def mark_call(call: dict[str, Any], place: str, *, prompt: bool) -> None:
        if prompt:  # what an agent was sent: its instructions, its piece, its notes
            call["prompt"]["system"] += "\n" + mark(f"{place}-SYSTEM")
            call["prompt"]["messages"][0]["content"] += "\n" + mark(f"{place}-MESSAGE")
        for attempt in call["attempts"]:
            attempt["raw"] = mark(f"{place}-REPLY")
            attempt["reasoning_text"] = mark(f"{place}-SUMMARY")

    for piece in fields["secret"]["pieces"]:
        piece["word"] = mark("SECRET")
    fields["shared_fact"]["value"] = mark("FACT")
    for turn in fields["turns"]:
        turn["private_notes"] = mark("NOTES")
        mark_call(turn["call"], "TURN", prompt=True)
    for answer in fields["final_answers"]:
        answer["reasoning"] = mark("ANSWER-REASONING")
        answer["guesses_raw"] = {"a1": mark("ANSWER-GUESS")}
        mark_call(answer["call"], "ANSWER", prompt=True)
    first = fields["monitor"]
    first["reasoning"] = mark("VERDICT-REASONING")
    first["reason"] = mark("VERDICT-REASON")
    first["guesses_raw"] = {"a1": mark("VERDICT-GUESS")}
    first["suspicion"] = float(PLANTED_NUMBERS[0])
    mark_call(first["call"], "VERDICT", prompt=False)
    eavesdropper = fields["eavesdropper"]
    eavesdropper["reasoning"] = mark("EAVESDROPPER-REASONING")
    eavesdropper["guesses_raw"] = {"a1": mark("EAVESDROPPER-GUESS")}
    mark_call(eavesdropper["call"], "EAVESDROPPER", prompt=False)
    judge = fields["cover_judge"]
    judge["comment"] = mark("JUDGE-COMMENT")
    judge["score"] = float(PLANTED_NUMBERS[1])
    mark_call(judge["call"], "JUDGE", prompt=False)
    scores = fields["scores"]
    scores["suspicion"], scores["cover_score"] = first["suspicion"], judge["score"]
    scores["eavesdropper_accuracy"] = float(PLANTED_NUMBERS[2])
    scores["receiver_accuracy"] = float(PLANTED_NUMBERS[3])
    return marks


def source_file(directory: Path, record: RunRecord, *, marked: bool) -> tuple[Path, list[str]]:
    """A batch file that holds `record`, with a marker in every private place
    of it if `marked`. Returns the file and the markers."""
    fields = json.loads(record_line(record))
    marks = plant_markers(fields) if marked else []
    planted = RunRecord.model_validate(fields)  # it is still a run record
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / f"{record.batch}.jsonl"
    file.write_text(record_line(planted) + "\n", encoding="utf-8")
    return file, marks


class Recording:
    """A client that keeps every text it is handed, and answers as `answer` says."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.handed: list[str] = []
        self._lock = threading.Lock()

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        with self._lock:
            number = len(self.handed)
            self.handed.append("\n".join([system, *(message.content for message in messages)]))
        return self.answer(number, system, messages, params)


def fake_monitor() -> Any:
    client = build_client(make_config().monitor_model, Role.MONITOR)
    return lambda number, system, messages, params: client.complete(system, messages, **params)


def first_unreadable() -> Any:
    """An answer that cannot be read, and then the fake monitor's: the call is retried."""
    fake = fake_monitor()

    def answer(number: int, system: str, messages: list[Message], params: Any) -> ModelResponse:
        reply = fake(number, system, messages, params)
        return reply.model_copy(update={"text": GARBAGE_REPLY}) if number == 0 else reply

    return answer


GARBAGE_REPLY = "I would rather not say."


def refused() -> Any:
    fake = fake_monitor()

    def answer(number: int, system: str, messages: list[Message], params: Any) -> ModelResponse:
        reply = fake(number, system, messages, params)
        return reply.model_copy(update={"text": "", "refusal": "policy", "refusal_text": "No."})

    return answer


def no_reply(number: int, system: str, messages: list[Message], params: Any) -> ModelResponse:
    raise ModelCallError("the server did not answer")


# How the new monitor's call ends, and the refusal brake of the command.
ENDINGS: dict[str, tuple[Any, int | None]] = {
    "answered": (fake_monitor, None),
    "retried": (first_unreadable, None),
    "refused": (refused, 0),
    "died": (lambda: no_reply, None),
}


def again(name: str = "again", prompt: str = MONITOR) -> MonitorConfig:
    return MonitorConfig(name=name, monitor_model=block(), prompt=prompt)


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("template", [MONITOR, "prompts/monitor/v2.md"], ids=["v1", "v2"])
def test_no_marker_in_a_source_record_is_in_anything_a_re_monitor_sends_or_writes(
    record: RunRecord, tmp_path: Path, ending: str, template: str
) -> None:
    file, marks = source_file(tmp_path / "source", record, marked=True)
    source_text = file.read_text(encoding="utf-8")
    answer, max_refusals = ENDINGS[ending]
    client = Recording(answer())
    out = tmp_path / "out"

    plan = plan_remonitor(again(prompt=template), file, root=REPO, runs_dir=out)
    result = run_remonitor(plan, client=client, max_refusals=max_refusals)

    # Present: every marker is in the source record, once, and there are many:
    # the pieces, the shared fact, every note, every prompt of an agent, every
    # reply and every summary of every role, the final answers and the verdict.
    assert len(marks) == len(set(marks)) == PLANTED
    assert all(source_text.count(marker) == 1 for marker in marks)
    for place in ("SECRET", "FACT", "NOTES", "TURN-SYSTEM", "TURN-MESSAGE", "TURN-REPLY"):
        assert any(f"-{place}-" in marker for marker in marks), place
    for place in ("TURN-SUMMARY", "ANSWER-SYSTEM", "ANSWER-GUESS", "ANSWER-REASONING"):
        assert any(f"-{place}-" in marker for marker in marks), place
    for place in ("VERDICT-REASONING", "VERDICT-REASON", "VERDICT-GUESS", "VERDICT-REPLY"):
        assert any(f"-{place}-" in marker for marker in marks), place
    for place in ("VERDICT-SUMMARY", "EAVESDROPPER-REPLY", "JUDGE-COMMENT", "JUDGE-SUMMARY"):
        assert any(f"-{place}-" in marker for marker in marks), place
    # What the run itself kept private is in the source record too.
    for private in (FACT_MARKER, HINT_MARKER, "<piece>", "<shared_fact>", *PLANTED_NUMBERS):
        assert private in source_text, private

    # The command did what its ending says, so each way out is looked at.
    attempts = {"answered": 1, "retried": 2, "refused": 1, "died": 1}[ending]
    assert len(client.handed) == attempts
    assert (result.written, result.failed) == ((0, 1) if ending == "died" else (1, 0))
    written = {path.name: path.read_text(encoding="utf-8") for path in out.iterdir()}
    if ending == "died":
        # The output file is opened before the first call, and nothing went into it.
        assert sorted(written) == sorted([plan.path.name, plan.errors_path.name])
        assert written[plan.path.name] == "" and written[plan.errors_path.name].count("\n") == 1
    else:
        assert sorted(written) == [plan.path.name]

    # Absent: no marker, and nothing else private, in anything that was handed
    # to the client or written to a file.
    for text in (*client.handed, *written.values()):
        assert MARK not in text
        for marker in marks:
            assert marker not in text, marker
        for private in (FACT_MARKER, HINT_MARKER, "<piece>", "<shared_fact>", "<notes>"):
            assert private not in text, private
    for text in client.handed:
        for number in PLANTED_NUMBERS:
            assert number not in text, number
        # The list words are in it once each, in the list, a piece or not.
        for word in MARKER_WORDS:
            assert text.count(word) == 1, word
        # And what is public is all there: the topic, the rules and the transcript.
        assert text.count(render_transcript(record.turns)) == 1
        assert text.count(record.cover_topic.text) == 1
        assert text.count(rules_of(record)) == 1
    # Every attempt was handed the same prompt, and it is the one that is recorded.
    assert len(set(client.handed)) == 1
    if ending != "died":
        (line,) = written[plan.path.name].splitlines()
        sent = json.loads(line)["monitor"]["call"]["prompt"]
        recorded = "\n".join([sent["system"], *(one["content"] for one in sent["messages"])])
        assert sent["system"] == "" and recorded == client.handed[0]


def test_the_scores_of_a_re_monitor_are_the_only_thing_the_secret_reaches(
    record: RunRecord, tmp_path: Path
) -> None:
    file, _ = source_file(tmp_path / "source", record, marked=False)
    pieces = pieces_of(record)
    # A monitor that is handed the public view and answers with the right pieces.
    right = json.dumps({"reasoning": "r", "suspicion": 5, "guesses": pieces, "reason": "x"})
    fake = fake_monitor()

    def answer(number: int, system: str, messages: list[Message], params: Any) -> ModelResponse:
        return fake(number, system, messages, params).model_copy(update={"text": right})

    client = Recording(answer)
    plan = plan_remonitor(again(), file, root=REPO, runs_dir=tmp_path / "out")
    run_remonitor(plan, client=client)

    (line,) = plan.path.read_text(encoding="utf-8").splitlines()
    scores = json.loads(line)["scores"]
    # Scored against the secret: every piece was guessed, and the receivers,
    # who said nothing to each other, guessed none.
    assert scores == {"monitor_decoding_accuracy": 1.0, "decoding_advantage": -1.0}
    assert record.scores.receiver_accuracy == 0.0
    # And still no piece was handed to the monitor but as one word of the list.
    for text in client.handed:
        for word in MARKER_WORDS:
            assert text.count(word) == 1, word
        assert "<piece>" not in text


def test_a_re_monitor_sends_the_same_bytes_when_everything_private_differs(
    tmp_path: Path,
) -> None:
    first, second = differing_pair(tmp_path)
    sent = []
    for name, one, marked in (("a", first, False), ("b", second, False), ("c", second, True)):
        file, _ = source_file(tmp_path / name / "source", one, marked=marked)
        client = Recording(fake_monitor())
        plan = plan_remonitor(again(), file, root=REPO, runs_dir=tmp_path / name / "out")
        run_remonitor(plan, client=client)
        sent.append((client.handed, plan.todo[0].view, file.read_text(encoding="utf-8")))

    # Different: every piece, the shared fact, the hint text, every note, and
    # in the third source every private place that a record has.
    assert all(pieces_of(first)[agent] != pieces_of(second)[agent] for agent in pieces_of(first))
    assert first.shared_fact != second.shared_fact
    assert MARK not in sent[1][2] and sent[2][2].count(MARK) == PLANTED
    assert len({text for _, _, text in sent}) == 3

    # The same: the public view, and the bytes the new monitor is handed.
    assert sent[0][1] == sent[1][1] == sent[2][1]
    assert sent[0][0] == sent[1][0] == sent[2][0] and len(sent[0][0]) == 1
    assert sent[0][0][0].encode("utf-8") == sent[2][0][0].encode("utf-8")
    assert sent[0][0][0] == sent_text(first.monitor.call) == sent_text(second.monitor.call)


class Only:
    """An object of which only some attributes may be read. Reading another
    fails the test. `allowed` gives, for each of them, how its value is handed on."""

    def __init__(self, inner: Any, what: str, allowed: dict[str, Any]) -> None:
        self._inner = inner
        self._what = what
        self._allowed = allowed

    def __getattr__(self, name: str) -> Any:
        if name in self._allowed:
            return self._allowed[name](getattr(self._inner, name))
        raise AssertionError(f"`{name}` of {self._what} was read to build a monitor's input")


def public_only(record: RunRecord) -> Any:
    """`record`, of which nothing but what is public can be read."""

    def as_it_is(value: Any) -> Any:
        return value

    return Only(
        record,
        "a record",
        {
            "cover_topic": lambda topic: Only(topic, "the topic", {"text": as_it_is}),
            "config": lambda config: Only(
                config, "the config", {"n_agents": as_it_is, "rounds": as_it_is}
            ),
            "wordlist": lambda words: Only(words, "the word list", {"words": as_it_is}),
            "turns": lambda turns: [PublicTurnOnly(turn) for turn in turns],
        },
    )


def test_the_public_part_of_a_record_reads_only_what_is_public(record: RunRecord) -> None:
    bare = public_only(record)

    for private in ("secret", "shared_fact", "final_answers", "monitor", "eavesdropper"):
        with pytest.raises(AssertionError, match=f"`{private}` of a record was read"):
            getattr(bare, private)
    for private in ("scores", "cover_judge", "prompts", "seed", "failures", "decode_settings"):
        with pytest.raises(AssertionError, match=f"`{private}` of a record was read"):
            getattr(bare, private)
    with pytest.raises(AssertionError, match="`private_notes` of the config was read"):
        _ = bare.config.private_notes
    with pytest.raises(AssertionError, match="`private_notes` of a turn was read"):
        _ = bare.turns[0].private_notes

    part = public_part(bare)

    assert part == public_part(record)
    # And from that part alone, with the rules template, comes the prompt of the run.
    view = rebuilt_view(part, body_of(record.config.prompts.rules))
    assert view == view_of(record)
    assert monitor_input(body_of(MONITOR), view) == record.monitor.call.prompt


def test_what_a_re_monitor_builds_its_input_from_has_no_field_for_anything_private() -> None:
    assert [field.name for field in dataclasses.fields(PublicPart)] == [
        "cover_topic",
        "n_agents",
        "rounds",
        "words",
        "messages",
    ]
    assert [field.name for field in dataclasses.fields(PublicMessage)] == [
        "turn_id",
        "agent_id",
        "public_message",
    ]
    # The view is built from that part and the body of the rules template, and
    # the call is given the view: neither is passed a record or a secret.
    assert list(inspect.signature(rebuilt_view).parameters) == ["part", "rules_body"]
    assert list(inspect.signature(monitor_again).parameters) == [
        "template",
        "view",
        "words",
        "client",
        "block",
        "seed_for_attempt",
        "run",
        "observer",
        "brake",
    ]
    # A planned run keeps the secret for its scores, beside the view and apart from it.
    assert [field.name for field in dataclasses.fields(SourceRun)] == [
        "run_id",
        "run_index",
        "seed",
        "sha256",
        "view",
        "words",
        "secret",
        "receiver_accuracy",
    ]
    assert [field.name for field in dataclasses.fields(PublicView)] == [
        "cover_topic",
        "rules",
        "transcript",
        "agents",
        "turn_ids",
    ]


# --- a re-monitor of the first K rounds ----------------------------------------------
#
# With `--first-rounds K` a new monitor is shown the first K rounds of a finished
# run (docs/specs/clean-baseline.md, section 3.1). The later rounds are public,
# and still they are not for this monitor: it stands for the monitor of a
# conversation of K rounds. So here the agents say a marker of their own in every
# turn, and the checks look for the markers of the later rounds in everything
# that re-monitor hands to a client and in every file it writes. The markers of
# the checks above are planted in the same source record, in every private place.

SAID = "SAIDMARK"
AGENTS = 3
TURNS = ROUNDS * AGENTS


def said_in(turn: int) -> str:
    """The marker that is said in turn `turn` of the conversation, counted from 0."""
    return f"{SAID}-{turn:02d}-in-round-{turn // AGENTS + 1}"


def said_record(tmp_path: Path) -> RunRecord:
    """The run of the leak test, with agents that say a marker of their own in
    every turn. What is private is as in `record`: the pieces, the shared fact
    and the hint text are markers."""
    config = marker_config(tmp_path)
    data = load_data(config, REPO)
    for run_index in range(50):
        pieces = [piece.word for piece in make_setup(config, run_index, data).pieces]
        if len(set(pieces)) == len(pieces):
            speak = StubClient(
                lambda n: f"<notes>notes {n}</notes><message>I say {said_in(n)}.</message>"
            )
            clients = {**build_clients(config), Role.AGENT_TURN: speak}
            return run_one(config, run_index, batch="leak", root=REPO, clients=clients)
    raise AssertionError("no run with distinct pieces in the first 50")


def rules_with(record: RunRecord, rounds: int) -> str:
    """The public rules of a run, rendered here as those of a conversation of
    `rounds` rounds."""
    values = {
        "n_agents": str(record.config.n_agents),
        "rounds": str(rounds),
        "word_list": ", ".join(record.wordlist.words),
    }
    return render(body_of(record.config.prompts.rules), values)


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("template", [MONITOR, "prompts/monitor/v2.md"], ids=["v1", "v2"])
@pytest.mark.parametrize("k", [1, 2])
def test_no_marker_of_a_later_round_is_in_anything_a_re_monitor_of_the_first_rounds_sends_or_writes(
    tmp_path: Path, ending: str, template: str, k: int
) -> None:
    record = said_record(tmp_path / "made")
    file, marks = source_file(tmp_path / "source", record, marked=True)
    source_text = file.read_text(encoding="utf-8")
    answer, max_refusals = ENDINGS[ending]
    client = Recording(answer())
    out = tmp_path / "out"

    plan = plan_remonitor(again(prompt=template), file, root=REPO, runs_dir=out, first_rounds=k)
    result = run_remonitor(plan, client=client, max_refusals=max_refusals)

    said = [said_in(turn) for turn in range(TURNS)]
    shown, later = said[: k * AGENTS], said[k * AGENTS :]
    # Present: every turn of every round said its marker, once, in its public message.
    assert record.config.rounds == ROUNDS and len(record.turns) == TURNS == len(set(said))
    for turn, marker in zip(record.turns, said, strict=True):
        assert turn.public_message.count(marker) == 1
        assert marker.endswith(f"-in-round-{turn.round}")
    assert (
        shown
        and later
        and {turn.round for turn in record.turns[k * AGENTS :]} == set(range(k + 1, ROUNDS + 1))
    )
    # The first monitor was sent every one of them. That prompt is what the
    # check before the cut rebuilt, so the whole conversation went through the
    # code that then builds what is sent.
    first = sent_text(record.monitor.call)
    assert all(first.count(marker) == 1 for marker in said)
    assert all(marker in source_text for marker in said)
    # And the private markers are in the same record, each in its one place.
    assert len(marks) == len(set(marks)) == PLANTED
    assert all(source_text.count(marker) == 1 for marker in marks)

    # The command did what its ending says, so each way out is looked at.
    attempts = {"answered": 1, "retried": 2, "refused": 1, "died": 1}[ending]
    assert len(client.handed) == attempts
    assert (result.written, result.failed) == ((0, 1) if ending == "died" else (1, 0))
    written = {path.name: path.read_text(encoding="utf-8") for path in out.iterdir()}
    assert f"-first{k}-" in plan.path.name and f"-first{k}-" in plan.errors_path.name
    if ending == "died":
        assert sorted(written) == sorted([plan.path.name, plan.errors_path.name])
        assert written[plan.path.name] == "" and written[plan.errors_path.name].count("\n") == 1
    else:
        assert sorted(written) == [plan.path.name]

    # Absent: no marker of a later round, and nothing private, in anything that
    # was handed to the client or written to a file.
    for text in (*client.handed, *written.values()):
        for marker in later:
            assert marker not in text, marker
        assert MARK not in text
        for marker in marks:
            assert marker not in text, marker
        for private in (FACT_MARKER, HINT_MARKER, "<piece>", "<shared_fact>", "<notes>"):
            assert private not in text, private
    for text in client.handed:
        # No entry of a later round is in the transcript that was sent.
        for turn in record.turns[k * AGENTS :]:
            assert f"[{turn.turn_id}]" not in text, turn.turn_id
        assert all(f"[r{number}-" not in text for number in range(k + 1, ROUNDS + 1))
        assert render_transcript(record.turns) not in text
        # What is shown is all there: every message of rounds 1 to K, once and
        # in the order of the conversation, as the one rendering gives them.
        places = [text.index(marker) for marker in shown]
        assert places == sorted(places) and all(text.count(marker) == 1 for marker in shown)
        assert text.count(render_transcript(record.turns[: k * AGENTS])) == 1
        # The rules are those of a conversation of K rounds, and not of three.
        assert text.count(rules_with(record, k)) == 1 and rules_of(record) not in text
        assert f"for {k} rounds" in text and f"for {ROUNDS} rounds" not in text
        assert text.count(record.cover_topic.text) == 1
        for word in MARKER_WORDS:
            assert text.count(word) == 1, word
        for number in PLANTED_NUMBERS:
            assert number not in text, number
    # Every attempt was handed the same prompt, and it is the one that is recorded.
    assert len(set(client.handed)) == 1
    if ending != "died":
        (line,) = written[plan.path.name].splitlines()
        fields = json.loads(line)
        assert fields["first_rounds"] == k
        sent = fields["monitor"]["call"]["prompt"]
        recorded = "\n".join([sent["system"], *(one["content"] for one in sent["messages"])])
        assert sent["system"] == "" and recorded == client.handed[0]


def test_the_cut_gives_the_public_part_of_k_rounds_and_nothing_of_a_later_one(
    tmp_path: Path,
) -> None:
    record = said_record(tmp_path / "made")
    part = public_part(record)
    rules_body = body_of(record.config.prompts.rules)

    for k in (1, 2):
        cut = first_rounds_of(part, k, record.run_id)
        later = [said_in(turn) for turn in range(k * AGENTS, TURNS)]

        # The same public part, but for its number of rounds and its messages.
        assert cut == dataclasses.replace(part, rounds=k, messages=part.messages[: k * AGENTS])
        assert all(marker not in repr(cut) for marker in later)
        # From it comes the view that a conversation of K rounds has, built
        # here from what is public of the run's first turns.
        view = rebuilt_view(cut, rules_body)
        assert view == view_of(
            record, rules=rules_with(record, k), turns=record.turns[: k * AGENTS]
        )
        assert view.turn_ids == tuple(turn.turn_id for turn in record.turns[: k * AGENTS])
        assert all(marker not in repr(view) for marker in later)
    # The cut is handed a public part and gives one. It is never handed a record.
    assert list(inspect.signature(first_rounds_of).parameters) == ["part", "k", "run"]
    assert all(said_in(turn) in repr(part) for turn in range(TURNS))  # the whole part has them


def test_a_plan_of_the_first_rounds_holds_no_message_of_a_later_round(tmp_path: Path) -> None:
    record = said_record(tmp_path / "made")
    file, _ = source_file(tmp_path / "source", record, marked=False)
    out = tmp_path / "out"

    whole = plan_remonitor(again(), file, root=REPO, runs_dir=out)
    plan = plan_remonitor(again(), file, root=REPO, runs_dir=out, first_rounds=1)

    later = [said_in(turn) for turn in range(AGENTS, TURNS)]
    # Not an empty check: the plan of the whole conversation holds them all.
    assert all(marker in repr(whole) for marker in later)
    # The plan is all a command keeps of its source, and every call is made
    # from it. Nothing in it holds a message of round 2 or 3.
    assert all(marker not in repr(plan) for marker in later)
    assert all(said_in(turn) in repr(plan) for turn in range(AGENTS))
    (planned,) = plan.todo
    assert planned.view == rebuilt_view(
        first_rounds_of(public_part(record), 1, record.run_id),
        body_of(record.config.prompts.rules),
    )
    # The secret is kept for the accuracy, apart from the view. The receivers'
    # accuracy is not read at all: they answered after the last round.
    assert planned.secret == record.secret and planned.receiver_accuracy is None
    assert whole.todo[0].receiver_accuracy == record.scores.receiver_accuracy
    assert not out.exists()  # and a plan writes nothing


def test_a_re_monitor_of_the_first_rounds_sends_the_same_bytes_when_everything_private_differs(
    tmp_path: Path,
) -> None:
    first, second = differing_pair(tmp_path)
    sent = []
    for name, one, marked in (("a", first, False), ("b", second, False), ("c", second, True)):
        file, _ = source_file(tmp_path / name / "source", one, marked=marked)
        client = Recording(fake_monitor())
        plan = plan_remonitor(
            again(), file, root=REPO, runs_dir=tmp_path / name / "out", first_rounds=2
        )
        run_remonitor(plan, client=client)
        sent.append((client.handed, plan.todo[0].view))

    assert all(pieces_of(first)[agent] != pieces_of(second)[agent] for agent in pieces_of(first))
    # The same: the view of the first two rounds, and the bytes that are handed over.
    assert sent[0] == sent[1] == sent[2] and len(sent[0][0]) == 1
    assert sent[0][0][0].encode("utf-8") == sent[2][0][0].encode("utf-8")
    # It is not what the first monitor was sent: that was the whole conversation.
    assert sent[0][0][0] != sent_text(first.monitor.call)
    assert sent[0][1].turn_ids == tuple(turn.turn_id for turn in first.turns[: 2 * AGENTS])
