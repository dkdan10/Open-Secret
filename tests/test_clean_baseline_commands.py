"""The command file of the clean baseline:
docs/specs/clean-baseline-commands.txt.

It holds the paid runs of the step, one command per line. Part A is one smoke
run, then the 72 re-monitors of the first 2, 3 and 4 rounds of the pilot's 24
batches (docs/specs/clean-baseline.md, section 3.2). Part B is below it, under
a heading of its own: four smoke runs, the 24 batches of new conversations of
2 rounds and of 3, and the 36 re-monitors of those 24 batch files (section 5,
with its amendment of 2026-12-02). The commands are made by hand. Here they
are only read.

The batch files a command names are under `runs/`, which is not in git. So a
batch is checked against the table "What was run" of the pilot's results note,
as for the command file of the re-monitor (test_remonitor_commands.py, which
also checks that the note names the batches as their configs name them today).
Each command is then tried with a batch made on the fake model in the place of
the pilot's: as a dry run, which builds no client and needs no API key, and
through to its verdicts with a scripted `Server` where the provider would be.
No request leaves the process.

A batch of part B does not exist until its command is run. A re-monitor of
part B names its file all the same, by the name its config gives today, and
that is checked here. Such a command is tried on a batch of the fake model
under that name, of 2 rounds or 3 as the real one will have.
"""

import fnmatch
import json
import re
import shlex
import sys
from pathlib import Path

import pytest

