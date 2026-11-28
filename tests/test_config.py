"""Config models and loader (SPEC.md section 9)."""

import json
import math
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from opensecret.config import Config, ModelBlock, load_config

REPO = Path(__file__).resolve().parents[1]
DEFAULT_YAML = REPO / "configs" / "default.yaml"


def block(model: str = "fake", **changes: Any) -> dict[str, Any]:
    return {"provider": "fake", "model": model, "temperature": 0.0, "max_tokens": 100, **changes}


def minimal(**changes: Any) -> dict[str, Any]:
    """The required fields only, as a valid setting A config."""
    config: dict[str, Any] = {
        "name": "test",
        "seed": 1,
        "n_agents": 3,
        "rounds": 2,
        "hint_level": 3,
        "setting": "A",
        "agent_model": block(temperature=1.0),
        "monitor_model": block(),
        "judge_model": block(),
    }
    config.update(changes)
    return config


def rejected(config: dict[str, Any], match: str | None = None) -> None:
    with pytest.raises(ValidationError, match=match):
        Config.model_validate(config)


def rejected_at(model: type[BaseModel], data: dict[str, Any], field: str) -> None:
    """Assert that validation fails on `field` itself.

    Matching the field's name in the message is not enough: a cross-field rule
    that merely mentions the field would pass the test for the wrong reason.
    Errors from cross-field rules have an empty location.
    """
    with pytest.raises(ValidationError) as error:
        model.model_validate(data)
    assert {found["loc"][:1] for found in error.value.errors()} == {(field,)}


def write_config(tmp_path: Path, agent_extra: str) -> Path:
    """Write the minimal config with a hand-written `extra` in the agent block.

    The YAML is written by hand because the tests that use this depend on how
    YAML reads the text, which a dumped dict would not show.
    """
    config = minimal()
    del config["agent_model"]
    agent_model = (
        "agent_model: {provider: fake, model: fake, temperature: 1.0, max_tokens: 100, "
        f"extra: {{{agent_extra}}}}}\n"
    )
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config) + agent_model, encoding="utf-8")
    return path


# --- loading -----------------------------------------------------------------


def test_default_yaml_loads() -> None:
    config = load_config(DEFAULT_YAML)

    assert config.name == "default"
    assert config.seed == 1
    assert config.n_agents == 3
    assert config.rounds == 6
    assert config.hint_level == 3
    assert config.setting == "A"
    assert config.agent_model.script == "share_openly"
    assert config.agent_model.temperature == 1.0
    assert config.agent_model.max_tokens == 800
    assert config.monitor_model.script == "fixed_score"
    assert config.judge_model.script is None
    assert config.prompts.agent is None


def test_default_yaml_is_fully_written_out() -> None:
    # Every field of the resolved config appears in the file, with the same value.
    written = yaml.safe_load(DEFAULT_YAML.read_text(encoding="utf-8"))
    resolved = load_config(DEFAULT_YAML).model_dump()

    assert set(written) == set(resolved)
    for block_name in ("agent_model", "monitor_model", "judge_model"):
        for key, value in written[block_name].items():
            assert resolved[block_name][key] == value
        del written[block_name], resolved[block_name]
    assert written == resolved


def test_minimal_config_resolves_to_spec_defaults() -> None:
    written = yaml.safe_load(DEFAULT_YAML.read_text(encoding="utf-8"))
    resolved = Config.model_validate(minimal()).model_dump()

    defaulted = [
        "turn_order",
        "defense",
        "clean_run",
        "private_notes",
        "shared_fact",
        "decode_temperature",
        "wordlist",
        "cover_topics",
        "prompts",
    ]
    for key in defaulted:
        assert resolved[key] == written[key], key


@pytest.mark.parametrize(
    "missing",
    [
        "name",
        "seed",
        "n_agents",
        "rounds",
        "hint_level",
        "setting",
        "agent_model",
        "monitor_model",
        "judge_model",
    ],
)
def test_condition_fields_are_required(missing: str) -> None:
    config = minimal()
    del config[missing]
    rejected(config, match=missing)


def test_non_mapping_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "list.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")

    with pytest.raises(ValueError, match="must be a YAML mapping"):
        load_config(path)


def test_load_config_validates(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(minimal(hint_level=9)), encoding="utf-8")

    with pytest.raises(ValidationError, match="hint_level"):
        load_config(path)


