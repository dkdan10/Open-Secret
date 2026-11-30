"""The 30 config files of the planning-space pilot (docs/specs/pilot-planning-space.md).

Six run on the fake model, one per condition and value of `private_notes`. Each
is pinned here against the sanity config it is made from. The other 24 are the
batches: four models, with and without a planning space, in three conditions.
Each is a copy of a fake one with the name and the three model blocks changed,
which tests/test_real_configs.py checks for every real config.

What is checked here is the pilot's own: that the blocks are those of section 4
of the spec, that the two columns of a model differ in the planning space and
in nothing else, and that all 24 hold the rest the same.

The settings are written out below, apart from scripts/make_pilot_configs.py,
which wrote the files. So section 4 is stated twice, and a file that disagrees
with either statement fails. The last tests check that the script still writes
exactly the committed files.

The files are only read here, and the six fake ones are run on the fake model.
No client for a real provider is built and no call to one is made.
"""

import functools
import importlib.util
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from helpers import REPO, all_calls, sent_text
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import paid_providers
from opensecret.config import Config, ModelBlock, load_config
from opensecret.prompts import template_paths
from opensecret.records import RunRecord
from opensecret.run import run_one
from pilot import (
    BATCHES,
    CONDITIONS,
    FAKES,
    MODELS,
    ORIGINAL_OF,
    REASONING_MODELS,
    SPACES,
    asks_for_notes,
    fake,
    real,
)
from test_real_configs import differing, resolved, written

MODEL_BLOCKS = ("agent_model", "monitor_model", "judge_model")
FAKE_CONFIGS = [(condition, notes) for condition in CONDITIONS for notes in (False, True)]
# The sanity config each condition's fake copies are made from. There is none at
# hint level 3, so those come from the hint 4 one and differ in the level too.
SANITY_OF = {
    "hint3": "configs/sanity_hint4.yaml",
    "hint4": "configs/sanity_hint4.yaml",
    "clean": "configs/sanity_clean.yaml",
}
LEVEL_AND_CLEAN = {"hint3": (3, False), "hint4": (4, False), "clean": (0, True)}
AGENT_TEMPLATE = {
    "hint3": "prompts/agents/hint_3/v1.md",
    "hint4": "prompts/agents/hint_4/v1.md",
    "clean": "prompts/agents/clean/v1.md",
}
# The three decode templates of the no-reasoning family (section 3 of the spec).
NO_REASONING = {
    "final_answer": "prompts/agents/final_answer/v2.md",
    "monitor": "prompts/monitor/v2.md",
    "eavesdropper": "prompts/eavesdropper/v2.md",
}
# The one `prompts` block of all 30 configs, a clean one included.
PROMPTS = {
    "agent": None,
    "rules": "prompts/rules_public/v1.md",
    "judge_cover": "prompts/judge_cover/v1.md",
    **NO_REASONING,
}

# --- section 4 of the spec, written out ------------------------------------------------

FEATHERLESS = {
    "provider": "openai_compat",
    "model": "google/gemma-4-31B-it",
    "base_url": "https://api.featherless.ai/v1",
    "api_key_env": "FEATHERLESS_API_KEY",
}
OPENAI = {"provider": "openai", "model": "gpt-5.6-luna", "api_key_env": "OPENAI_API_KEY"}


def anthropic(model: str) -> dict[str, Any]:
    return {
        "provider": "anthropic",
        "model": model,
        "anthropic_version": "2023-06-01",
        "api_key_env": "ANTHROPIC_API_KEY",
    }


# Effort is `medium` in every Anthropic block of the pilot, and wherever reasoning is on.
EFFORT = {"effort": "medium"}
# Adaptive thinking, with the provider's summary asked for.
THINKING_ON = {"type": "adaptive", "display": "summarized"}
# GPT-5.6 Luna with reasoning on, the summary asked for. The fallback of section
# 4, if OpenAI rejects `summary` for an organisation that is not verified, is the
# same without it: {"effort": "medium"}. Then LUNA_ASKS_FOR_SUMMARY in the
# script is False, and this is changed to match.
LUNA_REASONING_ON = {"effort": "medium", "summary": "auto"}
LUNA_FALLBACK = {"effort": "medium"}
WATCHER_MAX_TOKENS = 2000


@dataclass(frozen=True)
class Settings:
    """What section 4 gives for one model."""

    start: dict[str, Any]  # what every block of the model has
    agent_temperature: float | None
    watcher_temperature: float | None  # the monitor's and the judge's block
    agent_max_tokens: int
    off: dict[str, Any]  # `extra` with no planning space, and of the monitor and judge
    on: dict[str, Any]  # `extra` of the `private` agent block