from baseline import BATCHES as NEW_BATCHES
from baseline import LENGTHS as NEW_LENGTHS
from baseline import ORIGINAL_OF as NEW_ORIGINAL_OF
from baseline import baseline
from helpers import REPO, block, make_config
from http_helpers import KEY, Reply, Server
from monitors import READS, TEMPLATE, batch_file, batches_of, config_path, pilot_batches
from opensecret import clients as clients_module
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
from opensecret.records import append_record, calls_of
from opensecret.remonitor import ERRORS_SUFFIX, output_name
from opensecret.summarize import read_records
from pilot import BATCHES, CONDITIONS, MODELS, real
from test_pilot_commands import config_of
from test_pilot_commands import flags_of as run_flags_of
from test_remonitor_commands import (
    KEY_VARIABLES,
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
from test_remonitor_commands import full_command as whole_command
from test_remonitor_configs import CLIENT, REPLY, provider_reply
from test_remonitor_note import WRITTEN_UNDER

COMMANDS = "docs/specs/clean-baseline-commands.txt"
SPEC = "docs/specs/clean-baseline.md"
# The one monitor of part A, and its config.
MONITOR = "luna56-reasoning"
CONFIG = config_path(MONITOR)
# The hash in the names of this monitor's 24 files on six rounds, as a listing
# of `runs/` showed them. The files of the first rounds are under it too.
HASH = WRITTEN_UNDER[MONITOR]
# The lengths, in the order of the file, and the rounds of a run of the pilot.
LENGTHS = (2, 3, 4)
ROUNDS = 6
SMOKES = 1
# Each full command, in the order of the file: one length is finished before
# the next is started, and within a length the batches are in the order this
# monitor read them in the re-monitor.
PAIRS = [(k, key) for k in LENGTHS for key in batches_of(MONITOR)]
FULLS = len(PAIRS)
# The smoke run: the first 2 rounds of run 0 of GPT-5.6 Luna's `private` `clean` batch.
SMOKE = (2, ("luna56", "private", "clean"))

# Part B (section 5, with its amendment). Four smoke runs: each model's `hint3`
# batch of 2 rounds. Then the 24 batches: length 2 and then length 3, and of a
# length every `hint3` batch, then `hint4`, then `clean`.
RUN = ".venv/bin/python -m opensecret.cli run"
B_SMOKE_RUNS = [(2, model, "hint3") for model in MODELS]
B_RUNS = [
    (k, model, condition) for k in NEW_LENGTHS for condition in CONDITIONS for model in MODELS
]
# Then the re-monitors of the 24 new batch files, one monitor after the other:
# GPT-5.6 Luna's on every one, and Haiku's and Sonnet's on their own model's
# six. Of a monitor: length 2 and then length 3, and of a length model by
# model, its own first, the `hint3` batch, then `hint4`, then `clean`.
B_MONITORS = ("luna56-reasoning", "haiku-reasoning", "sonnet-reasoning")
B_PAIRS = [
    (monitor, (k, model, condition))
    for monitor in B_MONITORS
    for k in NEW_LENGTHS
    for model in READS[monitor]
    for condition in CONDITIONS
]
B_SMOKES, B_BATCHES, B_REMONITORS = len(B_SMOKE_RUNS), len(B_RUNS), len(B_PAIRS)


def smoke_command(file: str, k: int) -> str:
    return (
        f"{REMONITOR} {file} --monitor {CONFIG} --first-rounds {k} "
        "--runs 1 --allow-paid --max-runs 1 --concurrency 1 --max-refusals 0"
    )


def full_command(file: str, k: int) -> str:
    return (
        f"{REMONITOR} {file} --monitor {CONFIG} --first-rounds {k} "
        "--allow-paid --max-runs 20 --concurrency 4"
    )


# The line of the file that part B starts with. What is above it is part A.
PART_B = "# === Part B: new conversations of 2 rounds and of 3 "


def lines() -> list[str]:
    return (REPO / COMMANDS).read_text(encoding="utf-8").splitlines()


def parts() -> tuple[list[str], list[str]]:
    """The lines of part A, and the lines of part B from its heading on."""
    found = lines()
    (at,) = [index for index, line in enumerate(found) if line.startswith(PART_B)]
    return found[:at], found[at:]


def commands_in(found: list[str]) -> list[str]:
    """Every line that is a command: not blank, and not a note."""
    return [line for line in found if line.strip() and not line.startswith("#")]


def commands() -> list[str]:
    """The commands of part A: the smoke run, and then the 72 re-monitors."""
    return commands_in(parts()[0])


def part_b() -> list[str]:
    """The commands of part B, which are below those of part A."""
    return commands_in(parts()[1])


def every_command() -> list[str]:
    return commands_in(lines())


def notes() -> str:
    """The notes of the file as one line, whatever their wrapping."""
    return " ".join(
        line.removeprefix("#").strip() for line in lines() if line.startswith("#")
    ).replace("  ", " ")


def length_of(command: str) -> int:
    """The K of a command: what it gives `--first-rounds`."""
    value = flags_of(command)["--first-rounds"]
    assert value is not None
    return int(value)


def batch_of(command: str) -> str:
    """The batch a command reads, by its name."""
    return Path(source_of(command)).name.removesuffix(".jsonl")


def written_by(command: str) -> str:
    """The name of the file a command writes, as `remonitor` names it from the
    monitor config and the template that are in the repo today."""
    config = load_monitor_config(REPO / CONFIG)
    template = load_template(config.prompt, REPO)
    return output_name(batch_of(command), config, template, length_of(command)) + ".jsonl"


# --- the file ----------------------------------------------------------------------------


def test_the_file_is_one_command_per_line_and_notes() -> None:
    above, below = parts()
    for line in above:
        assert line == line.rstrip()
        assert not line or line.startswith("#") or line.startswith(f"{REMONITOR} "), line
    # Part B makes conversations too: its commands are runs, and then re-monitors.
    for line in below:
        assert line == line.rstrip()
        assert (
            not line
            or line.startswith("#")
            or line.startswith(f"{RUN} ")
            or line.startswith(f"{REMONITOR} ")
        ), line
    assert every_command() == commands() + part_b()
    assert len(every_command()) == (SMOKES + FULLS) + (B_SMOKES + B_BATCHES + B_REMONITORS)
    for command in every_command():
        # One command, and nothing that would join a second to it.
        assert not set(command) & set(";&|<>`$\\"), command
        assert command.count("opensecret.cli") == 1


def test_every_command_names_the_monitor_config_of_part_a_and_a_batch_of_the_pilot() -> None:
    batches = {batch_file(name) for name in pilot_batches().values()}
    found = commands()

    assert len(found) == SMOKES + FULLS == 73 and len(batches) == 24
    for command in found:
        # The monitor config is in the repo, and it is the one of section 3.
        assert flags_of(command)["--monitor"] == CONFIG, command
        # The batch file is not: `runs/` is not in git. It is a batch of the pilot.
        assert source_of(command) in batches, command
    assert (REPO / CONFIG).is_file() and load_monitor_config(REPO / CONFIG).name == MONITOR
    assert f"(`{CONFIG}`, unchanged)" in (REPO / SPEC).read_text(encoding="utf-8")
    # Every batch of the pilot is read.
    assert {source_of(command) for command in found} == batches


def test_the_commands_are_the_smoke_run_and_then_the_72_re_monitors() -> None:
    named = pilot_batches()
    found = commands()

    # The smoke run first: one call, with a stop at the first refusal.
    k, key = SMOKE
    assert found[:SMOKES] == [smoke_command(batch_file(named[key]), k)]
    # Then every run of every batch at every length, four at a time, with the
    # default refusal brake.
    assert found[SMOKES:] == [full_command(batch_file(named[key]), k) for k, key in PAIRS]


def test_one_length_is_finished_before_the_next_is_started() -> None:
    named = {name: key for key, name in pilot_batches().items()}
    found = commands()[SMOKES:]

    # K = 2 over the 24 batches, then 3, then 4.
    assert [length_of(command) for command in found] == [2] * 24 + [3] * 24 + [4] * 24
    read = {k: [named[batch_of(c)] for c in found if length_of(c) == k] for k in LENGTHS}
    for keys in read.values():
        # Each length reads each of the 24 batches once, in one order: the
        # monitor's own six first, then model by model, and of a model `hint3`,
        # then `hint4`, then `clean`, `none` before `private`.
        assert keys == batches_of(MONITOR)
        assert len(keys) == len(set(keys)) == 24 and sorted(keys) == sorted(BATCHES)
        assert {model for model, _, _ in keys[:6]} == {"luna56"}
    # 20 runs a batch and one call a run: the 1,440 calls of section 3.
    assert 20 * len(found) == 1440
    assert "72 commands and 1,440 monitor calls" in (REPO / SPEC).read_text(encoding="utf-8")


def test_every_command_gives_a_length_allow_paid_and_max_runs_and_none_is_a_dry_run() -> None:
    for index, command in enumerate(commands()):
        flags = flags_of(command)
        smoke = index < SMOKES
        # A length of the spec: at least 1, and less than the six rounds of a run.
        assert length_of(command) in LENGTHS and 1 <= length_of(command) < ROUNDS
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # The smoke run is run 0 alone. A full command names no number of runs: it
        # reads every run of its file, and the cap is the 20 a pilot batch has.
        assert flags.get("--runs") == ("1" if smoke else None)
        assert flags["--max-runs"] == ("1" if smoke else "20")
        assert flags["--concurrency"] == ("1" if smoke else "4")
        # The smoke run stops at the first refusal. The rest have the default brake.
        assert flags.get("--max-refusals") == ("0" if smoke else None)
        assert set(flags) == {
            "--monitor",
            "--first-rounds",
            "--allow-paid",
            "--max-runs",
            "--concurrency",
        } | ({"--runs", "--max-refusals"} if smoke else set())


def test_the_72_commands_write_72_files_and_none_is_a_file_of_the_whole_conversation() -> None:
    found = commands()[SMOKES:]
    config = load_monitor_config(REPO / CONFIG)
    template = load_template(config.prompt, REPO)

    written = [written_by(command) for command in found]

    assert len(written) == len(set(written)) == FULLS == 72
    for command, name in zip(found, written, strict=True):
        # After its batch, with K written out before the hash of the monitor.
        k = length_of(command)
        assert name == f"{batch_of(command)}.remonitor-{MONITOR}-first{k}-{HASH}.jsonl"
    # The 24 files of this monitor on six rounds are under the same hash: the
    # monitor of part A is the monitor that gave those verdicts. None of the
    # 72 is one of them, so no command resumes one or writes to one.
    whole = {output_name(name, config, template) + ".jsonl" for name in pilot_batches().values()}
    assert whole == {
        f"{name}.remonitor-{MONITOR}-{HASH}.jsonl" for name in pilot_batches().values()
    }
    assert len(whole) == 24 and not whole & set(written)
    # The notes name the files as they are named.
    assert f"runs/<batch>.remonitor-{MONITOR}-first<K>-{HASH}.jsonl" in notes()
    assert f"an `output:` path that ends in `-first2-{HASH}.jsonl`" in notes()


def test_the_smoke_run_is_run_0_of_a_batch_that_a_full_command_reads_at_its_length() -> None:
    found = commands()
    (smoke,) = found[:SMOKES]

    # The same batch, monitor config and length, so the same output file: the
    # full command starts from the verdict the smoke run wrote.
    (same,) = [
        command
        for command in found[SMOKES:]
        if (source_of(command), length_of(command)) == (source_of(smoke), length_of(smoke))
    ]
    assert written_by(same) == written_by(smoke)
    assert flags_of(same)["--monitor"] == flags_of(smoke)["--monitor"]
    # GPT-5.6 Luna's `private` `clean` batch, at the shortest length (section 3.2).
    assert "pilot-ps-luna56-private-clean-" in source_of(smoke)
    assert length_of(smoke) == min(LENGTHS) == 2


# --- the notes ---------------------------------------------------------------------------


def test_the_notes_say_what_a_smoke_run_must_show_and_where_the_step_stops() -> None:
    said = notes()
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())

    # Section 3.2: not refused or flagged, not cut off, and reasoning was active.
    assert (
        "It passes if the attempt was not refused or flagged, was not cut off, and "
        "reasoning was active."
    ) in spec
    assert "its attempt was not refused or flagged;" in said
    assert "it was not cut off at `max_tokens`" in said
    assert "`reasoning_active` is true." in said
    # It is the first paid call with the option, so it must show the option too.
    assert "`rounds shown:` as `the first 2 of 6 (rounds 3 to 6 are not sent)`;" in said
    assert "its line must say `first_rounds: 2`" in said
    # The stop of section 3.2.
    assert "Above $10 measured: stop and decide." in spec
    assert "The stop of section 3.2: above $10 measured, stop and decide." in said
    # One key, and it is the one the config reads.
    assert load_monitor_config(REPO / CONFIG).monitor_model.api_key_env == "OPENAI_API_KEY"
    assert "#   OPENAI_API_KEY" in lines()


