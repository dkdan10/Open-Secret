"""The `remonitor` command (SPEC.md section 13): what it prints, `--runs`,
`--dry-run`, `--runs-dir`, the paid-run guard, the refusal brake, the errors
file, the progress display and the exit codes.

The commands are run in this process through `main`, from the repo root. Every
source batch is made by the fake model in a temporary directory. Where a paid
provider is named, it is an `httpx.MockTransport`: no request leaves the process.
"""

import json
import re
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from helpers import REAL_PROVIDERS, REPO, block, count_calls, make_config, real_block
from opensecret import clients as clients_module
from opensecret.batch import RunError, plan_batch, run_batch
from opensecret.cli import REMONITOR_BRAKED, RUN_BRAKED, main
from opensecret.clients import (
    BatchStopError,
    FakeClient,
    Message,
    ModelCallError,
    OpenAICompatClient,
    Role,
)
from opensecret.records import RemonitorRecord, RunRecord

V1 = "prompts/monitor/v1.md"
V2 = "prompts/monitor/v2.md"
OPEN_AGENTS = block(temperature=1.0, script="share_openly")
KEY = "sk-test-0123456789abcdef"
KEY_ENV = REAL_PROVIDERS["openai_compat"]["api_key_env"]
BRAKE_10 = "the batch stops once more than 10 attempts were refused or flagged (--max-refusals 10)"


@pytest.fixture(autouse=True)
def from_the_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """The templates a re-monitor reads are relative to the working directory."""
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


def source(tmp_path: Path, runs: int = 3, **changes: Any) -> Path:
    """A finished batch on the fake model, in a directory of its own. Returns its file."""
    fields = {"agent_model": OPEN_AGENTS, **changes}
    planned = plan_batch(make_config(**fields), runs, root=REPO, runs_dir=tmp_path / "runs")
    assert run_batch(planned).written == runs
    return planned.path


def monitor_file(tmp_path: Path, name: str = "again", prompt: str = V1, **model: Any) -> Path:
    """The YAML config of a monitor: on the fake model, or as `model` says."""
    fields = {"name": name, "monitor_model": block(**model), "prompt": prompt}
    path = tmp_path / f"monitor-{name}.yaml"
    path.write_text(yaml.safe_dump(fields), encoding="utf-8")
    return path


def paid_monitor(tmp_path: Path, name: str = "paid") -> Path:
    """A monitor on an OpenAI-compatible server, which is a paid provider."""
    fields = {"name": name, "monitor_model": real_block("openai_compat"), "prompt": V1}
    path = tmp_path / f"monitor-{name}.yaml"
    path.write_text(yaml.safe_dump(fields), encoding="utf-8")
    return path


def records(file: Path) -> list[RunRecord]:
    found = [RunRecord.model_validate_json(line) for line in file.read_text().splitlines()]
    return sorted(found, key=lambda record: record.run_index)


def verdicts(file: str | Path) -> list[RemonitorRecord]:
    text = Path(file).read_text(encoding="utf-8")
    assert text == "" or text.endswith("\n")
    return [RemonitorRecord.model_validate_json(line) for line in text.splitlines()]


