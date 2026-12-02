"""The command file of part A of the clean baseline:
docs/specs/clean-baseline-commands.txt.

It holds the paid runs of the step, one command per line: one smoke run, then
the 72 re-monitors of the first 2, 3 and 4 rounds of the pilot's 24 batches
(docs/specs/clean-baseline.md, section 3.2). The commands are made by hand.
Here they are only read.

The batch files a command names are under `runs/`, which is not in git. So a
batch is checked against the table "What was run" of the pilot's results note,
as for the command file of the re-monitor (test_remonitor_commands.py, which
also checks that the note names the batches as their configs name them today).
Each command is then tried with a batch made on the fake model in the place of
the pilot's: as a dry run, which builds no client and needs no API key, and
through to its verdicts with a scripted `Server` where the provider would be.
No request leaves the process.
"""

import fnmatch
import json
import re
import shlex
import sys
from pathlib import Path

import pytest

from helpers import REPO, block, make_config
from http_helpers import KEY, Reply, Server
from monitors import TEMPLATE, batch_file, batches_of, config_path, pilot_batches
from opensecret import clients as clients_module
from opensecret.batch import DEFAULT_MAX_REFUSALS, plan_batch, run_batch
from opensecret.cli import OK, main
from opensecret.config import load_monitor_config
from opensecret.prompts import load_template
from opensecret.remonitor import ERRORS_SUFFIX, output_name
from pilot import BATCHES
from test_remonitor_commands import (
    REMONITOR,
    arguments,
    dry_run,
    field,
    flags_of,
    served,
    source_of,
    verdicts,
)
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
    for line in lines():
        assert line == line.rstrip()
        assert not line or line.startswith("#") or line.startswith(f"{REMONITOR} "), line
    for command in commands():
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
