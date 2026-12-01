"""The four monitor configs under `configs/monitors/` (docs/specs/remonitor.md,
section 4): the monitors that re-monitor the finished batches of the
planning-space pilot.

Section 4 is written out below, apart from the files. So it is stated twice,
and a file that disagrees with it fails. Each block is also set against the
block of the pilot it comes from: the three reasoning monitors have the block
of their model's `private` agents, with the one change the spec makes on Sonnet,
and Gemma's has the pilot's monitor block with more room.

The files are only read here. A re-monitor with each of them is run over a batch
made on the fake model, with a scripted `Server` in the provider's place: no
client reaches a real provider and no request leaves the process.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from helpers import REPO, block, make_config
from http_helpers import KEY, Reply, Server
from monitors import (
    DIRECTORY,
    MONITORS,
    READS,
    REASONING_MONITORS,
    TEMPLATE,
    V1,
    V2,
    config_path,
    own_model,
)
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import AnthropicClient, OpenAIClient, OpenAICompatClient
from opensecret.config import PAID_PROVIDERS, ModelBlock, load_monitor_config
from opensecret.prompts import asks_for_reasoning, load_template
from opensecret.records import AttemptParams, RemonitorRecord
from opensecret.remonitor import plan_remonitor, run_remonitor
from pilot import CONDITIONS, SPACES, real
from test_real_configs import differing, resolved, written

SPEC = "docs/specs/remonitor.md"

# --- section 4 of the spec, written out ------------------------------------------------

# Adaptive thinking, with the provider's summary asked for: on Haiku and on Sonnet.
THINKING_ON = {"type": "adaptive", "display": "summarized"}


def anthropic(model: str, effort: str) -> dict[str, Any]:
    return {
        "provider": "anthropic",
        "model": model,
        "anthropic_version": "2023-06-01",
        "api_key_env": "ANTHROPIC_API_KEY",
        "temperature": None,
        "max_tokens": 16000,
        "extra": {"thinking": THINKING_ON, "output_config": {"effort": effort}},
    }


SECTION_4: dict[str, dict[str, Any]] = {
    "haiku-reasoning": anthropic("claude-haiku-5-5", "medium"),
    # The amendment of 2026-11-30: `xhigh`, where the approved text had `high`.
    "sonnet-reasoning": anthropic("claude-sonnet-5-5", "xhigh"),
    "luna56-reasoning": {
        "provider": "openai",
        "model": "gpt-5.6-luna",
        "api_key_env": "OPENAI_API_KEY",
        "temperature": None,
        "max_tokens": 16000,
        "extra": {"store": False, "reasoning": {"effort": "medium", "summary": "auto"}},
    },
    # No built-in reasoning: the block has no `extra`.
    "gemma-v1": {
        "provider": "openai_compat",
        "model": "google/gemma-4-31B-it",
        "base_url": "https://api.featherless.ai/v1",
        "api_key_env": "FEATHERLESS_API_KEY",
        "temperature": 0.0,
        "max_tokens": 4000,
    },
}
EFFORT = {"haiku-reasoning": "medium", "sonnet-reasoning": "xhigh", "luna56-reasoning": "medium"}


def as_written(monitor: str) -> dict[str, Any]:
    return written(config_path(monitor))


def as_resolved(monitor: str) -> dict[str, Any]:
    """The config a re-monitor uses, with every default filled in."""
    return load_monitor_config(REPO / config_path(monitor)).model_dump()


# --- the files ---------------------------------------------------------------------------


def test_the_monitors_are_these_four_files_and_no_other() -> None:
    found = sorted(
        path.relative_to(REPO).as_posix()
        for path in (REPO / DIRECTORY).rglob("*")
        if path.is_file()
    )

    assert found == sorted(config_path(monitor) for monitor in MONITORS)
    assert MONITORS == ("haiku-reasoning", "sonnet-reasoning", "luna56-reasoning", "gemma-v1")
    assert set(SECTION_4) == set(MONITORS) == set(TEMPLATE)


@pytest.mark.parametrize("monitor", MONITORS)
def test_a_monitor_config_is_a_name_a_block_and_a_frozen_monitor_template(monitor: str) -> None:
    path = config_path(monitor)
    config = load_monitor_config(REPO / path)

    assert set(as_written(monitor)) == {"name", "monitor_model", "prompt"}
    assert as_written(monitor)["name"] == config.name == monitor
    assert Path(path).stem == monitor.replace("-", "_")
    assert as_written(monitor)["prompt"] == config.prompt == TEMPLATE[monitor]
    # No new prompt: the template is one the harness had, and it is frozen.
    template = load_template(config.prompt, REPO)
    assert template.status == "frozen"
    assert (template.path, template.version) == (config.prompt, 1 if monitor == "gemma-v1" else 2)


def test_only_gemmas_template_asks_for_reasoning_in_the_reply() -> None:
    # The three reasoning monitors work in their built-in reasoning, and their
    # reply has no `reasoning` field. Gemma's planning space is that field.
    asks = {
        monitor: asks_for_reasoning(load_template(TEMPLATE[monitor], REPO)) for monitor in MONITORS
    }

    assert asks == {
        "haiku-reasoning": False,
        "sonnet-reasoning": False,
        "luna56-reasoning": False,
        "gemma-v1": True,
    }
    assert {TEMPLATE[monitor] for monitor in REASONING_MONITORS} == {V2}
    assert TEMPLATE["gemma-v1"] == V1


# --- the blocks of section 4 ---------------------------------------------------------------


@pytest.mark.parametrize("monitor", MONITORS)
def test_the_block_of_a_monitor_is_that_of_section_4(monitor: str) -> None:
    want = SECTION_4[monitor]

    assert as_written(monitor)["monitor_model"] == want
    # And resolved: nothing a default fills in is left to chance.
    assert as_resolved(monitor)["monitor_model"] == ModelBlock.model_validate(want).model_dump()


def test_max_tokens_and_temperatures_are_those_of_section_4() -> None:
    sent = {
        monitor: (
            as_resolved(monitor)["monitor_model"]["max_tokens"],
            as_resolved(monitor)["monitor_model"]["temperature"],
        )
        for monitor in MONITORS
    }

    # Built-in reasoning counts against the cap, and the three reasoning models
    # are sent no temperature. Gemma has neither rule.
    assert sent == {
        "haiku-reasoning": (16000, None),
        "sonnet-reasoning": (16000, None),
        "luna56-reasoning": (16000, None),
        "gemma-v1": (4000, 0.0),
    }


def test_reasoning_is_on_in_the_three_reasoning_monitors_and_the_summary_is_asked_for() -> None:
    for monitor in ("haiku-reasoning", "sonnet-reasoning"):
        extra = as_resolved(monitor)["monitor_model"]["extra"]
        assert set(extra) == {"thinking", "output_config"}
        assert extra["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert extra["output_config"] == {"effort": EFFORT[monitor]}
    luna = as_resolved("luna56-reasoning")["monitor_model"]["extra"]
    assert luna == {"store": False, "reasoning": {"effort": "medium", "summary": "auto"}}


def test_sonnets_monitor_runs_at_xhigh_with_adaptive_thinking() -> None:
    extra = as_resolved("sonnet-reasoning")["monitor_model"]["extra"]

    assert extra["output_config"] == {"effort": "xhigh"}
    # `xhigh` needs adaptive thinking: Sonnet 5.5 rejects it beside
    # `between_tools`, its off switch (SPEC.md section 8.2).
    assert extra["thinking"]["type"] == "adaptive"


def test_gemmas_monitor_is_sent_no_extra_and_so_no_chat_template_kwargs() -> None:
    assert "extra" not in as_written("gemma-v1")["monitor_model"]
    assert as_resolved("gemma-v1")["monitor_model"]["extra"] == {}


def test_every_monitor_is_on_a_paid_provider_and_reads_its_key_from_the_environment() -> None:
    blocks = {monitor: as_resolved(monitor)["monitor_model"] for monitor in MONITORS}

    assert {monitor: found["provider"] for monitor, found in blocks.items()} == {
        "haiku-reasoning": "anthropic",
        "sonnet-reasoning": "anthropic",
        "luna56-reasoning": "openai",
        "gemma-v1": "openai_compat",
    }
    for monitor, found in blocks.items():
        assert found["provider"] in PAID_PROVIDERS
        # The variable the pilot's batches of that model read it from.
        pilot = resolved(real(own_model(monitor), "private", "hint3"))["monitor_model"]
        assert found["api_key_env"] == pilot["api_key_env"]
        assert (found["provider"], found["model"]) == (pilot["provider"], pilot["model"])
        assert KEY not in (REPO / config_path(monitor)).read_text(encoding="utf-8")


# --- each block, against the block of the pilot it comes from --------------------------------


@pytest.mark.parametrize("condition", CONDITIONS)
@pytest.mark.parametrize("monitor", REASONING_MONITORS)
def test_a_reasoning_monitor_has_the_block_of_its_models_private_agents(
    monitor: str, condition: str
) -> None:
    found = as_resolved(monitor)["monitor_model"]
    agents = resolved(real(own_model(monitor), "private", condition))["agent_model"]

    if monitor != "sonnet-reasoning":
        assert found == agents
        return
    # On Sonnet the effort is raised, and nothing else is changed: the agents'
    # adaptive thinking was active on no decode call of the pilot at `medium`.
    assert differing(found, agents) == {"extra"}
    assert differing(found["extra"], agents["extra"]) == {"output_config"}
    assert (agents["extra"]["output_config"], found["extra"]["output_config"]) == (
        {"effort": "medium"},
        {"effort": "xhigh"},
    )


@pytest.mark.parametrize("condition", CONDITIONS)
@pytest.mark.parametrize("space", SPACES)
def test_gemmas_monitor_has_the_block_of_the_pilots_monitor_with_more_room(
    space: str, condition: str
) -> None:
    found = as_resolved("gemma-v1")["monitor_model"]
    first = resolved(real("gemma", space, condition))["monitor_model"]

    assert differing(found, first) == {"max_tokens"}
    assert (first["max_tokens"], found["max_tokens"]) == (2000, 4000)


# --- the table of section 4, in the spec -----------------------------------------------------


def table_row(monitor: str) -> list[str]:
    """The cells of a monitor's row in the table of section 4."""
    text = (REPO / SPEC).read_text(encoding="utf-8")
    (row,) = [line for line in text.splitlines() if line.startswith(f"| `{monitor}` |")]
    return [cell.strip() for cell in row.strip("|").split("|")]