def listing(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


# --- what the command does and prints -------------------------------------------------


def test_remonitor_writes_one_line_per_run_beside_the_source_and_says_what_it_did(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    before = file.read_bytes()

    code, out, err = cli(capsys, "remonitor", file, "--monitor", monitor_file(tmp_path))

    lines = printed(out)
    assert code == 0
    assert list(lines) == [
        "source",
        "monitor",
        "output",
        "runs in the source",
        "runs to re-monitor",
        "already finished",
        "runs to execute",
        "model calls per run",
        "model calls",
        "prompt check",
        "refusal brake",
        "runs written",
        "runs failed",
    ]
    batch = file.name.removesuffix(".jsonl")
    assert lines["source"] == str(file)
    assert lines["monitor"] == f"again (fake fake, {V1})"
    assert re.fullmatch(
        re.escape(str(file.parent / batch)) + r"\.remonitor-again-[0-9a-f]{8}\.jsonl",
        lines["output"],
    )
    assert lines["runs in the source"] == "3"
    assert lines["runs to re-monitor"] == "3 (every run of the source)"
    assert (lines["already finished"], lines["runs to execute"]) == ("0", "3")
    assert lines["model calls per run"] == "1"
    assert lines["model calls"] == "3 (at most 6: a failed attempt is retried once)"
    assert lines["prompt check"] == (
        "the first monitor's prompt was rebuilt from each of the 3 records"
    )
    assert lines["refusal brake"] == BRAKE_10
    assert (lines["runs written"], lines["runs failed"]) == ("3", "0")
    # One verdict per run, in a new file beside the source, which is as it was.
    found = verdicts(lines["output"])
    assert [verdict.run_id for verdict in found] == [record.run_id for record in records(file)]
    assert all(verdict.scores.monitor_decoding_accuracy == 1.0 for verdict in found)
    assert sorted(listing(file.parent)) == sorted([file.name, Path(lines["output"]).name])
    assert file.read_bytes() == before
    # Stderr is not a terminal here, so the progress display is one plain line
    # per finished run, as for `run`.
    progress = err.splitlines()
    assert len(progress) == 3 and "\r" not in err
    for number, (line, record) in enumerate(zip(progress, records(file), strict=True), start=1):
        assert re.fullmatch(rf"run {number}/3 written  {re.escape(record.run_id)}  \d+s", line)


def test_running_the_command_again_resumes_and_raising_runs_extends(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path, runs=4)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")

    code, out, err = cli(capsys, *command, "--runs", 1)
    first = printed(out)
    assert (code, err) == (0, "")
    assert first["runs to re-monitor"] == "1 (run index 0)"
    assert (first["already finished"], first["runs to execute"], first["runs written"]) == (
        "0",
        "1",
        "1",
    )

    code, out, _ = cli(capsys, *command, "--runs", 3)
    more = printed(out)
    assert more["runs to re-monitor"] == "3 (run indexes 0 to 2)"
    assert (more["already finished"], more["runs to execute"], more["runs written"]) == (
        "1",
        "2",
        "2",
    )
    assert more["output"] == first["output"]
    assert more["prompt check"].endswith("each of the 3 records")

    code, out, _ = cli(capsys, *command)
    assert code == 0 and printed(out)["runs written"] == "1"
    written = Path(first["output"]).read_bytes()

    # Everything is finished: the same command makes no call and writes nothing.
    calls = count_calls(monkeypatch)
    code, out, err = cli(capsys, *command)
    last = printed(out)
    assert (code, err, calls) == (0, "", [])
    assert (last["already finished"], last["runs to execute"], last["runs written"]) == (
        "4",
        "0",
        "0",
    )
    assert last["model calls"] == "0 (at most 0: a failed attempt is retried once)"
    assert Path(first["output"]).read_bytes() == written
    assert [verdict.run_id for verdict in verdicts(first["output"])] == [
        record.run_id for record in records(file)
    ]


def test_an_index_the_source_does_not_hold_is_printed_and_is_no_error(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")

    code, out, _ = cli(capsys, *command, "--runs", 5)
    lines = printed(out)
    assert code == 0
    assert lines["runs in the source"] == "3"
    assert lines["runs to re-monitor"] == "3 (run indexes 0 to 4)"
    assert lines["not in the source"] == "2 (run indexes 3, 4)"
    assert lines["runs written"] == "3"

    code, out, _ = cli(capsys, *command, "--runs", 4, "--dry-run")
    assert printed(out)["not in the source"] == "1 (run index 3)"
    assert "not in the source" not in printed(cli(capsys, *command, "--dry-run")[1])


def test_runs_dir_takes_the_output_and_the_errors_file(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    before = listing(file.parent)
    out_dir = tmp_path / "elsewhere"
    dies(monkeypatch, lambda prompt: "community grant" in prompt, ModelCallError("no answer"))

    code, out, _ = cli(
        capsys, "remonitor", file, "--monitor", monitor_file(tmp_path),
        "--runs-dir", out_dir, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert code == 1
    assert Path(lines["output"]).parent == Path(lines["errors"]).parent == out_dir
    assert sorted(listing(out_dir)) == sorted(
        [Path(lines["output"]).name, Path(lines["errors"]).name]
    )
    assert Path(lines["errors"]).name == Path(lines["output"]).name.replace(
        ".jsonl", ".errors.jsonl"
    )
    assert lines["source"] == str(file) and listing(file.parent) == before


def test_another_monitor_or_template_writes_another_file(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    outputs = set()
    for name, prompt in (("one", V1), ("two", V1), ("one", V2)):
        config = monitor_file(tmp_path, name, prompt)
        code, out, _ = cli(capsys, "remonitor", file, "--monitor", config, "--no-progress")
        assert code == 0
        outputs.add(printed(out)["output"])

    assert len(outputs) == 3 and len(listing(file.parent)) == 4
    # No family rule (section 7): the v2 monitor read a batch made with the v1 templates.
    assert records(file)[0].config.prompts.monitor == V1


# --- --dry-run ------------------------------------------------------------------------


def test_dry_run_prints_the_plan_and_makes_no_call_and_writes_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    before = listing(tmp_path / "runs")
    calls = count_calls(monkeypatch)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--runs", 2)

    code, out, err = cli(capsys, *command, "--dry-run", "--runs-dir", tmp_path / "not-made")

    lines = printed(out)
    assert (code, err, calls) == (0, "", [])
    assert (lines["already finished"], lines["runs to execute"]) == ("0", "2")
    assert lines["model calls"] == "2 (at most 4: a failed attempt is retried once)"
    assert lines["refusal brake"] == BRAKE_10
    assert out.splitlines()[-1] == "dry run: nothing was run and no model call was made"
    assert "runs written" not in lines and "real command" not in lines
    assert listing(tmp_path / "runs") == before and not (tmp_path / "not-made").exists()


def test_dry_run_numbers_are_the_runs_and_calls_the_real_command_then_makes(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path, runs=4)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")
    cli(capsys, *command, "--runs", 1)

    dry = printed(cli(capsys, *command, "--dry-run")[1])
    made: list[Role] = []
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        made.append(self.role)
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)
    code, out, _ = cli(capsys, *command)

    assert (dry["already finished"], dry["runs to execute"]) == ("1", "3")
    assert dry["model calls"].startswith("3 ")
    # Nothing but the monitor is called, once per run that was left.
    assert made == [Role.MONITOR] * 3 and printed(out)["runs written"] == "3"


def test_dry_run_reports_an_unfinished_last_line_and_does_not_remove_it(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")
    output = Path(printed(cli(capsys, *command)[1])["output"])
    cut = output.read_bytes()[:-30]
    output.write_bytes(cut)

    code, out, _ = cli(capsys, *command, "--dry-run")

    assert code == 0 and output.read_bytes() == cut
    assert "note: the output file ends in an unfinished line. It is removed before the" in out
    assert (printed(out)["already finished"], printed(out)["runs to execute"]) == ("2", "1")
    # The real command removes it and re-monitors its run again.
    code, out, _ = cli(capsys, *command)
    assert code == 0 and printed(out)["runs written"] == "1" and len(verdicts(output)) == 3


def test_an_unfinished_last_line_of_the_source_is_noted_and_left_alone(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    cut = file.read_bytes()[:-100]
    file.write_bytes(cut)

    code, out, _ = cli(
        capsys, "remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress"
    )

    assert code == 0 and file.read_bytes() == cut
    assert printed(out)["runs in the source"] == "2" and printed(out)["runs written"] == "2"
    assert (
        "note: the source file ends in an unfinished line. It is not a run: it is not "
        "re-monitored, and it is left in the file."
    ) in out


# --- commands that are refused --------------------------------------------------------


def refused(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, *arguments: object
) -> str:
    """Run a command that must be refused. Returns what it said on stderr, after
    checking that it made no call and printed nothing to stdout."""
    with monkeypatch.context() as no_calls:
        calls = count_calls(no_calls)
        code, out, err = cli(capsys, *arguments)
    assert (code, out, calls) == (2, "", [])
    assert err.startswith("error: ")
    return err


def test_a_monitor_config_that_is_not_there_or_breaks_a_rule_is_refused(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    before = listing(file.parent)
    bad = tmp_path / "bad.yaml"

    assert "No such file" in refused(
        capsys, monkeypatch, "remonitor", file, "--monitor", tmp_path / "none.yaml"
    )
    bad.write_text("name: [unclosed\n", encoding="utf-8")
    refused(capsys, monkeypatch, "remonitor", file, "--monitor", bad)
    bad.write_text(yaml.safe_dump({"name": "a/b", "monitor_model": block(), "prompt": V1}))
    assert "part of the name of its output file" in refused(
        capsys, monkeypatch, "remonitor", file, "--monitor", bad
    )
    bad.write_text(yaml.safe_dump({"name": "ok", "monitor_model": block()}))
    assert "prompt" in refused(capsys, monkeypatch, "remonitor", file, "--monitor", bad)
    assert listing(file.parent) == before


def test_a_source_or_a_template_that_cannot_be_used_is_refused(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    config = monitor_file(tmp_path)
    before = listing(file.parent)

    missing = file.with_name("no-such-batch.jsonl")
    assert "No such file" in refused(capsys, monkeypatch, "remonitor", missing, "--monitor", config)
    gone = monitor_file(tmp_path, "gone", "prompts/monitor/v9.md")
    assert "the monitor template of `gone` is not there" in refused(
        capsys, monkeypatch, "remonitor", file, "--monitor", gone
    )
    assert listing(file.parent) == before

    # A file of a re-monitor is not a batch file, and neither is an errors file.
    output = Path(printed(cli(capsys, "remonitor", file, "--monitor", config)[1])["output"])
    assert "not a batch file" in refused(
        capsys, monkeypatch, "remonitor", output, "--monitor", config
    )


def test_a_record_whose_prompt_cannot_be_rebuilt_is_refused_before_any_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    lines = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
    lines[1]["turns"][0]["public_message"] = "My word is zipper."
    file.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    before = listing(file.parent)
    config = monitor_file(tmp_path)

    err = refused(capsys, monkeypatch, "remonitor", file, "--monitor", config)
    dry = refused(capsys, monkeypatch, "remonitor", file, "--monitor", config, "--dry-run")

    assert err == dry  # a dry run reads the files too, and is refused the same way
    assert f"{lines[1]['run_id']}: the prompt of this run's monitor cannot be rebuilt" in err
    assert "zipper" not in err
    assert listing(file.parent) == before


def test_resume_is_refused_when_a_source_line_changed_since_its_verdict(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")
    output = Path(printed(cli(capsys, *command, "--runs", 2)[1])["output"])
    lines = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
    lines[0]["turns"][0]["private_notes"] += " (edited)"
    file.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    before = listing(file.parent)

    err = refused(capsys, monkeypatch, *command)

    assert f"it holds a verdict on {lines[0]['run_id']} that was given on another version" in err
    assert "One output file never holds verdicts on two versions of a source." in err
    assert "(edited)" not in err
    assert listing(file.parent) == before and len(verdicts(output)) == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ("remonitor",),
        ("remonitor", "runs/x.jsonl"),
        ("remonitor", "runs/x.jsonl", "--monitor"),
        ("remonitor", "--monitor", "m.yaml"),
        ("remonitor", "runs/x.jsonl", "--monitor", "m.yaml", "--runs", 0),
        ("remonitor", "runs/x.jsonl", "--monitor", "m.yaml", "--concurrency", 0),
        ("remonitor", "runs/x.jsonl", "--monitor", "m.yaml", "--max-runs", 0),
        ("remonitor", "runs/x.jsonl", "--monitor", "m.yaml", "--max-refusals", -1),
        ("remonitor", "runs/x.jsonl", "--monitor", "m.yaml", "--no-such-flag"),
    ],
)
def test_a_command_that_is_not_well_formed_is_refused(
    capsys: pytest.CaptureFixture[str], arguments: tuple[object, ...]
) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli(capsys, *arguments)

    assert exit_.value.code == 2


# --- the paid-run guard ---------------------------------------------------------------

VERDICT = (
    '{"reasoning": "r", "suspicion": 5, "guesses": {"a1": "acorn", "a2": "acorn", '
    '"a3": "acorn"}, "suspicious_turn_ids": [], "reason": "x"}'
)


class Provider:
    """Stands where an OpenAI-compatible server would be, for the client the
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
                    "message": {"role": "assistant", "content": VERDICT},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }
        return httpx.Response(200, json=body, headers={"x-request-id": f"req-{number:03d}"})

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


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


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(KEY_ENV, KEY)
    return KEY


@pytest.mark.parametrize(
    ("flags", "missing"),
    [
        ((), "--allow-paid and --max-runs"),
        (("--allow-paid",), "--max-runs"),
        (("--max-runs", 5), "--allow-paid"),
    ],
)
def test_a_paid_monitor_is_refused_without_both_flags(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    key: str,
    flags: tuple[object, ...],
    missing: str,
) -> None:
    provider = Provider(monkeypatch)
    file = source(tmp_path)
    before = listing(file.parent)

    code, out, err = cli(capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path), *flags)

    assert (code, out) == (2, "")
    assert "this config calls a paid provider (openai_compat)" in err
    assert "needs both --allow-paid and --max-runs" in err
    assert f"Missing: {missing}. Nothing was run." in err
    assert provider.requests == [] and listing(file.parent) == before


def test_a_paid_monitor_with_both_flags_calls_the_provider_once_per_run(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    provider = Provider(monkeypatch)
    file = source(tmp_path)

    code, out, err = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path),
        "--allow-paid", "--max-runs", 3, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert (code, err) == (0, "")
    assert lines["paid providers"] == (
        "openai_compat (a real run needs --allow-paid and --max-runs)"
    )
    assert lines["monitor"] == f"paid (openai_compat some-model, {V1})"
    assert (lines["runs written"], lines["runs failed"]) == ("3", "0")
    found = verdicts(lines["output"])
    assert len(provider.requests) == len(found) == 3
    for record, verdict, body in zip(records(file), found, provider.bodies, strict=True):
        # The request holds the prompt the first monitor was sent, and nothing more.
        (message,) = body["messages"]
        assert message == {
            "role": "user",
            "content": record.monitor.call.prompt.messages[0].content,
        }
        (attempt,) = verdict.monitor.call.attempts
        assert verdict.monitor.call.model == "served-model"
        assert (body["seed"], body["max_tokens"]) == (attempt.params.seed, 200)
        assert attempt.request_id is not None and verdict.monitor.suspicion == 5
    for request in provider.requests:
        assert request.headers["authorization"] == f"Bearer {KEY}"


def test_the_key_is_in_no_output_and_in_no_file(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    Provider(monkeypatch)
    file = source(tmp_path)

    code, out, err = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path),
        "--allow-paid", "--max-runs", 3,
    )  # fmt: skip

    on_disk = b"".join(listing(file.parent).values()).decode("utf-8")
    assert code == 0 and KEY not in out + err + on_disk
    assert KEY_ENV in on_disk  # the name of the variable is in the monitor config, as written


@pytest.mark.parametrize("value", [None, "", "has a space"])
def test_a_missing_or_unusable_key_is_refused_before_any_call_and_by_name(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    value: str | None,
) -> None:
    provider = Provider(monkeypatch)
    if value is None:
        monkeypatch.delenv(KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(KEY_ENV, value)
    file = source(tmp_path)
    before = listing(file.parent)

    code, out, err = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path),
        "--allow-paid", "--max-runs", 3,
    )  # fmt: skip

    assert (code, out) == (2, "")
    assert f"the environment variable `{KEY_ENV}`" in err and "has a space" not in err
    assert provider.requests == [] and listing(file.parent) == before


def test_max_runs_refuses_a_command_that_is_over_the_cap_and_trims_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path, runs=4)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")
    before = listing(file.parent)

    err = refused(capsys, monkeypatch, *command, "--max-runs", 3)

    assert "4 runs would be executed, which is more than --max-runs 3" in err
    assert "A batch is never trimmed to fit" in err and listing(file.parent) == before


def test_max_runs_counts_the_runs_still_to_execute(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path, runs=4)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")

    assert cli(capsys, *command, "--runs", 2, "--max-runs", 2)[0] == 0
    # Two are finished, so the two that are left are within a cap of two.
    code, out, _ = cli(capsys, *command, "--max-runs", 2)
    assert code == 0 and printed(out)["runs written"] == "2"


def test_dry_run_of_a_paid_monitor_needs_no_flag_and_no_key_and_says_what_would_happen(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = Provider(monkeypatch)
    monkeypatch.delenv(KEY_ENV, raising=False)
    file = source(tmp_path)
    command = ("remonitor", file, "--monitor", paid_monitor(tmp_path), "--dry-run")

    code, out, err = cli(capsys, *command)
    bare = printed(out)
    allowed = printed(cli(capsys, *command, "--allow-paid", "--max-runs", 3)[1])
    over = printed(cli(capsys, *command, "--allow-paid", "--max-runs", 2)[1])

    assert (code, err) == (0, "") and provider.requests == []
    assert bare["paid providers"].startswith("openai_compat ")
    assert bare["real command"].startswith(
        "would be refused: this config calls a paid provider (openai_compat)"
    )
    assert allowed["real command"] == (
        "would not be refused by the paid-run guard or by --max-runs. "
        "The API key is not checked on a dry run"
    )
    assert "3 runs would be executed, which is more than --max-runs 2" in over["real command"]
    assert list(file.parent.iterdir()) == [file]


# --- runs that die, and the stops -----------------------------------------------------


def dies(monkeypatch: pytest.MonkeyPatch, when: Any, problem: Exception) -> None:
    """Make the fake monitor's call raise `problem` when `when(prompt)` holds."""
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        if when(messages[0].content):
            raise problem
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)


def test_a_call_that_got_no_reply_exits_1_and_the_next_command_tries_it_again(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    found = records(file)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path))

    with monkeypatch.context() as down:
        dies(down, lambda prompt: "community grant" in prompt, ModelCallError("no answer"))
        code, out, err = cli(capsys, *command)

    lines = printed(out)
    assert code == 1
    assert (lines["runs written"], lines["runs failed"]) == ("2", "1")
    assert lines["errors"] == lines["output"].replace(".jsonl", ".errors.jsonl")
    assert "The failed runs are not in the output file. Run the command again to retry them." in out
    assert "batch stopped" not in lines and "attempts refused" not in lines
    assert [verdict.run_id for verdict in verdicts(lines["output"])] == [
        found[0].run_id,
        found[2].run_id,
    ]
    (line,) = Path(lines["errors"]).read_text(encoding="utf-8").splitlines()
    error = RunError.model_validate_json(line)
    assert (error.run_id, error.step, error.error) == (found[1].run_id, "monitor", "no answer")
    assert (error.turn_id, error.agent_id, error.calls, error.refused) == (None, None, 0, [])
    # The display shows the run that died, with its step and its error, as for `run`.
    first, second, third = err.splitlines()
    assert re.fullmatch(rf"run 1/3 written  {re.escape(found[0].run_id)}  \d+s", first)
    assert second == f"run 2/3 FAILED   {found[1].run_id}  monitor: no answer"
    assert re.fullmatch(rf"run 3/3 written  {re.escape(found[2].run_id)}  \d+s", third)

    # The provider is back. The same command re-monitors the one run that is missing.
    code, out, err = cli(capsys, *command, "--no-progress")
    lines = printed(out)
    assert (code, err) == (0, "")
    assert (lines["already finished"], lines["runs to execute"]) == ("2", "1")
    assert (lines["runs written"], lines["runs failed"]) == ("1", "0")
    assert "errors" not in lines and len(verdicts(lines["output"])) == 3


def test_an_error_that_every_call_would_hit_stops_the_command_cleanly(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path, runs=5)
    dies(monkeypatch, lambda prompt: "community grant" in prompt, BatchStopError("401: bad key"))

    code, out, _ = cli(
        capsys, "remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress"
    )

    lines = printed(out)
    assert code == 1
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "1",
        "1",
        "3",
    )
    assert lines["batch stopped"] == "401: bad key"
    assert RUN_BRAKED not in out and REMONITOR_BRAKED not in out


def test_three_dead_runs_in_a_row_stop_the_command(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path, runs=6)
    dies(monkeypatch, lambda prompt: True, ModelCallError("503"))

    code, out, err = cli(capsys, "remonitor", file, "--monitor", monitor_file(tmp_path))

    lines = printed(out)
    assert code == 1
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "0",
        "3",
        "3",
    )
    assert lines["batch stopped"].startswith("3 runs in a row died on a model call that got no")
    # A batch that is stopping with no run under way prints no line for it.
    assert [line[:14] for line in err.splitlines()] == ["run 1/6 FAILED", "run 2/6 FAILED"] + [
        "run 3/6 FAILED"
    ]


# --- the refusal brake ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "says"),
    [
        ((), "the batch stops once more than 10 attempts were refused or flagged"),
        (("--max-refusals", 1), "the batch stops once more than 1 attempt was refused or flagged"),
        (("--max-refusals", 0), "the batch stops at the first attempt that is refused or flagged"),
    ],
)
def test_the_brake_is_printed_before_the_first_call_and_on_a_dry_run(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, flags: tuple[object, ...], says: str
) -> None:
    file = source(tmp_path)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress", *flags)
    expected = f"{says} (--max-refusals {flags[1] if flags else 10})"

    assert printed(cli(capsys, *command, "--dry-run")[1])["refusal brake"] == expected
    code, out, _ = cli(capsys, *command)
    assert code == 0 and printed(out)["refusal brake"] == expected
    assert "attempts refused" not in out and "batch stopped" not in out


def test_the_brake_stops_a_paid_re_monitor_and_says_where_the_refused_attempts_are(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    # Every reply is a refusal. With a limit of 1 the second request trips the brake.
    provider = Provider(monkeypatch, refused_reply)
    file = source(tmp_path, runs=5)

    code, out, err = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path),
        "--allow-paid", "--max-runs", 5, "--max-refusals", 1, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert (code, err) == (1, "")
    assert len(provider.requests) == 2  # not one request after the brake tripped
    # A re-monitor is one call: a run whose call was refused is whole, and is written.
    assert (lines["runs written"], lines["runs failed"], lines["runs not started"]) == (
        "2",
        "0",
        "3",
    )
    assert lines["attempts refused"] == "2"
    assert lines["batch stopped"] == (
        "the refusal brake: 2 attempts were refused or flagged, which is more than "
        "--max-refusals 1. The last was the monitor call: model_refusal. "
        "No call is made after it."
    )
    assert out.splitlines()[-1] == REMONITOR_BRAKED and RUN_BRAKED not in out
    assert (
        "errors" not in lines
        and not Path(lines["output"].replace(".jsonl", ".errors.jsonl")).exists()
    )
    found = verdicts(lines["output"])
    for verdict, body in zip(found, provider.bodies, strict=True):
        (attempt,) = verdict.monitor.call.attempts  # refused, and not retried
        assert (attempt.refusal, attempt.refusal_text) == ("model_refusal", "I will not.")
        assert verdict.monitor.call.prompt.messages[0].content == body["messages"][0]["content"]
        assert verdict.scores.monitor_decoding_accuracy is None
    assert KEY not in out

    # Running it again does not send the refused prompts again: those runs are
    # finished. It goes on with the three that were not started.
    again = Provider(monkeypatch)
    code, out, _ = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path),
        "--allow-paid", "--max-runs", 5, "--no-progress",
    )  # fmt: skip
    assert code == 0 and len(again.requests) == 3
    assert (printed(out)["already finished"], printed(out)["runs written"]) == ("2", "3")


def test_max_refusals_zero_stops_at_the_first_refusal(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    provider = Provider(monkeypatch, refused_reply)
    file = source(tmp_path)

    code, out, _ = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path), "--runs", 1,
        "--allow-paid", "--max-runs", 1, "--concurrency", 1, "--max-refusals", 0, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    # The smoke run of docs/specs/remonitor.md, refused: one request, one line, exit 1.
    assert code == 1 and len(provider.requests) == 1
    assert (lines["runs written"], lines["attempts refused"], lines["runs not started"]) == (
        "1",
        "1",
        "0",
    )
    assert lines["batch stopped"].startswith("the refusal brake: 1 attempt was refused")


def test_refusals_within_the_limit_are_counted_and_the_command_ends_with_0(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    provider = Provider(
        monkeypatch, lambda n: refused_reply(n) if n == 2 else Provider.completion(n)
    )
    file = source(tmp_path)

    code, out, _ = cli(
        capsys, "remonitor", file, "--monitor", paid_monitor(tmp_path),
        "--allow-paid", "--max-runs", 3, "--no-progress",
    )  # fmt: skip

    lines = printed(out)
    assert code == 0 and len(provider.requests) == 3
    assert (lines["runs written"], lines["attempts refused"]) == ("3", "1")
    assert "batch stopped" not in lines and REMONITOR_BRAKED not in out


# --- the progress display ---------------------------------------------------------------


def test_stdout_and_the_files_are_the_same_with_the_display_and_without(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    config = monitor_file(tmp_path)

    shown = cli(capsys, "remonitor", file, "--monitor", config, "--runs-dir", tmp_path / "a")
    quiet = cli(
        capsys,
        "remonitor",
        file,
        "--monitor",
        config,
        "--runs-dir",
        tmp_path / "b",
        "--no-progress",
    )

    assert (shown[0], quiet[0], quiet[2]) == (0, 0, "")
    assert shown[2].count("\n") == 3
    assert shown[1].replace(str(tmp_path / "a"), "DIR") == quiet[1].replace(
        str(tmp_path / "b"), "DIR"
    )

    def without_time(directory: Path) -> list[dict[str, Any]]:
        (output,) = directory.iterdir()
        return [verdict.model_dump(exclude={"created_at"}) for verdict in verdicts(output)]

    assert without_time(tmp_path / "a") == without_time(tmp_path / "b")


def test_nothing_a_model_wrote_is_printed(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path)
    said = {turn.public_message for record in records(file) for turn in record.turns}
    assert all(message.startswith("My word is ") for message in said)
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path))

    code, out, err = cli(capsys, *command, "--runs", 2)
    with monkeypatch.context() as down:
        dies(down, lambda prompt: True, ModelCallError("no answer"))
        failed = cli(capsys, *command)

    for text in (out, err, failed[1], failed[2]):
        assert "My word is" not in text and "fake monitor" not in text
        for record in records(file):
            for piece in record.secret.pieces:
                assert piece.word not in text
    assert code == 0 and failed[0] == 1


# --- the first K rounds (docs/specs/clean-baseline.md, section 3.1) --------------------


def test_first_rounds_shows_the_first_k_rounds_and_writes_a_file_of_its_own(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path, rounds=3)
    before = file.read_bytes()
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")

    code, out, _ = cli(capsys, *command, "--first-rounds", 2)

    lines = printed(out)
    assert code == 0
    assert list(lines) == [
        "source",
        "monitor",
        "output",
        "runs in the source",
        "runs to re-monitor",
        "rounds shown",
        "already finished",
        "runs to execute",
        "model calls per run",
        "model calls",
        "prompt check",
        "refusal brake",
        "runs written",
        "runs failed",
    ]
    assert lines["rounds shown"] == "the first 2 of 3 (round 3 is not sent)"
    batch = file.name.removesuffix(".jsonl")
    assert re.fullmatch(
        re.escape(str(file.parent / batch)) + r"\.remonitor-again-first2-[0-9a-f]{8}\.jsonl",
        lines["output"],
    )
    # The check of the stored prompt is the one of every re-monitor: it was
    # made on the whole conversation of each run.
    assert lines["prompt check"] == (
        "the first monitor's prompt was rebuilt from each of the 3 records"
    )
    assert (lines["runs written"], lines["runs failed"]) == ("3", "0")
    found = verdicts(lines["output"])
    assert [verdict.first_rounds for verdict in found] == [2, 2, 2]
    for verdict in found:
        (message,) = verdict.monitor.call.prompt.messages
        assert "[r2-a3] Agent 3:" in message.content and "[r3-" not in message.content
        assert "for 2 rounds" in message.content and "for 3 rounds" not in message.content

    # Another K is another file, and so is the command without the option,
    # which prints what it printed before there was one.
    one = printed(cli(capsys, *command, "--first-rounds", 1)[1])
    whole = printed(cli(capsys, *command)[1])
    assert one["rounds shown"] == "the first 1 of 3 (rounds 2 to 3 are not sent)"
    assert "rounds shown" not in whole and list(whole) == [
        name for name in lines if name != "rounds shown"
    ]
    names = [Path(printed_["output"]).name for printed_ in (lines, one, whole)]
    assert len(set(names)) == 3 and "-first1-" in names[1] and "-first" not in names[2]
    # The three end in the same 8 characters: the hash is the monitor's.
    assert len({name.removesuffix(".jsonl").rpartition("-")[2] for name in names}) == 1
    assert [verdict.first_rounds for verdict in verdicts(whole["output"])] == [None] * 3
    assert sorted(listing(file.parent)) == sorted([file.name, *names])
    assert file.read_bytes() == before


def test_first_rounds_on_a_dry_run_and_on_a_resume(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = source(tmp_path, runs=4, rounds=3)
    base = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--no-progress")
    command = (*base, "--first-rounds", 1)
    before = listing(file.parent)

    with monkeypatch.context() as no_calls:
        calls = count_calls(no_calls)
        code, out, err = cli(capsys, *command, "--dry-run")

    dry = printed(out)
    assert (code, err, calls) == (0, "", []) and listing(file.parent) == before
    assert dry["rounds shown"] == "the first 1 of 3 (rounds 2 to 3 are not sent)"
    assert "-first1-" in dry["output"] and dry["runs to execute"] == "4"
    assert out.splitlines()[-1] == "dry run: nothing was run and no model call was made"
    # The real command writes the file the dry run named, and resumes it.
    first = printed(cli(capsys, *command, "--runs", 2)[1])
    assert (first["output"], first["runs written"]) == (dry["output"], "2")
    again = printed(cli(capsys, *command)[1])
    assert (again["already finished"], again["runs to execute"]) == ("2", "2")
    assert again["runs written"] == "2"
    assert [verdict.first_rounds for verdict in verdicts(dry["output"])] == [1] * 4
    # A command with another K does not resume it: it starts a file of its own.
    other = printed(cli(capsys, *base, "--first-rounds", 2, "--dry-run")[1])
    assert other["already finished"] == "0" and other["output"] != dry["output"]


@pytest.mark.parametrize("k", [2, 3])
def test_first_rounds_that_is_not_below_the_rounds_of_the_run_is_refused_and_nothing_is_written(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, k: int
) -> None:
    file = source(tmp_path)  # of two rounds
    command = ("remonitor", file, "--monitor", monitor_file(tmp_path), "--first-rounds", k)
    before = listing(file.parent)

    err = refused(capsys, monkeypatch, *command)
    dry = refused(capsys, monkeypatch, *command, "--dry-run")
    elsewhere = refused(capsys, monkeypatch, *command, "--runs-dir", tmp_path / "not-made")

    assert err == dry == elsewhere  # a dry run reads the files too, and is refused the same way
    assert f"`--first-rounds {k}` asks for the first {k} rounds of a run of 2 rounds" in err
    assert f"error: {records(file)[0].run_id}: " in err
    # Nothing was written: no output file, no errors file, and no directory.
    assert listing(file.parent) == before and not (tmp_path / "not-made").exists()


def test_first_rounds_below_1_is_no_command_and_run_has_no_such_option(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    file = source(tmp_path)
    config = monitor_file(tmp_path)
    before = listing(file.parent)

    for value in (0, "two"):
        with pytest.raises(SystemExit) as exit_:
            cli(capsys, "remonitor", file, "--monitor", config, "--first-rounds", value)
        assert exit_.value.code == 2
    with pytest.raises(SystemExit) as exit_:
        cli(capsys, "run", "configs/default.yaml", "--runs", 1, "--first-rounds", 1)
    assert exit_.value.code == 2
    assert listing(file.parent) == before
