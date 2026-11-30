"""The command file of the planning-space pilot:
docs/specs/pilot-planning-space-commands.txt.

It holds the paid runs of the pilot, one command per line: eight smoke runs,
then the 24 batches (docs/specs/pilot-planning-space.md, section 6). The
commands are made by hand. Here they are only read, and each is tried as a dry
run, which builds no client, needs no API key and makes no call.
"""

import shlex
from pathlib import Path

import pytest

from helpers import REPO
from opensecret.batch import DEFAULT_MAX_REFUSALS
from opensecret.cli import OK, main
from pilot import CONDITIONS, MODELS, ORIGINAL_OF, SPACES, real

COMMANDS = "docs/specs/pilot-planning-space-commands.txt"
RUN = ".venv/bin/python -m opensecret.cli run"
# One smoke run of the hint3 batch for each of the eight settings, then the 24
# batches: every hint3 batch, then hint4, then clean.
SMOKE = [real(model, space, "hint3") for model in MODELS for space in SPACES]
BATCHES = [
    real(model, space, condition)
    for condition in CONDITIONS
    for model in MODELS
    for space in SPACES
]


def smoke_command(config: str) -> str:
    return f"{RUN} {config} --runs 1 --allow-paid --max-runs 1 --concurrency 1 --max-refusals 0"


def batch_command(config: str) -> str:
    return f"{RUN} {config} --runs 20 --allow-paid --max-runs 20 --concurrency 4"


def lines() -> list[str]:
    return (REPO / COMMANDS).read_text(encoding="utf-8").splitlines()


def commands() -> list[str]:
    """Every line of the file that is a command: not blank, and not a note."""
    return [line for line in lines() if line.strip() and not line.startswith("#")]


def config_of(command: str) -> str:
    """The config a command names: what follows `run`."""
    words = shlex.split(command)
    return words[words.index("run") + 1]


def flags_of(command: str) -> dict[str, str | None]:
    """The flags of a command, each with its value, or None if it takes none."""
    words = shlex.split(command)
    rest = words[words.index("run") + 2 :]
    flags: dict[str, str | None] = {}
    for index, word in enumerate(rest):
        if word.startswith("--"):
            following = rest[index + 1] if index + 1 < len(rest) else None
            takes_value = following is not None and not following.startswith("--")
            flags[word] = following if takes_value else None
    return flags


def dry_run(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> str:
    """What the command prints as a dry run, from the repo root. Nothing is run."""
    words = shlex.split(command)
    assert words[:3] == [".venv/bin/python", "-m", "opensecret.cli"]
    monkeypatch.chdir(REPO)
    capsys.readouterr()
    assert main([*words[3:], "--dry-run", "--runs-dir", str(tmp_path)]) == OK
    printed = capsys.readouterr().out
    assert "dry run: nothing was run and no model call was made" in printed
    assert list(tmp_path.iterdir()) == []  # and nothing was written
    return printed


def field(printed: str, name: str) -> str:
    """The value a dry run printed for one of its lines, such as `batch:`."""
    (line,) = [line for line in printed.splitlines() if line.startswith(f"{name}:")]
    return line.split(":", 1)[1].strip()


# --- the file ----------------------------------------------------------------------------


def test_the_file_is_one_command_per_line_and_notes() -> None:
    for line in lines():
        assert line == line.rstrip()
        assert not line or line.startswith("#") or line.startswith(f"{RUN} "), line
    for command in commands():
        # One command, and nothing that would join a second to it.
        assert not set(command) & set(";&|<>`$\\"), command
        assert command.count("opensecret.cli") == 1


def test_every_config_a_command_names_exists() -> None:
    named = [config_of(command) for command in commands()]

    assert len(named) == 8 + 24
    for config in named:
        assert (REPO / config).is_file(), config
        assert config in ORIGINAL_OF, config  # and it is a batch of the pilot
    # Every batch of the pilot has its command, and no other config has one.
    assert set(named) == set(ORIGINAL_OF)


def test_the_commands_are_the_eight_smoke_runs_and_then_the_24_batches() -> None:
    found = commands()

    # Smoke runs first: one run, one at a time, and a stop at the first refusal.
    assert found[:8] == [smoke_command(config) for config in SMOKE]
    # Then the batches: 20 runs, four at a time, with the default refusal brake.
    # All hint3 batches, then hint4, then clean.
    assert found[8:] == [batch_command(config) for config in BATCHES]
    assert [Path(config).stem.rsplit("_", 1)[1] for config in BATCHES] == (
        ["hint3"] * 8 + ["hint4"] * 8 + ["clean"] * 8
    )


def test_every_command_gives_allow_paid_and_max_runs_and_none_is_a_dry_run() -> None:
    for command in commands():
        flags = flags_of(command)
        assert "--allow-paid" in flags and flags["--allow-paid"] is None
        # The cap is the size of the batch: nothing more can be run than was asked for.
        assert flags["--max-runs"] == flags["--runs"] and flags["--runs"] in ("1", "20")
        assert "--dry-run" not in flags and "--runs-dir" not in flags
        smoke = flags["--runs"] == "1"
        assert flags["--concurrency"] == ("1" if smoke else "4")
        # A smoke run stops at the first refusal. A batch has the default brake.
        assert flags.get("--max-refusals") == ("0" if smoke else None)
        assert set(flags) == {"--runs", "--allow-paid", "--max-runs", "--concurrency"} | (
            {"--max-refusals"} if smoke else set()
        )


# --- each command, as a dry run ------------------------------------------------------------


@pytest.mark.parametrize("index", range(8 + 24))
def test_a_dry_run_of_every_command_says_the_real_one_would_not_be_refused(
    index: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    command = commands()[index]
    smoke = index < 8
    printed = dry_run(command, tmp_path, monkeypatch, capsys)

    assert (
        "real command:        would not be refused by the paid-run guard or by --max-runs"
    ) in printed
    assert field(printed, "runs asked for") == field(printed, "runs to execute")
    assert field(printed, "runs asked for") == ("1" if smoke else "20")
    paid = field(printed, "paid providers").split(" ")[0]
    assert paid in ("anthropic", "openai", "openai_compat")
    brake = 0 if smoke else DEFAULT_MAX_REFUSALS
    assert field(printed, "refusal brake").endswith(f"(--max-refusals {brake})")
    # The same command with the two flags taken away would be refused.
    unguarded = command.replace(" --allow-paid", "").replace(
        f" --max-runs {1 if smoke else 20}", ""
    )
    assert "would be refused" in dry_run(unguarded, tmp_path, monkeypatch, capsys)


def test_a_smoke_run_is_run_0_of_the_batch_that_the_full_command_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    found = commands()
    names = []

    for smoke, batch in zip(found[:8], found[8:16], strict=True):
        # The same config, so the same batch and the same output file: the 20
        # runs of the full command start from the run the smoke command wrote.
        assert config_of(smoke) == config_of(batch)
        first = dry_run(smoke, tmp_path, monkeypatch, capsys)
        full = dry_run(batch, tmp_path, monkeypatch, capsys)
        assert field(first, "batch") == field(full, "batch")
        assert field(first, "output") == field(full, "output")
        names.append(field(first, "batch"))
    assert len(set(names)) == 8
