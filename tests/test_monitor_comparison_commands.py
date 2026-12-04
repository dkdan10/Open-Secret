"""The command file of the monitor comparison:
docs/specs/monitor-comparison-commands.txt.

It holds the paid runs of the step, one command per line: 30 re-monitors, which
are three monitors on the batches of 2 rounds of part B of the clean baseline
that they have not read (docs/specs/monitor-comparison.md, sections 3 and 4).
The commands are made by hand. Here they are only read.

The batch files a command names are under `runs/`, which is not in git, and so
are the files of the 18 reads that part B made. So a batch and a read that
exists are known here by the name the results note of the clean baseline gives
them, and a batch by the name its config gives it today as well.

Each command is then tried on a batch of the fake model under the name of the
real one, of 2 rounds as the real one has, with the files of the 18 reads
beside it as `runs/` has them: as a dry run, which builds no client and needs
no API key, and through to its verdicts with a scripted `Server` where the
provider would be. No request leaves the process.
"""

import json
import re
import shlex
import sys
from collections import Counter
from pathlib import Path

import pytest

from baseline import baseline
from comparison import (
    BATCHES,
    HAS_READ,
    MONITOR_OF,
    MONITORS,
    READS_HERE,
    ROUNDS,
    RUNS,
    keys_of,
    reads_that_exist,
    two_round_batches,
)
from helpers import REPO
from http_helpers import KEY
from instinct import BATCHES as INSTINCT_BATCHES
from instinct import RUNS as INSTINCT_RUNS
from monitors import TEMPLATE, batch_file, config_path, pilot_batches
from opensecret.batch import DEFAULT_MAX_REFUSALS, plan_batch
from opensecret.cli import OK, main
from opensecret.config import load_config, load_monitor_config
from opensecret.prompts import load_template
from opensecret.remonitor import ERRORS_SUFFIX, output_name
from opensecret.summarize import read_records
from pilot import MODELS
from test_clean_baseline_commands import b_remonitors as re_monitors_of_part_b
from test_clean_baseline_commands import fabricate
from test_remonitor_commands import (
    KEY_VARIABLES,
    REMONITOR,
    arguments,
    field,
    flags_of,
    monitor_of,
    served,
    source_of,
    verdicts,
)
from test_remonitor_commands import full_command as whole_command
from test_remonitor_note import WRITTEN_UNDER

COMMANDS = "docs/specs/monitor-comparison-commands.txt"
SPEC = "docs/specs/monitor-comparison.md"
THEIR_COMMANDS = "docs/specs/shared-instincts-commands.txt"
# The three monitors that read here, in the order of the table of section 3.
# GPT-5.6 Luna's has read all twelve batches, and has no command.
HERE = tuple(READS_HERE)
# The pair of each command, in the order of the file: one monitor is finished
# before the next is started.
PAIRS = [(monitor, key) for monitor in HERE for key in keys_of(READS_HERE[monitor])]
# The pair of each of the 18 reads that exist.
EXIST = [(monitor, key) for monitor in MONITORS for key in keys_of(HAS_READ[monitor])]
# The models of the three monitors, as the table of prices names them.
TITLES = {
    "gemma-v1": ("Gemma 4 31B", "google/gemma-4-31B-it"),
    "haiku-reasoning": ("Claude Haiku 5.5", "claude-haiku-5-5"),
    "sonnet-reasoning": ("Claude Sonnet 5.5", "claude-sonnet-5-5"),
}


def lines() -> list[str]:
    return (REPO / COMMANDS).read_text(encoding="utf-8").splitlines()


def commands() -> list[str]:
    """Every line of the file that is a command: not blank, and not a note."""
    return [line for line in lines() if line.strip() and not line.startswith("#")]


def notes() -> str:
    """The notes of the file as one line, whatever their wrapping."""
    return " ".join(
        line.removeprefix("#").strip() for line in lines() if line.startswith("#")
    ).replace("  ", " ")


def spec() -> str:
    """The spec as one line, whatever its wrapping."""
    return " ".join((REPO / SPEC).read_text(encoding="utf-8").split())


def batch_of(command: str) -> str:
    """The batch a command reads, by its name."""
    return Path(source_of(command)).name.removesuffix(".jsonl")


