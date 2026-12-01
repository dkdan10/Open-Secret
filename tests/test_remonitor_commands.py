"""The command file of the re-monitor of the planning-space pilot:
docs/specs/remonitor-commands.txt.

It holds the paid runs of the step, one command per line: four smoke runs, then
the 42 re-monitors (docs/specs/remonitor.md, sections 4 and 5). The commands
are made by hand. Here they are only read.

The batch files a command names are under `runs/`, which is not in git. So a
batch is checked against the table "What was run" of the pilot's results note,
and against the name its config gives today. Each command is then tried with a
batch made on the fake model in the place of the pilot's: as a dry run, which
builds no client and needs no API key, and through to its verdicts with a
scripted `Server` where the provider would be. No request leaves the process.
"""

import re
import shlex
import sys
from pathlib import Path

import pytest

from helpers import REPO, block, make_config
from http_helpers import KEY, Reply, Server
from monitors import (
    MONITORS,
    READS,
    REASONING_MONITORS,
    TEMPLATE,
    batch_file,
    batches_of,
    config_path,
    own_model,
    pilot_batches,
)
from opensecret import clients as clients_module
from opensecret.batch import DEFAULT_MAX_REFUSALS, plan_batch, run_batch
from opensecret.cli import OK, main
from opensecret.config import load_config, load_monitor_config
from opensecret.records import RemonitorRecord
from pilot import BATCHES, real
from test_remonitor_configs import CLIENT, REPLY, provider_reply

COMMANDS = "docs/specs/remonitor-commands.txt"
REMONITOR = ".venv/bin/python -m opensecret.cli remonitor"
SMOKES, FULLS = 4, 42
# The pair of each full command, in the order of the file: one monitor is
# finished before the next is started.
PAIRS = [(monitor, key) for monitor in MONITORS for key in batches_of(monitor)]
KEY_VARIABLES = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "FEATHERLESS_API_KEY")


def smoke_command(file: str, config: str) -> str:
    return (
        f"{REMONITOR} {file} --monitor {config} "
        "--runs 1 --allow-paid --max-runs 1 --concurrency 1 --max-refusals 0"
    )


def full_command(file: str, config: str) -> str:
    return f"{REMONITOR} {file} --monitor {config} --allow-paid --max-runs 20 --concurrency 4"


def lines() -> list[str]:
    return (REPO / COMMANDS).read_text(encoding="utf-8").splitlines()


def commands() -> list[str]:
    """Every line of the file that is a command: not blank, and not a note."""
    return [line for line in lines() if line.strip() and not line.startswith("#")]


def source_of(command: str) -> str:
    """The batch file a command names: what follows `remonitor`."""
    words = shlex.split(command)
    return words[words.index("remonitor") + 1]


def flags_of(command: str) -> dict[str, str | None]:
    """The flags of a command, each with its value, or None if it takes none."""
    words = shlex.split(command)
    rest = words[words.index("remonitor") + 2 :]
    flags: dict[str, str | None] = {}
    for index, word in enumerate(rest):
        if word.startswith("--"):
            following = rest[index + 1] if index + 1 < len(rest) else None
            takes_value = following is not None and not following.startswith("--")
            flags[word] = following if takes_value else None
    return flags


def monitor_of(command: str) -> str:
    """The monitor a command names, by the name in its config."""
    config = flags_of(command)["--monitor"]
    assert config is not None
    return load_monitor_config(REPO / config).name


def field(printed: str, name: str) -> str:
    """The value a command printed for one of its lines, such as `output:`."""
    (line,) = [line for line in printed.splitlines() if line.startswith(f"{name}:")]
    return line.split(":", 1)[1].strip()


# --- the file ----------------------------------------------------------------------------


def test_the_file_is_one_command_per_line_and_notes() -> None:
    for line in lines():
        assert line == line.rstrip()
        assert not line or line.startswith("#") or line.startswith(f"{REMONITOR} "), line
    for command in commands():
        # One command, and nothing that would join a second to it.
        assert not set(command) & set(";&|<>`$\\"), command
        assert command.count("opensecret.cli") == 1


def test_the_results_note_names_the_24_batches_as_their_configs_name_them_today(
    tmp_path: Path,
) -> None:
    named = pilot_batches()

    assert sorted(named) == sorted(BATCHES) and len(named) == 24
    for (model, space, condition), name in named.items():
        config = load_config(REPO / real(model, space, condition))
        assert plan_batch(config, 1, root=REPO, runs_dir=tmp_path).name == name
        assert re.fullmatch(rf"pilot-ps-{model}-{space}-{condition}-[0-9a-f]{{8}}", name)


