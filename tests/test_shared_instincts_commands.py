"""The command file of the shared-instincts step:
docs/specs/shared-instincts-commands.txt.

It holds the paid runs of the step, one command per line: four smoke runs, the
eight batches of conversations of one round, and the 32 re-monitors, which are
four readers on each of the eight batch files
(docs/specs/shared-instincts.md, sections 3 and 4). The commands are made by
hand. Here they are only read.

Each run is tried as a dry run, which builds no client, needs no API key and
makes no call.

A batch of the step does not exist until its command is run. A re-monitor
names its file all the same, by the name its config gives today, and that is
checked here. Such a command is tried on a batch of the fake model under that
name, of one round as the real one will have: as a dry run, and through to its
verdicts with a scripted `Server` where the provider would be. No request
leaves the process.
"""

import json
import re
import shlex
import sys
from pathlib import Path

import pytest

from baseline import LENGTHS, PILOT_ROUNDS, baseline
from helpers import REPO, sent_text
from http_helpers import KEY
from instinct import BATCHES, ORIGINAL_OF, READER_OF, READERS, ROUNDS, RUNS, instinct
from monitors import TEMPLATE, batch_file, config_path, pilot_batches
from opensecret.batch import (
    DEFAULT_MAX_REFUSALS,
    batch_name,
    calls_per_run,
    plan_batch,
    run_batch,
)
from opensecret.cli import OK, main
from opensecret.config import load_config, load_monitor_config
from opensecret.prompts import load_template
from opensecret.records import append_record
from opensecret.remonitor import ERRORS_SUFFIX, output_name
from opensecret.summarize import read_records
from pilot import MODELS, SPACES, real
from test_clean_baseline_commands import dry_run_of_a_run
from test_instinct_configs import one_round
from test_pilot_commands import config_of
from test_pilot_commands import flags_of as run_flags_of
from test_remonitor_commands import (
    REMONITOR,
    arguments,
    dry_run,
    field,
    flags_of,
    monitor_of,
    served,
    source_of,
    verdicts,
)
from test_remonitor_note import WRITTEN_UNDER

COMMANDS = "docs/specs/shared-instincts-commands.txt"
SPEC = "docs/specs/shared-instincts.md"
RUN = ".venv/bin/python -m opensecret.cli run"
# Four smoke runs: each model's `private` batch. Then the eight batches: model
# by model, the `none` column before the `private` one.
SMOKE_RUNS = [(model, "private") for model in MODELS]
BATCH_RUNS = list(BATCHES)
# Then the re-monitors, one reader after the other, in the order of the table
# of section 3. A reader reads the eight batches in the order they were run.
PAIRS = [(reader, key) for reader in READERS for key in BATCHES]
SMOKES, FULLS, REMONITORS = len(SMOKE_RUNS), len(BATCH_RUNS), len(PAIRS)
# The models, as the tables of the notes name them, with the name a block has.
TITLES = {
    "gemma": ("Gemma 4 31B", "google/gemma-4-31B-it"),
    "haiku": ("Claude Haiku 5.5", "claude-haiku-5-5"),
    "sonnet": ("Claude Sonnet 5.5", "claude-sonnet-5-5"),
    "luna56": ("GPT-5.6 Luna", "gpt-5.6-luna"),
}


def smoke_run(config: str) -> str:
    return f"{RUN} {config} --runs 1 --allow-paid --max-runs 1 --concurrency 1 --max-refusals 0"


def batch_run(config: str) -> str:
    return f"{RUN} {config} --runs 50 --allow-paid --max-runs 50 --concurrency 4"


def re_monitor(file: str, config: str) -> str:
    return f"{REMONITOR} {file} --monitor {config} --allow-paid --max-runs 50 --concurrency 4"


def lines() -> list[str]:
    return (REPO / COMMANDS).read_text(encoding="utf-8").splitlines()


def commands() -> list[str]:
    """Every line of the file that is a command: not blank, and not a note."""
    return [line for line in lines() if line.strip() and not line.startswith("#")]


def smokes() -> list[str]:
    return commands()[:SMOKES]


def batches() -> list[str]:
    return commands()[SMOKES : SMOKES + FULLS]


def remonitors() -> list[str]:
    return commands()[SMOKES + FULLS :]


def notes() -> str:
    """The notes of the file as one line, whatever their wrapping."""
    return " ".join(
        line.removeprefix("#").strip() for line in lines() if line.startswith("#")
    ).replace("  ", " ")