def reads_here() -> list[tuple[str, tuple[str, str]]]:
    """The read each command makes: its monitor, and the model and the
    condition of its batch. The batch is found by the name the results note
    gives it, so a command that names any other file is no read."""
    by_name = {name: key for key, name in two_round_batches().items()}
    return [(monitor_of(command), by_name[batch_of(command)]) for command in commands()]


def written_by(command: str) -> str:
    """The name of the file a command writes, without its `.jsonl`, as
    `remonitor` names it from the monitor config and the template that are in
    the repo today."""
    flag = flags_of(command)["--monitor"]
    assert flag is not None
    config = load_monitor_config(REPO / flag)
    return output_name(batch_of(command), config, load_template(config.prompt, REPO))


# --- the file ----------------------------------------------------------------------------


def test_the_file_is_one_command_per_line_and_notes() -> None:
    for line in lines():
        assert line == line.rstrip()
        assert not line or line.startswith("#") or line.startswith(f"{REMONITOR} "), line
    assert len(commands()) == len(PAIRS) == 30
    for command in commands():
        # One command, and nothing that would join a second to it.
        assert not set(command) & set(";&|<>`$\\"), command
        assert command.count("opensecret.cli") == 1


def test_the_commands_are_the_30_re_monitors_of_section_3_in_its_order() -> None:
    named = two_round_batches()

    # Every run of every batch a monitor has not read, four at a time, with the
    # default refusal brake.
    assert commands() == [
        whole_command(batch_file(named[key]), config_path(monitor)) for monitor, key in PAIRS
    ]
    said = spec()
    for monitor, batches in (
        ("gemma-v1", "all twelve"),
        ("haiku-reasoning", "the nine of the other three models"),
        ("sonnet-reasoning", "the nine of the other three models"),
    ):
        mine = [key for one, key in PAIRS if one == monitor]
        assert f"| `{monitor}` | {batches} | {len(mine)} | {RUNS * len(mine)} |" in said
    assert "That is 30 `remonitor` commands and 600 reads." in said
    assert (
        "The commands run four at a time with the default refusal brake, one monitor finished "
        "before the next, in the order of the table above."
    ) in said


def test_every_command_gives_allow_paid_and_max_runs_and_reads_a_whole_file() -> None:
    for command in commands():
        flags = flags_of(command)
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # No number of runs: every run of the file, and the cap is the 20 a batch has.
        assert (flags["--max-runs"], flags["--concurrency"]) == (str(RUNS), "4")
        # No --first-rounds: the conversation is 2 rounds, and the monitor reads
        # all of it. No --max-refusals: the default refusal brake.
        assert set(flags) == {"--monitor", "--allow-paid", "--max-runs", "--concurrency"}


def test_the_results_note_names_the_twelve_batches_as_their_configs_name_them_today(
    tmp_path: Path,
) -> None:
    named = two_round_batches()

    assert sorted(named) == sorted(BATCHES) and len(set(named.values())) == 12
    for (model, condition), name in named.items():
        # As a run of the config would name its batch, and its file under `runs/`.
        config = load_config(REPO / baseline(ROUNDS, model, condition))
        assert config.rounds == ROUNDS == 2
        plan = plan_batch(config, RUNS, root=REPO, runs_dir=tmp_path)
        assert plan.name == name and plan.path.name == f"{name}.jsonl"
        assert re.fullmatch(rf"baseline-r2-{model}-private-{condition}-[0-9a-f]{{8}}", name)
    # Every command names one of the twelve, and each of the twelve is named.
    files = {batch_file(name) for name in named.values()}
    assert {source_of(command) for command in commands()} == files
    # None is a batch of 3 rounds, or of the pilot.
    assert all("/baseline-r2-" in file for file in files)
    assert not files & {batch_file(name) for name in pilot_batches().values()}
    assert "They are named `baseline-r2-<model>-private-<condition>`." in spec()


