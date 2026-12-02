"""scripts/make_phase1_note.py reads every batch under `runs/`. A re-monitor
writes its files beside the batches (SPEC.md section 13), and the script must
not take one of them for a batch.

It also reads every config under `configs/` as a run config. The configs of
the monitors of a re-monitor are under `configs/monitors/`, and the script must
not take one of them for a run config."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import ValidationError

from helpers import REPO, block, make_config
from opensecret.batch import batch_name, plan_batch, run_batch
from opensecret.clients import Message, ModelCallError, ModelResponse
from opensecret.config import MonitorConfig, load_config, load_monitor_config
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


# --- the monitor configs under configs/monitors/ -------------------------------------------


def test_the_phase_1_note_does_not_take_a_monitor_config_for_a_run_config() -> None:
    module = script()
    assert module.ROOT == REPO and module.MONITOR_CONFIGS == "configs/monitors"
    monitors = sorted((REPO / "configs/monitors").glob("*.yaml"))
    assert len(monitors) == 4
    read = module.run_config_paths()

    for path in monitors:
        # It is a monitor config, and read as a run config it is refused. So
        # without the rule the script would stop on it.
        assert load_monitor_config(path).prompt.startswith("prompts/monitor/")
        with pytest.raises(ValidationError):
            load_config(path)
        assert path not in read
    # Every other config is still read, the ones in a directory of their own too.
    every = sorted((REPO / "configs").rglob("*.yaml"))
    assert read == [path for path in every if path not in monitors]
    assert REPO / "configs/default.yaml" in read
    assert REPO / "configs/real/sanity_hint4_gemma.yaml" in read
    # And each of them is a run config, so the script finds a batch's config.
    for path in read:
        load_config(path)
    default = load_config(REPO / "configs/default.yaml")
    name = batch_name(default, REPO)
    assert module.configs_of([name]) == {name: default}


def test_the_rule_is_the_directory_and_not_the_names_of_the_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = script()
    kept = ["configs/a.yaml", "configs/real/b.yaml", "configs/monitors.yaml"]
    left_out = ["configs/monitors/c.yaml", "configs/monitors/deeper/d.yaml"]
    for name in [*kept, *left_out, "configs/monitors/notes.txt"]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "ROOT", tmp_path)

    assert module.run_config_paths() == sorted(tmp_path / name for name in kept)


# --- files of a re-monitor of the first rounds (docs/specs/clean-baseline.md, section 3.1) --


def test_the_phase_1_note_reads_the_same_batches_with_files_of_the_first_rounds_beside_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = script()
    runs = tmp_path / "runs"
    batch = plan_batch(make_config(rounds=3), 2, root=REPO, runs_dir=runs)
    run_batch(batch)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "RUNS", runs)
    before = module.read_batches()

    # Beside it: the first round and the first two, and a re-monitor of the
    # first two whose every call died, which leaves an errors file.
    config = MonitorConfig(name="done", monitor_model=block(), prompt="prompts/monitor/v1.md")
    lost = MonitorConfig(name="dead", monitor_model=block(), prompt="prompts/monitor/v1.md")
    written = []
    for k in (1, 2):
        done = plan_remonitor(config, batch.path, root=REPO, first_rounds=k)
        assert run_remonitor(done).written == 2
        written.append(done.path.name)
    dead = plan_remonitor(lost, batch.path, root=REPO, first_rounds=2)
    assert run_remonitor(dead, client=NoReply()).failed == 2
    written += [dead.path.name, dead.errors_path.name]
    names = sorted(path.name for path in runs.iterdir())
    assert names == sorted([batch.path.name, *written])
    assert all("-first" in name and is_remonitor_file(name) for name in written)

    after = module.read_batches()

    # The script lists `runs/` in this one place. It finds the same batch, with
    # the same runs, the same summary and no dead run.
    assert list(after) == list(before) == [batch.name]
    assert after[batch.name].records == before[batch.name].records
    assert after[batch.name].summary == before[batch.name].summary
    assert after[batch.name].errors == before[batch.name].errors == []


def test_the_files_of_the_first_rounds_are_named_like_files_of_a_re_monitor() -> None:
    batch = "pilot-ps-luna56-private-clean-4bfdbcf2"
    assert is_remonitor_file(f"{batch}.remonitor-luna56-reasoning-first2-a6b45057.jsonl")
    assert is_remonitor_file(f"{batch}.remonitor-luna56-reasoning-first2-a6b45057.errors.jsonl")