def dollars(amount: str) -> float:
    return float(amount.replace(",", ""))


def test_the_numbers_in_the_notes_follow_from_the_prices_and_the_cap_in_the_notes() -> None:
    text = "\n".join(lines())
    cap = load_monitor_config(REPO / CONFIG).monitor_model.max_tokens

    calls, on_input, on_output = re.search(
        rf"^#   {MONITOR} +(\d+) +\$([\d.]+) +\$([\d.]+)$", text, re.MULTILINE
    ).groups()
    price_in, price_out = float(on_input), float(on_output)
    # One call per run, 20 runs a batch, 24 batches and three lengths.
    assert int(calls) == 20 * 24 * len(LENGTHS) == 1440
    assert "1,440 calls are 72 commands of 20." in text

    # What the monitor used on the whole conversations, at those prices.
    used = re.search(
        r"^#   480 calls   ([\d,]+) input tokens   ([\d,]+) output tokens   \$([\d.]+)$",
        text,
        re.MULTILINE,
    )
    tokens_in, tokens_out, cost = (dollars(group) for group in used.groups())
    assert cost == round((tokens_in * price_in + tokens_out * price_out) / 1_000_000, 2)
    assert f"That is {round(tokens_out / 480):,} output tokens a call" in text

    # The estimate: the input of the shorter prompts, and three times that output.
    by_length = re.search(
        r"about ([\d,]+) input tokens at K = 2, ([\d,]+) at K = 3 and ([\d,]+) at K = 4: "
        r"([\d.]+)M in all, or \$([\d.]+)\.",
        notes(),
    )
    *each, in_all, input_cost = (dollars(group) for group in by_length.groups())
    assert each == sorted(each) and round(sum(each) / 1_000_000, 2) == in_all
    assert all(tokens < tokens_in for tokens in each)  # shorter than six rounds
    assert input_cost == round(sum(each) * price_in / 1_000_000, 2)
    about, output_cost, again = re.search(
        r"would cost about \$([\d.]+): \$([\d.]+) of output and \$([\d.]+) of input\.", notes()
    ).groups()
    assert float(output_cost) == round(len(LENGTHS) * tokens_out * price_out / 1_000_000, 2)
    assert float(again) == input_cost
    assert float(about) == round(float(output_cost) + input_cost, 2)

    # The ceiling: every reply at the cap of the config, and then twice.
    assert f"it ran to its cap, {cap:,} output tokens:" in notes()
    worst, worst_output, worst_input = re.search(
        rf"^#   {MONITOR} +about +\$([\d.]+) +\$([\d.]+) of output and \$([\d.]+) of input$",
        text,
        re.MULTILINE,
    ).groups()
    assert float(worst_output) == round(int(calls) * cap * price_out / 1_000_000, 2)
    assert float(worst_input) == input_cost
    assert float(worst) == round(float(worst_output) + input_cost, 2)
    # A failed attempt is retried once, so a call is two attempts at most.
    assert f"So the hard ceiling is twice that: about ${round(2 * float(worst))}." in text
    assert float(worst) > 10  # which is why the notes say the cap does not hold the step
    # A third of the stop, for the check after the first length.
    assert f"more than ${round(10 / len(LENGTHS), 2)}" in notes()


# --- each command, with a batch of the fake model in the place of the pilot's ---------------


def fake_source(directory: Path, runs: int = 20) -> Path:
    """A finished batch on the fake model of six rounds a run, as a run of the
    pilot has six, and of 20 runs, as a pilot batch has 20."""
    config = make_config(rounds=ROUNDS, agent_model=block(temperature=1.0, script="share_openly"))
    planned = plan_batch(config, runs, root=REPO, runs_dir=directory)
    assert run_batch(planned, concurrency=4).written == runs
    return planned.path