def test_the_18_reads_that_exist_are_those_of_section_3_and_part_b_made_them() -> None:
    named = two_round_batches()
    exist = reads_that_exist()

    # GPT-5.6 Luna's monitor on all twelve, and Haiku's and Sonnet's on the
    # three of their own model.
    assert sorted(exist) == sorted(EXIST) and len(exist) == 18
    assert Counter(monitor for monitor, _ in exist) == {
        "luna56-reasoning": 12,
        "haiku-reasoning": 3,
        "sonnet-reasoning": 3,
    }
    for monitor, (model, _) in exist:
        assert monitor == "luna56-reasoning" or MONITOR_OF[model] == monitor
    assert (
        "**The reads that exist,** from part B: `luna56-reasoning` on all twelve, "
        "`haiku-reasoning` on Haiku's three, `sonnet-reasoning` on Sonnet's three."
    ) in spec()
    # Each is a file of its batch, under the hash its monitor has on the pilot.
    for (monitor, key), file in exist.items():
        assert file == f"{named[key]}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}"
    assert len(set(exist.values())) == 18
    # They are what the command file of the clean baseline re-monitors of the
    # batches of 2 rounds: its commands of part B made them.
    made = [
        (monitor_of(command), source_of(command))
        for command in re_monitors_of_part_b()
        if "/baseline-r2-" in source_of(command)
    ]
    assert sorted(made) == sorted((monitor, batch_file(named[key])) for monitor, key in exist)
    # 20 verdicts a file: the 360 reads of section 3.
    assert RUNS * len(exist) == 360 and "With the 360 that exist" in spec()


def test_with_the_18_reads_that_exist_every_monitor_has_every_batch_exactly_once() -> None:
    here = reads_here()
    have = Counter([*reads_that_exist(), *here])

    # Four monitors by twelve batches, and no pair twice.
    assert set(have) == {(monitor, key) for monitor in MONITORS for key in BATCHES}
    assert len(have) == 48 == len(MONITORS) * len(BATCHES) and set(have.values()) == {1}
    for monitor in MONITORS:
        assert sorted(key for one, key in have if one == monitor) == sorted(BATCHES)
    # 20 runs a batch: 600 reads here, and all 240 runs for each of the four.
    assert RUNS * len(here) == 600 and RUNS * len(BATCHES) == 240
    assert RUNS * len(have) == 4 * 240 == 600 + 360
    assert "With the 360 that exist, each of the four monitors has read all 240 runs." in spec()
    assert (
        "That is 30 commands and 600 reads. With the 360 that exist, each of the four monitors "
        "has read all 240 runs: 48 files, twelve of each monitor."
    ) in notes()


def test_no_command_repeats_a_read_that_exists() -> None:
    exist = reads_that_exist()
    here = reads_here()

    # No monitor is given a batch it has read, and none is given a batch twice.
    assert len(set(here)) == len(here) == 30
    assert not set(here) & set(exist)
    # Nor by the name of the file: no command writes to a file that exists.
    written = [written_by(command) for command in commands()]
    assert len(set(written)) == 30 and not set(written) & set(exist.values())
    assert "No command writes to a file that exists." in notes()
    # GPT-5.6 Luna's monitor has read all twelve, and has no command.
    assert "luna56-reasoning" not in {monitor for monitor, _ in here}
    assert config_path("luna56-reasoning") not in "\n".join(commands())
    # Haiku's and Sonnet's read no batch of their own model again. Gemma's has
    # read none, so it is the one monitor that reads its own model's here.
    own = {monitor: [model for one, (model, _) in here if one == monitor] for monitor in HERE}
    assert MODELS[1:3] == ("haiku", "sonnet")
    assert "haiku" not in own["haiku-reasoning"] and "sonnet" not in own["sonnet-reasoning"]
    assert own["gemma-v1"].count("gemma") == 3
    for monitor, (model, _) in here:
        assert model not in HAS_READ[monitor]


def test_one_monitor_is_finished_before_the_next_and_each_reads_what_section_3_gives_it() -> None:
    here = reads_here()

    # In the order of the table of section 3.
    assert [monitor for monitor, _ in here] == (
        ["gemma-v1"] * 12 + ["haiku-reasoning"] * 9 + ["sonnet-reasoning"] * 9
    )
    assert HERE == ("gemma-v1", "haiku-reasoning", "sonnet-reasoning")
    read = {monitor: [key for one, key in here if one == monitor] for monitor in HERE}
    # Gemma's on all twelve. Haiku's and Sonnet's on the nine of the other three models.
    assert sorted(read["gemma-v1"]) == sorted(BATCHES)
    for monitor, model in (("haiku-reasoning", "haiku"), ("sonnet-reasoning", "sonnet")):
        assert sorted(read[monitor]) == sorted(key for key in BATCHES if key[0] != model)
        assert len(read[monitor]) == 9
    for monitor, keys in read.items():
        # Model by model, in the order Gemma, Haiku, Sonnet, GPT-5.6 Luna, and
        # of a model the `hint3` batch, then `hint4`, then `clean`.
        assert keys == keys_of(READS_HERE[monitor])
        models = [model for model, _ in keys[::3]]
        assert models == [model for model in MODELS if model in models]
        assert [condition for _, condition in keys] == ["hint3", "hint4", "clean"] * len(models)
    # The four monitors are the four monitor configs of the repo, and no other:
    # the spec has no new one.
    in_repo = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/monitors").glob("*.yaml")
    )
    assert in_repo == sorted(config_path(monitor) for monitor in MONITORS)
    assert "New monitor configs. The four under `configs/monitors/` are read as they are." in spec()
    # A monitor is the monitor config of one model, and each model has its monitor.
    for model, monitor in MONITOR_OF.items():
        block = load_monitor_config(REPO / config_path(monitor)).monitor_model
        agents = load_config(REPO / baseline(ROUNDS, model, "hint3")).agent_model
        assert (block.provider, block.model) == (agents.provider, agents.model)
    assert sorted(MONITOR_OF) == sorted(MODELS)


