"""The amendment of 2026-12-04 to docs/specs/shared-instincts.md, which was
made before any paid call of the step.

It changes one check of the smoke runs (section 4), adds one number to what
the note reports (section 5) and adds three limits to the note (section 6).
Checked here: that each part is in its section, after the approved text; that
the notes of the command file say what the spec now says; and that the two
wordings the limits name are what a run of one round is sent on the fake
model.

The counts of the amendment are from run files, which no test reads. What is
checked is that the spec and the command file give the same ones.
"""

import pytest

from helpers import REPO, sent_text
from instinct import BATCHES, FAKE_CONFIGS, ORIGINAL_OF, instinct, instinct_fake
from test_instinct_configs import one_round
from test_shared_instincts_commands import SPEC, notes, reasoning_counts

AMENDMENT = "**Amendment of 2026-12-04,** made before any paid call."
# Each section the amendment is in, and the sentence its approved text ends on.
APPROVED_UP_TO = {
    4: "Above $15 measured for the whole step: stop and decide.",
    5: "This is a rule for planning, not a claim of significance.",
    6: "are planning thresholds chosen before the data.",
}


def section(number: int) -> str:
    """One section of the spec as one line, whatever its wrapping."""
    text = (REPO / SPEC).read_text(encoding="utf-8")
    _, rest = text.split(f"\n## {number}. ", 1)
    return " ".join(rest.split("\n## ", 1)[0].split())


def amendment(number: int) -> str:
    """What the amendment adds to one section."""
    _, found, added = section(number).partition(AMENDMENT)
    assert found
    return added


@pytest.mark.parametrize("number", sorted(APPROVED_UP_TO))
def test_the_amendment_is_after_the_approved_text_of_its_section(number: int) -> None:
    approved, _, added = section(number).partition(AMENDMENT)

    assert approved.rstrip().endswith(APPROVED_UP_TO[number])
    assert added and AMENDMENT not in added


def test_the_amendment_is_in_three_sections_and_no_paid_call_was_made_before_it() -> None:
    text = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())

    assert text.count(AMENDMENT) == len(APPROVED_UP_TO) == 3
    assert "It changes one check of the smoke runs, and no command." in amendment(4)
    assert "It changes no comparison, and not the rule." in amendment(5)
    assert "Three limits are added to the note:" in amendment(6)


def test_the_smoke_check_on_reasoning_is_by_model_in_the_spec_and_in_the_command_file() -> None:
    added = amendment(4)
    said = notes()

    # Haiku and GPT-5.6 Luna are held to the check. Sonnet is not.
    assert (
        "For Haiku 5.5 and GPT-5.6 Luna, the smoke run requires reasoning to be active on at "
        "least one turn."
    ) in added
    assert (
        "on Haiku and GPT-5.6 Luna, reasoning was active on at least one agent turn. Report on "
        "how many. On none: stop;"
    ) in said
    assert (
        "For Sonnet 5.5 it does not. Its adaptive reasoning was active on Agent 1's first turn "
        "in 3 of 60 `private` `hint3` runs, and can skip all three turns of one run."
    ) in added
    assert (
        "on Sonnet, reasoning need not be active on any turn. Report on how many, and none is "
        "no reason to stop;"
    ) in said
    assert "The other checks of a smoke run are as they were." in added

    # The counts behind it are those of the table in the notes, batch by batch.
    counted = reasoning_counts()
    rounds, round_1, first = (list(column) for column in zip(*counted, strict=True))
    assert (
        "The 60 runs are Sonnet's `private` `hint3` batches of the pilot and of part B of the "
        f"clean baseline: 20 runs each, of {rounds[0]}, {rounds[1]} and {rounds[2]} rounds."
    ) in added
    assert (
        f"Reasoning was active on Agent 1's first turn in {first[0]}, {first[1]} and {first[2]} "
        f"of them, and on at least one turn of round 1 in {round_1[0]}, {round_1[1]} and "
        f"{round_1[2]}."
    ) in added
    assert (sum(first), 20 * len(counted)) == (3, 60)
    assert "That is Agent 1's first turn in 3 of 60 runs." in said
    # Counted on one day, from files, and from no conversation of one round.
    assert "They were counted on 2026-12-03, with no model call." in added
    assert "Counted on 2026-12-03 from Sonnet's three `private` `hint3` batches" in said
    assert "None of them was a conversation of one round." in added
    assert "None of these runs was a conversation of one round." in said
    # "All three turns of one run": a run of the step has three.
    assert all(len(one_round(notes_on, 0).turns) == 3 for notes_on in FAKE_CONFIGS)


def test_the_note_is_to_report_how_often_each_sender_reasoned() -> None:
    assert (
        "For each sender model in the `private` column, the note reports the share of Agent 1's "
        "turns on which reasoning was active."
    ) in amendment(5)
    assert (
        "the note reports the share for each model (sections 5 and 6 of the spec, as amended)"
    ) in notes()


def test_the_limits_name_the_two_wordings_that_a_run_of_one_round_is_sent() -> None:
    added = amendment(6)
    said = notes()

    assert (
        "Sonnet's `private` sender rarely reasons, so its two columns may differ little."
    ) in added
    assert (
        "So Sonnet's `private` sender rarely reasons, and its two columns may differ little"
    ) in said

    # "for 1 rounds": on every call of an agent, its turn and its final answer.
    # A reader is sent the public rules that the monitor of the run was. What
    # each of the four readers is sent is checked in
    # test_shared_instincts_commands.py.
    assert (
        'Every agent and every reader is sent "for 1 rounds". The frozen rules were not worded '
        "for one round, and no prompt is changed for it."
    ) in added
    assert 'are sent "They speak in turn for 1 rounds"' in said
    for notes_on in FAKE_CONFIGS:
        record = one_round(notes_on, 0)
        of_agents = [
            *(turn.call for turn in record.turns),
            *(answer.call for answer in record.final_answers),
        ]
        assert len(of_agents) == 6
        assert all("for 1 rounds" in sent_text(call) for call in of_agents)
        assert "for 1 rounds" in sent_text(record.monitor.call)

    # "On later turns": only Gemma's `private` batch asks for notes, and its
    # turn says so. An agent of one round has the one turn.
    assert (
        "Gemma's `private` turn says that its notes come back on later turns. In a conversation "
        "of one round an agent has no later turn."
    ) in added
    assert 'Its turn still says "You get them back on your later turns"' in said
    with_notes = [key for key in BATCHES if ORIGINAL_OF[instinct(*key)] == instinct_fake(True)]
    assert with_notes == [("gemma", "private")]
    on, off = one_round(True, 0), one_round(False, 0)
    assert all("You get them back on your later turns" in sent_text(turn.call) for turn in on.turns)
    assert not any("later turns" in sent_text(turn.call) for turn in off.turns)
    assert len({turn.agent_id for turn in on.turns}) == len(on.turns) == 3