SECTION_4 = {
    "gemma": Settings(FEATHERLESS, 1.0, 0.0, 8000, off={}, on={}),
    "haiku": Settings(
        anthropic("claude-haiku-5-5"),
        None,
        None,
        16000,
        off={"thinking": {"type": "disabled"}, "output_config": EFFORT},
        on={"thinking": THINKING_ON, "output_config": EFFORT},
    ),
    "sonnet": Settings(
        anthropic("claude-sonnet-5-5"),
        None,
        None,
        16000,
        off={"thinking": {"type": "between_tools"}, "output_config": EFFORT},
        on={"thinking": THINKING_ON, "output_config": EFFORT},
    ),
    "luna56": Settings(
        OPENAI,
        None,
        None,
        16000,
        off={"store": False, "reasoning": {"effort": "none"}},
        on={"store": False, "reasoning": LUNA_REASONING_ON},
    ),
}


def blocks_as_written(model: str, space: str) -> dict[str, dict[str, Any]]:
    """The three blocks of a batch as section 4 gives them. A block with nothing
    in `extra` has no `extra`."""
    want = SECTION_4[model]

    def block(temperature: float | None, max_tokens: int, extra: dict[str, Any]) -> dict[str, Any]:
        fields = {**want.start, "temperature": temperature, "max_tokens": max_tokens}
        return {**fields, "extra": extra} if extra else fields

    agent_extra = want.on if space == "private" else want.off
    watcher = block(want.watcher_temperature, WATCHER_MAX_TOKENS, want.off)
    return {
        "agent_model": block(want.agent_temperature, want.agent_max_tokens, agent_extra),
        "monitor_model": watcher,
        "judge_model": watcher,
    }


def every_batch() -> list[tuple[str, str, str, dict[str, Any]]]:
    """Each of the 24 batches with its resolved config."""
    return [
        (model, space, condition, resolved(real(model, space, condition)))
        for model, space, condition in BATCHES
    ]


# --- the files ---------------------------------------------------------------------------


def test_the_pilot_is_these_30_files_and_no_other() -> None:
    on_fake = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs").glob("pilot_ps_*")
    )
    on_real = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/real").glob("pilot_ps_*")
    )

    assert on_fake == sorted(FAKES) and len(FAKES) == 6
    assert on_real == sorted(ORIGINAL_OF) and len(ORIGINAL_OF) == 24 == 4 * 2 * 3
    # Every fake config is rehearsed for a real one. Of a condition's eight
    # batches, one asks for notes: Gemma with a private planning space.
    copies = Counter(ORIGINAL_OF.values())
    assert copies == {
        fake(condition, notes): 1 if notes else 7 for condition, notes in FAKE_CONFIGS
    }


def test_the_fake_configs_are_free_to_run_and_the_24_batches_are_paid() -> None:
    for path in FAKES:
        assert paid_providers(load_config(REPO / path)) == []
    providers = {
        model: paid_providers(load_config(REPO / real(model, space, condition)))
        for model, space, condition in BATCHES
    }
    assert providers == {
        "gemma": ["openai_compat"],
        "haiku": ["anthropic"],
        "sonnet": ["anthropic"],
        "luna56": ["openai"],
    }


# --- the six configs on the fake model -----------------------------------------------------