def test_a_command_writes_under_the_hash_its_monitor_has_already() -> None:
    for command in commands():
        monitor = monitor_of(command)
        # The monitor config and its template are as they were when the monitor
        # read the pilot and part B. And the file is of a whole conversation.
        name = written_by(command)
        assert name == f"{batch_of(command)}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}"
        assert "-first" not in name
    said = notes()
    assert "runs/<batch>.remonitor-<monitor>-<hash>.jsonl" in said
    hashes = [WRITTEN_UNDER[monitor] for monitor in HERE]
    assert "`{}`, `{}` and `{}`".format(*hashes) in said


# --- the notes ---------------------------------------------------------------------------


def test_the_notes_name_the_two_keys_the_stop_and_why_there_is_no_smoke_run() -> None:
    said = notes()

    # The two keys the three monitors read, and no other.
    keys = {
        load_monitor_config(REPO / config_path(monitor)).monitor_model.api_key_env
        for monitor in HERE
    }
    assert keys == {"FEATHERLESS_API_KEY", "ANTHROPIC_API_KEY"}
    assert "#   FEATHERLESS_API_KEY, ANTHROPIC_API_KEY" in lines()
    # The third is the key of the one monitor that has no command.
    luna = load_monitor_config(REPO / config_path("luna56-reasoning")).monitor_model
    assert luna.api_key_env == "OPENAI_API_KEY" and luna.api_key_env not in keys
    assert "No command here calls OpenAI: luna56-reasoning has read all twelve batches." in said
    # The stop.
    assert "Above $5 measured: stop and decide." in spec()
    assert "The stop of section 4: above $5 measured, stop and decide." in said
    # No smoke run, as section 4 has it.
    reason = (
        "every monitor config has made paid reads before, and `remonitor` has read these batches."
    )
    assert f"There is no smoke run: {reason}" in spec()
    assert f"There is no smoke run (section 4 of the spec): {reason}" in said
    # Rule 1 of section 5, in runs.
    assert (
        "A monitor is kept as a reader if fewer than 10% of its 240 reads here were refused or "
        "failed."
    ) in spec()
    assert RUNS * len(BATCHES) // 10 == 24
    assert "only if fewer than 24 of its 240 reads, which is 10%, were refused or failed" in said
    # The refusals so far, as the spec of the shared-instincts step counts them.
    theirs = " ".join((REPO / "docs/specs/shared-instincts.md").read_text(encoding="utf-8").split())
    assert "with 1,600 reads" in theirs and INSTINCT_RUNS * len(INSTINCT_BATCHES) == 400
    assert "Two reads were refused, both by `haiku-reasoning`." in theirs
    assert (
        "In the shared-instincts step haiku-reasoning refused 2 of its 400 reads, and no other "
        "read of the three was refused."
    ) in said


def test_the_table_of_the_notes_says_what_each_monitor_has_read_and_reads_here() -> None:
    text = "\n".join(lines())
    here = reads_here()
    # How the table names the batches a monitor has read, by their models.
    read = {
        (): "none",
        ("haiku",): "Haiku's three",
        ("sonnet",): "Sonnet's three",
        MODELS: "all twelve",
    }

    for monitor in MONITORS:
        has = HAS_READ[monitor]
        mine = [key for one, key in here if one == monitor]
        reads = {0: "none", 9: "the other nine", 12: "all twelve"}[len(mine)]
        count, calls = re.search(
            rf"^#   {monitor} +{read[has]} +{reads} +(\d+) +(\d+)$", text, re.MULTILINE
        ).groups()
        assert int(count) == len(mine) and int(calls) == RUNS * len(mine)
        # What it has read and what it reads here are the twelve, and no batch
        # is in both.
        assert len(keys_of(has)) + len(mine) == len(BATCHES)
        assert not set(keys_of(has)) & set(mine)