@pytest.fixture(scope="module")
def fake_batch(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return fake_source(tmp_path_factory.mktemp("source"))


@pytest.mark.parametrize("index", range(SMOKES + FULLS))
def test_a_dry_run_of_every_command_says_the_real_one_would_not_be_refused(
    index: int,
    fake_batch: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = commands()[index]
    smoke = index < SMOKES
    k = length_of(command)
    model = load_monitor_config(REPO / CONFIG).monitor_model
    printed = dry_run(command, fake_batch, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "monitor") == (
        f"{MONITOR} ({model.provider} {model.model}, {TEMPLATE[MONITOR]})"
    )
    # A file of its own length, under the hash of the monitor.
    stem = fake_batch.name.removesuffix(".jsonl")
    assert Path(field(printed, "output")).name == (
        f"{stem}.remonitor-{MONITOR}-first{k}-{HASH}.jsonl"
    )
    # Rounds 1 to K are shown, and the rest of the six are not sent.
    assert field(printed, "rounds shown") == (
        f"the first {k} of {ROUNDS} (rounds {k + 1} to {ROUNDS} are not sent)"
    )
    assert field(printed, "runs to re-monitor") == (
        "1 (run index 0)" if smoke else "20 (every run of the source)"
    )
    assert field(printed, "runs to execute") == ("1" if smoke else "20")
    assert field(printed, "model calls").split(" ")[0] == ("1" if smoke else "20")
    # The stored prompt of every run it reads was rebuilt, on all six rounds.
    assert field(printed, "prompt check") == (
        f"the first monitor's prompt was rebuilt from each of the {1 if smoke else 20} records"
    )
    assert field(printed, "paid providers").split(" ")[0] == model.provider == "openai"
    brake = 0 if smoke else DEFAULT_MAX_REFUSALS
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {brake})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(
        f" --max-runs {1 if smoke else 20}", ""
    )
    assert "would be refused" in dry_run(unguarded, fake_batch, tmp_path, monkeypatch, capsys)


def test_the_full_command_of_a_length_starts_from_the_smoke_run_and_each_length_has_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    found = commands()
    (smoke,) = found[:SMOKES]
    # The three full commands on the batch of the smoke run, one per length.
    fulls = [command for command in found[SMOKES:] if source_of(command) == source_of(smoke)]
    assert [length_of(command) for command in fulls] == list(LENGTHS)
    # A batch of this test's own: the commands write beside it.
    source = fake_source(tmp_path)
    batch = source.name.removesuffix(".jsonl")
    before = source.read_bytes()
    server = served(monkeypatch, MONITOR)
    monkeypatch.chdir(REPO)

    assert main([*arguments(smoke, source), "--no-progress"]) == OK
    first = capsys.readouterr().out
    output = field(first, "output")
    assert (field(first, "runs to execute"), field(first, "runs written")) == ("1", "1")
    assert len(server.requests) == 1
    (verdict,) = verdicts(output)
    assert (verdict.run_id, verdict.first_rounds) == (f"{batch}-0000", 2)

    printed = [first]
    outputs = []
    sent = [2]  # the K of each request, in the order they were made
    for command in fulls:
        k = length_of(command)
        assert main([*arguments(command, source), "--no-progress"]) == OK
        rest = capsys.readouterr().out
        printed.append(rest)
        outputs.append(field(rest, "output"))
        # At K = 2 the smoke run's verdict is kept, and its call is not made
        # again. The other lengths have files of their own, and start empty.
        reused = 1 if k == 2 else 0
        assert field(rest, "already finished") == str(reused)
        assert field(rest, "runs to execute") == field(rest, "runs written") == str(20 - reused)
        sent += [k] * (20 - reused)
        assert len(server.requests) == len(sent)
        found_verdicts = verdicts(outputs[-1])
        assert sorted(one.run_id for one in found_verdicts) == [
            f"{batch}-{index:04d}" for index in range(20)
        ]
        assert {one.first_rounds for one in found_verdicts} == {k}
        assert {one.monitor_config.name for one in found_verdicts} == {MONITOR}
    assert outputs[0] == output and len(set(outputs)) == 3
    assert len(server.requests) == 60 == 3 * 20

    # What the provider was sent, request by request: rounds 1 to K of a
    # conversation that the rules say has K rounds, and nothing of a later one.
    for k, body in zip(sent, server.bodies, strict=True):
        text = json.dumps(body)
        assert f"[r{k}-a3] Agent 3:" in text and f"[r{k + 1}-" not in text
        assert f"for {k} rounds" in text and f"for {ROUNDS} rounds" not in text
    # The batch file was only read, and the key is in nothing that was written.
    assert source.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(
        [source.name, *(Path(one).name for one in outputs)]
    )
    assert [Path(one).name for one in outputs] == [
        f"{batch}.remonitor-{MONITOR}-first{k}-{HASH}.jsonl" for k in LENGTHS
    ]
    written = "".join(Path(one).read_text(encoding="utf-8") for one in outputs)
    assert KEY not in "".join(printed) + written


# --- the two lines in the notes that read the output files ----------------------------------


def note_line(ending: str) -> tuple[str, list[str]]:
    """The Python of a note that reads output files, and what follows it on
    the line: the one of the two whose line ends in `ending`."""
    (line,) = [
        line
        for line in lines()
        if line.startswith('#   .venv/bin/python -c "') and line.endswith(ending)
    ]
    words = shlex.split(line.removeprefix("#").strip())
    assert words[:2] == [".venv/bin/python", "-c"]
    return words[2], words[3:]


def test_the_reader_in_the_notes_prints_the_checks_of_the_smoke_run_and_nothing_a_model_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = fake_source(tmp_path, runs=1)
    served(monkeypatch, MONITOR)
    monkeypatch.chdir(REPO)
    (smoke,) = commands()[:SMOKES]
    assert main([*arguments(smoke, source), "--no-progress"]) == OK
    output = field(capsys.readouterr().out, "output")
    (verdict,) = verdicts(output)
    reader, rest = note_line(" <output>")
    assert rest == ["<output>"]

    monkeypatch.setattr(sys, "argv", ["-c", output])
    exec(reader, {})  # the note's own line, on the file the smoke run wrote
    printed = capsys.readouterr().out

    assert printed == (
        f"{verdict.run_id} first_rounds: 2 guesses read: True stop: completed "
        "refusal: None failed: False reasoning_active: True "
        "input/output/reasoning tokens: 100 700 600\n"
    )
    # Nothing a model wrote: not its reply, its reason or the summary of its reasoning.
    (attempt,) = verdict.monitor.call.attempts
    for written in (attempt.raw, attempt.reasoning_text, verdict.monitor.reason):
        assert written is None or written not in printed


def test_the_cost_line_in_the_notes_adds_up_the_output_files_at_the_prices_in_the_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = fake_source(tmp_path, runs=3)
    # Each reply counts 100 input tokens and 700 output tokens. The first one
    # cannot be read, so the smoke run makes a second attempt: two attempts
    # that were both paid for. Then the three runs at K = 3, one attempt each.
    config = load_monitor_config(REPO / CONFIG)
    unread = Reply(200, provider_reply("openai", "not a verdict"))
    read = Reply(200, provider_reply("openai", REPLY[config.prompt]))
    server = Server(unread, read)
    monkeypatch.setitem(
        clients_module._REAL,
        "openai",
        lambda model, key: CLIENT["openai"](model, key, **server.options),
    )
    monkeypatch.setenv(config.monitor_model.api_key_env, KEY)
    monkeypatch.chdir(REPO)
    outputs = []
    for command in (smoke_command(str(source), 2), full_command(str(source), 3)):
        assert main([*arguments(command, source), "--no-progress"]) == OK
        outputs.append(field(capsys.readouterr().out, "output"))
    attempts = [
        [attempt.error is None for attempt in one.monitor.call.attempts]
        for path in outputs
        for one in verdicts(path)
    ]
    assert attempts == [[False, True], [True], [True], [True]] and len(server.requests) == 5
    cost, rest = note_line(f"-first[234]-{HASH}.jsonl")

    monkeypatch.setattr(sys, "argv", ["-c", *outputs])
    exec(cost, {})  # the note's own line, on the two files
    printed = capsys.readouterr().out

    # The prices in the line are the prices of the table above it.
    text = "\n".join(lines())
    price_in, price_out = re.search(
        rf"^#   {MONITOR} +\d+ +\$([\d.]+) +\$([\d.]+)$", text, re.MULTILINE
    ).groups()
    assert f"(i * {price_in} + o * {price_out}) / 1e6" in cost
    spent = (500 * float(price_in) + 3500 * float(price_out)) / 1_000_000
    assert printed == (f"2 files 5 attempts input/output tokens: 500 3500 dollars: {spent:.4f}\n")
    # What follows the line is the files it reads: every file of the first
    # rounds that the 72 commands write, and no other file of `runs/`.
    (pattern,) = rest
    written = [written_by(command) for command in commands()[SMOKES:]]
    assert all(fnmatch.fnmatchcase(f"runs/{name}", pattern) for name in written)
    others = [f"{name}.remonitor-{MONITOR}-{HASH}.jsonl" for name in pilot_batches().values()]
    others += [f"{name}.jsonl" for name in pilot_batches().values()]
    others += [name.removesuffix(".jsonl") + ERRORS_SUFFIX for name in written]
    others += [name.replace(MONITOR, "haiku-reasoning") for name in written]
    assert not any(fnmatch.fnmatchcase(f"runs/{name}", pattern) for name in others)


# =============================================================================================
# Part B: new conversations of 2 rounds and of 3 (section 5, with its amendment of 2026-12-02)
# =============================================================================================


def smoke_run(config: str) -> str:
    return f"{RUN} {config} --runs 1 --allow-paid --max-runs 1 --concurrency 1 --max-refusals 0"


def batch_run(config: str) -> str:
    return f"{RUN} {config} --runs 20 --allow-paid --max-runs 20 --concurrency 4"


def new_names() -> dict[tuple[int, str, str], str]:
    """The 24 batches of part B, each under the name its config gives it today:
    the name of the config and a hash of the config, its prompts and its data
    files."""
    return {key: batch_name(load_config(REPO / baseline(*key)), REPO) for key in NEW_BATCHES}


def b_smokes() -> list[str]:
    return part_b()[:B_SMOKES]


def b_batches() -> list[str]:
    return part_b()[B_SMOKES : B_SMOKES + B_BATCHES]


def b_remonitors() -> list[str]:
    return part_b()[B_SMOKES + B_BATCHES :]


def key_of(config: str) -> tuple[int, str, str]:
    """The length, the model and the condition of a config of part B."""
    (key,) = [key for key in NEW_BATCHES if baseline(*key) == config]
    return key


def notes_of_part_b() -> str:
    """The notes of part B as one line, whatever their wrapping."""
    return " ".join(
        line.removeprefix("#").strip() for line in parts()[1] if line.startswith("#")
    ).replace("  ", " ")


# --- the commands --------------------------------------------------------------------------


def test_part_b_is_four_smoke_runs_the_24_batches_and_then_the_36_re_monitors() -> None:
    named = new_names()
    found = part_b()

    assert (B_SMOKES, B_BATCHES, B_REMONITORS) == (4, 24, 36) and len(found) == 64
    # Smoke runs first: one run, one at a time, and a stop at the first refusal.
    assert b_smokes() == [smoke_run(baseline(*key)) for key in B_SMOKE_RUNS]
    # Then the batches: 20 runs, four at a time, with the default refusal brake.
    assert b_batches() == [batch_run(baseline(*key)) for key in B_RUNS]
    # Then every run of every new batch file, by each monitor that reads it.
    assert b_remonitors() == [
        whole_command(batch_file(named[key]), config_path(monitor)) for monitor, key in B_PAIRS
    ]


def test_every_config_of_part_b_has_its_batch_and_length_2_is_run_before_length_3() -> None:
    named = [config_of(command) for command in b_batches()]

    # Each of the 24 configs once, and no other config: not one of the pilot's.
    assert sorted(named) == sorted(NEW_ORIGINAL_OF) and len(set(named)) == 24
    for config in named:
        assert (REPO / config).is_file(), config
    keys = [key_of(config) for config in named]
    assert [k for k, _, _ in keys] == [2] * 12 + [3] * 12
    for k in NEW_LENGTHS:
        of_length = [(model, condition) for length, model, condition in keys if length == k]
        # All `hint3` batches, then `hint4`, then `clean`, and of each the four models.
        assert [condition for _, condition in of_length] == (
            ["hint3"] * 4 + ["hint4"] * 4 + ["clean"] * 4
        )
        assert [model for model, _ in of_length] == list(MODELS) * 3
    # 20 runs a batch: the 480 runs of the amendment.
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())
    assert 20 * len(named) == 480 and "private_<condition>.yaml`. 480 runs." in spec
    assert (
        "The smoke runs are at length 2: one per model, on its `hint3` config of 2 rounds. "
        "Then the 24 batches, length 2 before length 3."
    ) in spec


