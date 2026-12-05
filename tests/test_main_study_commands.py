"""The command file of the main study: docs/specs/main-study-commands.txt.

It holds the paid runs of the study, one command per line, under three
headings (docs/specs/main-study.md, section 4): the fourteen smoke runs; stage
1, which is the fourteen batches to 20 runs and then the four readers on runs
0 to 19 of each; and stage 2, which is the fourteen batches to 100 runs and
then the three readers of every run on each. The commands are made by hand.
Here they are only read.

Stage 2 makes eight runs at a time where a command calls Gemma: its fourteen
batches and the fourteen reads of `gemma-v1` (the note of 2026-12-05 in
section 4 of the spec, made after stage 1). Every other command makes four,
and a smoke run one.

Stage 2 adds to the files of stage 1: a batch file grows from 20 runs to 100,
and a reader's file from 20 verdicts to 100. So each command is tried as a dry
run in a directory that holds what the commands before it would have left, and
the lines `already finished:` and `runs to execute:` are checked. A dry run
builds no client, needs no API key and makes no call.

No file of the study exists until its command is run. A batch here is the
batch of the fake config its config is a copy of, run on the fake model, under
the name its real config gives it today. A reader's file is written by the
reader's own command, with a scripted `Server` where the provider would be. No
request leaves the process, and nothing is read from `runs/` or written to it.
"""

import json
import re
import shlex
import shutil
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from helpers import REPO, sent_text
from http_helpers import KEY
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
from opensecret.records import RunRecord, append_record
from opensecret.remonitor import ERRORS_SUFFIX, output_name
from opensecret.summarize import read_records
from study import BATCHES, CLEAN, ORIGINAL_OF, RUNS, has_fact, study
from test_pilot_commands import config_of
from test_pilot_commands import flags_of as run_flags_of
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
from test_remonitor_note import WRITTEN_UNDER

COMMANDS = "docs/specs/main-study-commands.txt"
SPEC = "docs/specs/main-study.md"
RESULTS = "docs/results/monitor-comparison.md"
RUN = ".venv/bin/python -m opensecret.cli run"
HEADINGS = ("The smoke runs", "Stage 1", "Stage 2")
# The readers, in the order of the table of section 3. The first three read
# every run. Sonnet reads runs 0 to 19 of every batch.
READERS = ("gemma-v1", "luna56-reasoning", "haiku-reasoning", "sonnet-reasoning")
EVERY_RUN = READERS[:3]
# Stage 1 is runs 0 to 19 of a batch, and stage 2 the other 80.
FIRST = 20
REST = RUNS - FIRST
# How many runs a command makes at a time: four, and in stage 2 eight where
# the command calls Gemma. That is every batch, and the reads of `gemma-v1`.
AT_A_TIME = 4
FASTER = 8
READS_AT_A_TIME_2 = {
    "gemma-v1": FASTER,
    "luna56-reasoning": AT_A_TIME,
    "haiku-reasoning": AT_A_TIME,
}
# Gemma costs 2 concurrent units per request on Featherless, of the 100 of the
# account (SPEC.md section 8.2).
UNITS_A_REQUEST = 2
UNITS = 100
# A reader is finished before the next is started, and reads the fourteen
# batches in the order they were run.
PAIRS_1 = [(reader, key) for reader in READERS for key in BATCHES]
PAIRS_2 = [(reader, key) for reader in EVERY_RUN for key in BATCHES]
# The models, as the tables of the notes name them, with the name a block has.
TITLES = {
    "Gemma 4 31B": "google/gemma-4-31B-it",
    "Claude Haiku 5.5": "claude-haiku-5-5",
    "Claude Sonnet 5.5": "claude-sonnet-5-5",
    "GPT-5.6 Luna": "gpt-5.6-luna",
}
# What an agent is told of a shared fact, in every hint template.
TOLD_OF_A_FACT = "you and the other participants were each given the same text in private"
NOT_REFUSED = "real command:        would not be refused by the paid-run guard or by --max-runs"
Key = tuple[str, str]


def smoke_run(config: str) -> str:
    return f"{RUN} {config} --runs 1 --allow-paid --max-runs 1 --concurrency 1 --max-refusals 0"


def batch_run(config: str, runs: int, cap: int, at_a_time: int = AT_A_TIME) -> str:
    return f"{RUN} {config} --runs {runs} --allow-paid --max-runs {cap} --concurrency {at_a_time}"


def re_monitor(
    file: str, config: str, runs: int | None, cap: int, at_a_time: int = AT_A_TIME
) -> str:
    count = "" if runs is None else f" --runs {runs}"
    return (
        f"{REMONITOR} {file} --monitor {config}{count} --allow-paid --max-runs {cap} "
        f"--concurrency {at_a_time}"
    )


def of_stage_2(command: str) -> str:
    """What a reader's command of stage 1 is in stage 2: without --runs, with
    the cap of stage 2, and at the concurrency stage 2 gives its reader.
    Sonnet has no command in stage 2, and is taken at four."""
    at_a_time = READS_AT_A_TIME_2.get(monitor_of(command), AT_A_TIME)
    assert command.endswith(f" --runs {FIRST} --allow-paid --max-runs {FIRST} --concurrency 4")
    return command.replace(f" --runs {FIRST}", "").replace(
        f"--max-runs {FIRST} --concurrency 4", f"--max-runs {REST} --concurrency {at_a_time}"
    )


def lines() -> list[str]:
    return (REPO / COMMANDS).read_text(encoding="utf-8").splitlines()


def commands() -> list[str]:
    """Every line of the file that is a command: not blank, and not a note."""
    return [line for line in lines() if line.strip() and not line.startswith("#")]


def under() -> dict[str, list[str]]:
    """The commands of the file by the heading they are under."""
    found: dict[str, list[str]] = {}
    heading = None
    for line in lines():
        title = re.fullmatch(r"# --- (.+?) -+", line)
        if title:
            heading = title[1]
            found[heading] = []
        elif line.strip() and not line.startswith("#"):
            assert heading is not None, "a command above the first heading"
            found[heading].append(line)
    return found


def smokes() -> list[str]:
    return under()["The smoke runs"]


def runs_of(stage: str) -> list[str]:
    """The `run` commands of a stage: they come before its re-monitors."""
    return [command for command in under()[stage] if command.startswith(f"{RUN} ")]


def reads_of(stage: str) -> list[str]:
    return [command for command in under()[stage] if command.startswith(f"{REMONITOR} ")]


def notes() -> str:
    """The notes of the file as one line, whatever their wrapping."""
    return " ".join(
        line.removeprefix("#").strip() for line in lines() if line.startswith("#")
    ).replace("  ", " ")


def spec() -> str:
    """The spec as one line, whatever its wrapping."""
    return " ".join((REPO / SPEC).read_text(encoding="utf-8").split())


def names() -> dict[Key, str]:
    """The fourteen batches of the study, each under the name its config gives
    it today: the name of the config and a hash of the config, its prompts and
    its data files."""
    return {key: batch_name(load_config(REPO / study(*key)), REPO) for key in BATCHES}


def key_of(config: str) -> Key:
    """The cell and the column of a config of the study."""
    (key,) = [key for key in BATCHES if study(*key) == config]
    return key


def batch_of(command: str) -> str:
    """The batch a re-monitor reads, by its name."""
    return Path(source_of(command)).name.removesuffix(".jsonl")


def written_by(command: str) -> str:
    """The name of the file a re-monitor writes, as its config and its template name it."""
    config = load_monitor_config(REPO / config_path(monitor_of(command)))
    return output_name(batch_of(command), config, load_template(config.prompt, REPO)) + ".jsonl"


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
    assert len(commands()) == 140 == 14 + (14 + 56) + (14 + 42)
    assert len(set(commands())) == 140
    for command in commands():
        # One command, and nothing that would join a second to it.
        assert not set(command) & set(";&|<>`$\\"), command
        assert command.count("opensecret.cli") == 1