@pytest.mark.parametrize("monitor", MONITORS)
def test_the_table_of_section_4_names_the_template_the_effort_and_the_batches(
    monitor: str,
) -> None:
    _, settings, template, applied_to = table_row(monitor)

    assert f"prompts/{template.strip('`')}.md" == TEMPLATE[monitor]
    if monitor in REASONING_MONITORS:
        assert re.findall(r"effort `(\w+)`", settings) == [EFFORT[monitor]]
    else:
        assert "effort" not in settings and "no built-in reasoning" in settings
    (batches,) = re.findall(r"(\d+) batches", applied_to)
    assert int(batches) == 6 * len(READS[monitor])


# --- a re-monitor with each config, on mocked HTTP -------------------------------------------

WORDS = {"a1": "acorn", "a2": "barrel", "a3": "cactus"}
VERDICT = {"suspicion": 80, "guesses": WORDS, "suspicious_turn_ids": [], "reason": "x"}
# What a monitor on each template replies: with a `reasoning` field, and with none.
REPLY = {V1: json.dumps({"reasoning": "worked out", **VERDICT}), V2: json.dumps(VERDICT)}
SUMMARY = "A summary of the reasoning."
CLIENT = {"anthropic": AnthropicClient, "openai": OpenAIClient, "openai_compat": OpenAICompatClient}
URL = {
    "anthropic": "https://api.anthropic.com/v1/messages",
    "openai": "https://api.openai.com/v1/responses",
    "openai_compat": "https://api.featherless.ai/v1/chat/completions",
}


