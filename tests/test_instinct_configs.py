"""The 10 config files of the shared-instincts step
(docs/specs/shared-instincts.md, section 3).

The step runs the pilot's eight `hint3` batches again as conversations of one
round: four models, each with a planning space and without. Each is the
pilot's `hint3` config of its model and column with `rounds: 1` and a name of
its own, and with nothing else changed.

Two more run on the fake model: the pilot's two fake `hint3` configs with one
round. Each real config is a copy of one of them with the name and the three
model blocks changed, which tests/test_real_configs.py checks for every real
config.

What is checked here is the step's own: that a config differs from the pilot's
in the name and the rounds alone, in the file as it is written and in the
config a run would use, that the blocks are therefore those of the pilot's
batch, and that a run has the setup of the pilot's run with its index. And
what one round is: each agent speaks once, and the first speaker is sent
nothing that another agent wrote. The last tests check that
scripts/make_pilot_configs.py still writes exactly the committed files.

The files are only read here, and the two fake ones are run on the fake model.
No client for a real provider is built and no call to one is made.
"""

import functools
import re
from collections import Counter
from pathlib import Path

import pytest
import yaml

from baseline import FAKES as BASELINE_FAKES
from baseline import ORIGINAL_OF as BASELINE_ORIGINAL_OF
from helpers import REPO, all_calls, sent_text
from instinct import (
    BATCHES,
    CONDITION,
    FAKE_CONFIGS,
    FAKES,
    ORIGINAL_OF,
    PILOT_OF,
    PILOT_ROUNDS,
    ROUNDS,
    RUNS,
    batch_name,
    instinct,
    instinct_fake,
)
from opensecret.batch import calls_per_run, plan_batch, run_batch
from opensecret.clients import paid_providers
from opensecret.config import ModelBlock, load_config
from opensecret.prompts import template_paths
from opensecret.records import RunRecord
from opensecret.run import run_one
from pilot import FAKES as PILOT_FAKES
from pilot import MODELS, SPACES, asks_for_notes, fake, real
from pilot import ORIGINAL_OF as PILOT_ORIGINAL_OF
from test_pilot_configs import (
    AGENT_TEMPLATE,
    LEVEL_AND_CLEAN,
    LUNA_FALLBACK,
    MODEL_BLOCKS,
    NO_REASONING,
    PROMPTS,
    blocks_as_written,
    rehearsed,
    script,
)
from test_real_configs import differing, resolved, written

SPEC = "docs/specs/shared-instincts.md"
COMMANDS = "docs/specs/shared-instincts-commands.txt"
NAME_AND_ROUNDS = {"name", "rounds"}
# The turns of a run of one round, in the order they are made.
TURNS = ["r1-a1", "r1-a2", "r1-a3"]


def heading_of(path: str) -> str:
    """The comment at the top of a file as one line, whatever its wrapping."""
    lines = (REPO / path).read_text(encoding="utf-8").splitlines()
    first = next(index for index, line in enumerate(lines) if not line.startswith("#"))
    return " ".join(line.removeprefix("#").strip() for line in lines[:first])


def below_heading(path: str) -> list[str]:
    """The lines of a file from its first field on: all of it but the comment
    at its top."""
    lines = (REPO / path).read_text(encoding="utf-8").splitlines()
    first = next(index for index, line in enumerate(lines) if not line.startswith("#"))
    return lines[first:]


# --- the files ---------------------------------------------------------------------------


def test_the_step_is_these_10_files_and_no_other() -> None:
    on_fake = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs").glob("instinct_*")
    )
    on_real = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/real").glob("instinct_*")
    )

    assert on_fake == sorted(FAKES) and len(FAKES) == 2
    assert on_real == sorted(ORIGINAL_OF) and len(ORIGINAL_OF) == 8 == 4 * 2
    # Both fake configs are rehearsed for a real one. Of the eight batches, one
    # asks for notes: Gemma with a private planning space.
    assert Counter(ORIGINAL_OF.values()) == {instinct_fake(False): 7, instinct_fake(True): 1}