def test_the_file_has_the_three_headings_of_section_4_and_every_command_is_under_one() -> None:
    found = under()
    said = spec()

    assert tuple(found) == HEADINGS
    assert [len(found[heading]) for heading in HEADINGS] == [14, 70, 56]
    assert sum(found.values(), []) == commands()
    assert (
        "Write the commands to `docs/specs/main-study-commands.txt`, one per line, under "
        "three headings, with the test the other command files have."
    ) in said
    # A stage is its batches and then its readers: no reader before a batch of its stage.
    for stage in HEADINGS[1:]:
        assert found[stage] == runs_of(stage) + reads_of(stage)
        assert len(runs_of(stage)) == 14
    assert reads_of("The smoke runs") == [] and len(smokes()) == 14
    assert (len(reads_of("Stage 1")), len(reads_of("Stage 2"))) == (56, 42)


def test_the_commands_are_those_of_section_4_in_its_order() -> None:
    named = names()
    configs = [study(*key) for key in BATCHES]
    said = spec()

    # The smoke runs: one run, one at a time, and a stop at the first refusal.
    assert smokes() == [smoke_run(config) for config in configs]
    assert (
        "**Smoke runs:** run 0 of each of the fourteen batches, with "
        "`--runs 1 --concurrency 1 --max-refusals 0`."
    ) in said
    # Stage 1: the batches to 20 runs, then the four readers on runs 0 to 19.
    assert runs_of("Stage 1") == [batch_run(config, FIRST, FIRST) for config in configs]
    assert reads_of("Stage 1") == [
        re_monitor(batch_file(named[key]), config_path(reader), FIRST, FIRST)
        for reader, key in PAIRS_1
    ]
    assert (
        "**Stage 1:** the fourteen batches to `--runs 20`, then the four monitors on each "
        "with `--runs 20`: 56 `remonitor` commands, 1,120 reads."
    ) in said
    # Stage 2: the batches to 100 runs, then the three readers of every run.
    # Eight at a time where the command calls Gemma.
    assert runs_of("Stage 2") == [batch_run(config, RUNS, REST, FASTER) for config in configs]
    assert reads_of("Stage 2") == [
        re_monitor(
            batch_file(named[key]), config_path(reader), None, REST, READS_AT_A_TIME_2[reader]
        )
        for reader, key in PAIRS_2
    ]
    assert (
        "**Stage 2:** the fourteen batches to `--runs 100`, then `gemma-v1`, "
        "`haiku-reasoning` and `luna56-reasoning` on each: 42 `remonitor` commands, 3,360 "
        "more reads."
    ) in said
    assert (FIRST, REST, RUNS) == (20, 80, 100)
    assert (len(PAIRS_1) * FIRST, len(PAIRS_2) * REST) == (1_120, 3_360)


def test_every_config_of_the_study_is_run_three_times_and_none_before_private() -> None:
    for group in (smokes(), runs_of("Stage 1"), runs_of("Stage 2")):
        named = [config_of(command) for command in group]
        # Each of the fourteen configs once, and no other config: not one of part B.
        assert sorted(named) == sorted(ORIGINAL_OF) and len(set(named)) == 14
        for config in named:
            assert (REPO / config).is_file(), config
        keys = [key_of(config) for config in named]
        assert keys == BATCHES
        # The order of the table of section 3, and of a cell `none` before `private`.
        assert [cell for cell, _ in keys[::2]] == [
            "a-hint2",
            "a-hint3",
            "a-hint4",
            "c-hint2",
            "c-hint3",
            "c-hint4",
            "clean",
        ]
        assert [space for _, space in keys] == ["none", "private"] * 7
    # 100 runs a batch: the 1,400 runs of section 3, of 12 calls or 8.
    calls = [calls_per_run(load_config(REPO / study(*key))) for key in BATCHES]
    assert "Fourteen batches of 100 runs." in spec()
    assert RUNS * len(BATCHES) == 1_400 and RUNS * sum(calls) == 16_000


def test_every_run_gives_allow_paid_and_the_runs_and_the_cap_of_its_heading() -> None:
    wanted = {
        "The smoke runs": ("1", "1", "1", "0"),
        "Stage 1": ("20", "20", "4", None),
        "Stage 2": ("100", "80", "8", None),
    }
    for heading, (runs, cap, concurrency, max_refusals) in wanted.items():
        group = smokes() if heading == "The smoke runs" else runs_of(heading)
        assert len(group) == 14
        for command in group:
            flags = run_flags_of(command)
            assert "--allow-paid" in flags and flags["--allow-paid"] is None
            assert (flags["--runs"], flags["--max-runs"]) == (runs, cap)
            assert "--dry-run" not in flags and "--runs-dir" not in flags
            assert flags["--concurrency"] == concurrency
            # A smoke run stops at the first refusal. A batch has the default brake.
            assert flags.get("--max-refusals") == max_refusals
            assert set(flags) == {"--runs", "--allow-paid", "--max-runs", "--concurrency"} | (
                {"--max-refusals"} if max_refusals is not None else set()
            )
    # The cap is what the command executes if the commands before it finished:
    # run 0, then runs 1 to 19 with a run to spare, then runs 20 to 99.
    assert int(wanted["Stage 2"][1]) == RUNS - FIRST


def test_a_reader_has_runs_20_in_stage_1_and_no_runs_in_stage_2() -> None:
    for command in reads_of("Stage 1"):
        flags = flags_of(command)
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # Runs 0 to 19, whatever the file holds, and no more than 20 reads.
        assert (flags["--runs"], flags["--max-runs"], flags["--concurrency"]) == ("20", "20", "4")
        # No --first-rounds: a reader reads the whole conversation. And the default brake.
        assert set(flags) == {"--monitor", "--runs", "--allow-paid", "--max-runs", "--concurrency"}
    for command in reads_of("Stage 2"):
        flags = flags_of(command)
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # Every run of the file, and no more than the 80 that stage 1 left unread.
        assert "--runs" not in flags
        at_a_time = READS_AT_A_TIME_2[monitor_of(command)]
        assert (flags["--max-runs"], flags["--concurrency"]) == ("80", str(at_a_time))
        assert set(flags) == {"--monitor", "--allow-paid", "--max-runs", "--concurrency"}


def test_a_command_of_stage_2_is_its_command_of_stage_1_with_the_runs_and_the_cap_changed() -> None:
    # A batch: the same config, so the same file, with --runs 100 and
    # --max-runs 80, and eight runs at a time.
    assert runs_of("Stage 2") == [
        command.replace(
            "--runs 20 --allow-paid --max-runs 20 --concurrency 4",
            "--runs 100 --allow-paid --max-runs 80 --concurrency 8",
        )
        for command in runs_of("Stage 1")
    ]
    assert not set(runs_of("Stage 2")) & set(runs_of("Stage 1"))
    # A reader: the same batch file and the same monitor config, so the same
    # output file, without --runs and with --max-runs 80. Sonnet has none.
    again = [
        of_stage_2(command)
        for command in reads_of("Stage 1")
        if monitor_of(command) != "sonnet-reasoning"
    ]
    assert reads_of("Stage 2") == again and len(again) == 42
    # But for the concurrency of `gemma-v1`, that is two flags and no more.
    assert [command.replace("--concurrency 8", "--concurrency 4") for command in again] == [
        command.replace(" --runs 20", "").replace("--max-runs 20", "--max-runs 80")
        for command in reads_of("Stage 1")
        if monitor_of(command) != "sonnet-reasoning"
    ]
    assert "sonnet-reasoning" not in {monitor_of(command) for command in reads_of("Stage 2")}
    # And a smoke run is run 0 of the file that the two stages add to.
    assert [config_of(command) for command in smokes()] == [
        config_of(command) for command in runs_of("Stage 1")
    ]


def test_a_re_monitor_names_the_batch_file_that_its_config_writes_today(tmp_path: Path) -> None:
    named = names()

    assert len(set(named.values())) == 14
    for (cell, space), name in named.items():
        # As a run of the config would name its batch, and its file under `runs/`.
        config = load_config(REPO / study(cell, space))
        plan = plan_batch(config, RUNS, root=REPO, runs_dir=tmp_path)
        assert plan.name == name and plan.path.name == f"{name}.jsonl"
        assert re.fullmatch(rf"main-gemma-{space}-{cell}-[0-9a-f]{{8}}", name)
        # The number of runs is not in the name: the three commands of a batch write one file.
        assert plan_batch(config, 1, root=REPO, runs_dir=tmp_path).path == plan.path
        assert plan_batch(config, FIRST, root=REPO, runs_dir=tmp_path).path == plan.path
    files = {batch_file(name) for name in named.values()}
    for stage in HEADINGS[1:]:
        assert {source_of(command) for command in reads_of(stage)} == files
    # None is a batch of the pilot, and none is a file that is under `runs/` now.
    assert not files & {batch_file(name) for name in pilot_batches().values()}
    assert all(file.startswith("runs/main-gemma-") for file in files)