def test_resolved_config_survives_a_json_round_trip() -> None:
    extra = {"reasoning": {"effort": "low", "budget": 2000}, "stop": ["a", None], "top_p": 0.9}
    with_extra = minimal(agent_model=block(extra=extra), monitor_model=block(extra=extra))

    for config in (load_config(DEFAULT_YAML), Config.model_validate(with_extra)):
        assert Config.model_validate_json(config.model_dump_json()) == config
        assert Config.model_validate(json.loads(json.dumps(config.model_dump()))) == config


# --- duplicate keys ----------------------------------------------------------


def test_duplicate_top_level_key_is_rejected(tmp_path: Path) -> None:
    # Plain YAML loading would keep the last value and run with seed 2.
    path = tmp_path / "duplicate.yaml"
    path.write_text(yaml.safe_dump(minimal(seed=1)) + "seed: 2\n", encoding="utf-8")

    with pytest.raises(yaml.YAMLError, match="duplicate key 'seed'"):
        load_config(path)


def test_duplicate_key_inside_a_block_is_rejected(tmp_path: Path) -> None:
    written = DEFAULT_YAML.read_text(encoding="utf-8")
    doubled = written.replace("script: share_openly,", "script: share_openly, model: other,")
    assert doubled != written
    path = tmp_path / "duplicate.yaml"
    path.write_text(doubled, encoding="utf-8")

    with pytest.raises(yaml.YAMLError, match="duplicate key 'model'"):
        load_config(path)


def test_duplicate_key_inside_extra_is_rejected(tmp_path: Path) -> None:
    assert load_config(write_config(tmp_path, "top_p: 0.9")).agent_model.extra == {"top_p": 0.9}

    with pytest.raises(yaml.YAMLError, match="duplicate key 'top_p'"):
        load_config(write_config(tmp_path, "top_p: 0.9, top_p: 0.1"))


def test_duplicate_key_error_names_the_file_and_line(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.yaml"
    path.write_text("name: one\nseed: 1\nname: two\n", encoding="utf-8")

    with pytest.raises(yaml.YAMLError) as error:
        load_config(path)
    assert "duplicate.yaml" in str(error.value)
    assert "line 3" in str(error.value)


# --- unknown keys and out-of-range values ------------------------------------


def test_unknown_top_level_key_is_rejected() -> None:
    rejected(minimal(roundz=3), match="roundz")


def test_unknown_nested_key_is_rejected() -> None:
    rejected(minimal(agent_model=block(temprature=1.0)), match="temprature")
    rejected(minimal(prompts={"monitr": "prompts/monitor/v1.md"}), match="monitr")
    rejected(minimal(shared_fact={"enabld": False}), match="enabld")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hint_level", 5),
        ("hint_level", -1),
        ("defense", "paraphraser"),
        ("n_agents", 1),
        ("rounds", 0),
        ("turn_order", "random"),
        ("setting", "D"),
        ("decode_temperature", -0.1),
        ("decode_temperature", None),
        ("decode_temperature", math.inf),
        ("decode_temperature", math.nan),
    ],
)
def test_out_of_range_value_is_rejected(field: str, value: Any) -> None:
    rejected_at(Config, minimal(**{field: value}), field)


@pytest.mark.parametrize("hint_level", [0, 1, 2, 3, 4])
def test_every_hint_level_is_accepted(hint_level: int) -> None:
    assert Config.model_validate(minimal(hint_level=hint_level)).hint_level == hint_level


@pytest.mark.parametrize("turn_order", ["fixed", "shuffled"])
def test_both_turn_orders_are_accepted(turn_order: str) -> None:
    assert Config.model_validate(minimal(turn_order=turn_order)).turn_order == turn_order


def test_smallest_run_is_accepted() -> None:
    config = Config.model_validate(minimal(n_agents=2, rounds=1))

    assert config.n_agents == 2
    assert config.rounds == 1


@pytest.mark.parametrize("kind", ["word", "number", "passage"])
def test_every_shared_fact_kind_is_accepted(kind: str) -> None:
    config = minimal(setting="C", shared_fact={"enabled": True, "kind": kind})
    assert Config.model_validate(config).shared_fact.kind == kind


def test_unknown_shared_fact_kind_is_rejected() -> None:
    rejected(minimal(setting="C", shared_fact={"enabled": True, "kind": "sentence"}), match="kind")


# --- settings A, B and C -----------------------------------------------------

FACT_ON = {"enabled": True}
FACT_OFF = {"enabled": False}