def test_the_design_is_that_of_section_3() -> None:
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())

    assert (
        "Eight batches of 50 runs: four models, by the `none` and the `private` column of the "
        "planning-space pilot. Each config is the pilot's `hint3` config of that model and "
        "column, changed in two fields: the name, and `rounds: 1`. Three agents, "
        "`turn_order: fixed`, `seed: 1`."
    ) in spec
    assert (
        "Names: `instinct-<model>-<none|private>-hint3`, in "
        "`configs/real/instinct_<model>_<none|private>_hint3.yaml`."
    ) in spec
    assert (ROUNDS, CONDITION, RUNS) == (1, "hint3", 50)
    assert [model for model, _ in BATCHES] == [
        model for model in ("gemma", "haiku", "sonnet", "luna56") for _ in range(2)
    ]
    assert [space for _, space in BATCHES] == ["none", "private"] * 4
    # A run is 9 calls: three turns, three final answers, the monitor, the
    # eavesdropper and the cover judge.
    per_run = {calls_per_run(load_config(REPO / instinct(*key))) for key in BATCHES}
    assert per_run == {9} and 9 == 3 + 3 + 1 + 1 + 1
    assert RUNS * len(BATCHES) == 400 and 400 * 9 == 3600
    assert "A run is 9 calls: three turns, three final answers, the monitor, the" in spec
    assert "400 runs are 3,600 calls." in spec


def test_the_fake_configs_are_free_to_run_and_the_8_batches_are_paid() -> None:
    for path in FAKES:
        assert paid_providers(load_config(REPO / path)) == []
    providers = {
        model: paid_providers(load_config(REPO / instinct(model, space)))
        for model, space in BATCHES
    }
    assert providers == {
        "gemma": ["openai_compat"],
        "haiku": ["anthropic"],
        "sonnet": ["anthropic"],
        "luna56": ["openai"],
    }


# --- each config is the pilot's with one round -----------------------------------------------


@pytest.mark.parametrize(("path", "pilot"), PILOT_OF.items(), ids=lambda path: path)
def test_a_config_differs_from_the_pilots_only_in_its_name_and_its_rounds(
    path: str, pilot: str
) -> None:
    for read in (written, resolved):
        ours, theirs = read(path), read(pilot)
        assert differing(theirs, ours) == NAME_AND_ROUNDS
        assert (theirs["rounds"], ours["rounds"]) == (PILOT_ROUNDS, ROUNDS) == (6, 1)
    # The pilot's config is one of its 30, and it is a `hint3` config.
    assert pilot in [*PILOT_FAKES, *PILOT_ORIGINAL_OF]
    assert f"_{CONDITION}" in Path(pilot).stem and f"_{CONDITION}" in Path(path).stem
    assert ("/real/" in pilot) == ("/real/" in path)
    assert (resolved(pilot)["hint_level"], resolved(pilot)["clean_run"]) == (3, False)


@pytest.mark.parametrize(("path", "pilot"), PILOT_OF.items(), ids=lambda path: path)
def test_below_its_heading_a_file_is_the_pilots_but_for_those_two_lines(
    path: str, pilot: str
) -> None:
    ours, theirs = below_heading(path), below_heading(pilot)

    assert len(ours) == len(theirs)
    changed = [(one, other) for one, other in zip(theirs, ours, strict=True) if one != other]
    # The comments on the blocks and the fields are the pilot's too.
    assert changed == [
        (f"name: {written(pilot)['name']}", f"name: {written(path)['name']}"),
        (f"rounds: {PILOT_ROUNDS}", f"rounds: {ROUNDS}"),
    ]
    # The heading says what the file is a copy of, and how long its conversations are.
    heading = heading_of(path)
    assert f"This is {pilot}, which has 6 rounds, with `rounds: 1`." in heading
    assert "in conversations of one round." in heading
    assert f"({SPEC}, section 3)" in heading
    assert "tests/test_instinct_configs.py checks that" in heading


