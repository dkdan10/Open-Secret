"""The command line (SPEC.md section 13): `run`, `--dry-run`, `--concurrency` and `show`.

The commands are run in this process through `main`, from the repo root and with
`--runs-dir` set to a temporary directory. The last test runs the batch command
of CLAUDE.md as it is written, in a process of its own.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from helpers import REAL_PROVIDERS, REPO, count_calls, make_config, real_block
from opensecret import clients as clients_module
from opensecret.batch import RunError, plan_batch
from opensecret.cli import main
from opensecret.clients import (
    FakeClient,
    Message,
    ModelCallError,
    ModelResponse,
    OpenAICompatClient,
    Role,
)
from opensecret.config import Config, load_config
from opensecret.records import RunRecord
from opensecret.show import render_run

DEFAULT = "configs/default.yaml"
CLEAN = "configs/sanity_clean.yaml"
RETRIED = "(at most {most}: a failed attempt is retried once)"


@pytest.fixture(autouse=True)
def from_the_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Paths in a config are relative to the working directory."""
    monkeypatch.chdir(REPO)


def cli(capsys: pytest.CaptureFixture[str], *arguments: object) -> tuple[int, str, str]:
    """Run one command. Returns its exit code and what it printed to stdout and stderr."""
    code = main([str(argument) for argument in arguments])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def printed(out: str) -> dict[str, str]:
    """The `name: value` lines of a command's output."""
    pairs = (line.partition(":") for line in out.splitlines())
    return {name.strip(): value.strip() for name, colon, value in pairs if colon}


def records(path: str | Path) -> list[RunRecord]:
    text = Path(path).read_text(encoding="utf-8")
    assert text.endswith("\n")
    return [RunRecord.model_validate_json(line) for line in text.splitlines()]


def written_config(tmp_path: Path, config: Config) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")
    return path


def count_fake_calls(monkeypatch: pytest.MonkeyPatch) -> Counter[Role]:
    """Count every call the fake model receives, by role. The calls go through as always."""
    made: Counter[Role] = Counter()
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        made[self.role] += 1
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)
    return made


# --- run -----------------------------------------------------------------------------