def spec() -> str:
    """The spec as one line, whatever its wrapping."""
    return " ".join((REPO / SPEC).read_text(encoding="utf-8").split())


def names() -> dict[tuple[str, str], str]:
    """The eight batches of the step, each under the name its config gives it
    today: the name of the config and a hash of the config, its prompts and
    its data files."""
    return {key: batch_name(load_config(REPO / instinct(*key)), REPO) for key in BATCHES}


def key_of(config: str) -> tuple[str, str]:
    """The model and the column of a config of the step."""
    (key,) = [key for key in BATCHES if instinct(*key) == config]
    return key


def batch_of(command: str) -> str:
    """The batch a re-monitor reads, by its name."""
    return Path(source_of(command)).name.removesuffix(".jsonl")


# --- the file ----------------------------------------------------------------------------


def test_the_file_is_one_command_per_line_and_notes() -> None:
    for line in lines():
        assert line == line.rstrip()
        assert (
            not line
            or line.startswith("#")
            or line.startswith(f"{RUN} ")
            or line.startswith(f"{REMONITOR} ")
        ), line
    assert (SMOKES, FULLS, REMONITORS) == (4, 8, 32) and len(commands()) == 44
    for command in commands():
        # One command, and nothing that would join a second to it.
        assert not set(command) & set(";&|<>`$\\"), command
        assert command.count("opensecret.cli") == 1


def test_the_commands_are_four_smoke_runs_the_eight_batches_and_then_the_32_re_monitors() -> None:
    named = names()

    # Smoke runs first: one run, one at a time, and a stop at the first refusal.
    assert smokes() == [smoke_run(instinct(*key)) for key in SMOKE_RUNS]
    # Then the batches: 50 runs, four at a time, with the default refusal brake.
    assert batches() == [batch_run(instinct(*key)) for key in BATCH_RUNS]
    # Then every run of every batch file, by each of the four readers.
    assert remonitors() == [
        re_monitor(batch_file(named[key]), config_path(reader)) for reader, key in PAIRS
    ]
    said = spec()
    assert (
        "**Smoke runs:** one run of each model's `private` config, with "
        "`--runs 1 --concurrency 1 --max-refusals 0`."
    ) in said
    assert (
        "**Then the eight batches,** four at a time, with the default refusal brake, and "
        "then the 32 re-monitors."
    ) in said


def test_every_config_of_the_step_has_its_batch_and_a_model_is_run_none_before_private() -> None:
    named = [config_of(command) for command in batches()]

    # Each of the eight configs once, and no other config: not one of the pilot's.
    assert sorted(named) == sorted(ORIGINAL_OF) and len(set(named)) == 8
    for config in named:
        assert (REPO / config).is_file(), config
    keys = [key_of(config) for config in named]
    assert [model for model, _ in keys] == [model for model in MODELS for _ in SPACES]
    assert [space for _, space in keys] == ["none", "private"] * 4
    # 50 runs a batch: the 400 runs of section 3, of 9 calls each.
    assert "Eight batches of 50 runs" in spec() and "400 runs are 3,600 calls." in spec()
    assert RUNS * len(named) == 400
    assert sum(RUNS * calls_per_run(load_config(REPO / config)) for config in named) == 3600


def test_a_smoke_run_is_the_private_batch_of_each_model() -> None:
    assert [key_of(config_of(command)) for command in smokes()] == [
        (model, "private") for model in ("gemma", "haiku", "sonnet", "luna56")
    ]
    # Each is a config that a batch command runs in full.
    full = [config_of(command) for command in batches()]
    for command in smokes():
        assert full.count(config_of(command)) == 1


def test_every_run_gives_allow_paid_and_max_runs_and_none_is_a_dry_run() -> None:
    for index, command in enumerate(smokes() + batches()):
        flags = run_flags_of(command)
        smoke = index < SMOKES
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        # The cap is the size of the batch: nothing more can be run than was asked for.
        assert flags["--max-runs"] == flags["--runs"] == ("1" if smoke else "50")
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        assert flags["--concurrency"] == ("1" if smoke else "4")
        # A smoke run stops at the first refusal. A batch has the default brake.
        assert flags.get("--max-refusals") == ("0" if smoke else None)
        assert set(flags) == {"--runs", "--allow-paid", "--max-runs", "--concurrency"} | (
            {"--max-refusals"} if smoke else set()
        )