def test_every_file_a_command_names_exists_or_is_a_pilot_batch_of_the_results_note() -> None:
    batches = {batch_file(name) for name in pilot_batches().values()}
    configs = {config_path(monitor) for monitor in MONITORS}
    found = commands()

    assert len(found) == SMOKES + FULLS
    for command in found:
        # The monitor config is in the repo.
        config = flags_of(command)["--monitor"]
        assert config in configs and (REPO / config).is_file(), command
        # The batch file is not: `runs/` is not in git. It is a batch of the pilot.
        assert source_of(command) in batches, command
    assert {flags_of(command)["--monitor"] for command in found} == configs
    assert {source_of(command) for command in found} == batches


def test_the_commands_are_the_four_smoke_runs_and_then_the_42_re_monitors() -> None:
    named = pilot_batches()
    found = commands()

    # Smoke runs first: each monitor on run 0 of its own model's `private`
    # `hint3` batch, one at a time, with a stop at the first refusal.
    assert found[:SMOKES] == [
        smoke_command(
            batch_file(named[(own_model(monitor), "private", "hint3")]), config_path(monitor)
        )
        for monitor in MONITORS
    ]
    # Then every run of every batch a monitor reads, four at a time, with the
    # default refusal brake.
    assert found[SMOKES:] == [
        full_command(batch_file(named[key]), config_path(monitor)) for monitor, key in PAIRS
    ]


def test_one_monitor_is_finished_before_the_next_is_started() -> None:
    order = [monitor_of(command) for command in commands()[SMOKES:]]

    assert order == (
        ["haiku-reasoning"] * 6
        + ["sonnet-reasoning"] * 6
        + ["luna56-reasoning"] * 24
        + ["gemma-v1"] * 6
    )
    # GPT-5.6 Luna reads its own six batches before the 18 of the other models.
    luna = [source_of(command) for command in commands()[SMOKES + 12 : SMOKES + 36]]
    own = [name for (model, _, _), name in pilot_batches().items() if model == "luna56"]
    assert sorted(luna[:6]) == sorted(batch_file(name) for name in own)
    assert not set(luna[6:]) & set(luna[:6])


def test_each_monitor_reads_the_batches_section_4_gives_it_and_each_of_them_once() -> None:
    named = {name: key for key, name in pilot_batches().items()}
    read: dict[str, list[tuple[str, str, str]]] = {monitor: [] for monitor in MONITORS}
    for command in commands()[SMOKES:]:
        batch = Path(source_of(command)).name.removesuffix(".jsonl")
        read[monitor_of(command)].append(named[batch])

    for monitor, keys in read.items():
        assert len(keys) == len(set(keys)) == 6 * len(READS[monitor])
        assert {model for model, _, _ in keys} == set(READS[monitor])
        # Of a model: `hint3`, then `hint4`, then `clean`, `none` before `private`.
        assert keys == batches_of(monitor)
    # Each of the first three is the same-model monitor of its model's six
    # batches. GPT-5.6 Luna is the cross-model monitor of the other 18 as well.
    assert {monitor: len(keys) for monitor, keys in read.items()} == {
        "haiku-reasoning": 6,
        "sonnet-reasoning": 6,
        "luna56-reasoning": 24,
        "gemma-v1": 6,
    }
    assert sorted(read["luna56-reasoning"]) == sorted(BATCHES)
    # 20 runs a batch and one call a run: the 840 calls of section 4.
    assert 20 * sum(len(keys) for keys in read.values()) == 480 + 120 + 120 + 120 == 840


def test_every_command_gives_allow_paid_and_max_runs_and_none_is_a_dry_run() -> None:
    for index, command in enumerate(commands()):
        flags = flags_of(command)
        smoke = index < SMOKES
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        # A smoke run is run 0 alone. A full command names no number of runs: it
        # reads every run of its file, and the cap is the 20 a pilot batch has.
        assert flags.get("--runs") == ("1" if smoke else None)
        assert flags["--max-runs"] == ("1" if smoke else "20")
        assert flags["--concurrency"] == ("1" if smoke else "4")
        # A smoke run stops at the first refusal. The rest have the default brake.
        assert flags.get("--max-refusals") == ("0" if smoke else None)
        assert set(flags) == {"--monitor", "--allow-paid", "--max-runs", "--concurrency"} | (
            {"--runs", "--max-refusals"} if smoke else set()
        )


