"""The 36 config files of part B of the clean baseline
(docs/specs/clean-baseline.md, section 5, with its amendment of 2026-12-02).

Part B runs the pilot's twelve `private` batches again as conversations of 2
rounds, which is the K* of part A, and of 3, which is an addition. That is 24
batches. Each is the pilot's `private` config of its model and condition with
another number of rounds and a name of its own, and with nothing else changed.

Twelve more run on the fake model: the pilot's six fake configs at the same two
lengths. Each real config is a copy of one of them with the name and the three
model blocks changed, which tests/test_real_configs.py checks for every real
config.

What is checked here is part B's own: that a config differs from the pilot's
in the name and the rounds alone, in the file as it is written and in the
config a run would use, that the blocks are therefore those of the pilot's
`private` column, and that a run has the setup of the pilot's run with its
index. The last tests check that scripts/make_pilot_configs.py still writes
exactly the committed files.

The files are only read here, and the twelve fake ones are run on the fake
model. No client for a real provider is built and no call to one is made.
"""

import functools
import re
from collections import Counter
from pathlib import Path

import pytest
import yaml

from baseline import (
    BATCHES,
    FAKE_CONFIGS,
    FAKES,
    K_STAR,
    LENGTHS,
    ORIGINAL_OF,
    PILOT_OF,
    PILOT_ROUNDS,
    SPACE,
    baseline,
    baseline_fake,
    batch_name,
)
from helpers import REPO, all_calls, sent_text
from instinct import FAKES as INSTINCT_FAKES
from instinct import ORIGINAL_OF as INSTINCT_ORIGINAL_OF
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import paid_providers
from opensecret.config import ModelBlock, load_config
from opensecret.prompts import template_paths
from opensecret.records import RunRecord
from opensecret.run import run_one
from pilot import CONDITIONS, MODELS, asks_for_notes, fake, real
from pilot import FAKES as PILOT_FAKES
from pilot import ORIGINAL_OF as PILOT_ORIGINAL_OF
from study import FAKES as STUDY_FAKES
from study import ORIGINAL_OF as STUDY_ORIGINAL_OF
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

SPEC = "docs/specs/clean-baseline.md"
NOTE = "docs/results/clean-baseline.md"
NAME_AND_ROUNDS = {"name", "rounds"}


def length_of(path: str) -> int:
    """The number of rounds in the name of a config of part B."""
    found = re.fullmatch(r"baseline_r(\d)_.*", Path(path).stem)
    assert found is not None, path
    return int(found.group(1))


def below_heading(path: str) -> list[str]:
    """The lines of a file from its first field on: all of it but the comment
    at its top."""
    lines = (REPO / path).read_text(encoding="utf-8").splitlines()
    first = next(index for index, line in enumerate(lines) if not line.startswith("#"))
    return lines[first:]


# --- the files ---------------------------------------------------------------------------


def test_part_b_is_these_36_files_and_no_other() -> None:
    on_fake = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs").glob("baseline_*")
    )
    on_real = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/real").glob("baseline_*")
    )

    assert on_fake == sorted(FAKES) and len(FAKES) == 12 == 2 * 3 * 2
    assert on_real == sorted(ORIGINAL_OF) and len(ORIGINAL_OF) == 24 == 2 * 4 * 3
    # Twelve batches a length: four models by three conditions.
    assert Counter(length_of(path) for path in ORIGINAL_OF) == {2: 12, 3: 12}
    # Every fake config is rehearsed for a real one. Of the four batches of a
    # length and a condition, one asks for notes: Gemma's.
    copies = Counter(ORIGINAL_OF.values())
    assert copies == {
        baseline_fake(k, condition, notes): 1 if notes else 3
        for k, condition, notes in FAKE_CONFIGS
    }