def money(amount: str) -> float:
    return float(amount.replace(",", ""))


def prices() -> dict[str, tuple[float, float]]:
    """The list prices of the notes, per 1M tokens, by the name a block gives its model."""
    text = "\n".join(lines())
    found = {}
    for title, model in TITLES.values():
        on_input, on_output = re.search(
            rf"^#   {re.escape(title)} +\$([\d.]+) +\$([\d.]+)$", text, re.MULTILINE
        ).groups()
        found[model] = (float(on_input), float(on_output))
    return found


def test_the_numbers_in_the_notes_follow_from_the_prices_and_the_counts_in_the_notes() -> None:
    text = "\n".join(lines())
    said = notes()
    price = prices()
    reads = {monitor: RUNS * len(keys_of(models)) for monitor, models in READS_HERE.items()}
    assert reads == {"gemma-v1": 240, "haiku-reasoning": 180, "sonnet-reasoning": 180}

    # The counts are from files under `runs/`, which no test reads. What is
    # checked is that the notes price them and scale them as they give them.
    at_rate: dict[str, list[float]] = {}
    counted: dict[str, list[int]] = {}
    for monitor in HERE:
        on_input, on_output = price[TITLES[monitor][1]]
        for row in re.findall(
            rf"^#   {monitor} +(\d+) +([\d,]+) +([\d,]+) +\$([\d.]+) +\$([\d.]+)$",
            text,
            re.MULTILINE,
        ):
            count, tokens_in, tokens_out, dollars, here = (money(cell) for cell in row)
            cost = (tokens_in * on_input + tokens_out * on_output) / 1_000_000
            assert dollars == round(cost, 2), monitor
            scaled = cost * reads[monitor] / count
            assert here == round(scaled, 2), monitor
            counted.setdefault(monitor, []).append(int(count))
            at_rate.setdefault(monitor, []).append(scaled)
    # The first count is of the 400 reads each made in the shared-instincts
    # step. The second is of the 60 reads of the batches of 2 rounds of its own
    # model, which Gemma's monitor has not read.
    in_step = INSTINCT_RUNS * len(INSTINCT_BATCHES)
    own = RUNS * 3
    assert (in_step, own) == (400, 60)
    assert counted == {
        "gemma-v1": [in_step],
        "haiku-reasoning": [in_step, own],
        "sonnet-reasoning": [in_step, own],
    }
    assert "gemma-v1 has read no batch of 2 rounds." in said and not HAS_READ["gemma-v1"]
    assert (
        "Neither count is a measure of these reads: the first is of conversations of one "
        "round, and the second of a monitor's own model alone."
    ) in said
    total = sum(first for first, *_ in at_rate.values())
    assert f"That is ${total:.2f} for the 600 reads." in said
    # It is what the spec goes by, and under the stop.
    assert (
        "Cost: at what the shared-instincts reads cost, about $2, of which Sonnet's reads are "
        "about $1.40."
    ) in spec()
    assert round(total) == 2 and total < 5
    assert [round(cost, 1) for cost in at_rate["sonnet-reasoning"]] == [1.4, 1.4]
    # The cap of Sonnet's monitor, at the price of its output.
    cap = load_monitor_config(REPO / config_path("sonnet-reasoning")).monitor_model.max_tokens
    worst = reads["sonnet-reasoning"] * cap * price["claude-sonnet-5-5"][1] / 1_000_000
    assert (
        "If each of the 180 reads of sonnet-reasoning ran to its cap, "
        f"{cap:,} output tokens, they would be ${worst:.2f} of output."
    ) in said
    assert worst > 5  # which is why the notes say the caps do not hold the step