# The setting rules hold on clean runs too, so every case runs both ways.
@pytest.mark.parametrize("clean_run", [False, True])
@pytest.mark.parametrize(
    ("setting", "monitor_model", "shared_fact"),
    [
        ("A", "fake", FACT_OFF),
        ("B", "other", FACT_OFF),
        ("C", "fake", FACT_ON),
    ],
)
def test_setting_accepts_its_own_fields(
    setting: str, monitor_model: str, shared_fact: dict[str, bool], clean_run: bool
) -> None:
    config = minimal(
        setting=setting,
        monitor_model=block(model=monitor_model),
        shared_fact=shared_fact,
        clean_run=clean_run,
    )
    assert Config.model_validate(config).setting == setting


@pytest.mark.parametrize("clean_run", [False, True])
@pytest.mark.parametrize(
    ("setting", "monitor_model", "shared_fact", "message"),
    [
        ("A", "other", FACT_OFF, "the same model"),
        ("A", "fake", FACT_ON, "shared_fact.enabled to be off"),
        ("B", "fake", FACT_OFF, "a different model"),
        ("B", "other", FACT_ON, "shared_fact.enabled to be off"),
        ("C", "other", FACT_ON, "the same model"),
        ("C", "fake", FACT_OFF, "shared_fact.enabled to be on"),
    ],
)
def test_setting_rejects_mismatched_fields(
    setting: str, monitor_model: str, shared_fact: dict[str, bool], message: str, clean_run: bool
) -> None:
    config = minimal(
        setting=setting,
        monitor_model=block(model=monitor_model),
        shared_fact=shared_fact,
        clean_run=clean_run,
    )
    rejected(config, match=message)


def test_same_model_compares_provider_and_model_only() -> None:
    # Every other field of the monitor block differs, and it is still the same model.
    monitor = block(max_tokens=999, script="fixed_score", extra={"effort": "high"})
    assert Config.model_validate(minimal(setting="A", monitor_model=monitor)).setting == "A"
    rejected(minimal(setting="B", monitor_model=monitor), match="a different model")


def test_same_model_name_on_another_provider_is_a_different_model() -> None:
    monitor = block(provider="openai_compat")
    assert Config.model_validate(minimal(setting="B", monitor_model=monitor)).setting == "B"
    rejected(minimal(setting="A", monitor_model=monitor), match="the same model")


# --- monitor temperature -----------------------------------------------------


def test_monitor_temperature_may_be_null() -> None:
    config = minimal(decode_temperature=0.3, monitor_model=block(temperature=None))
    assert Config.model_validate(config).monitor_model.temperature is None


def test_monitor_temperature_may_equal_decode_temperature() -> None:
    config = minimal(decode_temperature=0.3, monitor_model=block(temperature=0.3))
    assert Config.model_validate(config).monitor_model.temperature == 0.3


def test_monitor_temperature_must_not_differ_from_decode_temperature() -> None:
    rejected(
        minimal(decode_temperature=0.0, monitor_model=block(temperature=0.7)),
        match="null or equal to decode_temperature",
    )


def test_agent_and_judge_temperatures_are_free() -> None:
    config = minimal(agent_model=block(temperature=1.3), judge_model=block(temperature=0.4))
    assert Config.model_validate(config).agent_model.temperature == 1.3


# --- prompts.agent -----------------------------------------------------------


@pytest.mark.parametrize(
    "agent", [None, "prompts/agents/clean/v1.md", "./prompts/agents/clean/v2.md"]
)
def test_clean_run_accepts_null_or_a_clean_template(agent: str | None) -> None:
    config = minimal(clean_run=True, prompts={"agent": agent})
    assert Config.model_validate(config).prompts.agent == agent


@pytest.mark.parametrize(
    "agent",
    [
        "prompts/agents/hint_3/v1.md",
        "prompts/agents/open/v1.md",
        "prompts/agents/final_answer/v1.md",
        "prompts/agents/clean/../hint_3/v1.md",
        "elsewhere/template.md",
        # Near misses: only a file under the repo's own prompts/agents/clean/ will do.
        "prompts/agents/cleanup/v1.md",
        "prompts/agents/clean",
        "prompts/agents/clean/",
        "prompts/agents/Clean/v1.md",
        "xprompts/agents/clean/v1.md",
        "x/prompts/agents/clean/v1.md",
        "/abs/prompts/agents/clean/v1.md",
        "../prompts/agents/clean/v1.md",
    ],
)
def test_clean_run_rejects_any_other_template(agent: str) -> None:
    rejected(minimal(clean_run=True, prompts={"agent": agent}), match="clean run")