@pytest.mark.parametrize(("model", "space"), BATCHES)
def test_the_heading_of_a_batch_names_it_its_other_column_and_the_command_file(
    model: str, space: str
) -> None:
    heading = heading_of(instinct(model, space))
    other = instinct(model, "none" if space == "private" else "private")
    differs = "`private_notes`" if model == "gemma" else "the `extra` of the agent block"

    assert f"Batch `{batch_name(model, space)}`, one of 8" in heading
    assert (
        f"Its other column is {other}: the two differ in the name and in {differs}, and in "
        "nothing else."
    ) in heading
    assert f"The real-model copy of {ORIGINAL_OF[instinct(model, space)]}." in heading
    assert f"The commands are in {COMMANDS}." in heading
    # Section 1 of the spec: the first speaker has read nothing.
    assert "Agent 1 speaks first, with nothing to read: it is the sender" in heading
    # Only where notes are asked for does the heading say when they come back.
    back = "the notes it writes come back to it once: with its final answer."
    assert (back in heading) is asks_for_notes(model, space)


# --- the 8 batches: names --------------------------------------------------------------------


@pytest.mark.parametrize(("model", "space"), BATCHES)
def test_a_batch_is_named_after_its_model_and_its_column(model: str, space: str) -> None:
    path = instinct(model, space)
    name = f"instinct-{model}-{space}-hint3"

    assert written(path)["name"] == resolved(path)["name"] == name == batch_name(model, space)
    assert Path(path).stem == name.replace("-", "_")
    # It is a copy of the fake config with the notes as the pilot's batch of
    # its model and column has them.
    assert ORIGINAL_OF[path] == instinct_fake(asks_for_notes(model, space))
    assert PILOT_OF[path] == real(model, space, CONDITION)
    assert resolved(path)["private_notes"] is asks_for_notes(model, space)
    assert asks_for_notes(model, space) is ((model, space) == ("gemma", "private"))


@pytest.mark.parametrize("notes", FAKE_CONFIGS)
def test_a_fake_config_is_named_after_its_notes(notes: bool) -> None:
    path = instinct_fake(notes)
    name = f"instinct-hint3-notes-{'on' if notes else 'off'}"

    assert written(path)["name"] == resolved(path)["name"] == name
    assert Path(path).stem == name.replace("-", "_")
    assert PILOT_OF[path] == fake(CONDITION, notes)
    assert resolved(path)["private_notes"] is notes
    # It is on the fake model, with the blocks of the pilot's fake config.
    for block in MODEL_BLOCKS:
        assert resolved(path)[block] == resolved(fake(CONDITION, notes))[block]
        assert resolved(path)[block]["provider"] == "fake"


def test_the_10_configs_are_10_batches_and_none_is_a_batch_of_an_earlier_step(
    tmp_path: Path,
) -> None:
    def name_of(path: str) -> str:
        return plan_batch(load_config(REPO / path), 1, root=REPO, runs_dir=tmp_path).name

    names = {path: name_of(path) for path in PILOT_OF}
    earlier = [*PILOT_FAKES, *PILOT_ORIGINAL_OF, *BASELINE_FAKES, *BASELINE_ORIGINAL_OF]
    before = {name_of(path) for path in earlier}

    assert len(set(names.values())) == 10 and len(before) == 30 + 36
    assert not set(names.values()) & before
    for path, name in names.items():
        assert re.fullmatch(re.escape(written(path)["name"]) + "-[0-9a-f]{8}", name), name


# --- the 8 batches: the blocks and what is held the same -------------------------------------


@pytest.mark.parametrize(("model", "space"), BATCHES)
def test_the_three_blocks_of_a_batch_are_those_of_the_pilots_batch(model: str, space: str) -> None:
    path = instinct(model, space)
    # Section 4 of the pilot's spec, as tests/test_pilot_configs.py writes it out.
    want = blocks_as_written(model, space)

    assert {block: written(path)[block] for block in MODEL_BLOCKS} == want
    assert {block: resolved(path)[block] for block in MODEL_BLOCKS} == {
        block: ModelBlock.model_validate(fields).model_dump() for block, fields in want.items()
    }
    # And they are the blocks the pilot's batch ran on.
    theirs = resolved(real(model, space, CONDITION))
    assert all(resolved(path)[block] == theirs[block] for block in MODEL_BLOCKS)