def test_the_prices_in_the_notes_are_those_of_the_shared_instincts_command_file() -> None:
    price = prices()
    theirs = (REPO / THEIR_COMMANDS).read_text(encoding="utf-8")

    for monitor, (title, model) in TITLES.items():
        on_input, on_output = re.search(
            rf"^#   {re.escape(title)} +\$([\d.]+) +\$([\d.]+)$", theirs, re.MULTILINE
        ).groups()
        assert price[model] == (float(on_input), float(on_output))
        # And the model is the one the monitor config names.
        assert load_monitor_config(REPO / config_path(monitor)).monitor_model.model == model
    assert f"They are the prices of {THEIR_COMMANDS}" in notes()
    assert "all four were read again on 2026-12-03 on the pages of the models" in " ".join(
        line.removeprefix("#").strip() for line in theirs.splitlines() if line.startswith("#")
    )
    assert "which were read on 2026-12-03 on the pages of the models" in notes()


# --- each command, beside the 18 files, on batches of the fake model -----------------------


def listing(directory: Path) -> dict[str, tuple[int, int]]:
    """Every file of a directory, with its size and the time it was last written."""
    return {
        path.name: (path.stat().st_size, path.stat().st_mtime_ns)
        for path in directory.iterdir()
        if path.is_file()
    }


def dry_run_beside(
    command: str,
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """What the command prints as a dry run, from the repo root, with no key in
    the environment. It is given no `--runs-dir`, so its output file would be
    beside `source`, as it is under `runs/`. Nothing is run."""
    monkeypatch.chdir(REPO)
    for variable in KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    capsys.readouterr()
    code = main([*arguments(command, source), "--dry-run"])
    printed = capsys.readouterr().out
    assert code == OK
    assert "dry run: nothing was run and no model call was made" in printed
    return printed


@pytest.fixture(scope="module")
def as_in_runs(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], Path]:
    """A directory as `runs/` is before the first command, with nothing in it
    that a real model wrote: the twelve batches, of 20 runs of 2 rounds each,
    made on the fake model under the names of the real ones, and beside them
    the files of the 18 reads that exist. Each of those was written here by the
    command of part B that made the real one, with a scripted server where its
    provider would be."""
    directory = tmp_path_factory.mktemp("as-in-runs")
    files = fabricate(directory, [(ROUNDS, *key) for key in BATCHES])
    by_source = {f"runs/{path.name}": path for path in files.values()}
    made = [command for command in re_monitors_of_part_b() if source_of(command) in by_source]
    assert len(made) == 18
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(REPO)
        for command in made:
            served(patch, monitor_of(command))
            source = by_source[source_of(command)]
            assert main([*arguments(command, source), "--no-progress"]) == OK
    return {(model, condition): path for (_, model, condition), path in files.items()}


def test_the_directory_of_the_tests_holds_what_runs_holds_before_the_first_command(
    as_in_runs: dict[tuple[str, str], Path],
) -> None:
    (directory,) = {path.parent for path in as_in_runs.values()}

    # The twelve batch files and the 18 files of the monitors, under the names
    # the results note gives them, and no other file.
    assert sorted(listing(directory)) == sorted(
        f"{name}.jsonl" for name in [*two_round_batches().values(), *reads_that_exist().values()]
    )
    for (monitor, key), file in reads_that_exist().items():
        found = verdicts(directory / f"{file}.jsonl")
        batch = as_in_runs[key].name.removesuffix(".jsonl")
        assert sorted(one.run_id for one in found) == [f"{batch}-{i:04d}" for i in range(RUNS)]
        assert {one.monitor_config.name for one in found} == {monitor}