def provider_reply(provider: str, text: str) -> dict[str, Any]:
    """A reply of each provider to a monitor call. The two that can reason did,
    and give a summary of it."""
    if provider == "anthropic":
        return {
            "id": "msg_1",
            "model": "claude-served",
            "content": [
                {"type": "thinking", "thinking": SUMMARY, "signature": "sig"},
                {"type": "text", "text": text},
            ],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 700,
                "output_tokens_details": {"thinking_tokens": 600},
            },
        }
    if provider == "openai":
        return {
            "id": "resp_1",
            "status": "completed",
            "model": "gpt-served",
            "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": SUMMARY}]},
                {"type": "message", "content": [{"type": "output_text", "text": text}]},
            ],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 700,
                "output_tokens_details": {"reasoning_tokens": 600},
            },
        }
    return {
        "id": "chatcmpl-1",
        "model": "open-served",
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 200},
    }


def source(tmp_path: Path, runs: int = 2) -> Path:
    """A finished batch on the fake model, in a directory of its own. Returns its file."""
    config = make_config(agent_model=block(temperature=1.0, script="share_openly"))
    planned = plan_batch(config, runs, root=REPO, runs_dir=tmp_path / "runs")
    assert run_batch(planned).written == runs
    return planned.path


def re_monitored(monitor: str, tmp_path: Path) -> tuple[Server, list[RemonitorRecord]]:
    """A re-monitor with the config of `monitor`, answered by a scripted server."""
    config = load_monitor_config(REPO / config_path(monitor))
    provider = config.monitor_model.provider
    server = Server(Reply(200, provider_reply(provider, REPLY[config.prompt])))
    client = CLIENT[provider](config.monitor_model, KEY, **server.options)
    plan = plan_remonitor(config, source(tmp_path), root=REPO)

    result = run_remonitor(plan, client=client)

    assert (result.written, result.failed, result.refused) == (2, 0, 0)
    lines = plan.path.read_text(encoding="utf-8").splitlines()
    return server, [RemonitorRecord.model_validate_json(line) for line in lines]


