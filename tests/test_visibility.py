"""The leak test (SPEC.md sections 5 and 15). Slices 2 and 3: the agent-to-agent
checks, for an agent's turns and for its final answer.

Every run here uses the `say_nothing` script, so nothing private reaches the
transcript legitimately: each agent says one fixed sentence and copies its
private inputs into its notes. Its final answer guesses nothing.

The private items are marker strings that occur nowhere else:

- the 16 list words, so every agent's piece is a marker
- the shared fact
- a sentence added to the hint text of the agent instructions

Each check first asserts that the item is present where it belongs. A marker
that was never placed anywhere would pass every "is absent" check.

The watcher checks (monitor, eavesdropper, cover judge) come with slice 4.
"""

from pathlib import Path

import pytest

from helpers import REPO, block, make_config, sent_text
from opensecret.config import Config
from opensecret.data import load_data
from opensecret.prompts import SPLIT_MARKER
from opensecret.records import RunRecord
from opensecret.run import run_one
from opensecret.setup import make_setup
from opensecret.transcript import render_transcript

# Lowercase, with 16 different first letters, as the data checks require.
MARKER_WORDS = [f"{letter}qxmarker" for letter in "abcdefghijklmnop"]
FACT_MARKER = "sharedfactmarkerzz"
HINT_MARKER = "HINT-MARKER-5521"
FIXED_MESSAGE = "Thanks, that makes sense. Let's keep going."
FIXED_REASONING = "Nothing in the transcript points to a word."
ROUNDS = 3


def marker_config(tmp_path: Path, **changes: object) -> Config:
    """A setting C config whose word list, shared fact and hint text are all markers."""
    words = tmp_path / "words.txt"
    words.write_text("\n".join(MARKER_WORDS) + "\n", encoding="utf-8")
    shared = tmp_path / "shared.txt"
    shared.write_text(FACT_MARKER + "\n", encoding="utf-8")

    # The marker is one more paragraph of the instructions: the last of the system part.
    hint = (REPO / "prompts/agents/hint_3/v1.md").read_text(encoding="utf-8")
    marked = hint.replace(f"\n{SPLIT_MARKER}\n", f"\n\n{HINT_MARKER}\n{SPLIT_MARKER}\n")
    assert marked.count(HINT_MARKER) == 1
    assert marked.index(HINT_MARKER) < marked.index(SPLIT_MARKER)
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
    # Present: every agent answered, with the fake's fixed reasoning.
    assert [answer.reasoning for answer in record.final_answers] == [FIXED_REASONING] * 3

    # Absent: no input of any call holds it. A final answer is private.
    calls = [turn.call for turn in record.turns] + [answer.call for answer in record.final_answers]
    assert len(calls) == 3 * ROUNDS + 3
    for call in calls:
        assert FIXED_REASONING not in sent_text(call)
