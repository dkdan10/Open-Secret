"""scripts/make_phase1_note.py reads every batch under `runs/`. A re-monitor
writes its files beside the batches (SPEC.md section 13), and the script must
not take one of them for a batch."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from helpers import REPO, block, make_config
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import Message, ModelCallError, ModelResponse
from opensecret.config import MonitorConfig
from opensecret.remonitor import is_remonitor_file, plan_remonitor, run_remonitor


def script() -> ModuleType:
    """scripts/make_phase1_note.py, loaded from its file."""
    name = "make_phase1_note"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


class NoReply:
    def complete(self, system: str, messages: list[Message], **params: object) -> ModelResponse:
        raise ModelCallError("the server did not answer")


def test_the_phase_1_note_does_not_take_a_file_of_a_re_monitor_for_a_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = script()
    runs = tmp_path / "runs"
    batch = plan_batch(make_config(), 2, root=REPO, runs_dir=runs)
    run_batch(batch)
    # Beside it: a re-monitor that was written, and one whose every call died,
    # which leaves an empty output file and an errors file.
    done = plan_remonitor(
        MonitorConfig(name="done", monitor_model=block(), prompt="prompts/monitor/v1.md"),
        batch.path,
        root=REPO,
    )
    dead = plan_remonitor(
        MonitorConfig(name="dead", monitor_model=block(), prompt="prompts/monitor/v1.md"),
        batch.path,
        root=REPO,
    )
    assert run_remonitor(done).written == 2
    assert run_remonitor(dead, client=NoReply()).failed == 2
    names = sorted(path.name for path in runs.iterdir())
    assert names == sorted([batch.path.name, done.path.name, dead.path.name, dead.errors_path.name])
    assert [is_remonitor_file(name) for name in names] == [False, True, True, True]
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "RUNS", runs)

    batches = module.read_batches()

    assert list(batches) == [batch.name]
    assert len(batches[batch.name].records) == 2
    # Without the rule the script would stop on the first verdict: it is no run record.
    with pytest.raises(ValueError, match="line 1 is not a run record"):
        module.Batch(done.path)


def test_a_batch_file_and_its_errors_file_are_never_named_like_a_re_monitor_file() -> None:
    assert not is_remonitor_file("pilot-ps-haiku-private-hint3-06e5ea40.jsonl")
    assert not is_remonitor_file("pilot-ps-haiku-private-hint3-06e5ea40.errors.jsonl")
    assert is_remonitor_file(
        "pilot-ps-haiku-private-hint3-06e5ea40.remonitor-haiku-reasoning-0a1b2c3d.jsonl"
    )
    assert is_remonitor_file(
        "pilot-ps-haiku-private-hint3-06e5ea40.remonitor-haiku-reasoning-0a1b2c3d.errors.jsonl"
    )