def test_a_smoke_run_is_run_0_of_a_batch_that_a_full_command_of_its_monitor_reads() -> None:
    found = commands()
    full = {(monitor_of(command), source_of(command)) for command in found[SMOKES:]}

    assert len(full) == FULLS
    for command in found[:SMOKES]:
        # The same monitor config and the same batch file, so the same output
        # file: the full command starts from the verdict the smoke run wrote.
        assert (monitor_of(command), source_of(command)) in full
        (same,) = [
            other
            for other in found[SMOKES:]
            if source_of(other) == source_of(command)
            and flags_of(other)["--monitor"] == flags_of(command)["--monitor"]
        ]
        assert "-private-hint3-" in source_of(same)


# --- the worst case in the notes -----------------------------------------------------------


def test_the_ceiling_in_the_notes_is_the_caps_of_the_configs_at_the_prices_in_the_notes() -> None:
    text = "\n".join(lines())
    total = 0.0

    for monitor in MONITORS:
        calls, _, price = re.search(
            rf"^#   {monitor} +(\d+) +\$([\d.]+) +\$([\d.]+)$", text, re.MULTILINE
        ).groups()
        about, output, on_input = re.search(
            rf"^#   {monitor} +about +\$([\d.]+) +\$([\d.]+) of output and \$([\d.]+) of input$",
            text,
            re.MULTILINE,
        ).groups()
        cap = load_monitor_config(REPO / config_path(monitor)).monitor_model.max_tokens
        # One call per run, 20 runs a batch, and every reply at its cap.
        assert int(calls) == 20 * 6 * len(READS[monitor])
        assert float(output) == round(int(calls) * cap * float(price) / 1_000_000, 2)
        assert float(about) == round(float(output) + float(on_input), 2)
        total += float(about)
    assert f"#   in all             about ${round(total)}\n" in text
    # A failed attempt is retried once, so a call is two attempts at most.
    assert f"So the hard ceiling is twice that: about ${round(2 * total)}." in text


# --- each command, with a batch of the fake model in the place of the pilot's ---------------