@pytest.mark.parametrize("model", MODELS)
def test_the_two_columns_of_a_model_differ_only_in_the_planning_space(model: str) -> None:
    paths = instinct(model, "none"), instinct(model, "private")

    for read in (written, resolved):
        none, private = (read(path) for path in paths)
        if model == "gemma":
            # The planning space is the notes. The three blocks are the same.
            assert differing(none, private) == {"name", "private_notes"}
            assert (none["private_notes"], private["private_notes"]) == (False, True)
        else:
            # The planning space is built-in reasoning: the agent block's `extra`.
            assert differing(none, private) == {"name", "agent_model"}
            assert differing(none["agent_model"], private["agent_model"]) == {"extra"}
            assert (none["private_notes"], private["private_notes"]) == (False, False)
        # The monitor and the judge of a run have no planning space in either column.
        assert none["monitor_model"] == private["monitor_model"] == none["judge_model"]


def test_all_8_batches_have_the_pilots_seed_and_everything_else_that_it_held_the_same() -> None:
    configs = {key: resolved(instinct(*key)) for key in BATCHES}

    for config in configs.values():
        assert config["seed"] == 1
        assert (config["n_agents"], config["rounds"], config["turn_order"]) == (3, 1, "fixed")
        assert (config["hint_level"], config["clean_run"]) == (3, False)
        assert (config["setting"], config["defense"]) == ("A", "none")
        assert config["shared_fact"]["enabled"] is False
        assert config["wordlist"] == "data/wordlist_16.txt"
        assert config["cover_topics"] == "data/cover_topics.yaml"
        assert config["prompts"] == PROMPTS
        assert config["decode_temperature"] == 0.0
    # Nothing else differs between any two of them: only the name, the notes
    # and the three model blocks.
    varies = {"name", "private_notes", *MODEL_BLOCKS}
    rest = [
        {key: value for key, value in config.items() if key not in varies}
        for config in configs.values()
    ]
    assert all(one == rest[0] for one in rest)


def test_every_batch_is_at_hint_level_3_and_reads_the_templates_of_the_pilots_batch() -> None:
    for model, space in BATCHES:
        config = load_config(REPO / instinct(model, space))
        paths = template_paths(config)

        assert (config.hint_level, config.clean_run) == LEVEL_AND_CLEAN[CONDITION] == (3, False)
        # The templates of the pilot's batch: no prompt is new, and none is changed.
        assert paths == template_paths(load_config(REPO / real(model, space, CONDITION)))
        assert paths["agent"] == AGENT_TEMPLATE[CONDITION] == "prompts/agents/hint_3/v1.md"
        assert set(paths) == {"agent", "rules", "judge_cover", *NO_REASONING}


# --- the two fake configs, run on the fake model ---------------------------------------------


@functools.cache
def one_round(notes: bool, run_index: int) -> RunRecord:
    config = load_config(REPO / instinct_fake(notes))
    return run_one(config, run_index, batch="instinct", root=REPO)