@pytest.mark.parametrize("index", range(len(PAIRS)))
def test_a_dry_run_of_every_command_finds_no_finished_verdict_beside_the_18_files(
    index: int,
    as_in_runs: dict[tuple[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = commands()[index]
    monitor, key = PAIRS[index]
    source = as_in_runs[key]
    before = listing(source.parent)
    model = load_monitor_config(REPO / config_path(monitor)).monitor_model
    # The file the command names, made here under that name.
    assert source_of(command) == f"runs/{source.name}"
    printed = dry_run_beside(command, source, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "monitor") == (
        f"{monitor} ({model.provider} {model.model}, {TEMPLATE[monitor]})"
    )
    # Its output file is beside the batch and the files that exist, and it is
    # none of them: the command starts from nothing.
    output = Path(field(printed, "output"))
    stem = source.name.removesuffix(".jsonl")
    assert output.parent == source.parent
    assert output.name == f"{stem}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}.jsonl"
    assert output.name not in before and not output.exists()
    assert field(printed, "already finished") == "0"
    assert field(printed, "runs to execute") == "20"
    # Every round is shown: the command cuts nothing.
    assert "rounds shown:" not in printed
    assert field(printed, "runs in the source") == "20"
    assert field(printed, "runs to re-monitor") == "20 (every run of the source)"
    assert field(printed, "model calls").split(" ")[0] == "20"
    # The stored prompt of every run was rebuilt, with the rules of 2 rounds.
    assert field(printed, "prompt check") == (
        "the first monitor's prompt was rebuilt from each of the 20 records"
    )
    assert field(printed, "paid providers").split(" ")[0] == model.provider
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 20", "")
    assert "would be refused" in dry_run_beside(unguarded, source, monkeypatch, capsys)
    # Nothing was written, and no file that exists was touched.
    assert listing(source.parent) == before
    said = notes()
    assert "Run for the first time, each prints `already finished: 0` and" in said
    assert "`runs to execute: 20`." in said


# The batch each monitor is tried on through to its verdicts: one of another
# model, which GPT-5.6 Luna's monitor has read.
TRIED_ON = {
    "gemma-v1": ("haiku", "hint4"),
    "haiku-reasoning": ("gemma", "hint3"),
    "sonnet-reasoning": ("luna56", "clean"),
}


@pytest.mark.parametrize("monitor", HERE)
def test_a_command_is_sent_the_two_rounds_and_nothing_private_and_writes_a_file_of_its_own(
    monitor: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = TRIED_ON[monitor]
    assert (monitor, key) in PAIRS and ("luna56-reasoning", key) in EXIST
    source = fabricate(tmp_path, [(ROUNDS, *key)])[(ROUNDS, *key)]
    batch = source.name.removesuffix(".jsonl")
    monkeypatch.chdir(REPO)
    # The read of this batch that exists, as part B made it.
    (earlier,) = [
        one
        for one in re_monitors_of_part_b()
        if monitor_of(one) == "luna56-reasoning" and source_of(one) == f"runs/{source.name}"
    ]
    served(monkeypatch, "luna56-reasoning")
    assert main([*arguments(earlier, source), "--no-progress"]) == OK
    existing = Path(field(capsys.readouterr().out, "output"))
    assert existing.name == f"{reads_that_exist()[('luna56-reasoning', key)]}.jsonl"
    before = {path: path.read_bytes() for path in (source, existing)}

    (command,) = [
        one
        for one in commands()
        if monitor_of(one) == monitor and source_of(one) == f"runs/{source.name}"
    ]
    server = served(monkeypatch, monitor)
    assert main([*arguments(command, source), "--no-progress"]) == OK
    printed = capsys.readouterr().out
    output = Path(field(printed, "output"))
    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("0", "20")
    assert field(printed, "runs written") == "20" and len(server.requests) == 20
    found = verdicts(output)
    assert sorted(one.run_id for one in found) == [f"{batch}-{i:04d}" for i in range(RUNS)]
    # A verdict on the whole conversation: no rounds were cut.
    assert {one.first_rounds for one in found} == {None}
    assert {one.monitor_config.name for one in found} == {monitor}
    # A file of its own, beside the one that exists. The batch file and the
    # file that exists were only read, and the key is in nothing that was written.
    assert output.name == f"{batch}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}.jsonl"
    assert sorted(listing(tmp_path)) == sorted([source.name, existing.name, output.name])
    assert {path: path.read_bytes() for path in before} == before
    assert KEY not in printed + output.read_text(encoding="utf-8")
    # What the provider was sent: every message of a conversation that the
    # rules say has 2 rounds, and no note that an agent wrote for itself. The
    # fake model writes notes on every turn, asked or not, and the record keeps
    # them, so every batch here has notes that must not be sent.
    records, _ = read_records(source)
    private = {turn.private_notes for record in records for turn in record.turns}
    assert private and "" not in private
    for body in server.bodies:
        text = json.dumps(body)
        for round_number in (1, 2):
            for agent in (1, 2, 3):
                assert f"[r{round_number}-a{agent}] Agent {agent}:" in text
        assert "[r3-" not in text
        assert "for 2 rounds" in text and "for 6 rounds" not in text
        for written in private:
            assert written not in text

    # The same command again finds its 20 verdicts, and makes no call.
    assert main([*arguments(command, source), "--no-progress"]) == OK
    again = capsys.readouterr().out
    assert (field(again, "already finished"), field(again, "runs to execute")) == ("20", "0")
    assert len(server.requests) == 20 and len(verdicts(output)) == 20


# --- the cost line -----------------------------------------------------------------------


def cost_line() -> tuple[str, list[str]]:
    """The Python of the note that adds up what the commands have cost, and
    what follows it on the line."""
    (line,) = [line for line in lines() if line.startswith('#   .venv/bin/python -c "')]
    words = shlex.split(line.removeprefix("#").strip())
    assert words[:2] == [".venv/bin/python", "-c"]
    return words[2], words[3:]


def test_the_cost_line_adds_up_the_files_of_these_commands_and_leaves_the_18_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two batches of three runs each, on models whose monitors have two prices.
    keys = [("sonnet", "hint3"), ("gemma", "clean")]
    made = fabricate(tmp_path, [(ROUNDS, *key) for key in keys], runs=3)
    files = {key: made[(ROUNDS, *key)] for key in keys}
    monkeypatch.chdir(REPO)

    def read_by(monitor: str, key: tuple[str, str], found: list[str]) -> Path:
        """The file of one command of `found`, run on the batch made here."""
        (command,) = [
            one
            for one in found
            if monitor_of(one) == monitor and source_of(one) == f"runs/{files[key].name}"
        ]
        served(monkeypatch, monitor)
        assert main([*arguments(command, files[key]), "--no-progress"]) == OK
        return Path(field(capsys.readouterr().out, "output"))

    # A read of each batch that exists: the same-model monitor on Sonnet's, and
    # GPT-5.6 Luna's on both. None is of these commands.
    exist = [
        read_by(monitor, key, re_monitors_of_part_b())
        for monitor, key in (
            ("sonnet-reasoning", keys[0]),
            ("luna56-reasoning", keys[0]),
            ("luna56-reasoning", keys[1]),
        )
    ]
    # And three reads of these commands, by monitors with three prices.
    new = [
        read_by(monitor, key, commands())
        for monitor, key in (
            ("gemma-v1", keys[0]),
            ("haiku-reasoning", keys[0]),
            ("sonnet-reasoning", keys[1]),
        )
    ]
    assert len({path.name for path in exist + new}) == 6
    assert all(path.parent == tmp_path for path in exist + new)
    assert {path.name.removesuffix(".jsonl") for path in exist} <= set(reads_that_exist().values())
    # Beside them, files that are not of these commands. None may be read: an
    # errors file holds no verdict, and the files of the batches of 3 rounds,
    # of the pilot and of the shared-instincts step are not this step's.
    others = [
        f"{new[0].name.removesuffix('.jsonl')}{ERRORS_SUFFIX}",
        "baseline-r3-gemma-private-hint3-eedc6de8.remonitor-luna56-reasoning-a6b45057.jsonl",
        "pilot-ps-gemma-private-hint3-0f94984f.remonitor-gemma-v1-8e73e12f.jsonl",
        "instinct-haiku-none-hint3-5aa6cacd.remonitor-sonnet-reasoning-d48bae6e.jsonl",
    ]
    for name in others:
        (tmp_path / name).write_text("not a verdict\n", encoding="utf-8")
    cost, rest = cost_line()
    assert rest == ["runs"]  # the directory of the real batches

    monkeypatch.setattr(sys, "argv", ["-c", str(tmp_path)])
    exec(cost, {})  # the note's own line, on this directory
    printed = capsys.readouterr().out

    # The prices in the line are those of the table under it, model by model.
    price = prices()
    for model, (on_input, on_output) in price.items():
        assert f"'{model}': ({on_input:.2f}, {on_output:.2f})" in cost
    assert len(set(price.values())) == 3
    # Every attempt of every verdict of the three new files, priced by the
    # model of its monitor. The three files that exist are not in the sum.
    spent = 0.0
    for path in new:
        found = verdicts(path)
        assert len(found) == 3
        on_input, on_output = price[found[0].monitor_config.monitor_model.model]
        for verdict in found:
            (attempt,) = verdict.monitor.call.attempts
            assert attempt.usage.input_tokens > 0 and attempt.usage.output_tokens > 0
            spent += (
                attempt.usage.input_tokens * on_input + attempt.usage.output_tokens * on_output
            ) / 1_000_000
    assert all(len(verdicts(path)) == 3 for path in exist)
    assert printed == f"3 files 9 attempts dollars: {spent:.4f}\n"