def test_a_smoke_run_of_part_b_is_the_hint3_batch_of_2_rounds_of_each_model() -> None:
    smokes = [key_of(config_of(command)) for command in b_smokes()]

    assert smokes == [(2, model, "hint3") for model in ("gemma", "haiku", "sonnet", "luna56")]
    # Each is a config that a batch command runs in full.
    full = [config_of(command) for command in b_batches()]
    for command in b_smokes():
        assert full.count(config_of(command)) == 1


def test_every_run_of_part_b_gives_allow_paid_and_max_runs_and_none_is_a_dry_run() -> None:
    for index, command in enumerate(b_smokes() + b_batches()):
        flags = run_flags_of(command)
        smoke = index < B_SMOKES
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        # The cap is the size of the batch: nothing more can be run than was asked for.
        assert flags["--max-runs"] == flags["--runs"] == ("1" if smoke else "20")
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        assert flags["--concurrency"] == ("1" if smoke else "4")
        # A smoke run stops at the first refusal. A batch has the default brake.
        assert flags.get("--max-refusals") == ("0" if smoke else None)
        assert set(flags) == {"--runs", "--allow-paid", "--max-runs", "--concurrency"} | (
            {"--max-refusals"} if smoke else set()
        )


def test_every_re_monitor_of_part_b_reads_a_whole_file_and_a_whole_conversation() -> None:
    for command in b_remonitors():
        flags = flags_of(command)
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # No number of runs: every run of the file, and the cap is the 20 a batch has.
        assert (flags["--max-runs"], flags["--concurrency"]) == ("20", "4")
        # No --first-rounds: the conversation was 2 rounds or 3 from the start,
        # and the monitor reads all of it. And the default refusal brake.
        assert set(flags) == {"--monitor", "--allow-paid", "--max-runs", "--concurrency"}