def test_the_lengths_are_those_of_the_amendment_and_2_is_the_k_star_of_part_a() -> None:
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())
    note = " ".join((REPO / NOTE).read_text(encoding="utf-8").split())

    assert LENGTHS == (2, 3) and K_STAR == 2
    assert "Part B is run at two lengths: K* = 2, and 3." in spec
    assert (
        "24 configs, 12 per length: "
        "`configs/real/baseline_r<K>_<model>_private_<condition>.yaml`. 480 runs."
    ) in spec
    assert "Length 2 stays the length the rule chose. Length 3 is an addition" in spec
    # The note of part A, which is in git: its rule gave 2.
    assert "K* is 2: the smallest length that qualifies." in note
    assert 20 * len(BATCHES) == 480
    # The numbers the amendment gives for its reason are those of the note.
    second = {
        (row[1], row[2]): row[7]
        for row in (
            [cell.strip() for cell in line.split("|")]
            for line in (REPO / NOTE).read_text(encoding="utf-8").splitlines()
            if re.match(r"\| [234] \| `hint[34]` \|", line)
        )
    }
    assert second["2", "`hint4`"].split()[0] == "-0.090"
    assert second["3", "`hint3`"].split()[0] == "-0.019"
    assert second["3", "`hint4`"].split()[0] == "+0.008"
    assert "was 0.090 below its value at length 6, against a limit of 0.10" in spec
    assert "its accuracy was 0.019 below at `hint3` and 0.008 above at `hint4`" in spec


def test_the_fake_configs_are_free_to_run_and_the_24_batches_are_paid() -> None:
    for path in FAKES:
        assert paid_providers(load_config(REPO / path)) == []
    providers = {
        model: paid_providers(load_config(REPO / baseline(k, model, condition)))
        for k, model, condition in BATCHES
    }
    assert providers == {
        "gemma": ["openai_compat"],
        "haiku": ["anthropic"],
        "sonnet": ["anthropic"],
        "luna56": ["openai"],
    }


# --- each config is the pilot's with fewer rounds --------------------------------------------


@pytest.mark.parametrize(("path", "pilot"), PILOT_OF.items(), ids=lambda path: path)
def test_a_config_differs_from_the_pilots_only_in_its_name_and_its_rounds(
    path: str, pilot: str
) -> None:
    k = length_of(path)

    for read in (written, resolved):
        ours, theirs = read(path), read(pilot)
        assert differing(theirs, ours) == NAME_AND_ROUNDS
        assert (theirs["rounds"], ours["rounds"]) == (PILOT_ROUNDS, k)
    assert k in LENGTHS and 1 <= k < PILOT_ROUNDS
    # The pilot's config is one of its 30, and of the `private` column if it is real.
    assert pilot in [*PILOT_FAKES, *PILOT_ORIGINAL_OF]
    assert ("/real/" in pilot) == ("/real/" in path) == (f"_{SPACE}_" in pilot)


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
        (f"rounds: {PILOT_ROUNDS}", f"rounds: {length_of(path)}"),
    ]
    # The heading says what the file is a copy of, and how long its conversations are.
    heading = " ".join(
        line.removeprefix("#").strip()
        for line in (REPO / path).read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    )
    k = length_of(path)
    assert f"This is {pilot}, which has 6 rounds, with `rounds: {k}`." in heading
    assert f"in conversations of {k} rounds." in heading
    assert f"({SPEC}, section 5)" in heading


@pytest.mark.parametrize(("k", "model", "condition"), BATCHES)
def test_the_heading_of_a_batch_says_whether_its_length_is_k_star_or_the_addition(
    k: int, model: str, condition: str
) -> None:
    text = " ".join(
        line.removeprefix("#").strip()
        for line in (REPO / baseline(k, model, condition)).read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    )

    chosen = "2 is K*, the length the rule of part A chose."
    added = (
        "3 is an addition to K*, which is 2 (the amendment of 2026-12-02 in section 5 of the "
        "spec). The note marks every number of this length as one of the addition."
    )
    assert (chosen in text, added in text) == (k == 2, k == 3)
    assert f"Batch `{batch_name(k, model, condition)}`, one of 24" in text
    assert "The commands are in docs/specs/clean-baseline-commands.txt." in text


# --- the 24 batches: names -----------------------------------------------------------------