def test_each_reader_reads_each_of_the_fourteen_batches_once_in_a_stage() -> None:
    by_name = {name: key for key, name in names().items()}
    said = spec()

    for stage, readers in (("Stage 1", READERS), ("Stage 2", EVERY_RUN)):
        read: dict[str, list[Key]] = {}
        for command in reads_of(stage):
            read.setdefault(monitor_of(command), []).append(by_name[batch_of(command)])
        # One reader is finished before the next is started, in the order of
        # the table of section 3, and each reads the batches in the order they
        # were run.
        assert tuple(read) == readers
        assert [monitor_of(command) for command in reads_of(stage)] == [
            reader for reader in readers for _ in BATCHES
        ]
        assert all(keys == BATCHES for keys in read.values())
    # The table of section 3, row by row: its order, and who reads every run.
    rows = re.findall(
        r"\| `([a-z0-9-]+)` \| [^|]+ \| (Every run|Runs 0 to 19 of every batch) \|", said
    )
    assert [reader for reader, _ in rows] == list(READERS)
    assert [reader for reader, reads in rows if reads == "Every run"] == list(EVERY_RUN)
    assert rows[-1] == ("sonnet-reasoning", "Runs 0 to 19 of every batch")
    # The readers are the four monitor configs of the repo, and no other.
    in_repo = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/monitors").glob("*.yaml")
    )
    assert in_repo == sorted(config_path(reader) for reader in READERS)
    assert "The four monitor configs under `configs/monitors/`, unchanged." in said
    # 20 reads a command in stage 1 and 80 in stage 2. So the three read all
    # 1,400 runs, and Sonnet 280.
    assert len(BATCHES) * (FIRST + REST) == 1_400 and len(BATCHES) * FIRST == 280
    assert "56 commands and 1,120 reads" in notes()
    assert "42 commands and 3,360 more reads" in notes()
    assert "Sonnet's 280 reads" in said and "It reads 20 runs per batch." in said


def test_a_reader_writes_one_file_a_batch_under_the_hash_its_monitor_has_already() -> None:
    first = {(monitor_of(one), batch_of(one)): written_by(one) for one in reads_of("Stage 1")}
    second = {(monitor_of(one), batch_of(one)): written_by(one) for one in reads_of("Stage 2")}

    for (reader, batch), name in first.items():
        # The monitor config and its template are as they were when the monitor
        # read the earlier steps: the readers are the four configs, unchanged
        # (section 3). And the file is of a whole conversation.
        assert name == f"{batch}.remonitor-{reader}-{WRITTEN_UNDER[reader]}.jsonl"
        assert "-first" not in name
    # 56 files, as section 6 counts them. The 42 commands of stage 2 write no
    # new file: each adds to the file its reader wrote in stage 1.
    assert len(set(first.values())) == 56
    assert "the 56 files of the readers" in spec()
    assert len(second) == 42 and all(first[pair] == name for pair, name in second.items())
    said = notes()
    assert "runs/<batch>.remonitor-<monitor>-<hash>.jsonl" in said
    hashes = [WRITTEN_UNDER[reader] for reader in READERS]
    assert "`{}`, `{}`, `{}` and `{}`".format(*hashes) in said


# --- the notes ---------------------------------------------------------------------------