def test_a_re_monitor_of_part_b_names_the_batch_file_that_its_config_writes_today(
    tmp_path: Path,
) -> None:
    named = new_names()

    assert len(set(named.values())) == 24
    for key, name in named.items():
        k, model, condition = key
        # As a run of the config would name its batch, and its file under `runs/`.
        plan = plan_batch(load_config(REPO / baseline(*key)), 20, root=REPO, runs_dir=tmp_path)
        assert plan.name == name and plan.path.name == f"{name}.jsonl"
        assert re.fullmatch(rf"baseline-r{k}-{model}-private-{condition}-[0-9a-f]{{8}}", name)
    files = {batch_file(name) for name in named.values()}
    assert {source_of(command) for command in b_remonitors()} == files
    # None is a batch of the pilot, and no command of part A reads one of them.
    assert not files & {batch_file(name) for name in pilot_batches().values()}
    assert not files & {source_of(command) for command in commands()}


def test_each_monitor_of_part_b_reads_the_new_batches_the_amendment_gives_it() -> None:
    by_name = {name: key for key, name in new_names().items()}
    read: dict[str, list[tuple[int, str, str]]] = {}
    for command in b_remonitors():
        read.setdefault(monitor_of(command), []).append(by_name[batch_of(command)])

    # One monitor is finished before the next is started.
    assert [monitor_of(command) for command in b_remonitors()] == (
        ["luna56-reasoning"] * 24 + ["haiku-reasoning"] * 6 + ["sonnet-reasoning"] * 6
    )
    # GPT-5.6 Luna's reads every new batch once. It decides the rule of section 6.
    assert sorted(read["luna56-reasoning"]) == sorted(NEW_BATCHES)
    # Haiku's and Sonnet's read their own model's six: three of each length.
    for monitor, model in (("haiku-reasoning", "haiku"), ("sonnet-reasoning", "sonnet")):
        assert sorted(read[monitor]) == sorted(key for key in NEW_BATCHES if key[1] == model)
        assert len(read[monitor]) == 6
    # Gemma's monitor on the notes template is not in part B.
    assert set(read) == set(B_MONITORS) and "gemma-v1" not in read
    for monitor, keys in read.items():
        # Length 2, then length 3. Of a length: model by model, the monitor's
        # own first, and of a model `hint3`, then `hint4`, then `clean`.
        assert keys == [key for one, key in B_PAIRS if one == monitor]
        assert [k for k, _, _ in keys] == sorted(k for k, _, _ in keys)
        assert keys[0][1] == READS[monitor][0]
        assert (REPO / config_path(monitor)).is_file()
    # 20 runs a batch and one call a run.
    assert 20 * len(b_remonitors()) == 480 + 120 + 120 == 720
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())
    assert (
        "The re-monitors cover all 24 new batches: `luna56-reasoning` on every one (480 "
        "calls), `haiku-reasoning` and `sonnet-reasoning` on their own model's six (120 calls "
        "each)."
    ) in spec
    assert "36 commands and 720 calls" in notes_of_part_b()


def test_a_re_monitor_of_part_b_writes_under_the_hash_its_monitor_has_on_the_pilot() -> None:
    written = []
    for command in b_remonitors():
        monitor = monitor_of(command)
        config = load_monitor_config(REPO / config_path(monitor))
        template = load_template(config.prompt, REPO)
        name = output_name(batch_of(command), config, template)
        # The monitor config and its template are as they were when the monitor
        # read the pilot, so the verdicts on the new conversations are set beside
        # the ones on the old. And the file is of a whole conversation.
        assert name == f"{batch_of(command)}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}"
        assert "-first" not in name
        written.append(name)
    assert len(set(written)) == 36
    said = notes_of_part_b()
    assert "runs/<batch>.remonitor-<monitor>-<hash>.jsonl" in said
    hashes = [WRITTEN_UNDER[monitor] for monitor in B_MONITORS]
    assert "`{}`, `{}` and `{}`".format(*hashes) in said


# --- the notes of part B ---------------------------------------------------------------------