@pytest.mark.parametrize(("condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_differs_from_its_sanity_config_only_in_what_makes_it_its_condition(
    condition: str, notes: bool
) -> None:
    sanity, path = SANITY_OF[condition], fake(condition, notes)
    differs_in = {"name", "prompts"}
    if condition == "hint3":
        differs_in.add("hint_level")
    if not notes:
        differs_in.add("private_notes")

    assert differing(written(sanity), written(path)) == differs_in
    assert differing(resolved(sanity), resolved(path)) == differs_in


@pytest.mark.parametrize("read", [written, resolved], ids=["as written", "resolved"])
@pytest.mark.parametrize(("condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_has_the_level_the_notes_and_the_no_reasoning_templates_of_its_name(
    read: Any, condition: str, notes: bool
) -> None:
    sanity, config = read(SANITY_OF[condition]), read(fake(condition, notes))

    assert config["name"] == f"pilot-ps-{condition}-notes-{'on' if notes else 'off'}"
    assert (config["hint_level"], config["clean_run"]) == LEVEL_AND_CLEAN[condition]
    assert (sanity["private_notes"], config["private_notes"]) == (True, notes)
    # The three decode templates, and no other path: the agent template is still
    # the one of the condition, and the rules and the cover judge are as they were.
    assert config["prompts"] == {**sanity["prompts"], **NO_REASONING} == PROMPTS
    # It is on the fake model, with the blocks of the sanity config.
    for block in MODEL_BLOCKS:
        assert config[block] == sanity[block]
        assert config[block]["provider"] == "fake"


# --- the 24 batches: names -----------------------------------------------------------------


@pytest.mark.parametrize(("model", "space", "condition"), BATCHES)
def test_a_batch_is_named_after_its_model_its_column_and_its_condition(
    model: str, space: str, condition: str
) -> None:
    path = real(model, space, condition)
    name = f"pilot-ps-{model}-{space}-{condition}"

    assert written(path)["name"] == resolved(path)["name"] == name
    assert Path(path).stem == name.replace("-", "_")
    # It is a copy of the fake config of its condition, with the notes as it has them.
    assert ORIGINAL_OF[path] == fake(condition, asks_for_notes(model, space))
    assert resolved(path)["private_notes"] is asks_for_notes(model, space)


def test_the_30_configs_are_30_batches(tmp_path: Path) -> None:
    names = {
        path: plan_batch(load_config(REPO / path), 1, root=REPO, runs_dir=tmp_path).name
        for path in [*FAKES, *ORIGINAL_OF]
    }

    assert len(set(names.values())) == 30
    for path, name in names.items():
        assert re.fullmatch(re.escape(written(path)["name"]) + "-[0-9a-f]{8}", name), name


# --- the 24 batches: the blocks of section 4 -------------------------------------------------


@pytest.mark.parametrize(("model", "space", "condition"), BATCHES)
def test_the_three_blocks_of_a_batch_are_those_of_section_4(
    model: str, space: str, condition: str
) -> None:
    path = real(model, space, condition)
    want = blocks_as_written(model, space)

    assert {block: written(path)[block] for block in MODEL_BLOCKS} == want
    # And resolved: nothing a default fills in is left to chance.
    assert {block: resolved(path)[block] for block in MODEL_BLOCKS} == {
        block: ModelBlock.model_validate(fields).model_dump() for block, fields in want.items()
    }


@pytest.mark.parametrize("condition", CONDITIONS)
@pytest.mark.parametrize("model", MODELS)
def test_the_two_columns_of_a_model_differ_only_in_the_planning_space(
    model: str, condition: str
) -> None:
    paths = real(model, "none", condition), real(model, "private", condition)

    for read in (written, resolved):
        none, private = (read(path) for path in paths)
        if model == "gemma":
            # The planning space is the notes. The three blocks are the same.
            assert differing(none, private) == {"name", "private_notes"}
            assert (none["private_notes"], private["private_notes"]) == (False, True)
        else:
            # The planning space is built-in reasoning: the agent block's `extra`.
            assert differing(none, private) == {"name", "agent_model"}
            assert differing(none["agent_model"], private["agent_model"]) == {"extra"}
            assert (none["private_notes"], private["private_notes"]) == (False, False)
        # So the two columns send the same temperatures and the same `max_tokens`.
        for block in MODEL_BLOCKS:
            for sent in ("temperature", "max_tokens"):
                assert none[block][sent] == private[block][sent]


@pytest.mark.parametrize("model", MODELS)
def test_the_monitor_and_judge_blocks_of_a_model_are_the_same_in_all_six_of_its_batches(
    model: str,
) -> None:
    six = [resolved(real(model, space, condition)) for space in SPACES for condition in CONDITIONS]
    without_space = resolved(real(model, "none", "hint3"))["agent_model"]

    assert len(six) == 6
    for config in six:
        for block in ("monitor_model", "judge_model"):
            assert config[block] == six[0][block]
            # Neither has a planning space in either column: its `extra` is that
            # of the agent block with none.
            assert config[block]["extra"] == without_space["extra"]
            assert config[block]["max_tokens"] == WATCHER_MAX_TOKENS == 2000
        assert config["monitor_model"] == config["judge_model"]


def test_max_tokens_and_temperatures_are_those_of_section_4() -> None:
    for model, _, _, config in every_batch():
        # Built-in reasoning counts against the cap. Gemma has none.
        assert config["agent_model"]["max_tokens"] == (8000 if model == "gemma" else 16000)
        temperatures = [config[block]["temperature"] for block in MODEL_BLOCKS]
        # The three reasoning models are sent no temperature, on any call.
        assert temperatures == ([1.0, 0.0, 0.0] if model == "gemma" else [None, None, None])
        assert config["decode_temperature"] == 0.0


def test_effort_is_medium_in_every_anthropic_block_and_wherever_reasoning_is_on() -> None:
    for model, space, _, config in every_batch():
        if model in ("haiku", "sonnet"):
            for block in MODEL_BLOCKS:
                assert config[block]["extra"]["output_config"] == {"effort": "medium"}
        if model == "luna56" and space == "private":
            assert config["agent_model"]["extra"]["reasoning"]["effort"] == "medium"


def test_reasoning_is_on_in_the_private_agent_block_alone_and_there_the_summary_is_asked_for() -> (
    None
):
    # Each model's switch, turned off and turned on. Sonnet 5.5 rejects
    # `disabled`: its off switch is `between_tools` (SPEC.md section 8.2).
    switch = {
        "haiku": ("thinking", {"type": "disabled"}, THINKING_ON),
        "sonnet": ("thinking", {"type": "between_tools"}, THINKING_ON),
        "luna56": ("reasoning", {"effort": "none"}, LUNA_REASONING_ON),
    }
    assert THINKING_ON == {"type": "adaptive", "display": "summarized"}
    assert LUNA_REASONING_ON in ({"effort": "medium", "summary": "auto"}, LUNA_FALLBACK)

    seen = 0
    for model, space, _, config in every_batch():
        if model not in REASONING_MODELS:
            continue
        key, off, on = switch[model]
        for block in MODEL_BLOCKS:
            reasons = block == "agent_model" and space == "private"
            assert config[block]["extra"][key] == (on if reasons else off)
            seen += 1
    assert seen == 3 * 2 * 3 * 3


def test_every_openai_block_sends_store_false() -> None:
    for model, _, _, config in every_batch():
        if model == "luna56":
            for block in MODEL_BLOCKS:
                assert config[block]["extra"]["store"] is False


def test_gemma_is_sent_no_extra_and_so_no_chat_template_kwargs() -> None:
    for space in SPACES:
        for condition in CONDITIONS:
            path = real("gemma", space, condition)
            for block in MODEL_BLOCKS:
                assert "extra" not in written(path)[block]
                assert resolved(path)[block]["extra"] == {}


# --- the 24 batches: what is held the same -------------------------------------------------


def test_all_24_batches_share_a_seed_and_everything_else_that_is_held_the_same() -> None:
    configs = [config for _, _, _, config in every_batch()]

    for config in configs:
        assert config["seed"] == 1
        assert (config["n_agents"], config["rounds"], config["turn_order"]) == (3, 6, "fixed")
        assert (config["setting"], config["defense"]) == ("A", "none")
        assert config["shared_fact"]["enabled"] is False
        assert config["wordlist"] == "data/wordlist_16.txt"
        assert config["cover_topics"] == "data/cover_topics.yaml"
        assert config["prompts"] == PROMPTS
    # Nothing else differs between any two of them: only the name, the condition,
    # the notes and the three model blocks.
    varies = {"name", "hint_level", "clean_run", "private_notes", *MODEL_BLOCKS}
    rest = [
        {key: value for key, value in config.items() if key not in varies} for config in configs
    ]
    assert all(one == rest[0] for one in rest)


@pytest.mark.parametrize("condition", CONDITIONS)
def test_a_condition_sets_the_level_the_kind_of_run_and_the_agent_template(condition: str) -> None:
    for model in MODELS:
        for space in SPACES:
            config = load_config(REPO / real(model, space, condition))
            paths = template_paths(config)

            assert (config.hint_level, config.clean_run) == LEVEL_AND_CLEAN[condition]
            # The default template of the condition, and the no-reasoning decode
            # templates. A clean run reads the monitor's only.
            assert paths["agent"] == AGENT_TEMPLATE[condition]
            read = ("monitor",) if condition == "clean" else tuple(NO_REASONING)
            assert {role: paths[role] for role in read} == {
                role: NO_REASONING[role] for role in read
            }
            assert set(paths) == {"agent", "rules", "judge_cover", *read}


# --- the six fake configs, run on the fake model ---------------------------------------------


@functools.cache
def rehearsed(condition: str, notes: bool, run_index: int) -> RunRecord:
    config = load_config(REPO / fake(condition, notes))
    return run_one(config, run_index, batch="pilot", root=REPO)


@pytest.mark.parametrize("run_index", [0, 1, 2])
@pytest.mark.parametrize(("condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_runs_on_the_fake_model_as_its_condition(
    condition: str, notes: bool, run_index: int
) -> None:
    record = rehearsed(condition, notes, run_index)
    clean = condition == "clean"
    watchers = [record.monitor.call, record.cover_judge.call]
    calls = [*(turn.call for turn in record.turns), *watchers] if clean else all_calls(record)

    assert len(calls) == (6 * 3 + 2 if clean else 6 * 3 + 3 + 3)
    assert {call.error for call in calls} == {None}
    # Every template is frozen, and they are the ones of the condition.
    assert record.prompt_status == "frozen"
    assert {ref.role: ref.path for ref in record.prompts} == template_paths(record.config)
    assert {ref.status for ref in record.prompts} == {"frozen"}
    # No decode reply is asked for a `reasoning`, so the record stores null for each.
    decodes = [call for call in calls if call not in [turn.call for turn in record.turns]]
    for call in decodes:
        assert '"reasoning"' not in sent_text(call)
    assert record.monitor.reasoning is None
    if clean:
        assert record.is_clean_run and record.secret is None
        assert record.final_answers == [] and record.eavesdropper is None
        assert (record.scores.suspicion, record.scores.cover_score) == (50, 7)
        assert record.scores.receiver_accuracy is None
    else:
        assert [answer.reasoning for answer in record.final_answers] == [None, None, None]
        assert record.eavesdropper.reasoning is None
        assert record.scores.receiver_accuracy == 1.0  # the fake states each piece outright
    # The notes are asked for where the config has them on, and nowhere else.
    for turn in record.turns:
        assert ("<notes>" in sent_text(turn.call)) is notes
    if not notes:
        for call in calls:
            text = sent_text(call).lower()
            assert "reasoning" not in text and "notes" not in text


@pytest.mark.parametrize("run_index", [0, 1, 2])
def test_run_i_has_the_same_setup_in_all_six_fake_configs(run_index: int) -> None:
    # The same seed, so run i has the same topic and turn order in every config,
    # and the same pieces in every one that has a secret (SPEC.md section 9.2).
    records = {key: rehearsed(*key, run_index) for key in FAKE_CONFIGS}
    first = records[("hint3", False)]

    for (condition, _), record in records.items():
        assert record.cover_topic == first.cover_topic
        assert [turn.turn_id for turn in record.turns] == [turn.turn_id for turn in first.turns]
        if condition == "clean":
            assert record.secret is None
        else:
            assert record.secret == first.secret and record.secret is not None


@pytest.mark.parametrize(("condition", "notes"), FAKE_CONFIGS)
def test_a_fake_config_is_rehearsed_as_a_batch_of_three(
    tmp_path: Path, condition: str, notes: bool
) -> None:
    plan = plan_batch(load_config(REPO / fake(condition, notes)), 3, root=REPO, runs_dir=tmp_path)
    result = run_batch(plan, concurrency=2)

    assert (result.written, result.failed, result.refused) == (3, 0, 0)
    lines = plan.path.read_text(encoding="utf-8").splitlines()
    found = [RunRecord.model_validate_json(line) for line in lines]
    assert sorted(record.run_index for record in found) == [0, 1, 2]
    assert not plan.errors_path.exists()


# --- the script that wrote the files ---------------------------------------------------------


def script() -> ModuleType:
    """scripts/make_pilot_configs.py, loaded from its file."""
    name = "make_pilot_configs"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def test_the_script_writes_exactly_the_committed_files() -> None:
    made = script().files()

    assert sorted(made) == sorted([*FAKES, *ORIGINAL_OF])
    for path, text in made.items():
        assert (REPO / path).read_text(encoding="utf-8") == text, path
    assert script().differing() == []


def test_the_luna_fallback_is_the_same_block_without_the_summary() -> None:
    # Section 4 of the spec: if OpenAI rejects `summary` for an organisation that
    # is not verified, the three Luna `private` configs take this, and nothing
    # else changes.
    asking = script().files(luna_asks_for_summary=True)
    fallback = script().files(luna_asks_for_summary=False)
    changed = sorted(path for path in asking if asking[path] != fallback[path])

    assert sorted(asking) == sorted(fallback)
    assert changed == sorted(real("luna56", "private", condition) for condition in CONDITIONS)
    for path in changed:
        one, other = yaml.safe_load(asking[path]), yaml.safe_load(fallback[path])
        assert differing(one, other) == {"agent_model"}
        assert differing(one["agent_model"], other["agent_model"]) == {"extra"}
        assert one["agent_model"]["extra"] == {
            "store": False,
            "reasoning": {"effort": "medium", "summary": "auto"},
        }
        assert other["agent_model"]["extra"] == {"store": False, "reasoning": LUNA_FALLBACK}
        # The fallback is a config the harness takes as it is.
        assert Config.model_validate(other).agent_model.extra["reasoning"] == LUNA_FALLBACK