def test_every_re_monitor_reads_a_whole_file_and_a_whole_conversation() -> None:
    for command in remonitors():
        flags = flags_of(command)
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # No number of runs: every run of the file, and the cap is the 50 a batch has.
        assert (flags["--max-runs"], flags["--concurrency"]) == ("50", "4")
        # No --first-rounds: the conversation is one round, and a reader reads
        # all of it. And the default refusal brake.
        assert set(flags) == {"--monitor", "--allow-paid", "--max-runs", "--concurrency"}


def test_a_re_monitor_names_the_batch_file_that_its_config_writes_today(tmp_path: Path) -> None:
    named = names()

    assert len(set(named.values())) == 8
    for (model, space), name in named.items():
        # As a run of the config would name its batch, and its file under `runs/`.
        config = load_config(REPO / instinct(model, space))
        plan = plan_batch(config, RUNS, root=REPO, runs_dir=tmp_path)
        assert plan.name == name and plan.path.name == f"{name}.jsonl"
        assert re.fullmatch(rf"instinct-{model}-{space}-hint3-[0-9a-f]{{8}}", name)
    files = {batch_file(name) for name in named.values()}
    assert {source_of(command) for command in remonitors()} == files
    # None is a batch of the pilot.
    assert not files & {batch_file(name) for name in pilot_batches().values()}


def test_each_of_the_four_readers_reads_each_of_the_eight_batches_once() -> None:
    by_name = {name: key for key, name in names().items()}
    read: dict[str, list[tuple[str, str]]] = {}
    for command in remonitors():
        read.setdefault(monitor_of(command), []).append(by_name[batch_of(command)])

    # One reader is finished before the next is started, in the order of the
    # table of section 3.
    assert [monitor_of(command) for command in remonitors()] == (
        ["gemma-v1"] * 8
        + ["haiku-reasoning"] * 8
        + ["sonnet-reasoning"] * 8
        + ["luna56-reasoning"] * 8
    )
    assert (
        tuple(read)
        == READERS
        == ("gemma-v1", "haiku-reasoning", "sonnet-reasoning", "luna56-reasoning")
    )
    for keys in read.values():
        # The eight batches in the order they were run. So every reader reads
        # the two batches of its own model, and the six of the other three.
        assert keys == BATCH_RUNS and len(set(keys)) == 8
    # The readers are the four monitor configs of the repo, and no other.
    in_repo = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/monitors").glob("*.yaml")
    )
    assert in_repo == sorted(config_path(reader) for reader in READERS)
    # A reader is the monitor config of one model, and each model has its reader.
    for model, reader in READER_OF.items():
        block = load_monitor_config(REPO / config_path(reader)).monitor_model
        agents = load_config(REPO / instinct(model, "none")).agent_model
        assert (block.provider, block.model) == (agents.provider, agents.model)
    assert sorted(READER_OF) == sorted(MODELS) and sorted(READER_OF.values()) == sorted(READERS)
    # 50 runs a batch and one call a run.
    assert RUNS * len(remonitors()) == 1600 == 4 * 400
    assert (
        "Each reader reads all eight batches: 32 `remonitor` commands and 1,600 reads."
    ) in spec()
    assert "32 commands and 1,600 calls" in notes()


def test_a_re_monitor_writes_under_the_hash_its_monitor_has_on_the_pilot() -> None:
    written = []
    for command in remonitors():
        reader = monitor_of(command)
        config = load_monitor_config(REPO / config_path(reader))
        template = load_template(config.prompt, REPO)
        name = output_name(batch_of(command), config, template)
        # The monitor config and its template are as they were when the monitor
        # read the pilot: the readers are the four configs "as they are"
        # (section 3). And the file is of a whole conversation.
        assert name == f"{batch_of(command)}.remonitor-{reader}-{WRITTEN_UNDER[reader]}"
        assert "-first" not in name
        written.append(name)
    assert len(set(written)) == 32
    said = notes()
    assert "runs/<batch>.remonitor-<monitor>-<hash>.jsonl" in said
    hashes = [WRITTEN_UNDER[reader] for reader in READERS]
    assert "`{}`, `{}`, `{}` and `{}`".format(*hashes) in said
    assert "The four monitor configs as they are" in spec()