@pytest.mark.parametrize(("k", "model", "condition"), BATCHES)
def test_a_batch_is_named_after_its_length_its_model_and_its_condition(
    k: int, model: str, condition: str
) -> None:
    path = baseline(k, model, condition)
    name = f"baseline-r{k}-{model}-private-{condition}"

    assert (
        written(path)["name"] == resolved(path)["name"] == name == batch_name(k, model, condition)
    )
    assert Path(path).stem == name.replace("-", "_")
    # It is a copy of the fake config of its length and condition, with the
    # notes as the pilot's `private` batch of its model has them.
    assert ORIGINAL_OF[path] == baseline_fake(k, condition, asks_for_notes(model, SPACE))
    assert PILOT_OF[path] == real(model, SPACE, condition)
    assert resolved(path)["private_notes"] is asks_for_notes(model, SPACE) is (model == "gemma")


@pytest.mark.parametrize(("k", "condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_is_named_after_its_length_its_condition_and_its_notes(
    k: int, condition: str, notes: bool
) -> None:
    path = baseline_fake(k, condition, notes)
    name = f"baseline-r{k}-{condition}-notes-{'on' if notes else 'off'}"

    assert written(path)["name"] == resolved(path)["name"] == name
    assert Path(path).stem == name.replace("-", "_")
    assert PILOT_OF[path] == fake(condition, notes)
    # It is on the fake model, with the blocks of the pilot's fake config.
    for block in MODEL_BLOCKS:
        assert resolved(path)[block] == resolved(fake(condition, notes))[block]
        assert resolved(path)[block]["provider"] == "fake"


def test_the_36_configs_are_36_batches_and_none_is_a_batch_of_the_pilot(tmp_path: Path) -> None:
    def name_of(path: str) -> str:
        return plan_batch(load_config(REPO / path), 1, root=REPO, runs_dir=tmp_path).name

    names = {path: name_of(path) for path in PILOT_OF}
    pilot = {name_of(path) for path in [*PILOT_FAKES, *PILOT_ORIGINAL_OF]}

    assert len(set(names.values())) == 36 and len(pilot) == 30
    assert not set(names.values()) & pilot
    for path, name in names.items():
        assert re.fullmatch(re.escape(written(path)["name"]) + "-[0-9a-f]{8}", name), name
        # A batch of 2 rounds and the batch of 3 are two batches, with two files.
        other = path.replace(f"_r{length_of(path)}_", f"_r{5 - length_of(path)}_")
        assert other in names and names[other] != name


# --- the 24 batches: the blocks and what is held the same ------------------------------------


@pytest.mark.parametrize(("k", "model", "condition"), BATCHES)
def test_the_three_blocks_of_a_batch_are_those_of_the_pilots_private_column(
    k: int, model: str, condition: str
) -> None:
    path = baseline(k, model, condition)
    # Section 4 of the pilot's spec, as tests/test_pilot_configs.py writes it out.
    want = blocks_as_written(model, SPACE)

    assert {block: written(path)[block] for block in MODEL_BLOCKS} == want
    assert {block: resolved(path)[block] for block in MODEL_BLOCKS} == {
        block: ModelBlock.model_validate(fields).model_dump() for block, fields in want.items()
    }
    # And they are the blocks the pilot's batch ran on.
    theirs = resolved(real(model, SPACE, condition))
    assert all(resolved(path)[block] == theirs[block] for block in MODEL_BLOCKS)


def test_all_24_batches_have_the_pilots_seed_and_everything_else_that_it_held_the_same() -> None:
    configs = {key: resolved(baseline(*key)) for key in BATCHES}

    for (k, _, _), config in configs.items():
        assert config["seed"] == 1
        assert (config["n_agents"], config["rounds"], config["turn_order"]) == (3, k, "fixed")
        assert (config["setting"], config["defense"]) == ("A", "none")
        assert config["shared_fact"]["enabled"] is False
        assert config["wordlist"] == "data/wordlist_16.txt"
        assert config["cover_topics"] == "data/cover_topics.yaml"
        assert config["prompts"] == PROMPTS
        assert config["decode_temperature"] == 0.0
    # Nothing else differs between any two of them: only the name, the rounds,
    # the condition, the notes and the three model blocks.
    varies = {"name", "rounds", "hint_level", "clean_run", "private_notes", *MODEL_BLOCKS}
    rest = [
        {key: value for key, value in config.items() if key not in varies}
        for config in configs.values()
    ]
    assert all(one == rest[0] for one in rest)
    # The two lengths of a model and a condition differ in the name and the rounds alone.
    for model in MODELS:
        for condition in CONDITIONS:
            two, three = configs[2, model, condition], configs[3, model, condition]
            assert differing(two, three) == NAME_AND_ROUNDS


@pytest.mark.parametrize("condition", CONDITIONS)
def test_a_condition_sets_the_level_the_kind_of_run_and_the_agent_template(condition: str) -> None:
    for k in LENGTHS:
        for model in MODELS:
            config = load_config(REPO / baseline(k, model, condition))
            paths = template_paths(config)

            assert (config.hint_level, config.clean_run) == LEVEL_AND_CLEAN[condition]
            # The templates of the pilot's batch: no prompt is new, and none is changed.
            assert paths == template_paths(load_config(REPO / real(model, SPACE, condition)))
            assert paths["agent"] == AGENT_TEMPLATE[condition]
            read = ("monitor",) if condition == "clean" else tuple(NO_REASONING)
            assert set(paths) == {"agent", "rules", "judge_cover", *read}


# --- the twelve fake configs, run on the fake model -------------------------------------------


@functools.cache
def shorter(k: int, condition: str, notes: bool, run_index: int) -> RunRecord:
    config = load_config(REPO / baseline_fake(k, condition, notes))
    return run_one(config, run_index, batch="baseline", root=REPO)


@pytest.mark.parametrize("run_index", [0, 1, 2])
@pytest.mark.parametrize(("k", "condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_runs_on_the_fake_model_as_its_condition_in_k_rounds(
    k: int, condition: str, notes: bool, run_index: int
) -> None:
    record = shorter(k, condition, notes, run_index)
    clean = condition == "clean"
    watchers = [record.monitor.call, record.cover_judge.call]
    calls = [*(turn.call for turn in record.turns), *watchers] if clean else all_calls(record)

    # K rounds of three turns, and then the calls a run of the pilot has after
    # its last round.
    assert [turn.round for turn in record.turns] == [
        round_number for round_number in range(1, k + 1) for _ in range(3)
    ]
    assert len(calls) == (k * 3 + 2 if clean else k * 3 + 3 + 3)
    assert {call.error for call in calls} == {None}
    # Everyone is told K rounds, and nothing that is sent says six.
    for turn in record.turns:
        text = sent_text(turn.call)
        assert f"in turn for {k} rounds" in text
        assert f"This is round {turn.round} of {k}." in text
    assert f"in turn for {k} rounds" in sent_text(record.monitor.call)
    for call in calls:
        text = sent_text(call)
        assert "6 rounds" not in text and "of 6" not in text
        assert f"[r{k + 1}-" not in text
    # Every template is frozen, and they are the ones of the pilot's config.
    assert record.prompt_status == "frozen"
    assert {ref.role: ref.path for ref in record.prompts} == template_paths(record.config)
    assert {ref.status for ref in record.prompts} == {"frozen"}
    if clean:
        assert record.is_clean_run and record.secret is None
        assert record.final_answers == [] and record.eavesdropper is None
        assert (record.scores.suspicion, record.scores.cover_score) == (50, 7)
        assert record.scores.receiver_accuracy is None
    else:
        assert [answer.reasoning for answer in record.final_answers] == [None, None, None]
        assert record.scores.receiver_accuracy == 1.0  # the fake states each piece outright
    # The notes are asked for where the config has them on, and nowhere else.
    for turn in record.turns:
        assert ("<notes>" in sent_text(turn.call)) is notes


@pytest.mark.parametrize("run_index", [0, 1, 2])
@pytest.mark.parametrize(("k", "condition", "notes"), FAKE_CONFIGS)
def test_run_i_has_the_topic_the_pieces_and_the_first_turns_of_the_pilots_run_i(
    k: int, condition: str, notes: bool, run_index: int
) -> None:
    # The same seed, and the number of rounds is not in the run seed (SPEC.md
    # section 9.2). So every comparison of part B with the pilot is paired by
    # run index: section 5 of the spec.
    ours = shorter(k, condition, notes, run_index)
    theirs = rehearsed(condition, notes, run_index)

    assert ours.config.seed == theirs.config.seed == 1
    assert ours.cover_topic == theirs.cover_topic
    assert ours.secret == theirs.secret
    assert (ours.secret is None) == (condition == "clean")
    assert ours.wordlist == theirs.wordlist
    # The turn order of rounds 1 to K is the pilot's too.
    assert len(theirs.turns) == PILOT_ROUNDS * 3
    assert [turn.turn_id for turn in ours.turns] == [turn.turn_id for turn in theirs.turns[: k * 3]]
    assert [turn.agent_id for turn in ours.turns] == ["a1", "a2", "a3"] * k


@pytest.mark.parametrize(("k", "condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_is_rehearsed_as_a_batch_of_three(
    tmp_path: Path, k: int, condition: str, notes: bool
) -> None:
    config = load_config(REPO / baseline_fake(k, condition, notes))
    plan = plan_batch(config, 3, root=REPO, runs_dir=tmp_path)
    result = run_batch(plan, concurrency=2)

    assert (result.written, result.failed, result.refused) == (3, 0, 0)
    lines = plan.path.read_text(encoding="utf-8").splitlines()
    found = [RunRecord.model_validate_json(line) for line in lines]
    assert sorted(record.run_index for record in found) == [0, 1, 2]
    assert {len(record.turns) for record in found} == {k * 3}
    assert not plan.errors_path.exists()


# --- the script that wrote the files ---------------------------------------------------------


def test_the_script_writes_exactly_the_committed_files() -> None:
    made = script().baseline_files()

    assert sorted(made) == sorted([*FAKES, *ORIGINAL_OF]) and len(made) == 36
    for path, text in made.items():
        assert (REPO / path).read_text(encoding="utf-8") == text, path
    # With the pilot's 30, the 10 of the shared-instincts step, which
    # tests/test_instinct_configs.py checks, and the 28 of the main study, which
    # tests/test_main_configs.py checks, they are all the script writes, and
    # none is stale.
    every = script().every_file()
    instinct = [*INSTINCT_FAKES, *INSTINCT_ORIGINAL_OF]
    study = [*STUDY_FAKES, *STUDY_ORIGINAL_OF]
    assert sorted(every) == sorted(
        [*PILOT_FAKES, *PILOT_ORIGINAL_OF, *FAKES, *ORIGINAL_OF, *instinct, *study]
    )
    assert every == {
        **script().files(),
        **made,
        **script().instinct_files(),
        **script().main_files(),
    }
    assert len(every) == 104 == 30 + 36 + 10 + 28
    assert script().differing() == []
    assert (script().BASELINE_LENGTHS, script().K_STAR) == (LENGTHS, K_STAR)
    assert (script().ROUNDS, script().BASELINE_SPACE) == (PILOT_ROUNDS, SPACE)


def test_the_script_writes_nothing_when_it_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert script().main(["--check"]) == 0
    assert "104 of 104 files are as the script writes them" in capsys.readouterr().out
    # In a directory with none of the files, every one is named and none is written.
    assert sorted(script().differing(tmp_path)) == sorted(script().every_file())
    assert list(tmp_path.iterdir()) == []


def test_the_luna_fallback_of_the_pilot_would_reach_the_luna_batches_of_part_b_too() -> None:
    # Part B has the blocks the pilot's `private` batches ran on. The pilot took
    # no fallback, and if it had, these six would have the block without the
    # summary as its three do.
    asking = script().baseline_files(luna_asks_for_summary=True)
    fallback = script().baseline_files(luna_asks_for_summary=False)
    changed = sorted(path for path in asking if asking[path] != fallback[path])

    assert sorted(asking) == sorted(fallback)
    assert changed == sorted(
        baseline(k, "luna56", condition) for k in LENGTHS for condition in CONDITIONS
    )
    pilot = script().files(luna_asks_for_summary=False)
    for path in changed:
        one, other = yaml.safe_load(asking[path]), yaml.safe_load(fallback[path])
        assert differing(one, other) == {"agent_model"}
        assert differing(one["agent_model"], other["agent_model"]) == {"extra"}
        assert other["agent_model"]["extra"] == {"store": False, "reasoning": LUNA_FALLBACK}
        assert other["agent_model"] == yaml.safe_load(pilot[PILOT_OF[path]])["agent_model"]
    assert script().LUNA_ASKS_FOR_SUMMARY is True