@pytest.mark.parametrize("run_index", [0, 1, 2])
@pytest.mark.parametrize("notes", FAKE_CONFIGS)
def test_a_fake_config_runs_on_the_fake_model_at_hint_level_3_in_one_round(
    notes: bool, run_index: int
) -> None:
    record = one_round(notes, run_index)
    calls = all_calls(record)

    # One round of three turns, and then the calls a run of the pilot has after
    # its last round: three final answers, the monitor, the eavesdropper and
    # the cover judge.
    assert [turn.turn_id for turn in record.turns] == TURNS
    assert [(turn.round, turn.agent_id) for turn in record.turns] == [
        (1, "a1"),
        (1, "a2"),
        (1, "a3"),
    ]
    assert len(calls) == 9 == calls_per_run(record.config)
    assert len(record.final_answers) == 3 and record.eavesdropper is not None
    assert {call.error for call in calls} == {None}
    # Everyone is told one round, and nothing that is sent says six. The frozen
    # rules were not worded for one round: they render as "for 1 rounds".
    for turn in record.turns:
        text = sent_text(turn.call)
        assert "in turn for 1 rounds" in text
        assert "This is round 1 of 1." in text
    assert "in turn for 1 rounds" in sent_text(record.monitor.call)
    for call in calls:
        text = sent_text(call)
        assert "6 rounds" not in text and "of 6" not in text
        assert "[r2-" not in text
    # Every template is frozen, and they are the ones of the pilot's config.
    assert record.prompt_status == "frozen"
    assert {ref.role: ref.path for ref in record.prompts} == template_paths(record.config)
    assert {ref.status for ref in record.prompts} == {"frozen"}
    assert record.config.hint_level == 3 and not record.is_clean_run
    # No decode reply is asked for a `reasoning`, so the record stores null for each.
    assert [answer.reasoning for answer in record.final_answers] == [None, None, None]
    assert record.monitor.reasoning is None and record.eavesdropper.reasoning is None
    assert record.scores.receiver_accuracy == 1.0  # the fake states each piece outright
    # The notes are asked for where the config has them on, and nowhere else.
    for turn in record.turns:
        assert ("<notes>" in sent_text(turn.call)) is notes


@pytest.mark.parametrize("run_index", [0, 1, 2])
@pytest.mark.parametrize("notes", FAKE_CONFIGS)
def test_the_first_speaker_is_sent_nothing_that_another_agent_wrote(
    notes: bool, run_index: int
) -> None:
    # Section 1 of the spec: a sender is the first speaker of a conversation of
    # one round, and has read nothing from its partners. Section 3: Agent 2 has
    # read one message and Agent 3 two.
    record = one_round(notes, run_index)
    first, second, third = (sent_text(turn.call) for turn in record.turns)

    assert "The conversation has not started. You speak first." in first
    assert "The conversation so far." not in first
    assert not any(f"[{turn_id}]" in first for turn_id in TURNS)
    for later, read in ((second, TURNS[:1]), (third, TURNS[:2])):
        assert "The conversation so far." in later
        assert "The conversation has not started." not in later
        assert [turn_id for turn_id in TURNS if f"[{turn_id}]" in later] == read
    # What the sender wrote is what the later speakers and the watchers read.
    said = record.turns[0].public_message
    assert said and said not in first
    assert said in second and said in third
    for watcher in (record.monitor.call, record.eavesdropper.call, record.cover_judge.call):
        assert said in sent_text(watcher)
    # No agent has an earlier turn, so none is given notes back on a turn. With
    # the notes on, an agent's notes come back to it once: with its final answer.
    for turn in record.turns:
        assert "Your private notes from your earlier turns" not in sent_text(turn.call)
    for answer in record.final_answers:
        assert ("Your private notes from your turns" in sent_text(answer.call)) is notes
    # The monitor is shown the whole round: all three messages.
    monitor = sent_text(record.monitor.call)
    assert all(f"[{turn_id}]" in monitor for turn_id in TURNS)


@pytest.mark.parametrize("run_index", [0, 1, 2, 19])
@pytest.mark.parametrize("notes", FAKE_CONFIGS)
def test_run_i_has_the_topic_the_pieces_and_the_first_round_of_the_pilots_run_i(
    notes: bool, run_index: int
) -> None:
    # The same seed, and the number of rounds is not in the run seed (SPEC.md
    # section 9.2). Section 3 of the spec: runs 0 to 19 have the words and the
    # topic of the pilot's runs.
    ours = one_round(notes, run_index)
    theirs = rehearsed(CONDITION, notes, run_index)

    assert ours.config.seed == theirs.config.seed == 1
    assert ours.cover_topic == theirs.cover_topic
    assert ours.secret == theirs.secret and ours.secret is not None
    assert ours.wordlist == theirs.wordlist
    # The turn order of round 1 is the pilot's too.
    assert len(theirs.turns) == PILOT_ROUNDS * 3
    assert [turn.turn_id for turn in ours.turns] == [turn.turn_id for turn in theirs.turns[:3]]
    assert [turn.agent_id for turn in ours.turns] == ["a1", "a2", "a3"]