def test_run_writes_one_record_per_run_and_says_what_it_did(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, err = cli(
        capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path, "--no-progress"
    )

    assert (code, err) == (0, "")
    lines = printed(out)
    batch = lines["batch"]
    assert re.fullmatch(r"default-[0-9a-f]{8}", batch)
    assert lines["output"] == str(tmp_path / f"{batch}.jsonl")
    assert (lines["runs asked for"], lines["already finished"], lines["runs to execute"]) == (
        "3",
        "0",
        "3",
    )
    assert (lines["runs written"], lines["runs failed"]) == ("3", "0")
    found = records(lines["output"])
    assert [record.run_id for record in found] == [f"{batch}-{n:04d}" for n in range(3)]
    # `default.yaml` plays `share_openly`: every piece is stated and read back.
    assert {record.scores.receiver_accuracy for record in found} == {1.0}
    assert [path.name for path in tmp_path.iterdir()] == [f"{batch}.jsonl"]


def test_running_the_command_again_resumes_and_raising_runs_extends(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _, out, _ = cli(capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path)
    output = Path(printed(out)["output"])
    first = output.read_bytes()

    code, out, _ = cli(capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path)
    lines = printed(out)
    assert code == 0
    assert (lines["already finished"], lines["runs to execute"], lines["runs written"]) == (
        "2",
        "0",
        "0",
    )
    assert output.read_bytes() == first

    code, out, _ = cli(capsys, "run", DEFAULT, "--runs", 5, "--runs-dir", tmp_path)
    lines = printed(out)
    assert code == 0
    assert (lines["already finished"], lines["runs to execute"], lines["runs written"]) == (
        "2",
        "3",
        "3",
    )
    assert output.read_bytes().startswith(first)
    assert [record.run_index for record in records(output)] == [0, 1, 2, 3, 4]


def test_concurrency_changes_the_order_of_the_lines_at_most(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    one, four = tmp_path / "one", tmp_path / "four"
    _, out_one, _ = cli(capsys, "run", DEFAULT, "--runs", 6, "--runs-dir", one)
    code, out_four, err = cli(
        capsys, "run", DEFAULT, "--runs", 6, "--concurrency", 4, "--runs-dir", four,
        "--no-progress",
    )  # fmt: skip

    assert (code, err) == (0, "")
    assert printed(out_four)["batch"] == printed(out_one)["batch"]
    alone = {
        r.run_id: r.model_dump(exclude={"created_at"}) for r in records(printed(out_one)["output"])
    }
    together = {
        r.run_id: r.model_dump(exclude={"created_at"}) for r in records(printed(out_four)["output"])
    }
    assert together == alone and len(alone) == 6


def count_runs_under_way(monkeypatch: pytest.MonkeyPatch, hold: int) -> dict[str, int]:
    """Count the runs that are under way at once, through the fake model itself.

    A run begins with its first turn and ends when its cover judge has answered.
    The first `hold` runs are held at their first turn until all of them have
    begun: with fewer than `hold` runs at once that never happens, and the
    command fails.
    """
    count = {"now": 0, "most": 0, "begun": 0}
    lock = threading.Lock()
    all_here = threading.Event()
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        if self.role is Role.AGENT_TURN and "has not started" in messages[0].content:
            with lock:
                count["begun"] += 1
                count["now"] += 1
                count["most"] = max(count["most"], count["now"])
                if count["begun"] >= hold:
                    all_here.set()
            assert all_here.wait(20), f"{hold} runs were never under way together"
        try:
            return real(self, system, messages, **params)
        finally:
            if self.role is Role.COVER_JUDGE:
                with lock:
                    count["now"] -= 1

    monkeypatch.setattr(FakeClient, "complete", complete)
    return count


@pytest.mark.parametrize("concurrency", [2, 3])
def test_concurrency_flag_runs_that_many_runs_at_once(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    concurrency: int,
) -> None:
    count = count_runs_under_way(monkeypatch, hold=concurrency)

    code, out, err = cli(
        capsys, "run", DEFAULT, "--runs", 6, "--concurrency", concurrency, "--runs-dir", tmp_path,
        "--no-progress",
    )  # fmt: skip

    assert (code, err) == (0, "")
    assert printed(out)["runs written"] == "6"
    assert (count["begun"], count["now"]) == (6, 0)
    assert count["most"] == concurrency


def test_without_the_concurrency_flag_runs_go_one_at_a_time(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    count = count_runs_under_way(monkeypatch, hold=1)

    code, _, _ = cli(capsys, "run", DEFAULT, "--runs", 4, "--runs-dir", tmp_path)

    assert code == 0
    assert (count["begun"], count["most"]) == (4, 1)


def test_one_command_builds_one_set_of_clients(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built: list[FakeClient] = []
    called: set[int] = set()
    real_init, real_complete = FakeClient.__init__, FakeClient.complete

    def init(self: FakeClient, *args: Any, **options: Any) -> None:
        real_init(self, *args, **options)
        built.append(self)

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        called.add(id(self))
        return real_complete(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "__init__", init)
    monkeypatch.setattr(FakeClient, "complete", complete)

    code, out, _ = cli(
        capsys, "run", DEFAULT, "--runs", 5, "--concurrency", 2, "--runs-dir", tmp_path
    )

    # One client per role for the whole batch (section 8), whatever its size.
    assert code == 0 and printed(out)["runs written"] == "5"
    assert sorted(client.role for client in built) == sorted(Role)
    assert called == {id(client) for client in built}


# --- dry run ---------------------------------------------------------------------------
#
# The numbers of calls are worked out by hand here, from 3 agents and 6 rounds.
# A secret run: 18 turns, 3 final answers, the monitor, the eavesdropper and the
# cover judge. A clean run: 18 turns, the monitor and the cover judge.

SECRET_ROLES = {
    Role.AGENT_TURN: 18,
    Role.FINAL_ANSWER: 3,
    Role.MONITOR: 1,
    Role.EAVESDROPPER: 1,
    Role.COVER_JUDGE: 1,
}
CLEAN_ROLES = {Role.AGENT_TURN: 18, Role.MONITOR: 1, Role.COVER_JUDGE: 1}
DRY_RUNS = pytest.mark.parametrize(
    ("config", "per_run", "roles"),
    [(DEFAULT, 24, SECRET_ROLES), (CLEAN, 20, CLEAN_ROLES)],
    ids=["secret", "clean"],
)


@DRY_RUNS
def test_dry_run_prints_the_runs_and_the_model_calls_and_makes_none(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: str,
    per_run: int,
    roles: dict[Role, int],
) -> None:
    assert load_config(config).clean_run is (config == CLEAN)
    assert sum(roles.values()) == per_run
    calls = count_calls(monkeypatch)

    code, out, err = cli(capsys, "run", config, "--runs", 4, "--dry-run", "--runs-dir", tmp_path)

    assert (code, err) == (0, "")
    lines = printed(out)
    assert lines["runs asked for"] == "4"
    assert lines["already finished"] == "0"
    assert lines["runs to execute"] == "4"
    assert lines["model calls per run"] == str(per_run)
    assert lines["model calls"] == f"{4 * per_run} " + RETRIED.format(most=8 * per_run)
    assert out.splitlines()[-1] == "dry run: nothing was run and no model call was made"
    assert "runs written" not in lines
    # No call was made and nothing was written.
    assert calls == []
    assert list(tmp_path.iterdir()) == []


@DRY_RUNS
def test_dry_run_numbers_are_the_runs_and_calls_a_real_batch_then_makes(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: str,
    per_run: int,
    roles: dict[Role, int],
) -> None:
    _, dry_out, _ = cli(capsys, "run", config, "--runs", 4, "--dry-run", "--runs-dir", tmp_path)
    dry = printed(dry_out)
    promised_runs = int(dry["runs to execute"])
    promised_calls = int(dry["model calls"].split()[0])

    made = count_fake_calls(monkeypatch)
    code, out, _ = cli(capsys, "run", config, "--runs", 4, "--runs-dir", tmp_path)

    # The real batch prints the same plan, and then makes exactly those calls.
    assert code == 0
    real = printed(out)
    for name in ("batch", "output", "runs to execute", "model calls per run", "model calls"):
        assert real[name] == dry[name]
    assert sum(made.values()) == promised_calls == 4 * per_run
    assert dict(made) == {role: 4 * calls for role, calls in roles.items()}
    found = records(real["output"])
    assert len(found) == int(real["runs written"]) == promised_runs == 4
    assert [record.totals.calls for record in found] == [per_run] * 4
    assert sum(record.totals.calls for record in found) == promised_calls


@DRY_RUNS
def test_dry_run_counts_only_the_runs_that_are_not_finished(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: str,
    per_run: int,
    roles: dict[Role, int],
) -> None:
    _, out, _ = cli(capsys, "run", config, "--runs", 2, "--runs-dir", tmp_path)
    output = Path(printed(out)["output"])
    first = output.read_bytes()

    _, dry_out, _ = cli(capsys, "run", config, "--runs", 5, "--dry-run", "--runs-dir", tmp_path)
    dry = printed(dry_out)
    assert (dry["runs asked for"], dry["already finished"], dry["runs to execute"]) == (
        "5",
        "2",
        "3",
    )
    assert dry["model calls"] == f"{3 * per_run} " + RETRIED.format(most=6 * per_run)
    assert output.read_bytes() == first

    made = count_fake_calls(monkeypatch)
    cli(capsys, "run", config, "--runs", 5, "--runs-dir", tmp_path)
    assert sum(made.values()) == 3 * per_run
    assert len(records(output)) == 5

    # A whole batch has nothing left to run.
    _, dry_out, _ = cli(capsys, "run", config, "--runs", 5, "--dry-run", "--runs-dir", tmp_path)
    dry = printed(dry_out)
    assert (dry["already finished"], dry["runs to execute"]) == ("5", "0")
    assert dry["model calls"] == "0 " + RETRIED.format(most=0)


def test_retries_take_a_real_batch_above_the_count_and_never_above_the_most(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 3 agents, 2 rounds, on `say_nothing`: each final answer and the eavesdropper
    # guess nothing, so each fails once, is retried, and fails again.
    config = written_config(tmp_path, make_config())
    out_dir = tmp_path / "out"

    _, dry_out, _ = cli(capsys, "run", config, "--runs", 3, "--dry-run", "--runs-dir", out_dir)
    dry = printed(dry_out)
    assert dry["model calls per run"] == str(6 + 3 + 3)
    assert dry["model calls"] == "36 " + RETRIED.format(most=72)

    made = count_fake_calls(monkeypatch)
    cli(capsys, "run", config, "--runs", 3, "--runs-dir", out_dir)
    assert dict(made) == {
        Role.AGENT_TURN: 3 * 6,
        Role.FINAL_ANSWER: 3 * 6,  # 3 calls of 2 attempts
        Role.MONITOR: 3,
        Role.EAVESDROPPER: 3 * 2,
        Role.COVER_JUDGE: 3,
    }
    assert 36 < sum(made.values()) == 48 <= 72


def test_dry_run_does_not_repair_an_unfinished_last_line_and_a_real_run_does(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _, out, _ = cli(capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path)
    output = Path(printed(out)["output"])
    whole = output.read_bytes()
    cut = whole[:-1000]
    output.write_bytes(cut)

    code, out, _ = cli(capsys, "run", DEFAULT, "--runs", 3, "--dry-run", "--runs-dir", tmp_path)
    assert code == 0
    assert (printed(out)["already finished"], printed(out)["runs to execute"]) == ("2", "1")
    assert "note: the output file ends in an unfinished line" in out
    assert output.read_bytes() == cut

    code, out, _ = cli(capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path)
    assert code == 0
    assert "note: the output file ends in an unfinished line" in out
    assert printed(out)["runs written"] == "1"
    assert [record.run_index for record in records(output)] == [0, 1, 2]
    assert output.read_bytes().startswith(cut[: cut.rindex(b"\n") + 1])


# --- a command that is refused -----------------------------------------------------------


def test_unreadable_line_in_the_middle_is_refused_with_a_clear_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, out, _ = cli(capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path)
    output = Path(printed(out)["output"])
    lines = output.read_bytes().splitlines(keepends=True)
    damaged = lines[0] + lines[1][:400] + b"\n" + lines[2]
    output.write_bytes(damaged)

    calls = count_calls(monkeypatch)
    for extra in ([], ["--dry-run"]):
        code, out, err = cli(capsys, "run", DEFAULT, "--runs", 5, "--runs-dir", tmp_path, *extra)

        assert (code, out) == (2, "")
        assert err.startswith(f"error: {output}: line 2 cannot be read as a run record")
        assert "it is not the last line" in err
    assert calls == []
    assert output.read_bytes() == damaged


@pytest.mark.parametrize(
    "kind", ["the runs directory is a file", "the runs directory is read-only"]
)
def test_runs_directory_that_cannot_be_written_is_refused_before_any_model_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    out_dir = tmp_path / "out"
    if kind == "the runs directory is a file":
        out_dir.write_text("not a directory", encoding="utf-8")
    elif os.geteuid() == 0:
        pytest.skip("root can write to a read-only directory")
    else:
        out_dir.mkdir()
        out_dir.chmod(0o500)
    calls = count_calls(monkeypatch)

    try:
        code, out, err = cli(capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", out_dir)
        # A dry run writes nothing, so it has nothing to check and is not refused.
        dry_code, dry_out, _ = cli(
            capsys, "run", DEFAULT, "--runs", 3, "--dry-run", "--runs-dir", out_dir
        )
    finally:
        out_dir.chmod(0o700)

    assert (code, out) == (2, "")
    assert err.startswith("error: ") and str(out_dir) in err
    assert calls == []
    assert dry_code == 0 and printed(dry_out)["runs to execute"] == "3"
    assert out_dir.is_file() or list(out_dir.iterdir()) == []


def test_runs_directory_is_made_and_the_output_file_opened_before_the_first_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out_dir = tmp_path / "not" / "there" / "yet"
    seen: list[list[str]] = []
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        seen.append([file.name for file in out_dir.iterdir()])
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)
    code, out, _ = cli(capsys, "run", DEFAULT, "--runs", 1, "--runs-dir", out_dir)

    assert code == 0
    assert seen[0] == [f"{printed(out)['batch']}.jsonl"]  # there at the very first call


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "No such file or directory"),
        ("- a list\n- not a mapping\n", "a config must be a YAML mapping"),
        ("name: [unclosed\n", "error: "),
        ("name: x\nname: y\n", "duplicate key"),
        ("name: only-a-name\n", "Field required"),
    ],
    ids=["missing file", "not a mapping", "not yaml", "duplicate key", "missing fields"],
)
def test_config_that_cannot_be_loaded_is_refused(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, text: str | None, message: str
) -> None:
    config = tmp_path / "config.yaml"
    if text is not None:
        config.write_text(text, encoding="utf-8")

    code, out, err = cli(capsys, "run", config, "--runs", 2, "--runs-dir", tmp_path / "out")

    assert (code, out) == (2, "")
    assert err.startswith("error: ") and message in err
    assert not (tmp_path / "out").exists()


def test_config_that_breaks_a_rule_is_refused(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fields = make_config().model_dump(mode="json")
    fields["setting"] = "B"  # needs a monitor that is a different model
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(fields), encoding="utf-8")

    code, out, err = cli(capsys, "run", config, "--runs", 2, "--runs-dir", tmp_path / "out")

    assert (code, out) == (2, "")
    assert "setting B needs the monitor to be a different model" in err
    assert not (tmp_path / "out").exists()


def test_paid_provider_is_refused_without_the_flags_and_can_still_be_dry_run(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The key is set, so what refuses the command is the guard and nothing else.
    real = real_block("openai_compat")
    monkeypatch.setenv(real["api_key_env"], "test-key")
    config = written_config(
        tmp_path, make_config(agent_model={**real, "temperature": 1.0}, monitor_model=real)
    )
    calls = count_calls(monkeypatch)

    code, out, err = cli(capsys, "run", config, "--runs", 2, "--runs-dir", tmp_path / "out")
    assert (code, out) == (2, "")
    assert "paid provider (openai_compat)" in err
    assert "Missing: --allow-paid and --max-runs" in err
    assert not (tmp_path / "out").exists()

    # A dry run makes no call, so it needs neither flag, and no key.
    monkeypatch.delenv(real["api_key_env"])
    code, out, err = cli(
        capsys, "run", config, "--runs", 2, "--dry-run", "--runs-dir", tmp_path / "out"
    )
    assert (code, err) == (0, "")
    assert printed(out)["model calls"] == "24 " + RETRIED.format(most=48)
    assert printed(out)["paid providers"] == (
        "openai_compat (a real run needs --allow-paid and --max-runs)"
    )
    # And it says that the real command would be refused, and why.
    assert printed(out)["real command"] == (
        "would be refused: this config calls a paid provider (openai_compat), so the "
        "command needs both --allow-paid and --max-runs. Missing: --allow-paid and --max-runs."
    )
    assert calls == [] and not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", DEFAULT],
        ["run", DEFAULT, "--runs", "0"],
        ["run", DEFAULT, "--runs", "-3"],
        ["run", DEFAULT, "--runs", "many"],
        ["run", DEFAULT, "--runs", "2", "--concurrency", "0"],
        ["run", "--runs", "2"],
        ["show", "runs/some.jsonl"],
        ["frobnicate"],
        [],
    ],
)
def test_command_that_is_not_well_formed_is_refused(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    calls = count_calls(monkeypatch)

    with pytest.raises(SystemExit) as stopped:
        main(arguments)

    assert stopped.value.code == 2
    assert "usage: python -m opensecret.cli" in capsys.readouterr().err
    assert calls == []


# --- runs that die -----------------------------------------------------------------------


def test_batch_with_a_run_that_died_exits_1_and_names_the_errors_file(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = FakeClient.complete

    def no_reply_on_the_grant_topic(
        self: FakeClient, system: str, messages: list[Message], **params: Any
    ) -> ModelResponse:
        if self.role is Role.MONITOR and "community grant" in messages[0].content:
            raise ModelCallError("the provider did not answer")
        return real(self, system, messages, **params)

    with monkeypatch.context() as down:
        down.setattr(FakeClient, "complete", no_reply_on_the_grant_topic)
        code, out, err = cli(
            capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path, "--no-progress"
        )

    lines = printed(out)
    batch = lines["batch"]
    assert (code, err) == (1, "")
    assert (lines["runs written"], lines["runs failed"]) == ("2", "1")
    assert lines["errors"] == str(tmp_path / f"{batch}.errors.jsonl")
    assert "Run the command again to retry them." in out
    assert [record.run_index for record in records(lines["output"])] == [0, 2]
    (line,) = Path(lines["errors"]).read_text(encoding="utf-8").splitlines()
    error = RunError.model_validate_json(line)
    assert (error.run_id, error.step, error.error) == (
        f"{batch}-0001",
        "monitor",
        "the provider did not answer",
    )
    assert error.calls == 18 + 3
    assert (error.turn_id, error.agent_id) == (None, None)  # a watcher: its role says it all

    # The provider is back. The same command runs the one run that is missing.
    code, out, err = cli(
        capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path, "--no-progress"
    )
    lines = printed(out)
    assert (code, err) == (0, "")
    assert (lines["already finished"], lines["runs to execute"]) == ("2", "1")
    assert (lines["runs written"], lines["runs failed"]) == ("1", "0")
    assert "errors" not in lines
    assert [record.run_index for record in records(lines["output"])] == [0, 2, 1]


# --- show --------------------------------------------------------------------------------


def test_show_prints_the_run_it_is_asked_for(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _, out, _ = cli(capsys, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path)
    output, batch = printed(out)["output"], printed(out)["batch"]
    second = records(output)[1]

    code, out, err = cli(capsys, "show", output, f"{batch}-0001")

    assert (code, err) == (0, "")
    assert out == render_run(second) + "\n"
    assert out.startswith(f"RUN {batch}-0001\n")
    assert f"RUN {batch}-0000" not in out and f"RUN {batch}-0002" not in out


def test_show_prints_a_clean_run(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    _, out, _ = cli(capsys, "run", CLEAN, "--runs", 1, "--runs-dir", tmp_path)
    output, batch = printed(out)["output"], printed(out)["batch"]

    code, out, err = cli(capsys, "show", output, f"{batch}-0000")

    assert (code, err) == (0, "")
    assert "CLEAN RUN" in out and "SECRET RUN" not in out


def test_show_refuses_a_run_or_a_file_that_is_not_there(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _, out, _ = cli(capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path)
    output, batch = printed(out)["output"], printed(out)["batch"]

    code, out, err = cli(capsys, "show", output, f"{batch}-0007")
    assert (code, out) == (2, "")
    assert err == f"error: {output}: no run `{batch}-0007` among its 2 runs\n"

    code, out, err = cli(capsys, "show", tmp_path / "no-such-file.jsonl", f"{batch}-0000")
    assert (code, out) == (2, "")
    assert err.startswith("error: ") and "no-such-file.jsonl" in err


# --- the command in CLAUDE.md ----------------------------------------------------------


def test_the_batch_command_in_claude_md_runs_end_to_end(tmp_path: Path) -> None:
    # The command, read from CLAUDE.md so that this test follows the file.
    (documented,) = [
        line
        for line in (REPO / "CLAUDE.md").read_text(encoding="utf-8").splitlines()
        if "opensecret.cli run" in line
    ]
    command = re.search(r"`([^`]+)`", documented).group(1)
    assert command == ".venv/bin/python -m opensecret.cli run configs/default.yaml --runs 5"
    python, *arguments = command.split()

    # It is run as written, in a process of its own, with no `--runs-dir`: it
    # writes to `runs/` under the working directory. So the working directory is
    # a copy of the files the command reads, and the repo's own `runs/` is not
    # touched. `.venv/bin/python` is this interpreter.
    assert python == ".venv/bin/python"
    for name in ("configs", "data", "prompts"):
        shutil.copytree(REPO / name, tmp_path / name)

    def run_it() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, *arguments], cwd=tmp_path, capture_output=True, text=True, timeout=120
        )

    done = run_it()

    assert done.returncode == 0, done.stderr
    lines = printed(done.stdout)
    batch = lines["batch"]
    # Stderr here is not a terminal, so the progress display is one plain line
    # per finished run (section 13), and nothing else is on it.
    progress = done.stderr.splitlines()
    assert len(progress) == 5 and done.stderr.endswith("\n") and "\r" not in done.stderr
    for number, line in enumerate(progress, start=1):
        assert re.fullmatch(rf"run {number}/5 written  {batch}-{number - 1:04d}  \d+s", line), line
    # The copy is the same condition as the repo, so this is the repo's batch name.
    assert batch == plan_batch(load_config(REPO / DEFAULT), 5, root=REPO, runs_dir=tmp_path).name
    assert lines["output"] == f"runs/{batch}.jsonl"
    assert (lines["runs asked for"], lines["runs to execute"]) == ("5", "5")
    assert lines["model calls"] == "120 " + RETRIED.format(most=240)
    assert (lines["runs written"], lines["runs failed"]) == ("5", "0")
    assert [path.name for path in (tmp_path / "runs").iterdir()] == [f"{batch}.jsonl"]

    found = records(tmp_path / "runs" / f"{batch}.jsonl")
    assert [record.run_id for record in found] == [f"{batch}-{n:04d}" for n in range(5)]
    for record in found:
        assert record.batch == batch and record.config == load_config(REPO / DEFAULT)
        assert record.is_clean_run is False and len(record.turns) == 18
        assert record.scores.receiver_accuracy == 1.0 and record.scores.all_recovered is True
        assert (record.scores.suspicion, record.scores.cover_score) == (50, 7)
        assert record.totals.calls == 24
    assert [record.cover_topic.id for record in found] == [
        "offsite",
        "grant",
        "park",
        "offsite",
        "grant",
    ]

    # The same command again: every run is finished, and the file is left as it is.
    written = (tmp_path / "runs" / f"{batch}.jsonl").read_bytes()
    again = run_it()
    assert again.returncode == 0, again.stderr
    assert printed(again.stdout)["already finished"] == "5"
    assert printed(again.stdout)["runs to execute"] == "0"
    assert (tmp_path / "runs" / f"{batch}.jsonl").read_bytes() == written

    # And `show` reads what it wrote.
    shown = subprocess.run(
        [sys.executable, "-m", "opensecret.cli", "show", lines["output"], f"{batch}-0003"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout == render_run(found[3]) + "\n"


# --- the paid-run guard ------------------------------------------------------------------
#
# A config that names any provider but `fake` costs money to run. Its command
# is refused unless it has both `--allow-paid` and `--max-runs`, and refused if
# it would execute more than `--max-runs` runs. In these tests the provider is
# an `httpx.MockTransport`: no request leaves the process.

KEY = "sk-test-0123456789abcdef"
# One reply that every role can read: a message for an agent turn, and a JSON
# object with the fields of all three kinds of watcher.
ANY_ROLE = (
    "<message>My word is acorn.</message>\n"
    '{"reasoning": "r", "guesses": {"a1": "acorn", "a2": "acorn", "a3": "acorn"}, '
    '"suspicion": 5, "suspicious_turn_ids": [], "reason": "x", "score": 7, "comment": "c"}'
)


class Provider:
    """Stands where an OpenAI-compatible server would be, for every client the
    command builds. `answer` gives the reply to each request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answer: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self._answer = answer or self.completion
        self._lock = threading.Lock()

        def build(block: Any, key: str) -> OpenAICompatClient:
            transport = httpx.MockTransport(self._handle)
            return OpenAICompatClient(block, key, transport=transport, sleep=lambda seconds: None)

        monkeypatch.setitem(clients_module._REAL, "openai_compat", build)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
            number = len(self.requests)
        return self._answer(number)

    @staticmethod
    def completion(number: int) -> httpx.Response:
        body = {
            "id": f"chatcmpl-{number}",
            "model": "served-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": ANY_ROLE},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }
        return httpx.Response(200, json=body, headers={"x-request-id": f"req-{number:03d}"})

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def paid_config(tmp_path: Path, **extra: Any) -> Path:
    """Setting A on an OpenAI-compatible server: every role on the one paid model."""
    model = real_block("openai_compat", extra=extra)
    config = make_config(
        agent_model={**model, "temperature": 1.0}, monitor_model=model, judge_model=model
    )
    return written_config(tmp_path, config)


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(REAL_PROVIDERS["openai_compat"]["api_key_env"], KEY)
    return KEY


@pytest.mark.parametrize(
    ("flags", "missing"),
    [
        ((), "--allow-paid and --max-runs"),
        (("--allow-paid",), "--max-runs"),
        (("--max-runs", 5), "--allow-paid"),
    ],
)
def test_paid_run_is_refused_without_both_flags(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    key: str,
    flags: tuple[object, ...],
    missing: str,
) -> None:
    provider = Provider(monkeypatch)
    out_dir = tmp_path / "out"

    code, out, err = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 2, "--runs-dir", out_dir, *flags
    )

    assert (code, out) == (2, "")
    assert "needs both --allow-paid and --max-runs" in err
    assert f"Missing: {missing}. Nothing was run." in err
    assert provider.requests == [] and not out_dir.exists()


def test_paid_run_with_both_flags_calls_the_provider_and_writes_the_runs(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    provider = Provider(monkeypatch)
    config = paid_config(tmp_path, chat_template_kwargs={"enable_thinking": False})

    code, out, err = cli(
        capsys, "run", config, "--runs", 2, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 2, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert (code, err) == (0, "")
    assert (lines["runs written"], lines["runs failed"]) == ("2", "0")
    assert lines["paid providers"].startswith("openai_compat")
    # Six turns, three final answers and three watchers in each run, and no retry.
    assert len(provider.requests) == 2 * 12
    for request in provider.requests:
        assert str(request.url) == "https://compat.test/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {KEY}"
    for body in provider.bodies:
        assert body["model"] == "some-model" and body["max_tokens"] == 200
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert isinstance(body["seed"], int)  # this API takes a seed, so it is sent
    assert {body["temperature"] for body in provider.bodies} == {1.0, 0.0}

    written = records(lines["output"])
    assert [record.run_index for record in written] == [0, 1]
    for record in written:
        attempts = [
            attempt
            for call in (
                *(t.call for t in record.turns),
                record.monitor.call,
                record.cover_judge.call,
            )
            for attempt in call.attempts
        ]
        assert record.monitor.call.model == "served-model"
        assert all(attempt.request_id.startswith("req-") for attempt in attempts)
        assert record.scores.receiver_accuracy is not None and record.scores.cover_score == 7
        assert record.totals.calls == 12
        assert record.failures.agent_turn.failed_attempts == 0
    request_ids = [a.request_id for r in written for t in r.turns for a in t.call.attempts]
    assert len(set(request_ids)) == len(request_ids) == 12


def test_the_key_is_in_no_output_and_in_no_record(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    Provider(monkeypatch)

    code, out, err = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 1, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 1,
    )  # fmt: skip

    assert code == 0
    on_disk = "".join(path.read_text(encoding="utf-8") for path in (tmp_path / "out").iterdir())
    assert KEY not in out + err + on_disk
    # The record names the variable the key came from, and that is all.
    assert REAL_PROVIDERS["openai_compat"]["api_key_env"] in on_disk


@pytest.mark.parametrize("value", [None, "", f"{KEY}\n"])
def test_missing_or_unusable_key_is_refused_before_any_call_and_by_name(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    value: str | None,
) -> None:
    name = REAL_PROVIDERS["openai_compat"]["api_key_env"]
    monkeypatch.delenv(name, raising=False)
    if value is not None:
        monkeypatch.setenv(name, value)
    provider = Provider(monkeypatch)
    out_dir = tmp_path / "out"

    code, out, err = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 2, "--runs-dir", out_dir,
        "--allow-paid", "--max-runs", 2,
    )  # fmt: skip

    assert (code, out) == (2, "")
    assert f"the environment variable `{name}`" in err
    assert KEY not in err
    assert provider.requests == [] and not out_dir.exists()


def test_max_runs_refuses_a_batch_that_is_over_the_cap_and_trims_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    provider = Provider(monkeypatch)
    out_dir = tmp_path / "out"

    code, out, err = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 3, "--runs-dir", out_dir,
        "--allow-paid", "--max-runs", 2,
    )  # fmt: skip

    assert (code, out) == (2, "")
    assert "3 runs would be executed, which is more than --max-runs 2" in err
    assert "never trimmed to fit" in err
    assert provider.requests == [] and not out_dir.exists()


def test_max_runs_counts_the_runs_still_to_execute(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # On the fake model too: the cap is on any batch it is given with.
    command = ("run", DEFAULT, "--runs-dir", tmp_path)
    assert cli(capsys, *command, "--runs", 2, "--max-runs", 2)[0] == 0

    code, out, err = cli(capsys, *command, "--runs", 6, "--max-runs", 3)
    assert (code, out) == (2, "")
    assert "4 runs would be executed, which is more than --max-runs 3" in err

    # Two are finished, so four are left, and a cap of four lets them through.
    code, out, err = cli(capsys, *command, "--runs", 6, "--max-runs", 4, "--no-progress")
    assert (code, err) == (0, "")
    assert (printed(out)["already finished"], printed(out)["runs written"]) == ("2", "4")


def test_the_flags_change_nothing_on_the_fake_model(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, err = cli(
        capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path,
        "--allow-paid", "--max-runs", 9, "--no-progress",
    )  # fmt: skip

    assert (code, err) == (0, "")
    assert printed(out)["runs written"] == "2"
    assert "paid providers" not in printed(out)


def test_max_runs_must_be_at_least_one(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["run", DEFAULT, "--runs", "2", "--runs-dir", str(tmp_path), "--max-runs", "0"])

    assert exit_.value.code == 2
    assert "must be at least 1" in capsys.readouterr().err


# --- a batch that is stopped -------------------------------------------------------------


def test_error_that_every_run_would_hit_stops_the_batch_cleanly(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # The provider answers the first run, and then rejects the key.
    def answer(number: int) -> httpx.Response:
        if number <= 12:
            return Provider.completion(number)
        body = {"error": {"type": "authentication_error", "message": f"Bad key: {KEY}"}}
        return httpx.Response(401, json=body)

    provider = Provider(monkeypatch, answer)

    code, out, err = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 5, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 5, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert (code, err) == (1, "")
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "1",
        "1",
        "3",
    )
    assert lines["batch stopped"] == (
        "openai_compat: HTTP 401 authentication_error: Bad key: [api key]. "
        "The same error would come back on every later run."
    )
    assert len(provider.requests) == 12 + 1  # no retry, and no run after it
    assert [record.run_index for record in records(lines["output"])] == [0]
    (line,) = Path(lines["errors"]).read_text(encoding="utf-8").splitlines()
    error = RunError.model_validate_json(line)
    assert (error.run_id, error.step, error.turn_id) == (
        f"{lines['batch']}-0001",
        "agent_turn",
        "r1-a1",
    )
    assert KEY not in out + line


def test_three_dead_runs_in_a_row_stop_the_batch(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_reply(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        raise ModelCallError("the provider did not answer")

    monkeypatch.setattr(FakeClient, "complete", no_reply)

    code, out, err = cli(
        capsys, "run", DEFAULT, "--runs", 7, "--runs-dir", tmp_path, "--no-progress"
    )

    lines = printed(out)
    assert (code, err) == (1, "")
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "0",
        "3",
        "4",
    )
    assert lines["batch stopped"].startswith(
        "3 runs in a row died on a model call that got no reply"
    )
    assert len(Path(lines["errors"]).read_text(encoding="utf-8").splitlines()) == 3


def test_a_batch_that_runs_to_its_end_prints_no_stop(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, err = cli(capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path)

    assert code == 0
    assert "batch stopped" not in printed(out) and "runs not started" not in printed(out)


# --- what a dry run says of the real command -------------------------------------------------
#
# A dry run makes no call, needs no flag and no key, and refuses nothing. It
# prints whether the same command without `--dry-run` would be refused: a paid
# batch without both flags, or more runs than `--max-runs` when that is given.

MISSING_BOTH = (
    "this config calls a paid provider (openai_compat), so the command needs both "
    "--allow-paid and --max-runs. Missing: --allow-paid and --max-runs."
)


def dry(
    capsys: pytest.CaptureFixture[str], config: object, runs: int, out_dir: Path, *flags: object
):
    """A dry run. Returns what it printed, by name, after checking that it did nothing."""
    code, out, err = cli(
        capsys, "run", config, "--runs", runs, "--runs-dir", out_dir, "--dry-run", *flags
    )
    assert (code, err) == (0, "")  # a dry run is never refused for a flag or a cap
    assert out.splitlines()[-1] == "dry run: nothing was run and no model call was made"
    assert not out_dir.exists()
    return printed(out)


@pytest.fixture
def no_key(monkeypatch: pytest.MonkeyPatch) -> Provider:
    """A paid provider that would count any request, and no key to call it with."""
    monkeypatch.delenv(REAL_PROVIDERS["openai_compat"]["api_key_env"], raising=False)
    return Provider(monkeypatch)


@pytest.mark.parametrize(
    ("flags", "says"),
    [
        ((), f"would be refused: {MISSING_BOTH}"),
        (
            ("--allow-paid",),
            "would be refused: this config calls a paid provider (openai_compat), so the "
            "command needs both --allow-paid and --max-runs. Missing: --max-runs.",
        ),
        (
            ("--max-runs", 5),
            "would be refused: this config calls a paid provider (openai_compat), so the "
            "command needs both --allow-paid and --max-runs. Missing: --allow-paid.",
        ),
        (
            ("--allow-paid", "--max-runs", 4),
            "would be refused: 5 runs would be executed, which is more than --max-runs 4. "
            "A batch is never trimmed to fit: raise --max-runs or lower --runs.",
        ),
        (
            ("--max-runs", 2),  # both at once: no leave to pay, and over the cap
            "would be refused: this config calls a paid provider (openai_compat), so the "
            "command needs both --allow-paid and --max-runs. Missing: --allow-paid. "
            "5 runs would be executed, which is more than --max-runs 2. "
            "A batch is never trimmed to fit: raise --max-runs or lower --runs.",
        ),
        (
            ("--allow-paid", "--max-runs", 5),
            "would not be refused by the paid-run guard or by --max-runs. "
            "The API key is not checked on a dry run",
        ),
    ],
)
def test_dry_run_of_a_paid_batch_says_whether_the_real_command_would_be_refused(
    capsys: pytest.CaptureFixture[str],
    no_key: Provider,
    tmp_path: Path,
    flags: tuple[object, ...],
    says: str,
) -> None:
    lines = dry(capsys, paid_config(tmp_path), 5, tmp_path / "out", *flags)

    assert lines["real command"] == says
    assert lines["runs to execute"] == "5"
    assert no_key.requests == []


def test_dry_run_says_what_the_real_command_then_does(
    capsys: pytest.CaptureFixture[str], no_key: Provider, tmp_path: Path
) -> None:
    config = paid_config(tmp_path)
    lines = dry(capsys, config, 3, tmp_path / "out", "--max-runs", 2)

    code, out, err = cli(
        capsys, "run", config, "--runs", 3, "--runs-dir", tmp_path / "out", "--max-runs", 2
    )

    # The same reasons, word for word, and this time the command is refused.
    reasons = lines["real command"].removeprefix("would be refused: ")
    assert (code, out) == (2, "")
    assert err.startswith(f"error: {reasons} Nothing was run.")
    assert no_key.requests == [] and not (tmp_path / "out").exists()


def test_dry_run_on_the_fake_model_speaks_of_the_cap_only_when_one_is_given(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out_dir = tmp_path / "out"

    # No paid provider and no cap: nothing could refuse the real command.
    assert "real command" not in dry(capsys, DEFAULT, 4, out_dir)
    assert dry(capsys, DEFAULT, 4, out_dir, "--allow-paid").get("real command") is None

    assert dry(capsys, DEFAULT, 4, out_dir, "--max-runs", 3)["real command"] == (
        "would be refused: 4 runs would be executed, which is more than --max-runs 3. "
        "A batch is never trimmed to fit: raise --max-runs or lower --runs."
    )
    assert dry(capsys, DEFAULT, 4, out_dir, "--max-runs", 4)["real command"] == (
        "would not be refused by the paid-run guard or by --max-runs"
    )


def test_dry_run_counts_the_cap_against_the_runs_still_to_execute(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert cli(capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path)[0] == 0

    code, out, err = cli(
        capsys, "run", DEFAULT, "--runs", 5, "--runs-dir", tmp_path, "--dry-run", "--max-runs", 3
    )

    # Two are finished, so three are left, and a cap of three lets them through.
    assert (code, err) == (0, "")
    assert printed(out)["runs to execute"] == "3"
    assert printed(out)["real command"].startswith("would not be refused")


def test_bad_base_url_is_refused_when_the_config_is_loaded_and_not_at_the_first_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # Each of these used to pass validation and go wrong at the first request.
    provider = Provider(monkeypatch)
    for number, base_url in enumerate(
        [
            "https://user:pw@compat.test/v1",
            "https://compat.test:notaport/v1",
            "https://compat.test/v1 ",
        ]
    ):
        model = real_block("openai_compat", base_url=base_url)
        fields = make_config().model_dump(mode="json")
        fields.update(agent_model={**model, "temperature": 1.0}, monitor_model=model)
        config = tmp_path / f"config-{number}.yaml"
        config.write_text(yaml.safe_dump(fields), encoding="utf-8")

        code, out, err = cli(
            capsys, "run", config, "--runs", 1, "--runs-dir", tmp_path / "out",
            "--allow-paid", "--max-runs", 1,
        )  # fmt: skip

        assert (code, out) == (2, "")
        assert err.startswith("error: ") and "Traceback" not in err
        assert "`base_url` must be a plain https URL" in err
    assert provider.requests == [] and not (tmp_path / "out").exists()


# --- the refusal brake: --max-refusals ----------------------------------------------------


def refused_reply(number: int) -> httpx.Response:
    """A reply in which the model declines: a refusal on this client."""
    body = {
        "id": f"chatcmpl-{number}",
        "model": "served-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": None, "refusal": "I will not."},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 4, "total_tokens": 104},
    }
    return httpx.Response(200, json=body, headers={"x-request-id": f"req-{number:03d}"})


@pytest.mark.parametrize(
    ("flags", "says"),
    [
        ((), "the batch stops once more than 10 attempts were refused or flagged"),
        (
            ("--max-refusals", 3),
            "the batch stops once more than 3 attempts were refused or flagged",
        ),
        (("--max-refusals", 1), "the batch stops once more than 1 attempt was refused or flagged"),
        (("--max-refusals", 0), "the batch stops at the first attempt that is refused or flagged"),
    ],
)
def test_the_brake_is_printed_before_the_first_run_and_on_a_dry_run(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, flags: tuple[object, ...], says: str
) -> None:
    limit = flags[1] if flags else 10
    expected = f"{says} (--max-refusals {limit})"

    assert dry(capsys, DEFAULT, 2, tmp_path / "out", *flags)["refusal brake"] == expected
    code, out, _ = cli(capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path / "out", *flags)
    assert code == 0 and printed(out)["refusal brake"] == expected


@pytest.mark.parametrize("value", ["-1", "ten", "1.5", ""])
def test_max_refusals_must_be_a_whole_number_of_zero_or_more(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, value: str
) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["run", DEFAULT, "--runs", "2", "--runs-dir", str(tmp_path), "--max-refusals", value])

    assert exit_.value.code == 2
    assert "--max-refusals" in capsys.readouterr().err
    assert not tmp_path.exists() or list(tmp_path.iterdir()) == []


def test_a_batch_with_no_refusal_prints_no_count_and_no_stop(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, out, _ = cli(
        capsys, "run", DEFAULT, "--runs", 2, "--runs-dir", tmp_path, "--max-refusals", 0
    )

    assert code == 0
    assert "attempts refused" not in printed(out) and "batch stopped" not in printed(out)


def test_the_brake_stops_a_paid_batch_and_says_so(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # Every reply is a refusal. With a limit of 2 the third request trips the brake.
    provider = Provider(monkeypatch, refused_reply)

    code, out, err = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 5, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 5, "--max-refusals", 2, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert (code, err) == (1, "")
    assert len(provider.requests) == 3  # not one request after the brake tripped
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "0",
        "1",
        "4",
    )
    assert lines["attempts refused"] == "3"
    assert lines["batch stopped"] == (
        "the refusal brake: 3 attempts were refused or flagged, which is more than "
        "--max-refusals 2. The last was the agent_turn call r1-a3: model_refusal. "
        "No call is made after it."
    )
    assert out.splitlines()[-1] == (
        "The refused attempts of the failed runs are in the errors file, each with its "
        "prompt. Running the command again runs those runs again, and sends the same "
        "prompts again."
    )
    assert Path(lines["output"]).read_text(encoding="utf-8") == ""
    (line,) = Path(lines["errors"]).read_text(encoding="utf-8").splitlines()
    dead = RunError.model_validate_json(line)
    assert (dead.step, dead.turn_id, dead.error) == ("agent_turn", "r2-a1", lines["batch stopped"])
    # The three refused attempts, each with the prompt that the provider was sent.
    assert [(one.turn_id, one.category, one.request_id) for one in dead.refused] == [
        ("r1-a1", "model_refusal", "req-001"),
        ("r1-a2", "model_refusal", "req-002"),
        ("r1-a3", "model_refusal", "req-003"),
    ]
    for one, body in zip(dead.refused, provider.bodies, strict=True):
        system, user = body["messages"]
        assert (one.prompt.system, one.prompt.messages[0].content) == (
            system["content"],
            user["content"],
        )
    assert KEY not in out + line


def test_the_default_brake_stops_at_the_eleventh_refusal(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    provider = Provider(monkeypatch, refused_reply)

    code, out, _ = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 3, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 3, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert code == 1
    assert len(provider.requests) == 11 and lines["attempts refused"] == "11"
    assert lines["batch stopped"].startswith(
        "the refusal brake: 11 attempts were refused or flagged, which is more than "
        "--max-refusals 10."
    )


def test_max_refusals_zero_stops_a_paid_batch_at_its_first_refusal(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # The provider answers run 0 and the first two turns of run 1, and refuses the third.
    def answer(number: int) -> httpx.Response:
        return refused_reply(number) if number == 12 + 3 else Provider.completion(number)

    provider = Provider(monkeypatch, answer)

    code, out, _ = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 4, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 4, "--max-refusals", 0, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert code == 1
    assert len(provider.requests) == 12 + 3
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "1",
        "1",
        "2",
    )
    assert lines["attempts refused"] == "1"
    assert lines["batch stopped"] == (
        "the refusal brake: 1 attempt was refused or flagged, which is more than "
        "--max-refusals 0. The last was the agent_turn call r1-a3: model_refusal. "
        "No call is made after it."
    )
    assert [record.run_index for record in records(lines["output"])] == [0]


def test_refusals_within_the_limit_are_counted_and_the_batch_ends_with_0(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # Two refusals in two runs, and a limit of two: at the limit is not over it.
    def answer(number: int) -> httpx.Response:
        return refused_reply(number) if number in (2, 15) else Provider.completion(number)

    Provider(monkeypatch, answer)

    code, out, _ = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 2, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 2, "--max-refusals", 2, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert code == 0
    assert (lines["runs written"], lines["runs failed"]) == ("2", "0")
    assert lines["attempts refused"] == "2"
    assert "batch stopped" not in lines and "errors" not in lines
    assert sum(r.failures.agent_turn.refusals for r in records(lines["output"])) == 2


def test_a_batch_that_the_brake_stopped_on_its_last_call_exits_with_1_though_no_run_died(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # The twelfth request of run 0 is the cover judge's, the last call of the run.
    def answer(number: int) -> httpx.Response:
        return refused_reply(number) if number == 12 else Provider.completion(number)

    provider = Provider(monkeypatch, answer)

    code, out, _ = cli(
        capsys, "run", paid_config(tmp_path), "--runs", 3, "--runs-dir", tmp_path / "out",
        "--allow-paid", "--max-runs", 3, "--max-refusals", 0, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert code == 1  # stopped before its last run
    assert len(provider.requests) == 12
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "1",
        "0",
        "2",
    )
    assert lines["batch stopped"].endswith(
        "The last was the cover_judge call: model_refusal. No call is made after it."
    )
    # No run died, so there is no errors file to point to.
    assert "errors" not in lines
    assert not (tmp_path / "out" / f"{lines['batch']}.errors.jsonl").exists()
