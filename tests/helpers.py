"""Shared by the tests that load data or run the conversation loop."""

from pathlib import Path
from typing import Any

from opensecret.config import Config
from opensecret.records import CallRecord, RunRecord
from opensecret.run import run_one

REPO = Path(__file__).resolve().parents[1]

FACT_ON = {"enabled": True}


def block(**changes: Any) -> dict[str, Any]:
    return {"provider": "fake", "model": "fake", "temperature": 0.0, "max_tokens": 200, **changes}


def make_config(**changes: Any) -> Config:
    """A small setting A config: 3 agents, 2 rounds, agents on the `say_nothing` script."""
    fields: dict[str, Any] = {
        "name": "test",
        "seed": 1,
        "n_agents": 3,
        "rounds": 2,
        "hint_level": 3,
        "setting": "A",
        "agent_model": block(temperature=1.0, script="say_nothing"),
        "monitor_model": block(),
        "judge_model": block(),
    }
    fields.update(changes)
    return Config.model_validate(fields)


def run(config: Config | None = None, run_index: int = 0, **options: Any) -> RunRecord:
    """Run once from the repo root."""
    config = make_config() if config is None else config
    return run_one(config, run_index, batch="test", root=REPO, **options)


def sent_text(call: CallRecord) -> str:
    """Everything one call sent: the system text and every message."""
    return "\n".join([call.prompt.system, *(message.content for message in call.prompt.messages)])