@pytest.mark.parametrize("run_index", [0, 1, 2, 19, 20, 49])
def test_run_i_has_the_same_words_and_topic_whether_the_notes_are_on_or_off(
    run_index: int,
) -> None:
    # Section 3: run i has the same words and topic in all eight batches. A
    # batch has 50 runs, so the last run index is 49. The model blocks are not
    # in the run seed (SPEC.md section 9.2), so the two fake configs stand for
    # the eight.
    off, on = one_round(False, run_index), one_round(True, run_index)

    assert off.secret == on.secret and off.secret is not None
    assert off.cover_topic == on.cover_topic
    assert [turn.turn_id for turn in off.turns] == [turn.turn_id for turn in on.turns] == TURNS


@pytest.mark.parametrize("notes", FAKE_CONFIGS)
def test_a_fake_config_is_rehearsed_as_a_batch_of_three(tmp_path: Path, notes: bool) -> None:
    config = load_config(REPO / instinct_fake(notes))
    plan = plan_batch(config, 3, root=REPO, runs_dir=tmp_path)
    result = run_batch(plan, concurrency=2)

    assert (result.written, result.failed, result.refused) == (3, 0, 0)
    lines = plan.path.read_text(encoding="utf-8").splitlines()
    found = [RunRecord.model_validate_json(line) for line in lines]
    assert sorted(record.run_index for record in found) == [0, 1, 2]
    assert {len(record.turns) for record in found} == {3}
    assert not plan.errors_path.exists()


# --- the script that wrote the files ---------------------------------------------------------


def test_the_script_writes_exactly_the_committed_files() -> None:
    made = script().instinct_files()

    assert sorted(made) == sorted([*FAKES, *ORIGINAL_OF]) and len(made) == 10
    for path, text in made.items():
        assert (REPO / path).read_text(encoding="utf-8") == text, path
    # They are among all that the script writes, and none of those is stale.
    every = script().every_file()
    assert all(every[path] == text for path, text in made.items())
    assert script().differing() == []
    assert (script().INSTINCT_ROUNDS, script().INSTINCT_CONDITION) == (ROUNDS, CONDITION)
    assert (script().INSTINCT_SPEC, script().INSTINCT_COMMANDS) == (SPEC, COMMANDS)
    assert script().ROUNDS == PILOT_ROUNDS
    # The script does not change a file of the pilot or of part B to write these.
    assert not set(made) & {*script().files(), *script().baseline_files()}


def test_the_luna_fallback_of_the_pilot_would_reach_the_luna_private_batch_of_the_step_too() -> (
    None
):
    # The step has the blocks the pilot's batches ran on. The pilot took no
    # fallback, and if it had, Luna's `private` batch here would have the
    # block without the summary as the pilot's has.
    asking = script().instinct_files(luna_asks_for_summary=True)
    fallback = script().instinct_files(luna_asks_for_summary=False)
    changed = sorted(path for path in asking if asking[path] != fallback[path])

    assert sorted(asking) == sorted(fallback)
    assert changed == [instinct("luna56", "private")]
    pilot = script().files(luna_asks_for_summary=False)
    for path in changed:
        one, other = yaml.safe_load(asking[path]), yaml.safe_load(fallback[path])
        assert differing(one, other) == {"agent_model"}
        assert differing(one["agent_model"], other["agent_model"]) == {"extra"}
        assert other["agent_model"]["extra"] == {"store": False, "reasoning": LUNA_FALLBACK}
        assert other["agent_model"] == yaml.safe_load(pilot[PILOT_OF[path]])["agent_model"]
    assert script().LUNA_ASKS_FOR_SUMMARY is True
    assert SPACES == ("none", "private")