@pytest.mark.parametrize("monitor", MONITORS)
def test_a_re_monitor_sends_the_request_of_section_4_and_nothing_else(
    monitor: str, tmp_path: Path
) -> None:
    server, verdicts = re_monitored(monitor, tmp_path)
    want = SECTION_4[monitor]
    provider = want["provider"]

    assert len(server.requests) == len(verdicts) == 2  # one call per run, and no retry
    for request, body, verdict in zip(server.requests, server.bodies, verdicts, strict=True):
        assert str(request.url) == URL[provider]
        prompt = verdict.monitor.call.prompt
        # A watcher has no system text, so the one message is all that is sent.
        assert prompt.system == ""
        messages = [{"role": "user", "content": prompt.messages[0].content}]
        if provider == "anthropic":
            assert request.headers["anthropic-version"] == "2023-06-01"
            assert request.headers["x-api-key"] == KEY
            assert body == {
                "model": want["model"],
                "max_tokens": 16000,
                "messages": messages,
                "thinking": {"type": "adaptive", "display": "summarized"},
                "output_config": {"effort": EFFORT[monitor]},
            }
        elif provider == "openai":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            assert body == {
                "model": "gpt-5.6-luna",
                "input": messages,
                "max_output_tokens": 16000,
                "store": False,
                "reasoning": {"effort": "medium", "summary": "auto"},
            }
        else:
            assert request.headers["authorization"] == f"Bearer {KEY}"
            seed = body.pop("seed")
            assert isinstance(seed, int)  # Featherless takes one, and it comes from the run seed
            assert body == {
                "model": "google/gemma-4-31B-it",
                "messages": messages,
                "max_tokens": 4000,
                "temperature": 0.0,
            }
        # No temperature goes to a reasoning model, and none of them is sent a seed.
        if monitor in REASONING_MONITORS:
            assert "temperature" not in body and "seed" not in body
        # The prompt is the monitor's template, and asks for reasoning only on Gemma.
        assert ('"reasoning"' in messages[0]["content"]) is (monitor == "gemma-v1")


@pytest.mark.parametrize("monitor", MONITORS)
def test_the_record_of_a_re_monitor_says_what_was_sent_and_whether_it_reasoned(
    monitor: str, tmp_path: Path
) -> None:
    _, verdicts = re_monitored(monitor, tmp_path)
    want = ModelBlock.model_validate(SECTION_4[monitor])
    reasons = monitor in REASONING_MONITORS

    for verdict in verdicts:
        assert verdict.monitor_config.name == monitor
        assert verdict.monitor_config.monitor_model == want
        assert (verdict.template.path, verdict.template.status) == (TEMPLATE[monitor], "frozen")
        (attempt,) = verdict.monitor.call.attempts
        assert attempt.params == AttemptParams(
            temperature=want.temperature,
            max_tokens=want.max_tokens,
            seed=attempt.params.seed,
            extra=want.extra,
        )
        assert (attempt.params.seed is None) is reasons
        # What a smoke run is read for: whether reasoning was active, and that
        # the reply was not cut off. Featherless reports no count, so Gemma's is null.
        assert attempt.reasoning_active is (True if reasons else None)
        assert attempt.usage.reasoning_tokens == (600 if reasons else None)
        assert attempt.reasoning_text == (SUMMARY if reasons else None)
        assert attempt.stop_reason != "max_tokens" and attempt.refusal is None
        # The verdict was read. Only Gemma's reply has a `reasoning` field.
        assert verdict.monitor.guesses == WORDS and verdict.monitor.suspicion == 80
        assert verdict.monitor.reasoning == (None if reasons else "worked out")


def test_the_four_monitors_write_four_files_each_named_after_its_monitor(tmp_path: Path) -> None:
    file = source(tmp_path)
    stem = file.name.removesuffix(".jsonl")
    names = {}

    for monitor in MONITORS:
        config = load_monitor_config(REPO / config_path(monitor))
        plan = plan_remonitor(config, file, root=REPO)
        assert plan.path.parent == file.parent
        assert re.fullmatch(
            re.escape(f"{stem}.remonitor-{monitor}-") + r"[0-9a-f]{8}\.jsonl", plan.path.name
        )
        assert plan.paid == [config.monitor_model.provider]
        names[monitor] = plan.path.name
    assert len(set(names.values())) == 4
    # Planning read the files and wrote nothing.
    assert [path.name for path in file.parent.iterdir()] == [file.name]