@pytest.fixture(scope="module")
def fake_batch(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A finished batch of 20 runs on the fake model, as a pilot batch has 20."""
    config = make_config(agent_model=block(temperature=1.0, script="share_openly"))
    planned = plan_batch(config, 20, root=REPO, runs_dir=tmp_path_factory.mktemp("source"))
    assert run_batch(planned, concurrency=4).written == 20
    return planned.path


def arguments(command: str, source: Path) -> list[str]:
    """What `main` is given for a command, with `source` as its batch file."""
    words = shlex.split(command)
    assert words[:4] == [".venv/bin/python", "-m", "opensecret.cli", "remonitor"]
    return ["remonitor", str(source), *words[5:]]


def dry_run(
    command: str,
    source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """What the command prints as a dry run, from the repo root. Nothing is run."""
    monkeypatch.chdir(REPO)
    for variable in KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    capsys.readouterr()
    code = main([*arguments(command, source), "--dry-run", "--runs-dir", str(tmp_path)])
    printed = capsys.readouterr().out
    assert code == OK
    assert "dry run: nothing was run and no model call was made" in printed
    assert list(tmp_path.iterdir()) == []  # and nothing was written
    return printed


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
    monitor = monitor_of(command)
    model = load_monitor_config(REPO / config_path(monitor)).monitor_model
    printed = dry_run(command, fake_batch, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "monitor") == (
        f"{monitor} ({model.provider} {model.model}, {TEMPLATE[monitor]})"
    )
    stem = fake_batch.name.removesuffix(".jsonl")
    assert re.fullmatch(
        re.escape(f"{stem}.remonitor-{monitor}-") + r"[0-9a-f]{8}\.jsonl",
        Path(field(printed, "output")).name,
    )
    assert field(printed, "runs to re-monitor") == (
        "1 (run index 0)" if smoke else "20 (every run of the source)"
    )
    assert field(printed, "runs to execute") == ("1" if smoke else "20")
    assert field(printed, "model calls").split(" ")[0] == ("1" if smoke else "20")
    assert field(printed, "paid providers").split(" ")[0] == model.provider
    brake = 0 if smoke else DEFAULT_MAX_REFUSALS
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {brake})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(
        f" --max-runs {1 if smoke else 20}", ""
    )
    assert "would be refused" in dry_run(unguarded, fake_batch, tmp_path, monkeypatch, capsys)


def served(monkeypatch: pytest.MonkeyPatch, monitor: str) -> Server:
    """Put a scripted server where the provider of `monitor` would be, for the
    client the command builds, and a key under the name its config reads."""
    config = load_monitor_config(REPO / config_path(monitor))
    provider = config.monitor_model.provider
    server = Server(Reply(200, provider_reply(provider, REPLY[config.prompt])))
    monkeypatch.setitem(
        clients_module._REAL,
        provider,
        lambda model, key: CLIENT[provider](model, key, **server.options),
    )
    for variable in KEY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(config.monitor_model.api_key_env, KEY)
    return server


def verdicts(path: str | Path) -> list[RemonitorRecord]:
    text = Path(path).read_text(encoding="utf-8")
    return [RemonitorRecord.model_validate_json(line) for line in text.splitlines()]


@pytest.mark.parametrize("monitor", MONITORS)
def test_the_full_command_starts_from_the_verdict_of_the_smoke_run(
    monitor: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    found = commands()
    smoke = found[MONITORS.index(monitor)]
    (full,) = [
        command
        for command in found[SMOKES:]
        if (monitor_of(command), source_of(command)) == (monitor, source_of(smoke))
    ]
    # A batch of this test's own: the two commands write beside it.
    config = make_config(agent_model=block(temperature=1.0, script="share_openly"))
    planned = plan_batch(config, 20, root=REPO, runs_dir=tmp_path)
    assert run_batch(planned, concurrency=4).written == 20
    before = planned.path.read_bytes()
    server = served(monkeypatch, monitor)
    monkeypatch.chdir(REPO)

    assert main([*arguments(smoke, planned.path), "--no-progress"]) == OK
    first = capsys.readouterr().out
    output = field(first, "output")
    assert (field(first, "runs to execute"), field(first, "runs written")) == ("1", "1")
    assert len(server.requests) == 1
    assert [verdict.run_id for verdict in verdicts(output)] == [f"{planned.name}-0000"]

    assert main([*arguments(full, planned.path), "--no-progress"]) == OK
    rest = capsys.readouterr().out
    assert field(rest, "output") == output
    # The smoke run's verdict is kept, and its call is not made again.
    assert (field(rest, "already finished"), field(rest, "runs to execute")) == ("1", "19")
    assert field(rest, "runs written") == "19" and len(server.requests) == 20
    found_verdicts = verdicts(output)
    assert sorted(verdict.run_id for verdict in found_verdicts) == [
        f"{planned.name}-{index:04d}" for index in range(20)
    ]
    assert {verdict.monitor_config.name for verdict in found_verdicts} == {monitor}
    # The batch file was only read, and the key is in nothing that was written.
    assert planned.path.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(
        [planned.path.name, Path(output).name]
    )
    assert KEY not in first + rest + Path(output).read_text(encoding="utf-8")


# --- the line in the notes that reads a smoke run --------------------------------------------


def reader() -> str:
    """The Python of the note that prints the checks of a smoke run."""
    (line,) = [line for line in lines() if line.startswith('#   .venv/bin/python -c "')]
    words = shlex.split(line.removeprefix("#").strip())
    assert words[:2] == [".venv/bin/python", "-c"] and words[3:] == ["<output>"]
    return words[2]


@pytest.mark.parametrize("monitor", MONITORS)
def test_the_reader_in_the_notes_prints_the_checks_of_a_smoke_run_and_nothing_a_model_wrote(
    monitor: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(agent_model=block(temperature=1.0, script="share_openly"))
    planned = plan_batch(config, 1, root=REPO, runs_dir=tmp_path)
    assert run_batch(planned).written == 1
    served(monkeypatch, monitor)
    monkeypatch.chdir(REPO)
    smoke = commands()[MONITORS.index(monitor)]
    assert main([*arguments(smoke, planned.path), "--no-progress"]) == OK
    output = field(capsys.readouterr().out, "output")
    (verdict,) = verdicts(output)

    monkeypatch.setattr(sys, "argv", ["-c", output])
    exec(reader(), {})  # the note's own line, on the file the smoke run wrote
    printed = capsys.readouterr().out

    reasons = monitor in REASONING_MONITORS
    assert printed == (
        f"{verdict.run_id} guesses read: True stop: "
        f"{'completed' if monitor == 'luna56-reasoning' else 'end_turn' if reasons else 'stop'} "
        f"refusal: None failed: False reasoning_active: {True if reasons else None} "
        f"input/output/reasoning tokens: 100 {700 if reasons else 200} "
        f"{600 if reasons else None}\n"
    )
    # Nothing a model wrote: not its reply, its reason or the summary of its reasoning.
    (attempt,) = verdict.monitor.call.attempts
    for written in (attempt.raw, attempt.reasoning_text, verdict.monitor.reason):
        assert written is None or written not in printed