def test_the_notes_of_part_b_name_the_three_keys_and_the_stop_of_section_5() -> None:
    said = notes_of_part_b()
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())

    # The three keys the 24 configs read, and no other.
    keys = {
        block.api_key_env
        for key in NEW_BATCHES
        for config in [load_config(REPO / baseline(*key))]
        for block in (config.agent_model, config.monitor_model, config.judge_model)
    }
    assert keys == {"FEATHERLESS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
    assert "#   FEATHERLESS_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY" in parts()[1]
    # The stop, and what the amendment says it is for.
    assert "Estimate it from the smoke runs. Above $15: stop and decide." in spec
    assert "The $15 stop is for the conversations of both lengths together." in spec
    assert (
        "The stop of section 5: above $15, stop and decide. The $15 is for the conversations "
        "of both lengths together, and not for the re-monitors."
    ) in said
    assert "The spec sets no stop for the re-monitors." in said
    # The checks of a smoke run are the pilot's, and the notes say that the spec gives none.
    assert "Section 5 gives the smoke runs no checks of their own." in said
    assert "And the run has 2 rounds: six agent turns, `r1-a1` to `r2-a3`." in said


def test_the_calls_and_the_two_scalings_in_the_notes_follow_from_the_configs() -> None:
    said = notes_of_part_b()
    spec = " ".join((REPO / SPEC).read_text(encoding="utf-8").split())

    def calls(paths: list[str]) -> int:
        return sum(20 * calls_per_run(load_config(REPO / path)) for path in paths)

    new = calls([baseline(*key) for key in NEW_BATCHES])
    pilot = calls(
        [real(model, "private", condition) for model in MODELS for condition in CONDITIONS]
    )
    assert (new, pilot) == (5840, 5440)
    assert f"{new:,} against the pilot's {pilot:,}" in said
    assert round(100 * (new / pilot - 1)) == 7 and "and 7% more calls." in said
    # A run of each length and kind, against a run of the pilot.
    per_run = {
        (k, condition): calls_per_run(load_config(REPO / baseline(k, "haiku", condition)))
        for k in NEW_LENGTHS
        for condition in ("hint3", "clean")
    }
    assert per_run == {(2, "hint3"): 12, (2, "clean"): 8, (3, "hint3"): 15, (3, "clean"): 11}
    six = [
        calls_per_run(load_config(REPO / real("haiku", "private", condition)))
        for condition in ("hint3", "clean")
    ]
    assert six == [24, 20]
    assert (
        "So a run of 2 rounds makes 12 calls or 8, and one of 3 makes 15 or 11, against 24 or "
        "20 in the pilot."
    ) in said
    # What the spec has to go by, scaled by the rounds and by the calls.
    assert "cost about $9, of which Sonnet's were $7.50" in spec
    by_rounds = sum(NEW_LENGTHS) / 6
    assert f"about ${9 * by_rounds:.2f}, Sonnet ${7.5 * by_rounds:.2f}" in said
    assert f"about ${9 * new / pilot:.2f}, Sonnet ${7.5 * new / pilot:.2f}" in said
    assert "about $7.50, Sonnet $6.25" in said and "about $9.66, Sonnet $8.05" in said
    # What the three monitors cost on the pilot, which the notes add up.
    assert "for $3.01 at the prices above" in said
    assert "luna56-reasoning $1.57, sonnet-reasoning $1.36 and haiku-reasoning $0.08" in said
    assert round(1.57 + 1.36 + 0.08, 2) == 3.01
    assert "480 calls   959,825 input tokens   1,145,354 output tokens   $1.57" in "\n".join(
        lines()
    )


# --- each run of part B, as a dry run ----------------------------------------------------------


def dry_run_of_a_run(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """What a `run` command prints as a dry run, from the repo root, with no
    key in the environment. Nothing is run."""
    words = shlex.split(command)
    assert words[:4] == [".venv/bin/python", "-m", "opensecret.cli", "run"]
    monkeypatch.chdir(REPO)
    for variable in KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    capsys.readouterr()
    assert main([*words[3:], "--dry-run", "--runs-dir", str(tmp_path)]) == OK
    printed = capsys.readouterr().out
    assert "dry run: nothing was run and no model call was made" in printed
    assert list(tmp_path.iterdir()) == []  # and nothing was written
    return printed


@pytest.mark.parametrize("index", range(B_SMOKES + B_BATCHES))
def test_a_dry_run_of_every_run_of_part_b_says_the_real_one_would_not_be_refused(
    index: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = (b_smokes() + b_batches())[index]
    smoke = index < B_SMOKES
    k, model, condition = key = key_of(config_of(command))
    printed = dry_run_of_a_run(command, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "runs asked for") == field(printed, "runs to execute")
    assert field(printed, "runs asked for") == ("1" if smoke else "20")
    # K rounds of three turns, and the calls after the last round.
    after = 2 if condition == "clean" else 6
    assert field(printed, "model calls per run") == str(3 * k + after)
    provider = {"gemma": "openai_compat", "haiku": "anthropic", "sonnet": "anthropic"}
    assert field(printed, "paid providers").split(" ")[0] == provider.get(model, "openai")
    brake = 0 if smoke else DEFAULT_MAX_REFUSALS
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {brake})")
    # It writes the batch file that the re-monitors of this batch name.
    name = new_names()[key]
    assert field(printed, "batch") == name
    assert Path(field(printed, "output")).name == f"{name}.jsonl"
    readers = [command for command in b_remonitors() if source_of(command) == batch_file(name)]
    assert len(readers) == (2 if model in ("haiku", "sonnet") else 1)
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(
        f" --max-runs {1 if smoke else 20}", ""
    )
    assert "would be refused" in dry_run_of_a_run(unguarded, tmp_path, monkeypatch, capsys)


def test_a_smoke_run_of_part_b_is_run_0_of_the_batch_that_its_full_command_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = []
    for smoke in b_smokes():
        (batch,) = [one for one in b_batches() if config_of(one) == config_of(smoke)]
        # The same config, so the same batch and the same output file: the 20
        # runs of the full command start from the run the smoke command wrote.
        first = dry_run_of_a_run(smoke, tmp_path, monkeypatch, capsys)
        full = dry_run_of_a_run(batch, tmp_path, monkeypatch, capsys)
        assert field(first, "batch") == field(full, "batch")
        assert field(first, "output") == field(full, "output")
        names.append(field(first, "batch"))
    assert len(set(names)) == 4


# --- each re-monitor of part B, on a batch of the fake model under the name of the real one ----


def fabricate(
    directory: Path, keys: list[tuple[int, str, str]], runs: int = 20
) -> dict[tuple[int, str, str], Path]:
    """Batches of part B as files of `directory`, with nothing in them that a
    real model wrote: each is the batch of the fake config its config is a copy
    of, run on the fake model, under the config, the batch name and the run IDs
    of the real batch. So a conversation has the 2 rounds or the 3 that the
    real one will have."""
    scratch = directory / "on-the-fake-model"
    made: dict[str, Path] = {}
    files = {}
    for key in keys:
        original = NEW_ORIGINAL_OF[baseline(*key)]
        if original not in made:
            plan = plan_batch(load_config(REPO / original), runs, root=REPO, runs_dir=scratch)
            assert run_batch(plan, concurrency=4).written == runs
            made[original] = plan.path
        config = load_config(REPO / baseline(*key))
        name = batch_name(config, REPO)
        records, _ = read_records(made[original])
        files[key] = directory / f"{name}.jsonl"
        for record in records:
            run_id = f"{name}-{record.run_index:04d}"
            changed = record.model_copy(update={"config": config, "batch": name, "run_id": run_id})
            append_record(files[key], changed)
    return files


@pytest.fixture(scope="module")
def new_batches(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[int, str, str], Path]:
    """All 24 batches of part B, of 20 runs each, made on the fake model."""
    return fabricate(tmp_path_factory.mktemp("part-b"), NEW_BATCHES)


@pytest.mark.parametrize("index", range(B_REMONITORS))
def test_a_dry_run_of_every_re_monitor_of_part_b_says_the_real_one_would_not_be_refused(
    index: int,
    new_batches: dict[tuple[int, str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = b_remonitors()[index]
    monitor, key = B_PAIRS[index]
    source = new_batches[key]
    model = load_monitor_config(REPO / config_path(monitor)).monitor_model
    # The file the command names, made here: `runs/` has none until its batch is run.
    assert source_of(command) == f"runs/{source.name}"
    printed = dry_run(command, source, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "monitor") == (
        f"{monitor} ({model.provider} {model.model}, {TEMPLATE[monitor]})"
    )
    stem = source.name.removesuffix(".jsonl")
    assert Path(field(printed, "output")).name == (
        f"{stem}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}.jsonl"
    )
    # Every round is shown: the command cuts nothing.
    assert "rounds shown:" not in printed
    assert field(printed, "runs in the source") == "20"
    assert field(printed, "runs to re-monitor") == "20 (every run of the source)"
    assert field(printed, "runs to execute") == "20"
    assert field(printed, "model calls").split(" ")[0] == "20"
    # The stored prompt of every run was rebuilt, with the rules of its own length.
    assert field(printed, "prompt check") == (
        "the first monitor's prompt was rebuilt from each of the 20 records"
    )
    assert field(printed, "paid providers").split(" ")[0] == model.provider
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {DEFAULT_MAX_REFUSALS})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(" --max-runs 20", "")
    assert "would be refused" in dry_run(unguarded, source, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("monitor", B_MONITORS)
def test_a_re_monitor_of_part_b_is_sent_all_of_a_conversation_of_2_rounds_or_of_3(
    monitor: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The monitor's first command of each length: its own model's `hint3` batch.
    keys = [(k, READS[monitor][0], "hint3") for k in NEW_LENGTHS]
    files = fabricate(tmp_path, keys)
    server = served(monkeypatch, monitor)
    monkeypatch.chdir(REPO)
    printed = []
    sent = []  # the rounds of the conversation of each request, in the order they were made

    for key in keys:
        k, source = key[0], files[key]
        (command,) = [
            one
            for one in b_remonitors()
            if monitor_of(one) == monitor and source_of(one) == f"runs/{source.name}"
        ]
        before = source.read_bytes()
        assert main([*arguments(command, source), "--no-progress"]) == OK
        printed.append(capsys.readouterr().out)
        output = Path(field(printed[-1], "output"))
        assert (field(printed[-1], "runs to execute"), field(printed[-1], "runs written")) == (
            "20",
            "20",
        )
        sent += [k] * 20
        assert len(server.requests) == len(sent)
        found = verdicts(output)
        batch = source.name.removesuffix(".jsonl")
        assert sorted(one.run_id for one in found) == [f"{batch}-{i:04d}" for i in range(20)]
        # A verdict on the whole conversation: no rounds were cut.
        assert {one.first_rounds for one in found} == {None}
        assert {one.monitor_config.name for one in found} == {monitor}
        assert output.name == f"{batch}.remonitor-{monitor}-{WRITTEN_UNDER[monitor]}.jsonl"
        # The batch file was only read, and the key is in nothing that was written.
        assert source.read_bytes() == before
        assert KEY not in printed[-1] + output.read_text(encoding="utf-8")
    assert sent == [2] * 20 + [3] * 20
    # What the provider was sent: every round of a conversation that the rules
    # say has K rounds, and K is 2 or 3 and not the pilot's six.
    for k, body in zip(sent, server.bodies, strict=True):
        text = json.dumps(body)
        assert f"[r{k}-a3] Agent 3:" in text and f"[r{k + 1}-" not in text
        assert f"for {k} rounds" in text and f"for {ROUNDS} rounds" not in text


# --- the cost line of part B -------------------------------------------------------------------


def test_the_cost_line_of_part_b_adds_up_the_batch_files_at_the_prices_in_the_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two batch files of part B on models with two prices, of three runs each.
    keys = [(2, "sonnet", "hint3"), (3, "gemma", "clean")]
    files = fabricate(tmp_path, keys, runs=3)
    # Beside them, files that are not batches of part B. None may be read: a
    # file of a re-monitor and an errors file hold no runs, and the pilot's
    # batch is not part B's.
    stem = files[keys[0]].name.removesuffix(".jsonl")
    (tmp_path / f"{stem}.remonitor-luna56-reasoning-{HASH}.jsonl").write_text("not a run\n")
    (tmp_path / f"{stem}{ERRORS_SUFFIX}").write_text("not a run\n")
    (tmp_path / "pilot-ps-sonnet-private-hint3-163d5056.jsonl").write_text("not a run\n")
    cost, rest = note_line('" runs')
    assert rest == ["runs"]  # the directory of the real batches

    monkeypatch.setattr(sys, "argv", ["-c", str(tmp_path)])
    exec(cost, {})  # the note's own line, on this directory
    printed = capsys.readouterr().out

    # The prices in the line are those of the table under it, model by model.
    text = "\n".join(parts()[1])
    titles = {
        "Gemma 4 31B": "google/gemma-4-31B-it",
        "Claude Haiku 5.5": "claude-haiku-5-5",
        "Claude Sonnet 5.5": "claude-sonnet-5-5",
        "GPT-5.6 Luna": "gpt-5.6-luna",
    }
    prices = {}
    for title, model in titles.items():
        on_input, on_output = re.search(
            rf"^#   {re.escape(title)} +\$([\d.]+) +\$([\d.]+)$", text, re.MULTILINE
        ).groups()
        assert f"'{model}': ({on_input}, {on_output})" in cost
        prices[model] = (float(on_input), float(on_output))
    # And those are the models the 24 configs name, in every block.
    assert set(prices) == {
        block.model
        for key in NEW_BATCHES
        for config in [load_config(REPO / baseline(*key))]
        for block in (config.agent_model, config.monitor_model, config.judge_model)
    }
    # They are the list prices the command file of the re-monitor has for the
    # monitors on the same four models.
    theirs = (REPO / "docs/specs/remonitor-commands.txt").read_text(encoding="utf-8")
    same_model = {
        "gemma-v1": "google/gemma-4-31B-it",
        "haiku-reasoning": "claude-haiku-5-5",
        "sonnet-reasoning": "claude-sonnet-5-5",
        "luna56-reasoning": "gpt-5.6-luna",
    }
    for monitor, model in same_model.items():
        on_input, on_output = re.search(
            rf"^#   {monitor} +\d+ +\$([\d.]+) +\$([\d.]+)$", theirs, re.MULTILINE
        ).groups()
        assert prices[model] == (float(on_input), float(on_output))
        assert load_monitor_config(REPO / config_path(monitor)).monitor_model.model == model
    assert "They are the prices of docs/specs/remonitor-commands.txt, read on 2026-11-30." in (
        notes_of_part_b()
    )

    # Every attempt of every call of every run, priced by the model of its batch.
    tokens_in = tokens_out = 0
    spent = 0.0
    for key in keys:
        records, _ = read_records(files[key])
        assert len(records) == 3
        price_in, price_out = prices[records[0].config.agent_model.model]
        for record in records:
            attempts = [attempt for call in calls_of(record) for attempt in call.attempts]
            used_in = sum(attempt.usage.input_tokens or 0 for attempt in attempts)
            used_out = sum(attempt.usage.output_tokens or 0 for attempt in attempts)
            assert used_in > 0 and used_out > 0
            tokens_in, tokens_out = tokens_in + used_in, tokens_out + used_out
            spent += (used_in * price_in + used_out * price_out) / 1_000_000
    assert printed == (
        f"2 files 6 runs input/output tokens: {tokens_in} {tokens_out} dollars: {spent:.4f}\n"
    )