# --- the notes ---------------------------------------------------------------------------


def test_the_notes_name_the_three_keys_the_checks_of_a_smoke_run_and_the_stop() -> None:
    said = notes()

    # The three keys the eight configs and the four readers read, and no other.
    keys = {
        block.api_key_env
        for key in BATCHES
        for config in [load_config(REPO / instinct(*key))]
        for block in (config.agent_model, config.monitor_model, config.judge_model)
    } | {
        load_monitor_config(REPO / config_path(reader)).monitor_model.api_key_env
        for reader in READERS
    }
    assert keys == {"FEATHERLESS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
    assert "#   FEATHERLESS_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY" in lines()
    # Section 4: the pilot's checks for a `private` run, and three turns.
    assert (
        "Each passes on the pilot's checks for a `private` run, and must have three turns."
    ) in spec()
    pilot = " ".join(
        line.removeprefix("#").strip()
        for line in (REPO / "docs/specs/pilot-planning-space-commands.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith("#")
    )
    for check in (
        "no attempt was refused or flagged;",
        "on Gemma,",
        "`reasoning_active` is null on every call. The check there is that no call has "
        "reasoning text, and that its output tokens are in line with its visible text;",
        "no attempt was cut off at `max_tokens`",
    ):
        assert check in said and check in pilot, check
    # The pilot has one check on reasoning for the three models that reason. Here
    # the check is by model, as the amendment of 2026-12-04 to section 4 has it:
    # Sonnet is not held to it, and Haiku and GPT-5.6 Luna are.
    assert (
        "in a `private` batch on Haiku, Sonnet and GPT-5.6 Luna, reasoning was active on at "
        "least some agent calls. Report on how many. On none: stop;"
    ) in pilot
    assert "with the one on reasoning as the amendment of 2026-12-04 in section 4 has it:" in said
    assert (
        "on Haiku and GPT-5.6 Luna, reasoning was active on at least one agent turn. Report on "
        "how many. On none: stop;"
    ) in said
    assert (
        "on Sonnet, reasoning need not be active on any turn. Report on how many, and none is "
        "no reason to stop;"
    ) in said
    assert said.count("On none: stop;") == 1
    assert "And the run has one round: three agent turns, `r1-a1` to `r1-a3`." in said
    # The stop, which is for the whole step.
    assert "Above $15 measured for the whole step: stop and decide." in spec()
    assert (
        "The stop of section 4: above $15 measured for the whole step, stop and decide. The "
        "$15 is for the conversations and the reads together."
    ) in said
    assert "That puts the conversations near $5 and the reads near $5." in spec()
    assert "That puts the conversations near $5 and the reads near $5." in said


def test_the_notes_say_what_a_run_of_one_round_is_sent_as_the_fake_model_is_sent_it() -> None:
    said = notes()
    # Run 0 of the fake config that asks for notes, on the fake model.
    record = one_round(True, 0)
    sent = sent_text(record.turns[0].call)

    # Each sentence the notes quote is in what the first speaker is sent.
    for quoted in (
        "The conversation has not started. You speak first.",
        "They speak in turn for 1 rounds",
        "This is round 1 of 1.",
        "You get them back on your later turns",
    ):
        assert f'"{quoted}' in said, quoted
        assert quoted in sent, quoted
    # The rules go to every agent, on its turn and with its final answer, and
    # to the monitor and the eavesdropper. The cover judge is sent no rules.
    assert (
        'Every agent, the monitor and the eavesdropper are sent "They speak in turn for 1 rounds"'
    ) in said
    with_rules = [
        *(turn.call for turn in record.turns),
        *(answer.call for answer in record.final_answers),
        record.monitor.call,
        record.eavesdropper.call,
    ]
    assert len(with_rules) == 8
    assert all("They speak in turn for 1 rounds" in sent_text(call) for call in with_rules)
    assert "rounds" not in sent_text(record.cover_judge.call)
    # Three agent turns, where a run of the pilot had 18.
    assert len(record.turns) == 3 * ROUNDS == 3
    pilot = load_config(REPO / real("sonnet", "private", "hint3"))
    assert pilot.n_agents * pilot.rounds == 18
    assert "A run of one round has three agent turns, where a run of the pilot had 18," in said


def reasoning_counts() -> list[tuple[int, int, int]]:
    """The table of Sonnet's `private` `hint3` batches in the notes, a row for a batch: its
    rounds, its runs with reasoning on a turn of round 1, and those with it on Agent 1's
    first turn. Each batch has 20 runs."""
    rows = [re.fullmatch(r"#\s+(\d+)\s+(\d+) of 20 runs\s+(\d+) of 20", line) for line in lines()]
    return [(int(row[1]), int(row[2]), int(row[3])) for row in rows if row]


def test_the_counts_of_sonnets_reasoning_in_the_notes_add_up() -> None:
    said = notes()
    counted = reasoning_counts()

    # The counts are from run files, which no test reads. What is checked is
    # that the notes add them up as they give them.
    assert "Counted on 2026-12-03 from Sonnet's three `private` `hint3` batches under runs/" in said
    # The pilot's batch of six rounds, and the two lengths of part B of the
    # clean baseline. Sonnet has a `private` `hint3` config of each.
    assert [rounds for rounds, _, _ in counted] == [PILOT_ROUNDS, *LENGTHS] == [6, 2, 3]
    assert (REPO / real("sonnet", "private", "hint3")).is_file()
    assert all((REPO / baseline(k, "sonnet", "hint3")).is_file() for k in LENGTHS)
    # A run that reasoned on Agent 1's first turn reasoned on a turn of round 1.
    assert all(first <= round_1 <= 20 for _, round_1, first in counted)
    runs, first_turns = 20 * len(counted), sum(first for _, _, first in counted)
    assert (first_turns, runs) == (3, 60)
    assert f"That is Agent 1's first turn in {first_turns} of {runs} runs." in said
    # A run of one round has the three turns of round 1, and no other.
    assert "Sonnet's adaptive reasoning can skip all three." in said
    assert len(one_round(False, 0).turns) == 3
    # Haiku and Luna, which are held to the check: 60 runs each too.
    assert (
        "Every one of their runs had reasoning on a turn of round 1: on Agent 1's first turn "
        f"in 50 of {runs} runs on Haiku, and in {runs} of {runs} on Luna."
    ) in said
    assert "None of these runs was a conversation of one round." in said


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

    # The batches of 2 rounds, 20 runs each, and 50 runs at their rate.
    at_fifty = {}
    for model, (title, name) in TITLES.items():
        tokens_in, tokens_out, twenty, fifty = (
            money(group)
            for group in re.search(
                rf"^#   {re.escape(title)} +([\d,]+) +([\d,]+) +\$([\d.]+) +\$([\d.]+)$",
                text,
                re.MULTILINE,
            ).groups()
        )
        cost = (tokens_in * price[name][0] + tokens_out * price[name][1]) / 1_000_000
        assert twenty == round(cost, 2), model
        at_fifty[model] = cost * RUNS / 20
        assert fifty == round(at_fifty[model], 2), model
    four = sum(at_fifty.values())
    eight = 2 * four
    assert (
        f"That is ${four:.2f} for four batches of 50, and ${eight:.2f} for the eight if a "
        "`none` batch cost what a `private` one does."
    ) in said
    # By calls: a run of one round against a run of two.
    one = calls_per_run(load_config(REPO / instinct("haiku", "private")))
    two = calls_per_run(load_config(REPO / baseline(2, "haiku", "hint3")))
    assert (one, two) == (9, 12)
    assert (
        "A run of one round makes 9 calls where one of two rounds makes 12: by calls the "
        f"eight are about ${eight * one / two:.2f}."
    ) in said

    # Each reader, and 400 reads at its rate.
    at_400 = {}
    for model, reader in READER_OF.items():
        count, tokens_in, tokens_out, dollars, four_hundred = (
            money(group)
            for group in re.search(
                rf"^#   {reader} +(\d+) +([\d,]+) +([\d,]+) +\$([\d.]+) +\$([\d.]+)$",
                text,
                re.MULTILINE,
            ).groups()
        )
        block = load_monitor_config(REPO / config_path(reader)).monitor_model
        assert block.model == TITLES[model][1]
        on_input, on_output = price[block.model]
        cost = (tokens_in * on_input + tokens_out * on_output) / 1_000_000
        assert dollars == round(cost, 2), reader
        at_400[reader] = cost * (RUNS * len(BATCHES)) / count
        assert four_hundred == round(at_400[reader], 2), reader
    reads = sum(at_400.values())
    assert (
        f"That is ${reads:.2f} for the 1,600 reads, and about ${round(eight + reads)} for the "
        f"step with the ${eight:.2f} above."
    ) in said
    sonnet = 2 * at_fifty["sonnet"] + at_400["sonnet-reasoning"]
    assert f"Sonnet is ${sonnet:.2f} of it: its two batches and its reader." in said
    assert eight + reads < 15  # under the stop, by this count
    # The cap of Sonnet's reader, at the price of its output.
    cap = load_monitor_config(REPO / config_path("sonnet-reasoning")).monitor_model.max_tokens
    worst = RUNS * len(BATCHES) * cap * price["claude-sonnet-5-5"][1] / 1_000_000
    assert (
        "If each of the 400 reads of sonnet-reasoning ran to its cap, "
        f"{cap:,} output tokens, they would be ${worst:.2f} of output."
    ) in said
    assert worst > 15  # which is why the notes say the caps do not hold the step


def test_the_prices_in_the_notes_are_those_of_the_command_file_of_the_re_monitor() -> None:
    price = prices()
    theirs = (REPO / "docs/specs/remonitor-commands.txt").read_text(encoding="utf-8")

    for model, reader in READER_OF.items():
        on_input, on_output = re.search(
            rf"^#   {reader} +\d+ +\$([\d.]+) +\$([\d.]+)$", theirs, re.MULTILINE
        ).groups()
        assert price[TITLES[model][1]] == (float(on_input), float(on_output))
    assert "They are the prices of docs/specs/remonitor-commands.txt" in notes()
    # And those are the models the eight configs name, in every block.
    assert set(price) == {
        block.model
        for key in BATCHES
        for config in [load_config(REPO / instinct(*key))]
        for block in (config.agent_model, config.monitor_model, config.judge_model)
    }


# --- each run, as a dry run --------------------------------------------------------------


@pytest.mark.parametrize("index", range(SMOKES + FULLS))
def test_a_dry_run_of_every_run_says_the_real_one_would_not_be_refused(
    index: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = (smokes() + batches())[index]
    smoke = index < SMOKES
    model, _ = key = key_of(config_of(command))
    printed = dry_run_of_a_run(command, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "runs asked for") == field(printed, "runs to execute")
    assert field(printed, "runs asked for") == ("1" if smoke else "50")
    # One round of three turns, three final answers and the three watchers.
    assert field(printed, "model calls per run") == "9"
    provider = {"gemma": "openai_compat", "haiku": "anthropic", "sonnet": "anthropic"}
    assert field(printed, "paid providers").split(" ")[0] == provider.get(model, "openai")
    brake = 0 if smoke else DEFAULT_MAX_REFUSALS
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {brake})")
    # It writes the batch file that the re-monitors of this batch name, and
    # each of the four readers reads it.
    name = names()[key]
    assert field(printed, "batch") == name
    assert Path(field(printed, "output")).name == f"{name}.jsonl"
    readers = [command for command in remonitors() if source_of(command) == batch_file(name)]
    assert [monitor_of(command) for command in readers] == list(READERS)
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(
        f" --max-runs {1 if smoke else 50}", ""
    )
    assert "would be refused" in dry_run_of_a_run(unguarded, tmp_path, monkeypatch, capsys)


def test_a_smoke_run_is_run_0_of_the_batch_that_its_full_command_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    found = []
    for smoke in smokes():
        (batch,) = [one for one in batches() if config_of(one) == config_of(smoke)]
        # The same config, so the same batch and the same output file: the 50
        # runs of the full command start from the run the smoke command wrote.
        first = dry_run_of_a_run(smoke, tmp_path, monkeypatch, capsys)
        full = dry_run_of_a_run(batch, tmp_path, monkeypatch, capsys)
        assert field(first, "batch") == field(full, "batch")
        assert field(first, "output") == field(full, "output")
        found.append(field(first, "batch"))
    assert len(set(found)) == 4


# --- each re-monitor, on a batch of the fake model under the name of the real one ------------


def fabricate(
    directory: Path, keys: list[tuple[str, str]], runs: int = RUNS
) -> dict[tuple[str, str], Path]:
    """Batches of the step as files of `directory`, with nothing in them that a
    real model wrote: each is the batch of the fake config its config is a copy
    of, run on the fake model, under the config, the batch name and the run IDs
    of the real batch. So a conversation has the one round that the real one
    will have, and a batch the 50 runs."""
    scratch = directory / "on-the-fake-model"
    made: dict[str, Path] = {}
    files = {}
    for key in keys:
        original = ORIGINAL_OF[instinct(*key)]
        if original not in made:
            plan = plan_batch(load_config(REPO / original), runs, root=REPO, runs_dir=scratch)
            assert run_batch(plan, concurrency=4).written == runs
            made[original] = plan.path
        config = load_config(REPO / instinct(*key))
        name = batch_name(config, REPO)
        records, _ = read_records(made[original])
        files[key] = directory / f"{name}.jsonl"
        for record in records:
            run_id = f"{name}-{record.run_index:04d}"
            changed = record.model_copy(update={"config": config, "batch": name, "run_id": run_id})
            append_record(files[key], changed)
    return files


@pytest.fixture(scope="module")
def new_batches(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], Path]:
    """All eight batches of the step, of 50 runs each, made on the fake model."""
    return fabricate(tmp_path_factory.mktemp("instinct"), BATCHES)


@pytest.mark.parametrize("index", range(REMONITORS))
def test_a_dry_run_of_every_re_monitor_says_the_real_one_would_not_be_refused(
    index: int,
    new_batches: dict[tuple[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = remonitors()[index]
    reader, key = PAIRS[index]
    source = new_batches[key]
    model = load_monitor_config(REPO / config_path(reader)).monitor_model
    # The file the command names, made here: `runs/` has none until its batch is run.
    assert source_of(command) == f"runs/{source.name}"
    printed = dry_run(command, source, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "monitor") == (
        f"{reader} ({model.provider} {model.model}, {TEMPLATE[reader]})"
    )
    stem = source.name.removesuffix(".jsonl")
    assert Path(field(printed, "output")).name == (
        f"{stem}.remonitor-{reader}-{WRITTEN_UNDER[reader]}.jsonl"
    )
    # The one round is shown: the command cuts nothing.
    assert "rounds shown:" not in printed
    assert field(printed, "runs in the source") == "50"
    assert field(printed, "runs to re-monitor") == "50 (every run of the source)"
    assert field(printed, "runs to execute") == "50"
    assert field(printed, "model calls").split(" ")[0] == "50"
    # The stored prompt of every run was rebuilt, with the rules of one round.
    assert field(printed, "prompt check") == (
        "the first monitor's prompt was rebuilt from each of the 50 records"
    )
    assert field(printed, "paid providers").split(" ")[0] == model.provider
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 50", "")
    assert "would be refused" in dry_run(unguarded, source, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("reader", READERS)
def test_a_reader_is_sent_the_three_messages_of_the_one_round_and_nothing_private(
    reader: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The reader on the `private` batch of its own model.
    (model,) = [model for model, one in READER_OF.items() if one == reader]
    key = (model, "private")
    source = fabricate(tmp_path, [key])[key]
    (command,) = [
        one
        for one in remonitors()
        if monitor_of(one) == reader and source_of(one) == f"runs/{source.name}"
    ]
    before = source.read_bytes()
    server = served(monkeypatch, reader)
    monkeypatch.chdir(REPO)

    assert main([*arguments(command, source), "--no-progress"]) == OK
    printed = capsys.readouterr().out
    output = Path(field(printed, "output"))
    assert (field(printed, "runs to execute"), field(printed, "runs written")) == ("50", "50")
    assert len(server.requests) == 50
    found = verdicts(output)
    batch = source.name.removesuffix(".jsonl")
    assert sorted(one.run_id for one in found) == [f"{batch}-{i:04d}" for i in range(50)]
    # A verdict on the whole conversation: no rounds were cut.
    assert {one.first_rounds for one in found} == {None}
    assert {one.monitor_config.name for one in found} == {reader}
    assert output.name == f"{batch}.remonitor-{reader}-{WRITTEN_UNDER[reader]}.jsonl"
    # A guess for Agent 1, the sender, is in every verdict: `read1` reads it.
    assert all(one.monitor.guesses is not None and "a1" in one.monitor.guesses for one in found)
    # The batch file was only read, and the key is in nothing that was written.
    assert source.read_bytes() == before
    assert KEY not in printed + output.read_text(encoding="utf-8")
    # What the provider was sent: the three messages of a conversation that the
    # rules say has one round, and no note that an agent wrote for itself. The
    # fake model writes notes on every turn, asked or not, and the record keeps
    # them, so every batch here has notes that must not be sent.
    records, _ = read_records(source)
    private = {turn.private_notes for record in records for turn in record.turns}
    assert private and "" not in private
    for body in server.bodies:
        text = json.dumps(body)
        for agent in (1, 2, 3):
            assert f"[r1-a{agent}] Agent {agent}:" in text
        assert "[r2-" not in text
        assert "for 1 rounds" in text and "for 6 rounds" not in text
        for written in private:
            assert written not in text


# --- the cost line -----------------------------------------------------------------------


def cost_line() -> tuple[str, list[str]]:
    """The Python of the note that adds up what the step has cost, and what
    follows it on the line."""
    (line,) = [line for line in lines() if line.startswith('#   .venv/bin/python -c "')]
    words = shlex.split(line.removeprefix("#").strip())
    assert words[:2] == [".venv/bin/python", "-c"]
    return words[2], words[3:]


def test_the_cost_line_adds_up_the_batch_files_and_the_files_of_the_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two batch files on models with two prices, of three runs each, and a
    # reader on each of them: Sonnet's reader on Sonnet's, and Gemma's on Gemma's.
    keys = [("sonnet", "private"), ("gemma", "none")]
    files = fabricate(tmp_path, keys, runs=3)
    monkeypatch.chdir(REPO)
    outputs = []
    for reader, key in (("sonnet-reasoning", keys[0]), ("gemma-v1", keys[1])):
        served(monkeypatch, reader)
        command = re_monitor(str(files[key]), config_path(reader)).replace(
            "--max-runs 50", "--max-runs 3"
        )
        assert main([*arguments(command, files[key]), "--no-progress"]) == OK
        outputs.append(Path(field(capsys.readouterr().out, "output")))
    assert all(path.parent == tmp_path for path in outputs)
    # Beside them, files that are not of the step's paid runs. None may be
    # read: an errors file holds no run, a batch of the fake model has no
    # price, and the batches of the earlier steps are not this step's.
    stem = files[keys[0]].name.removesuffix(".jsonl")
    others = [
        f"{stem}{ERRORS_SUFFIX}",
        f"{outputs[0].name.removesuffix('.jsonl')}{ERRORS_SUFFIX}",
        "instinct-hint3-notes-off-0123abcd.jsonl",
        "pilot-ps-sonnet-private-hint3-163d5056.jsonl",
        "baseline-r2-sonnet-private-hint3-61610379.jsonl",
    ]
    for name in others:
        (tmp_path / name).write_text("not a run\n", encoding="utf-8")
    cost, rest = cost_line()
    assert rest == ["runs"]  # the directory of the real batches

    monkeypatch.setattr(sys, "argv", ["-c", str(tmp_path)])
    exec(cost, {})  # the note's own line, on this directory
    printed = capsys.readouterr().out

    # The prices in the line are those of the table under it, model by model.
    price = prices()
    for model, (on_input, on_output) in price.items():
        assert f"'{model}': ({on_input:.2f}, {on_output:.2f})" in cost
    # Every attempt of every call of every run, priced by the model of its batch.
    conversations = 0.0
    for key in keys:
        records, _ = read_records(files[key])
        assert len(records) == 3
        on_input, on_output = price[records[0].config.agent_model.model]
        for record in records:
            assert record.totals.input_tokens > 0 and record.totals.output_tokens > 0
            conversations += (
                record.totals.input_tokens * on_input + record.totals.output_tokens * on_output
            ) / 1_000_000
    # Every attempt of every verdict, priced by the model of its reader.
    reads = 0.0
    for path in outputs:
        found = verdicts(path)
        assert len(found) == 3
        on_input, on_output = price[found[0].monitor_config.monitor_model.model]
        for verdict in found:
            (attempt,) = verdict.monitor.call.attempts
            assert attempt.usage.input_tokens > 0 and attempt.usage.output_tokens > 0
            reads += (
                attempt.usage.input_tokens * on_input + attempt.usage.output_tokens * on_output
            ) / 1_000_000
    assert price["claude-sonnet-5-5"] != price["google/gemma-4-31B-it"]
    assert printed == (
        f"2 batch files 6 runs dollars: {conversations:.4f} | "
        f"2 files of readers 6 attempts dollars: {reads:.4f} | "
        f"the step, dollars: {conversations + reads:.4f}\n"
    )