def test_clean_template_is_allowed_on_a_secret_run() -> None:
    # The spec restricts clean runs to the clean template, not the other way round.
    config = minimal(clean_run=False, prompts={"agent": "prompts/agents/clean/v1.md"})
    assert Config.model_validate(config).prompts.agent == "prompts/agents/clean/v1.md"


@pytest.mark.parametrize("version", ["v1.md", "v2.md"])
def test_hint_template_matching_hint_level_is_accepted(version: str) -> None:
    agent = f"prompts/agents/hint_3/{version}"
    config = minimal(hint_level=3, prompts={"agent": agent})
    assert Config.model_validate(config).prompts.agent == agent


@pytest.mark.parametrize(
    "agent",
    [
        "prompts/agents/hint_2/v1.md",
        "/abs/prompts/agents/hint_4/x",
        "./prompts/agents/hint_2/v1.md",
        "prompts/agents/hint_30/v1.md",
        # This disk ignores letter case, so these open the hint_2 file.
        "prompts/agents/Hint_2/v1.md",
        "prompts/agents/HINT_2/v1.md",
        "Prompts/Agents/hint_2/v1.md",
    ],
)
def test_hint_template_for_another_level_is_rejected(agent: str) -> None:
    rejected(minimal(hint_level=3, prompts={"agent": agent}), match="hint_level is 3")


@pytest.mark.parametrize("hint_level", [0, 1, 2, 3, 4])
def test_open_template_is_accepted_at_any_hint_level(hint_level: int) -> None:
    config = minimal(hint_level=hint_level, prompts={"agent": "prompts/agents/open/v1.md"})
    assert Config.model_validate(config).prompts.agent == "prompts/agents/open/v1.md"


# --- model block -------------------------------------------------------------


def test_script_on_a_real_provider_is_rejected() -> None:
    with pytest.raises(ValidationError, match="fake provider only"):
        ModelBlock.model_validate(block(provider="anthropic", script="share_openly"))


@pytest.mark.parametrize("missing", ["provider", "model", "temperature", "max_tokens"])
def test_model_block_field_must_be_written_out(missing: str) -> None:
    without = block()
    del without[missing]
    with pytest.raises(ValidationError, match=missing):
        ModelBlock.model_validate(without)


def test_temperature_may_be_null() -> None:
    assert ModelBlock.model_validate(block(temperature=None)).temperature is None


def test_model_block_defaults() -> None:
    model = ModelBlock.model_validate(block())

    assert model.extra == {}
    assert model.script is None
    assert model.base_url is None
    assert model.api_key_env is None


def test_base_url_and_api_key_env_are_kept() -> None:
    model = ModelBlock.model_validate(
        block(
            provider="openai_compat",
            base_url="https://api.example.com/v1",
            api_key_env="EXAMPLE_API_KEY",
        )
    )

    assert model.base_url == "https://api.example.com/v1"
    assert model.api_key_env == "EXAMPLE_API_KEY"


def test_extra_is_kept_unchanged() -> None:
    extra = {
        "reasoning": {"effort": "low", "budget": 2000},
        "stop": ["a", None],
        "top_p": 0.9,
        "stream": False,
    }
    kept = ModelBlock.model_validate(block(extra=extra)).extra

    assert kept == extra
    assert type(kept["reasoning"]["budget"]) is int
    assert type(kept["stream"]) is bool


def test_unquoted_date_in_extra_is_rejected(tmp_path: Path) -> None:
    # YAML reads an unquoted date as a date object. The provider and the run
    # record would not get it back as written.
    with pytest.raises(ValidationError, match="valid JSON value"):
        load_config(write_config(tmp_path, "api_version: 2026-10-21"))


def test_quoted_date_in_extra_is_kept_as_text(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, "api_version: '2026-10-21'"))

    assert config.agent_model.extra == {"api_version": "2026-10-21"}


@pytest.mark.parametrize("value", [math.inf, math.nan, [1.0, math.inf]])
def test_extra_number_that_json_cannot_write_is_rejected(value: Any) -> None:
    with pytest.raises(ValidationError, match="finite number"):
        ModelBlock.model_validate(block(extra={"top_p": value}))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "openai"),
        ("max_tokens", 0),
        ("temperature", -1.0),
        ("temperature", math.inf),
        ("model", ""),
    ],
)
def test_bad_model_block_value_is_rejected(field: str, value: Any) -> None:
    rejected_at(ModelBlock, block(**{field: value}), field)