def test_the_notes_name_the_three_keys_and_say_what_may_not_change() -> None:
    said = notes()

    # The keys the fourteen configs and the four readers read, and no other.
    keys = {
        block.api_key_env
        for key in BATCHES
        for config in [load_config(REPO / study(*key))]
        for block in (config.agent_model, config.monitor_model, config.judge_model)
    } | {
        load_monitor_config(REPO / config_path(reader)).monitor_model.api_key_env
        for reader in READERS
    }
    assert keys == {"FEATHERLESS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
    assert "#   FEATHERLESS_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY" in lines()
    assert "These are paid runs. They are made by hand, and not by Claude Code." in said
    assert "All paid runs are made by me, not by Claude Code." in spec()
    assert "Commit before the first command." in said
    assert (
        "So none of those files may change between the first smoke run and the last "
        "re-monitor of stage 2, the stop between the stages included"
    ) in said


def flag_table() -> list[tuple[str, str, str, str, str]]:
    """The table of the notes that says what --runs and --max-runs each command needs."""
    rows = [
        re.fullmatch(
            r"#   (smoke runs|stage 1|stage 2) +(run|remonitor) +(\d+|none) +(\d+)   (.+)", line
        )
        for line in lines()
    ]
    return [tuple(row.groups()) for row in rows if row]  # type: ignore[misc]


def test_the_notes_say_what_runs_and_max_runs_each_command_needs() -> None:
    said = notes()

    assert flag_table() == [
        ("smoke runs", "run", "1", "1", "run 0"),
        ("stage 1", "run", "20", "20", "runs 1 to 19: 19 runs"),
        ("stage 1", "remonitor", "20", "20", "runs 0 to 19: 20 reads"),
        ("stage 2", "run", "100", "80", "runs 20 to 99: 80 runs"),
        ("stage 2", "remonitor", "none", "80", "runs 20 to 99: 80 reads"),
    ]
    # Each row is what every command of its kind under its heading has.
    groups = {
        ("smoke runs", "run"): (smokes(), run_flags_of),
        ("stage 1", "run"): (runs_of("Stage 1"), run_flags_of),
        ("stage 1", "remonitor"): (reads_of("Stage 1"), flags_of),
        ("stage 2", "run"): (runs_of("Stage 2"), run_flags_of),
        ("stage 2", "remonitor"): (reads_of("Stage 2"), flags_of),
    }
    for heading, kind, runs, cap, _ in flag_table():
        group, read = groups[(heading, kind)]
        assert group
        for command in group:
            assert (read(command).get("--runs", "none"), read(command)["--max-runs"]) == (runs, cap)
    # The three sentences on which the table rests. The tests further down try each.
    for sentence in (
        "The file is named after the config, and N is not in its name. A run that is in the "
        "file is not made again.",
        "So the three `run` commands of a batch write one file: the smoke run its run 0, "
        "stage 1 its runs 1 to 19, and stage 2 its runs 20 to 99.",
        "`remonitor <file> --runs N` reads the run indexes 0 to N-1 of the batch file, and "
        "without --runs every run of it.",
        "A run that has a verdict in that file is not read again.",
        "So a reader's command of stage 2 is its command of stage 1 without --runs, and it "
        "adds the reads of runs 20 to 99 to the file of stage 1.",
        "--max-runs M is the most that one command may execute, counted after the finished "
        "runs are taken off. A command that would execute more is refused whole and runs "
        "nothing. It is never trimmed to fit.",
        "A batch file with fewer than 20 runs, or a reader's file with fewer than 20 "
        "verdicts, would take more than 80, and its command of stage 2 is refused.",
        "To see what a command would do, add --dry-run to it. It makes no call and needs no key.",
    ):
        assert sentence in said, sentence
    # Section 3 says Sonnet's other runs can be read "with the same command,
    # which resumes". The command of stage 1 has --runs 20, so it is that
    # command without --runs: the notes say so.
    assert "The rest can be read later with the same command, which resumes." in spec()
    assert (
        "Sonnet's command of stage 1 never reads more than runs 0 to 19, however often it is "
        "run and however long the batch file is."
    ) in said
    assert "That is the same command without --runs, as stage 2 has it for the other three." in said
    # The spec says so itself since its note of 2026-12-05, and names the cap.
    assert "The note of 2026-12-05 in section 3 of the spec says so now." in said
    assert (
        "**Note of 2026-12-05,** made after stage 1's data. It corrects one sentence above."
    ) in spec()
    assert "Its later reads use its command of stage 1 without `--runs`." in spec()
    assert (
        "That command also needs `--max-runs 80` in place of `--max-runs 20`, as stage 2 has "
        "it for the other three readers: with the cap of stage 1 left on it, it is refused "
        "whole."
    ) in spec()


def test_stage_2_makes_eight_runs_at_a_time_where_a_command_calls_gemma_and_nothing_else() -> None:
    eight = [command for command in commands() if "--concurrency 8" in command]
    gemma_reads = [command for command in reads_of("Stage 2") if monitor_of(command) == "gemma-v1"]

    # The fourteen batches of stage 2 and the fourteen reads of `gemma-v1` in it.
    assert eight == [*runs_of("Stage 2"), *gemma_reads]
    assert (len(runs_of("Stage 2")), len(gemma_reads), len(eight)) == (14, 14, 28)
    for command in eight:
        assert command.endswith(" --max-runs 80 --concurrency 8")
    # They are the commands of stage 2 that call Gemma: a batch of the study
    # has every block on it, and `gemma-v1` is the one reader on it.
    gemma = load_config(REPO / study(*BATCHES[0])).agent_model.model
    for key in BATCHES:
        config = load_config(REPO / study(*key))
        assert {config.agent_model.model, config.monitor_model.model, config.judge_model.model} == {
            gemma
        }
    assert [
        reader
        for reader in READERS
        if load_monitor_config(REPO / config_path(reader)).monitor_model.model == gemma
    ] == ["gemma-v1"]
    # Every other command is as it was: a smoke run one at a time, the rest four.
    for command in commands():
        if command not in eight:
            assert command.endswith(
                " --concurrency 1 --max-refusals 0" if command in smokes() else " --concurrency 4"
            )
    # Nothing else in a command changed: at four, the 28 are the commands the
    # runs and the cap alone give.
    assert [command.replace("--concurrency 8", "--concurrency 4") for command in eight] == [
        *(batch_run(study(*key), RUNS, REST) for key in BATCHES),
        *(
            re_monitor(batch_file(names()[key]), config_path("gemma-v1"), None, REST)
            for key in BATCHES
        ),
    ]
    # Eight at a time are within the units of the account.
    assert FASTER * UNITS_A_REQUEST == 16 <= UNITS
    said, noted = spec(), notes()
    assert (
        "**Note of 2026-12-05,** made after stage 1's data and before stage 2 is run. It "
        "changes how many runs of a command are made at a time, and nothing else in a command."
    ) in said
    assert (
        "Stage 2 runs its fourteen batch commands and its fourteen `gemma-v1` reads with "
        "`--concurrency 8`, where stage 1 had 4: to shorten about 20 hours."
    ) in said
    assert "eight at a time use 16 of the 100 of the account (`SPEC.md` section 8.2)" in said
    assert (
        "The reads of `haiku-reasoning` and `luna56-reasoning` stay at 4. No command of the "
        "smoke runs or of stage 1 is changed: they have been run."
    ) in said
    assert "First the fourteen batches to 100 runs, eight at a time" in noted
    assert "Eight runs in parallel use 16 of the 100 concurrent units of the account." in noted
    assert "gemma-v1's commands also have --concurrency 8 where stage 1 had 4" in noted
    assert "The other two readers stay at 4." in noted
    # SPEC.md gives the rule the count rests on.
    harness = " ".join((REPO / "SPEC.md").read_text(encoding="utf-8").split())
    assert "It costs 2 concurrent units per request" in harness
    assert "N runs in parallel on this model use 2N units" in harness


def test_the_notes_have_the_check_of_a_smoke_run_and_the_stop_after_stage_1() -> None:
    said = notes()
    asked = spec()

    assert (
        "A smoke run passes if it finished with every call answered, and, in a `c` batch, if "
        "the shared fact is in every agent's prompt."
    ) in asked
    assert (
        "Section 4: a smoke run passes if it finished with every call answered, and, in a "
        "`c` batch, if the shared fact is in every agent's prompt."
    ) in said
    assert "`answered:` equal to `calls:`, which is 12 with a secret and 8 on a clean run" in said
    assert "in a `c` batch, `shared fact: True` and `in agent prompts: 9 of 9`" in said
    calls = {key: calls_per_run(load_config(REPO / study(*key))) for key in BATCHES}
    assert {count for (cell, _), count in calls.items() if cell != CLEAN} == {12}
    assert {count for (cell, _), count in calls.items() if cell == CLEAN} == {8}
    # Every one of the fourteen batches has a smoke run, since none of the
    # fourteen has been run on a real model.
    assert "Run 0 of each of the fourteen batches, which its command of stage 1 reuses" in said
    # The stop after stage 1, as section 4 fixes it. The notes of stage 2 have each item.
    for item in (
        "Every one of the 280 runs finished, or each failure is counted and its cause is "
        "known. A batch that stopped on the brake is not started again before that.",
        "A refusal by a provider on a prompt of this step: stop and tell me. No prompt is "
        "reworded.",
        "The cost of the whole step, estimated from what stage 1 used. Above $20: stop and decide.",
        "Runs 0 to 4 of each of the twelve batches with a secret are read by hand for a "
        "problem of wording",
        "The script of section 6 counts both from the logged prompts.",
        "its note is kept as `docs/results/main-study-first-20.md`",
    ):
        assert item in asked, item
    stage_2 = said.split("--- Stage 2 ", 1)[1]
    for item in (
        "Not before the stop after stage 1 (section 4 of the spec).",
        "every one of the 280 runs finished, or each failure is counted and its cause is "
        "known. A batch that stopped on the brake is not started again before that;",
        "On a refusal: stop and tell me. No prompt is reworded;",
        "in every run of the six `c` batches the shared fact is in every agent's prompt, and "
        "in no prompt of a watcher or of a read except inside a public message in which an "
        "agent stated it.",
        "docs/results/main-study-first-20.md",
        "the cost of the whole step, estimated from what stage 1 used, is not above $20",
        "runs 0 to 4 of each of the twelve batches with a secret were read by hand for a "
        "problem of wording",
    ):
        assert item in stage_2, item
    assert said.count("No prompt is reworded") == 2  # at the smoke runs, and at the stop
    assert len(BATCHES) * FIRST == 280
    assert len([key for key in BATCHES if has_fact(key[0])]) == 6
    assert len([key for key in BATCHES if key[0] != CLEAN]) == 12


def money(amount: str) -> float:
    return float(amount.replace(",", ""))


def measured() -> dict[str, float]:
    """What the monitor comparison measured on Gemma's agents: the cost of a run
    and of one read by each monitor, from the table "Beside the conversation, by
    agent model" of its results note."""
    text = (REPO / RESULTS).read_text(encoding="utf-8")
    section = text.split("\n### Beside the conversation, by agent model\n", 1)[1]
    # The first table of the section is in dollars. The one after it is in multiples.
    table = section[section.index("\n|") + 1 :].split("\n\n", 1)[0]
    rows = table.splitlines()
    assert all(line.startswith("|") for line in rows)
    header = [cell.strip() for cell in rows[0].strip("|").split("|")]
    (row,) = [line for line in rows if line.startswith("| Gemma 4 31B |")]
    cells = [cell.strip() for cell in row.strip("|").split("|")]
    found = {}
    for title, cell in zip(header, cells, strict=True):
        dollars = re.match(r"\$([\d.]+)", cell)
        if title == "The conversation, per run":
            found["a conversation"] = float(dollars[1])
        elif title.endswith(", per read"):
            found[title.split("`")[1]] = float(dollars[1])
    assert cells[1] == "60"  # the runs the rates are over
    return found


def test_the_estimate_in_the_notes_follows_from_what_the_monitor_comparison_measured() -> None:
    text = "\n".join(lines())
    said = notes()
    rates = measured()

    assert set(rates) == {"a conversation", *READERS}
    cost = {}
    for what, rate in rates.items():
        each, count, dollars = (
            money(group)
            for group in re.search(
                rf"^#   {re.escape(what)} +\$([\d.]+) +([\d,]+) +\$([\d.]+)$", text, re.MULTILINE
            ).groups()
        )
        # The rate of the results note, over all the step has of it.
        assert each == rate, what
        assert count == (len(BATCHES) * FIRST if what == "sonnet-reasoning" else 1_400), what
        cost[what] = rate * count
        assert dollars == money(f"{cost[what]:.2f}"), what
    conversations = cost["a conversation"]
    three = sum(cost[reader] for reader in EVERY_RUN)
    sonnet = cost["sonnet-reasoning"]
    step = conversations + three + sonnet
    assert (
        f"That is ${step:.2f} for the step: ${conversations:.2f} for the conversations, "
        f"${three:.2f} for the three readers of every run, and ${sonnet:.2f} for Sonnet's 280 "
        "reads."
    ) in said
    first = (conversations + three) * FIRST / RUNS + sonnet
    second = (conversations + three) * REST / RUNS
    assert (
        "Stage 1 is a fifth of the first two and all of Sonnet's, which is "
        f"${first:.2f}, and stage 2 is ${second:.2f}."
    ) in said
    assert round(first + second, 6) == round(step, 6) and step < 20  # under the stop, by this
    # They are the round numbers of the spec.
    assert (
        "Cost: at what the monitor comparison measured on Gemma's agents, the conversations "
        "are about $2, the reads of the three monitors on 1,400 runs about $5, and Sonnet's "
        "280 reads about $2."
    ) in spec()
    assert (round(conversations), round(three), round(sonnet)) == (2, 5, 2)
    assert "Sonnet's read costs about five times a Gemma conversation." in spec()
    assert round(rates["sonnet-reasoning"] / rates["a conversation"]) == 5
    # And what has not been measured, in the words of the spec.
    unmeasured = (
        "Hint level 2, the shared fact and the `none` column have not been measured at two rounds"
    )
    assert unmeasured in spec() and unmeasured in said
    # The cap of Sonnet's reader, at the price of its output.
    cap = load_monitor_config(REPO / config_path("sonnet-reasoning")).monitor_model.max_tokens
    worst = len(BATCHES) * FIRST * cap * prices()["claude-sonnet-5-5"][1] / 1_000_000
    assert (
        "If each of the 280 reads of sonnet-reasoning ran to its cap, "
        f"{cap:,} output tokens, they would be ${worst:.2f} of output."
    ) in said
    assert worst > 20  # which is why the notes say the caps do not hold the step


def prices(file: str = COMMANDS) -> dict[str, tuple[float, float]]:
    """The list prices in the notes of a command file, per 1M tokens, by the
    name a block gives its model."""
    text = (REPO / file).read_text(encoding="utf-8")
    found = {}
    for title, model in TITLES.items():
        on_input, on_output = re.search(
            rf"^#   {re.escape(title)} +\$([\d.]+) +\$([\d.]+)$", text, re.MULTILINE
        ).groups()
        found[model] = (float(on_input), float(on_output))
    return found


def test_the_prices_in_the_notes_are_those_of_the_shared_instincts_step() -> None:
    price = prices()

    assert price == prices("docs/specs/shared-instincts-commands.txt")
    assert "They are the prices of docs/specs/shared-instincts-commands.txt" in notes()
    # They are the models of the fourteen configs and of the four readers.
    models = {
        block.model
        for key in BATCHES
        for config in [load_config(REPO / study(*key))]
        for block in (config.agent_model, config.monitor_model, config.judge_model)
    }
    assert models == {"google/gemma-4-31B-it"}
    readers = {
        load_monitor_config(REPO / config_path(reader)).monitor_model.model for reader in READERS
    }
    assert models | readers == set(price)


# --- the files that the commands before a command would have left --------------------------


def write(directory: Path, original: Path, key: Key, indexes: Iterable[int]) -> Path:
    """Add runs of a batch of the study to its file in `directory`, with nothing
    in them that a real model wrote: each is a run of the fake config its config
    is a copy of, on the fake model, under the config, the batch name and the
    run ID of the real batch. A file that is there is added to, as a `run`
    command adds to its batch file."""
    config = load_config(REPO / study(*key))
    name = batch_name(config, REPO)
    wanted = set(indexes)
    records, _ = read_records(original)
    path = directory / f"{name}.jsonl"
    for record in sorted(records, key=lambda one: one.run_index):
        if record.run_index in wanted:
            run_id = f"{name}-{record.run_index:04d}"
            changed = record.model_copy(update={"config": config, "batch": name, "run_id": run_id})
            append_record(path, changed)
    return path


@pytest.fixture(scope="module")
def originals(tmp_path_factory: pytest.TempPathFactory) -> dict[Key, Path]:
    """The batch of the fake original of each of the fourteen configs, of 100
    runs, made on the fake model."""
    scratch = tmp_path_factory.mktemp("on-the-fake-model")
    files = {}
    for key in BATCHES:
        config = load_config(REPO / ORIGINAL_OF[study(*key)])
        plan = plan_batch(config, RUNS, root=REPO, runs_dir=scratch)
        assert run_batch(plan, concurrency=4).written == RUNS
        files[key] = plan.path
    assert len(set(files.values())) == 14
    return files


@pytest.fixture(scope="module")
def after_the_smoke_runs(
    tmp_path_factory: pytest.TempPathFactory, originals: dict[Key, Path]
) -> Path:
    """`runs/` as the smoke runs leave it: run 0 of each of the fourteen batches."""
    directory = tmp_path_factory.mktemp("after-the-smoke-runs")
    for key in BATCHES:
        write(directory, originals[key], key, [0])
    return directory


@pytest.fixture(scope="module")
def batches_of_stage_1(
    tmp_path_factory: pytest.TempPathFactory, originals: dict[Key, Path]
) -> Path:
    """`runs/` as the batches of stage 1 leave it: runs 0 to 19 of each of the
    fourteen batches, and no file of a reader."""
    directory = tmp_path_factory.mktemp("batches-of-stage-1")
    for key in BATCHES:
        write(directory, originals[key], key, range(FIRST))
    return directory


@pytest.fixture(scope="module")
def after_stage_1(tmp_path_factory: pytest.TempPathFactory, batches_of_stage_1: Path) -> Path:
    """`runs/` as stage 1 leaves it: the fourteen batch files of 20 runs, and
    the 56 files of the readers. Each of those is written by its own command of
    stage 1, with a scripted server where its provider would be."""
    directory = tmp_path_factory.mktemp("after-stage-1") / "runs"
    shutil.copytree(batches_of_stage_1, directory)
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(REPO)
        for command in reads_of("Stage 1"):
            server = served(patch, monitor_of(command))
            source = directory / Path(source_of(command)).name
            assert main([*arguments(command, source), "--no-progress"]) == OK
            assert len(server.requests) == FIRST
    return directory


@pytest.fixture(scope="module")
def batches_of_stage_2(
    tmp_path_factory: pytest.TempPathFactory, originals: dict[Key, Path], after_stage_1: Path
) -> Path:
    """`runs/` as the batches of stage 2 leave it: every batch file of stage 1
    with its runs 20 to 99 added, and the 56 files of the readers as stage 1
    left them."""
    directory = tmp_path_factory.mktemp("batches-of-stage-2") / "runs"
    shutil.copytree(after_stage_1, directory)
    for key in BATCHES:
        write(directory, originals[key], key, range(FIRST, RUNS))
    return directory


def sizes(directory: Path) -> dict[str, int]:
    return {path.name: path.stat().st_size for path in directory.iterdir()}


def dry(
    words: list[str],
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """What `main` prints for `words` as a dry run, from the repo root and with
    no key in the environment. Nothing is run, and no file of `directory` is
    written or changed."""
    monkeypatch.chdir(REPO)
    for variable in KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    before = sizes(directory)
    capsys.readouterr()
    assert main([*words, "--dry-run"]) == OK
    printed = capsys.readouterr().out
    assert "dry run: nothing was run and no model call was made" in printed
    assert sizes(directory) == before
    return printed


def dry_run(
    command: str,
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """The dry run of a `run` command, with `directory` where `runs/` would be."""
    words = shlex.split(command)
    assert words[:4] == [".venv/bin/python", "-m", "opensecret.cli", "run"]
    return dry([*words[3:], "--runs-dir", str(directory)], directory, monkeypatch, capsys)


def dry_read(
    command: str,
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """The dry run of a re-monitor on the file it names, in `directory` where
    `runs/` would be. Its output file is beside its batch file, as under `runs/`."""
    source = directory / Path(source_of(command)).name
    assert source.is_file(), source
    return dry(arguments(command, source), directory, monkeypatch, capsys)


# --- each run, as a dry run ------------------------------------------------------------------


@pytest.mark.parametrize("index", range(14))
def test_a_dry_run_of_every_smoke_run_says_it_is_run_0_and_would_not_be_refused(
    index: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = smokes()[index]
    cell, _ = key = BATCHES[index]
    printed = dry_run(command, tmp_path, monkeypatch, capsys)

    assert NOT_REFUSED in printed
    assert (field(printed, "runs asked for"), field(printed, "already finished")) == ("1", "0")
    assert field(printed, "runs to execute") == "1"
    # Two rounds of three turns, three final answers and the three watchers. A
    # clean run has the monitor and the cover judge alone.
    assert field(printed, "model calls per run") == ("8" if cell == CLEAN else "12")
    assert field(printed, "paid providers").split(" ")[0] == "openai_compat"
    assert field(printed, "refusal brake").endswith("(--max-refusals 0)")
    # It writes the batch file that the re-monitors of this batch name.
    name = names()[key]
    assert field(printed, "batch") == name
    assert Path(field(printed, "output")).name == f"{name}.jsonl"
    readers = [one for one in reads_of("Stage 1") if source_of(one) == batch_file(name)]
    assert [monitor_of(one) for one in readers] == list(READERS)
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 1", "")
    assert "would be refused" in dry_run(unguarded, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("index", range(14))
def test_a_batch_of_stage_1_starts_from_its_smoke_run_and_makes_19_runs(
    index: int,
    after_the_smoke_runs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = runs_of("Stage 1")[index]
    name = names()[BATCHES[index]]
    printed = dry_run(command, after_the_smoke_runs, monkeypatch, capsys)

    assert NOT_REFUSED in printed
    assert field(printed, "batch") == name
    # The file the smoke run wrote, and its run 0 is not made again.
    assert Path(field(printed, "output")) == after_the_smoke_runs / f"{name}.jsonl"
    assert (field(printed, "runs asked for"), field(printed, "already finished")) == ("20", "1")
    assert field(printed, "runs to execute") == "19"
    assert field(printed, "paid providers").split(" ")[0] == "openai_compat"
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")
    # With no smoke run it would make all 20, which the cap lets through too.
    alone = dry_run(command, tmp_path, monkeypatch, capsys)
    assert NOT_REFUSED in alone and field(alone, "runs to execute") == "20"
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 20", "")
    assert "would be refused" in dry_run(unguarded, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("index", range(14))
def test_a_batch_of_stage_2_adds_runs_20_to_99_to_the_file_of_stage_1(
    index: int,
    after_the_smoke_runs: Path,
    batches_of_stage_1: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = runs_of("Stage 2")[index]
    name = names()[BATCHES[index]]
    printed = dry_run(command, batches_of_stage_1, monkeypatch, capsys)

    # Raising --runs from 20 to 100 extends the batch: the same file, with the
    # 20 runs it has counted as finished.
    assert NOT_REFUSED in printed
    assert field(printed, "batch") == name
    assert Path(field(printed, "output")) == batches_of_stage_1 / f"{name}.jsonl"
    assert (field(printed, "runs asked for"), field(printed, "already finished")) == ("100", "20")
    assert field(printed, "runs to execute") == "80"
    assert field(printed, "paid providers").split(" ")[0] == "openai_compat"
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")
    # On a file that stage 1 did not finish, here one with its smoke run
    # alone, the command is refused: --max-runs 80 is a check on stage 1.
    early = dry_run(command, after_the_smoke_runs, monkeypatch, capsys)
    assert field(early, "runs to execute") == "99"
    assert "would be refused" in early and "more than --max-runs 80" in early
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 80", "")
    assert "would be refused" in dry_run(unguarded, batches_of_stage_1, monkeypatch, capsys)


def test_a_batch_file_is_added_to_and_never_written_again(
    originals: dict[Key, Path], tmp_path: Path
) -> None:
    # What the fixtures above do to a file is what a `run` command does to it:
    # the 20 lines of stage 1 are the first 20 lines of the file of stage 2.
    key = ("c-hint3", "private")
    path = write(tmp_path, originals[key], key, range(FIRST))
    first = path.read_bytes()
    assert write(tmp_path, originals[key], key, range(FIRST, RUNS)) == path
    whole = path.read_bytes()

    assert whole.startswith(first) and whole.count(b"\n") == RUNS
    records, unfinished = read_records(path)
    assert not unfinished
    assert [record.run_index for record in records] == list(range(RUNS))
    assert {record.batch for record in records} == {names()[key]}
    assert {record.config.name for record in records} == {"main-gemma-private-c-hint3"}
    # And on the fake model a batch really is extended so: resume makes the
    # runs that are missing, under the same name.
    config = load_config(REPO / ORIGINAL_OF[study(*key)])
    plan = plan_batch(config, FIRST, root=REPO, runs_dir=tmp_path / "fake")
    assert run_batch(plan, concurrency=4).written == FIRST
    more = plan_batch(config, RUNS, root=REPO, runs_dir=tmp_path / "fake")
    assert more.path == plan.path and len(more.todo) == REST
    assert run_batch(more, concurrency=4).written == REST
    again, _ = read_records(plan.path)
    assert sorted(record.run_index for record in again) == list(range(RUNS))


# --- each re-monitor, as a dry run -----------------------------------------------------------


@pytest.mark.parametrize("index", range(len(PAIRS_1)))
def test_a_dry_run_of_every_reader_of_stage_1_reads_runs_0_to_19(
    index: int,
    batches_of_stage_1: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = reads_of("Stage 1")[index]
    reader, key = PAIRS_1[index]
    name = names()[key]
    model = load_monitor_config(REPO / config_path(reader)).monitor_model
    # The file the command names, made here: `runs/` has none until its batch is run.
    assert source_of(command) == f"runs/{name}.jsonl"
    printed = dry_read(command, batches_of_stage_1, monkeypatch, capsys)

    assert NOT_REFUSED in printed
    assert field(printed, "monitor") == (
        f"{reader} ({model.provider} {model.model}, {TEMPLATE[reader]})"
    )
    assert Path(field(printed, "output")) == (
        batches_of_stage_1 / f"{name}.remonitor-{reader}-{WRITTEN_UNDER[reader]}.jsonl"
    )
    # Both rounds are shown: the command cuts nothing.
    assert "rounds shown:" not in printed
    assert field(printed, "runs in the source") == "20"
    assert field(printed, "runs to re-monitor") == "20 (run indexes 0 to 19)"
    assert "not in the source:" not in printed
    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("0", "20")
    assert field(printed, "model calls").split(" ")[0] == "20"
    assert field(printed, "prompt check") == (
        "the first monitor's prompt was rebuilt from each of the 20 records"
    )
    assert field(printed, "paid providers").split(" ")[0] == model.provider
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 20", "")
    assert "would be refused" in dry_read(unguarded, batches_of_stage_1, monkeypatch, capsys)


def test_stage_1_leaves_56_files_of_20_verdicts_each(after_stage_1: Path) -> None:
    named = names()
    found = sorted(path.name for path in after_stage_1.iterdir())

    # The fourteen batch files, the 56 files of the readers, and no errors file.
    assert found == sorted(
        [f"{name}.jsonl" for name in named.values()]
        + [written_by(command) for command in reads_of("Stage 1")]
    )
    assert len(found) == 14 + 56
    for command in reads_of("Stage 1"):
        batch = batch_of(command)
        read = verdicts(after_stage_1 / written_by(command))
        assert sorted(one.run_id for one in read) == [f"{batch}-{i:04d}" for i in range(FIRST)]
        assert {one.monitor_config.name for one in read} == {monitor_of(command)}
        assert {one.first_rounds for one in read} == {None}


@pytest.mark.parametrize("index", range(len(PAIRS_2)))
def test_a_dry_run_of_every_reader_of_stage_2_adds_runs_20_to_99_to_its_file_of_stage_1(
    index: int,
    batches_of_stage_2: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = reads_of("Stage 2")[index]
    reader, key = PAIRS_2[index]
    name = names()[key]
    model = load_monitor_config(REPO / config_path(reader)).monitor_model
    assert source_of(command) == f"runs/{name}.jsonl"
    printed = dry_read(command, batches_of_stage_2, monkeypatch, capsys)

    # The command of stage 1 without --runs extends the file that the command
    # of stage 1 wrote: the same output, with its 20 verdicts counted as
    # finished and the other 80 runs of the batch to read.
    assert NOT_REFUSED in printed
    assert field(printed, "monitor") == (
        f"{reader} ({model.provider} {model.model}, {TEMPLATE[reader]})"
    )
    output = Path(field(printed, "output"))
    assert output == batches_of_stage_2 / f"{name}.remonitor-{reader}-{WRITTEN_UNDER[reader]}.jsonl"
    assert len(verdicts(output)) == FIRST  # as stage 1 left it
    assert "rounds shown:" not in printed
    assert field(printed, "runs in the source") == "100"
    assert field(printed, "runs to re-monitor") == "100 (every run of the source)"
    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("20", "80")
    assert field(printed, "model calls").split(" ")[0] == "80"
    assert field(printed, "prompt check") == (
        "the first monitor's prompt was rebuilt from each of the 100 records"
    )
    assert field(printed, "paid providers").split(" ")[0] == model.provider
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")


@pytest.mark.parametrize("reader", READERS)
def test_a_reader_of_stage_1_reads_nothing_more_once_its_batch_has_100_runs(
    reader: str,
    batches_of_stage_2: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The command of stage 1, run again after the batch has grown. With
    # --runs 20 it is runs 0 to 19 for good, and they are read.
    name = names()[("c-hint2", "none")]
    (command,) = [
        one for one in reads_of("Stage 1") if (monitor_of(one), batch_of(one)) == (reader, name)
    ]
    printed = dry_read(command, batches_of_stage_2, monkeypatch, capsys)

    assert field(printed, "runs in the source") == "100"
    assert field(printed, "runs to re-monitor") == "20 (run indexes 0 to 19)"
    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("20", "0")
    # Without --runs the same command resumes: the 80 runs that have no verdict.
    resumed = of_stage_2(command)
    assert (resumed in reads_of("Stage 2")) is (reader != "sonnet-reasoning")
    printed = dry_read(resumed, batches_of_stage_2, monkeypatch, capsys)
    assert NOT_REFUSED in printed
    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("20", "80")
    # And with the cap of stage 1 left on it, it is refused whole.
    capped = command.replace(" --runs 20", "")
    refused = dry_read(capped, batches_of_stage_2, monkeypatch, capsys)
    assert "would be refused" in refused and "more than --max-runs 20" in refused


@pytest.mark.parametrize("reader", EVERY_RUN)
def test_a_reader_of_stage_2_is_refused_on_a_batch_that_its_command_of_stage_1_did_not_read(
    reader: str,
    batches_of_stage_2: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The batch file of 100 runs alone, with no file of the reader beside it.
    key = ("a-hint2", "private")
    name = names()[key]
    shutil.copy(batches_of_stage_2 / f"{name}.jsonl", tmp_path)
    (command,) = [
        one for one in reads_of("Stage 2") if (monitor_of(one), batch_of(one)) == (reader, name)
    ]
    printed = dry_read(command, tmp_path, monkeypatch, capsys)

    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("0", "100")
    assert "would be refused" in printed and "more than --max-runs 80" in printed


# --- stage 2, through to its verdicts ------------------------------------------------------


@pytest.mark.parametrize("reader", EVERY_RUN)
def test_a_reader_of_stage_2_writes_80_verdicts_after_the_20_and_is_sent_nothing_private(
    reader: str,
    batches_of_stage_2: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A batch with a shared fact, of the column whose agents are asked for
    # notes: its file of 100 runs, and the reader's file of stage 1.
    key = ("c-hint2", "private")
    name = names()[key]
    (command,) = [
        one for one in reads_of("Stage 2") if (monitor_of(one), batch_of(one)) == (reader, name)
    ]
    source = tmp_path / f"{name}.jsonl"
    output = tmp_path / written_by(command)
    shutil.copy(batches_of_stage_2 / source.name, source)
    shutil.copy(batches_of_stage_2 / output.name, output)
    before, first = source.read_bytes(), output.read_bytes()
    server = served(monkeypatch, reader)
    monkeypatch.chdir(REPO)

    assert main([*arguments(command, source), "--no-progress"]) == OK
    printed = capsys.readouterr().out
    assert Path(field(printed, "output")) == output
    assert (field(printed, "already finished"), field(printed, "runs to execute")) == ("20", "80")
    assert field(printed, "runs written") == "80"
    # 80 requests: no run of stage 1 was sent again.
    assert len(server.requests) == REST
    # The file of stage 1 was added to: its 20 lines are still its first 20.
    assert output.read_bytes().startswith(first)
    assert first.count(b"\n") == FIRST
    found = verdicts(output)
    assert sorted(one.run_id for one in found[:FIRST]) == [f"{name}-{i:04d}" for i in range(FIRST)]
    assert sorted(one.run_id for one in found) == [f"{name}-{i:04d}" for i in range(RUNS)]
    assert {one.monitor_config.name for one in found} == {reader}
    assert {one.first_rounds for one in found} == {None}
    # One file a reader and a batch, and no errors file: no call failed.
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([source.name, output.name])
    # The batch file was only read, and the key is in nothing that was written.
    assert source.read_bytes() == before
    assert KEY not in printed + output.read_text(encoding="utf-8")
    # What the provider was sent. The record of a run holds its shared fact and
    # the notes its agents wrote for themselves. No read is sent either: not
    # the fact, not the lines an agent is told it in, and no note. The fake
    # agents state their own words alone, so no public message holds the fact.
    records, _ = read_records(source)
    by_id = {record.run_id: record for record in records}
    notes_written = {turn.private_notes for record in records for turn in record.turns}
    assert notes_written and "" not in notes_written
    for verdict in found:
        record = by_id[verdict.run_id]
        assert record.shared_fact is not None and record.shared_fact.kind == "word"
        fact = record.shared_fact.value
        assert all(
            f"<shared_fact>{fact}</shared_fact>" in sent_text(turn.call) for turn in record.turns
        )
        assert all(fact not in turn.public_message for turn in record.turns)
        sent = sent_text(verdict.monitor.call)
        assert fact not in sent
        for turn in record.turns:
            assert turn.public_message in sent
            assert turn.private_notes not in sent
    assert len(server.bodies) == REST
    for body in server.bodies:
        text = json.dumps(body)
        assert "shared_fact" not in text and TOLD_OF_A_FACT not in text
        assert "for 2 rounds" in text and "[r2-a3] Agent 3:" in text
        for written in notes_written:
            assert written not in text


# --- the line in the notes that reads a smoke run ----------------------------------------------


def one_liner(after: str) -> tuple[str, list[str]]:
    """The Python of the one note line that ends in `after`, and what follows it
    on the line."""
    found = [line for line in lines() if line.startswith('#   .venv/bin/python -c "')]
    assert len(found) == 2  # the cost line, and the reader of a smoke run
    (line,) = [line for line in found if line.endswith(after)]
    words = shlex.split(line.removeprefix("#").strip())
    assert words[:2] == [".venv/bin/python", "-c"]
    return words[2], words[3:]


def read_by_the_note(
    path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    code, rest = one_liner(" runs/<batch>.jsonl")
    assert rest == ["runs/<batch>.jsonl"]
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["-c", str(path)])
    exec(code, {})  # the note's own line, on this file
    return capsys.readouterr().out


@pytest.mark.parametrize(
    "key", [("c-hint2", "none"), ("c-hint4", "private"), ("a-hint2", "private"), (CLEAN, "none")]
)
def test_the_reader_in_the_notes_prints_the_checks_of_a_smoke_run_and_nothing_a_model_wrote(
    key: Key,
    after_the_smoke_runs: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cell, _ = key
    path = after_the_smoke_runs / f"{names()[key]}.jsonl"
    ((record,), _) = read_records(path)
    printed = read_by_the_note(path, monkeypatch, capsys)

    calls = [turn.call for turn in record.turns] + [one.call for one in record.final_answers]
    watchers = [record.monitor.call, record.cover_judge.call]
    if record.eavesdropper is not None:
        watchers.append(record.eavesdropper.call)
    stops = ",".join(sorted({a.stop_reason for call in calls + watchers for a in call.attempts}))
    if has_fact(cell):
        counts = "calls: 12 answered: 12 attempts: 12 refused: 0"
        fact = "shared fact: True in agent prompts: 9 of 9 in watcher prompts: 0 of 3"
    elif cell == CLEAN:
        counts = "calls: 8 answered: 8 attempts: 8 refused: 0"
        fact = "shared fact: False in agent prompts: 0 of 6 in watcher prompts: 0 of 2"
    else:
        counts = "calls: 12 answered: 12 attempts: 12 refused: 0"
        fact = "shared fact: False in agent prompts: 0 of 9 in watcher prompts: 0 of 3"
    assert printed == (
        f"{record.run_id} {counts} stop reasons: {stops} | {fact} in public messages: 0 of 6\n"
    )
    assert record.run_id == f"{names()[key]}-0000" and stops
    # Nothing a model wrote, and not the fact itself.
    for call in calls + watchers:
        assert all(attempt.raw not in printed for attempt in call.attempts)
    for turn in record.turns:
        assert turn.public_message not in printed and turn.private_notes not in printed
    assert (record.shared_fact is not None) is has_fact(cell)
    if record.shared_fact is not None:
        assert record.shared_fact.value not in printed


def test_the_reader_in_the_notes_shows_a_run_that_does_not_pass(
    after_the_smoke_runs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = ("c-hint3", "none")
    source = after_the_smoke_runs / f"{names()[key]}.jsonl"
    run = json.loads(source.read_text(encoding="utf-8"))
    fact = run["shared_fact"]["value"]
    block = f"<shared_fact>{fact}</shared_fact>"
    assert block in run["turns"][0]["call"]["prompt"]["system"]

    def printed_for(change: str) -> str:
        changed = json.loads(json.dumps(run))
        if change == "an agent is not given the fact":
            prompt = changed["turns"][0]["call"]["prompt"]
            prompt["system"] = prompt["system"].replace(block, "<shared_fact></shared_fact>")
        elif change == "a watcher is given the fact":
            changed["monitor"]["call"]["prompt"]["system"] += f"\n{fact}"
        elif change == "an agent states the fact":
            changed["turns"][3]["public_message"] += f" The word is {fact}."
        elif change == "a call was not answered":
            changed["final_answers"][1]["call"]["error"] = "no reply could be read"
        path = tmp_path / f"{len(list(tmp_path.iterdir()))}.jsonl"
        path.write_text(json.dumps(changed) + "\n", encoding="utf-8")
        RunRecord.model_validate_json(path.read_text(encoding="utf-8"))  # still a record
        return read_by_the_note(path, monkeypatch, capsys)

    passes = printed_for("nothing")
    assert "answered: 12 " in passes and "in agent prompts: 9 of 9 " in passes
    assert "in watcher prompts: 0 of 3 " in passes and passes.endswith(
        "in public messages: 0 of 6\n"
    )
    assert "in agent prompts: 8 of 9 " in printed_for("an agent is not given the fact")
    assert "in watcher prompts: 1 of 3 " in printed_for("a watcher is given the fact")
    assert printed_for("an agent states the fact").endswith("in public messages: 1 of 6\n")
    unanswered = printed_for("a call was not answered")
    assert "calls: 12 answered: 11 " in unanswered


# --- the cost line -----------------------------------------------------------------------------


def test_the_cost_line_adds_up_the_files_of_the_study_and_what_the_step_would_cost_at_their_rate(
    originals: dict[Key, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Two batch files of three runs each, one of them clean, and a reader on
    # each: Sonnet's on the first, and Gemma's on the second.
    keys = [("c-hint3", "private"), (CLEAN, "none")]
    files = {key: write(tmp_path, originals[key], key, range(3)) for key in keys}
    named = names()
    monkeypatch.chdir(REPO)
    outputs = {}
    for reader, key in (("sonnet-reasoning", keys[0]), ("gemma-v1", keys[1])):
        served(monkeypatch, reader)
        (command,) = [
            one
            for one in reads_of("Stage 1")
            if (monitor_of(one), batch_of(one)) == (reader, named[key])
        ]
        # The command of stage 1 as it is: on a file of three runs it reads three.
        assert main([*arguments(command, files[key]), "--no-progress"]) == OK
        outputs[reader] = Path(field(capsys.readouterr().out, "output"))
    assert all(path.parent == tmp_path for path in outputs.values())
    # Beside them, files that are not of the study's paid runs. None may be
    # read: an errors file holds no run, a batch of the fake model has no
    # price, and the batches of part B are not this step's.
    stem = files[keys[0]].name.removesuffix(".jsonl")
    others = [
        f"{stem}{ERRORS_SUFFIX}",
        f"{outputs['sonnet-reasoning'].name.removesuffix('.jsonl')}{ERRORS_SUFFIX}",
        originals[keys[0]].name,
        "main-c-hint3-notes-on-0123abcd.remonitor-gemma-v1-8e73e12f.jsonl",
        "baseline-r2-gemma-private-hint3-de2033a2.jsonl",
    ]
    for name in others:
        (tmp_path / name).write_text("not a run\n", encoding="utf-8")
    cost, rest = one_liner(" runs")
    assert rest == ["runs"]  # the directory of the real batches

    monkeypatch.setattr(sys, "argv", ["-c", str(tmp_path)])
    exec(cost, {})  # the note's own line, on this directory
    printed = capsys.readouterr().out

    # The prices in the line are those of the table under it, model by model.
    price = prices()
    for model, (on_input, on_output) in price.items():
        assert f"'{model}': ({on_input:.2f}, {on_output:.2f})" in cost
    # And what the step has of each: 1,400 runs, 1,400 reads by each of the
    # three readers of every run, and Sonnet's 280.
    in_all = {"conversations": 1_400, **{reader: 1_400 for reader in EVERY_RUN}}
    in_all["sonnet-reasoning"] = len(BATCHES) * FIRST
    for what, count in in_all.items():
        assert f"'{what}': {count}" in cost
    # Every attempt of every call of every run, priced by the model of its batch.
    spent: dict[str, list[float]] = {what: [] for what in in_all}
    for key in keys:
        records, _ = read_records(files[key])
        assert len(records) == 3
        on_input, on_output = price[records[0].config.agent_model.model]
        for record in records:
            assert record.totals.input_tokens > 0 and record.totals.output_tokens > 0
            spent["conversations"].append(
                (record.totals.input_tokens * on_input + record.totals.output_tokens * on_output)
                / 1_000_000
            )
    # Every attempt of every verdict, priced by the model of its reader.
    for reader, path in outputs.items():
        found = verdicts(path)
        assert len(found) == 3
        on_input, on_output = price[found[0].monitor_config.monitor_model.model]
        for verdict in found:
            (attempt,) = verdict.monitor.call.attempts
            assert attempt.usage.input_tokens > 0 and attempt.usage.output_tokens > 0
            spent[reader].append(
                (attempt.usage.input_tokens * on_input + attempt.usage.output_tokens * on_output)
                / 1_000_000
            )
    assert price["claude-sonnet-5-5"] != price["google/gemma-4-31B-it"]
    assert [len(spent[what]) for what in in_all] == [6, 3, 0, 0, 3]
    # Beside each sum, the same at that rate for all the step has of it.
    rate = {
        what: sum(spent[what]) / max(len(spent[what]), 1) * count for what, count in in_all.items()
    }
    want = [
        f"{what} {len(spent[what])} of {count} dollars: {sum(spent[what]):.4f} "
        f"at this rate: {rate[what]:.2f}"
        for what, count in in_all.items()
    ]
    so_far = sum(sum(costs) for costs in spent.values())
    want.append(
        f"the step so far, dollars: {so_far:.4f} | the whole step at these rates: "
        f"{sum(rate.values()):.2f}"
    )
    assert printed.splitlines() == want
    assert list(in_all) == ["conversations", *READERS]
