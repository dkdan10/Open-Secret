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
    monitor = block(
        provider="openai_compat", base_url="https://compat.test/v1", api_key_env="COMPAT_KEY"
    )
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
        ("provider", "openrouter"),
        ("max_tokens", 0),
        ("temperature", -1.0),
        ("temperature", math.inf),
        ("model", ""),
    ],
)
def test_bad_model_block_value_is_rejected(field: str, value: Any) -> None:
    rejected_at(ModelBlock, block(**{field: value}), field)


# --- the real providers ------------------------------------------------------
#
# A block for a real provider has what its client needs and nothing the client
# would ignore (SPEC.md section 9). No test here builds a client or reads a key.

REAL: dict[str, dict[str, Any]] = {
    "openai": {"api_key_env": "OPENAI_API_KEY"},
    "openai_compat": {
        "api_key_env": "FEATHERLESS_API_KEY",
        "base_url": "https://api.featherless.ai/v1",
    },
    "anthropic": {"api_key_env": "ANTHROPIC_API_KEY", "anthropic_version": "2023-06-01"},
}
REAL_PROVIDERS = sorted(REAL)


def real(provider: str, **changes: Any) -> dict[str, Any]:
    return block("some-model", provider=provider, **{**REAL[provider], **changes})


def without(data: dict[str, Any], field: str) -> dict[str, Any]:
    return {name: value for name, value in data.items() if name != field}


def bad_block(data: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        ModelBlock.model_validate(data)


@pytest.mark.parametrize("provider", REAL_PROVIDERS)
def test_real_provider_block_is_accepted(provider: str) -> None:
    model = ModelBlock.model_validate(real(provider))

    assert (model.provider, model.model) == (provider, "some-model")
    assert model.api_key_env == REAL[provider]["api_key_env"]


def test_the_providers_are_these_four() -> None:
    for provider in ("fake", "openai", "openai_compat", "anthropic"):
        data = block() if provider == "fake" else real(provider)
        assert ModelBlock.model_validate(data).provider == provider
    for unknown in ("openrouter", "featherless", "OpenAI", ""):
        rejected_at(ModelBlock, block(provider=unknown), "provider")


@pytest.mark.parametrize("provider", REAL_PROVIDERS)
def test_real_provider_needs_api_key_env(provider: str) -> None:
    bad_block(without(real(provider), "api_key_env"), f"provider `{provider}` needs `api_key_env`")


def test_api_key_env_is_a_name_and_cannot_be_empty() -> None:
    rejected_at(ModelBlock, real("openai", api_key_env=""), "api_key_env")


def test_openai_compat_needs_base_url() -> None:
    bad_block(without(real("openai_compat"), "base_url"), "`openai_compat` needs `base_url`")


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_base_url_is_optional_where_the_provider_has_an_address_of_its_own(provider: str) -> None:
    assert ModelBlock.model_validate(real(provider)).base_url is None
    moved = ModelBlock.model_validate(real(provider, base_url="https://gateway.test/v1"))
    assert moved.base_url == "https://gateway.test/v1"


def test_anthropic_needs_a_version_and_there_is_no_default() -> None:
    bad_block(
        without(real("anthropic"), "anthropic_version"),
        "provider `anthropic` needs `anthropic_version`.*It has no default",
    )


@pytest.mark.parametrize("provider", ["fake", "openai", "openai_compat"])
def test_anthropic_version_is_for_anthropic_only(provider: str) -> None:
    data = block() if provider == "fake" else real(provider)

    bad_block({**data, "anthropic_version": "2023-06-01"}, "for the anthropic provider only")


@pytest.mark.parametrize(
    ("field", "value"), [("base_url", "https://api.example.com/v1"), ("api_key_env", "A_KEY")]
)
def test_fake_block_takes_no_field_of_a_real_provider(field: str, value: str) -> None:
    bad_block(block(**{field: value}), f"`{field}` is for a real provider, not `fake`")


PLAIN_HTTPS = "`base_url` must be a plain https URL"


@pytest.mark.parametrize(
    ("base_url", "because"),
    [
        # Not https: a key would go out in the clear.
        ("http://api.example.com/v1", "it does not start with https://"),
        ("http://localhost.example.com/v1", "it does not start with https://"),
        ("http://127.0.0.1.example.com/v1", "it does not start with https://"),
        ("ftp://api.example.com/v1", "it does not start with https://"),
        ("api.example.com/v1", "it has no host name"),
        ("https://", "it has no host name"),
        ("https:///v1", "it has no host name"),
        ("", "it has no host name"),
        # User info: httpx would send it as the Authorization header, in place of the key.
        ("https://user:pw@api.example.com/v1", "it has a user name or a password"),
        ("https://user@api.example.com/v1", "it has a user name or a password"),
        ("https://:pw@api.example.com/v1", "it has a user name or a password"),
        ("https://api.example.com@evil.example/v1", "it has a user name or a password"),
        ("http://user:pw@localhost:8000/v1", "it has a user name or a password"),
        # A port that is not one.
        ("https://api.example.com:notaport/v1", "its host or its port cannot be read"),
        ("https://api.example.com:99999/v1", "its host or its port cannot be read"),
        ("https://api.example.com:-1/v1", "its host or its port cannot be read"),
        ("https://api.example.com:0/v1", "its port is not a number from 1 to 65535"),
        ("https://api.example.com:/v1", "its port is not a number from 1 to 65535"),
        ("https://api.example.com:0443/v1", "its port is not a number from 1 to 65535"),
        # Anything after the path.
        ("https://api.example.com/v1?key=1", "it has a query or a fragment"),
        ("https://api.example.com/v1?", "it has a query or a fragment"),
        ("https://api.example.com/v1#top", "it has a query or a fragment"),
        # Spaces and characters that cannot be in a URL.
        (" https://api.example.com/v1", "it holds a space"),
        ("https://api.example.com/v1 ", "it holds a space"),
        ("https://api.example.com/v1\n", "it holds a space"),
        ("https://api.exa mple.com/v1", "it holds a space"),
        ("https://api.example.com/\x00v1", "it holds a space"),
        # A host that is not a host name.
        ("https://api_example.com/v1", "it has no host name, or one with a character"),
        ("https://api.example.com\\evil/v1", "it has no host name, or one with a character"),
        ("https://[::1]:8000/v1", "it has no host name, or one with a character"),
        ("https://-bad.example/v1", "it has no host name, or one with a character"),
    ],
)
def test_base_url_must_be_a_plain_https_url(base_url: str, because: str) -> None:
    with pytest.raises(ValidationError) as refused:
        ModelBlock.model_validate(real("openai_compat", base_url=base_url))

    (error,) = refused.value.errors()
    assert PLAIN_HTTPS in error["msg"]
    assert f"This one is refused: {because}" in error["msg"]


@pytest.mark.parametrize("provider", ["openai", "anthropic", "openai_compat"])
def test_base_url_is_checked_on_every_real_provider(provider: str) -> None:
    bad_block(real(provider, base_url="https://user:pw@gateway.test/v1"), PLAIN_HTTPS)


def test_the_message_of_a_refused_base_url_does_not_repeat_its_password() -> None:
    with pytest.raises(ValidationError) as refused:
        ModelBlock.model_validate(real("openai", base_url="https://user:hunter2@gateway.test/v1"))

    (error,) = refused.value.errors()
    assert "hunter2" not in error["msg"]


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.featherless.ai/v1",
        "https://api.featherless.ai/v1/",
        "https://api.featherless.ai",
        "https://API.Example.com:8443/some/path-1.0/v1",
        "https://10.0.0.7:8443/v1",
        "http://localhost:8000/v1",
        "http://localhost/v1",
        "http://127.0.0.1:1234/v1",
    ],
)
def test_plain_https_url_is_accepted_and_plain_http_on_this_machine_only(base_url: str) -> None:
    assert ModelBlock.model_validate(real("openai_compat", base_url=base_url)).base_url == base_url


def test_bad_base_url_is_refused_when_the_config_is_loaded(tmp_path: Path) -> None:
    model = real("openai_compat", base_url="https://api.example.com:notaport/v1")
    config = minimal(agent_model={**model, "temperature": 1.0}, monitor_model=model)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(ValidationError, match="its host or its port cannot be read"):
        load_config(path)


@pytest.mark.parametrize(
    "version",
    [
        "2023-6-1",
        "20230601",
        "2023-13-01",
        "2023-02-30",
        "latest",
        " 2023-06-01",
        "2023-06-01T00:00",
        "",
    ],
)
def test_anthropic_version_must_be_a_date(version: str) -> None:
    bad_block(real("anthropic", anthropic_version=version), "must be a date written YYYY-MM-DD")


def anthropic_yaml(tmp_path: Path, agent_version: str) -> Path:
    """A config on Anthropic, with the agent block's version written as given."""
    config = minimal()
    del config["agent_model"], config["monitor_model"]
    shared = "provider: anthropic, model: m, max_tokens: 100, api_key_env: A_KEY"
    text = (
        yaml.safe_dump(config)
        + f"agent_model: {{{shared}, temperature: 1.0, anthropic_version: {agent_version}}}\n"
        + f'monitor_model: {{{shared}, temperature: 0.0, anthropic_version: "2023-06-01"}}\n'
    )
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_unquoted_version_in_yaml_is_refused_with_the_way_to_write_it(tmp_path: Path) -> None:
    # YAML reads an unquoted 2023-06-01 as a date, and the header is text.
    with pytest.raises(ValidationError, match='write it in quotes, as "2023-06-01"'):
        load_config(anthropic_yaml(tmp_path, "2023-06-01"))


def test_quoted_version_in_yaml_is_kept_as_text(tmp_path: Path) -> None:
    config = load_config(anthropic_yaml(tmp_path, '"2023-06-01"'))

    assert config.agent_model.anthropic_version == "2023-06-01"


@pytest.mark.parametrize("version", ["2026-10-21", "2026-10-22", "2027-01-15"])
def test_no_temperature_from_the_version_that_removed_it(version: str) -> None:
    bad_block(
        real("anthropic", anthropic_version=version, temperature=1.0),
        f"`temperature` must be null with `anthropic_version` {version}",
    )
    bad_block(real("anthropic", anthropic_version=version, temperature=0.0), "must be null")
    model = ModelBlock.model_validate(
        real("anthropic", anthropic_version=version, temperature=None)
    )
    assert (model.anthropic_version, model.temperature) == (version, None)


@pytest.mark.parametrize("version", ["2023-06-01", "2026-10-20"])
def test_an_earlier_version_may_have_a_temperature(version: str) -> None:
    model = ModelBlock.model_validate(real("anthropic", anthropic_version=version, temperature=0.3))

    assert model.temperature == 0.3


def test_a_config_on_the_new_version_decodes_with_no_temperature() -> None:
    model = real("anthropic", anthropic_version="2026-10-21", temperature=None)

    config = Config.model_validate(minimal(agent_model=model, monitor_model=model))

    # `decode_temperature` stays 0.0, and a model with no temperature is sent none.
    assert config.decode_temperature == 0.0 and config.monitor_model.temperature is None


@pytest.mark.parametrize(
    ("provider", "key"),
    [
        *[
            ("anthropic", key)
            for key in (
                "model",
                "messages",
                "system",
                "max_tokens",
                "temperature",
                "seed",
                "stream",
            )
        ],
        *[
            ("openai", key)
            for key in (
                "model",
                "input",
                "instructions",
                "max_output_tokens",
                "temperature",
                "seed",
                "stream",
            )
        ],
        *[
            ("openai_compat", key)
            for key in (
                "model",
                "messages",
                "max_tokens",
                "max_completion_tokens",
                "temperature",
                "seed",
                "stream",
            )
        ],
    ],
)
def test_extra_may_not_name_a_field_the_client_builds(provider: str, key: str) -> None:
    bad_block(
        real(provider, extra={key: 1}), f"`extra` may not name `{key}` on provider `{provider}`"
    )


def test_every_reserved_key_in_extra_is_named() -> None:
    bad_block(
        real("openai", extra={"stream": True, "store": False, "model": "other"}),
        "`extra` may not name `model`, `stream` on provider `openai`",
    )


@pytest.mark.parametrize(
    ("provider", "extra"),
    [
        ("anthropic", {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}),
        ("anthropic", {"top_p": 0.99, "stop_sequences": ["x"]}),
        ("openai", {"store": False, "reasoning": {"effort": "none"}}),
        ("openai_compat", {"chat_template_kwargs": {"enable_thinking": False}, "top_k": 40}),
    ],
)
def test_extra_takes_every_other_option(provider: str, extra: dict[str, Any]) -> None:
    assert ModelBlock.model_validate(real(provider, extra=extra)).extra == extra


def test_extra_of_a_fake_block_is_only_stored_and_may_name_anything_but_a_seed() -> None:
    extra = {"model": "x", "stream": True, "max_tokens": 1}

    assert ModelBlock.model_validate(block(extra=extra)).extra == extra
    bad_block(block(extra={"seed": 7}), "`extra` may not name `seed` on provider `fake`")


@pytest.mark.parametrize("provider", ["fake", "openai", "openai_compat", "anthropic"])
def test_extra_may_not_name_a_seed_on_any_provider(provider: str) -> None:
    # The record says whether a seed was sent. One in `extra` would be sent, or
    # stored, beside a record that says something else.
    data = block() if provider == "fake" else real(provider)

    bad_block({**data, "extra": {"seed": 7}}, f"may not name `seed` on provider `{provider}`")
    bad_block({**data, "extra": {"seed": None}}, "may not name `seed`")


def test_timeout_is_300_seconds_unless_the_block_says_otherwise() -> None:
    assert ModelBlock.model_validate(block()).timeout_s == 300.0
    for provider in REAL_PROVIDERS:
        assert ModelBlock.model_validate(real(provider)).timeout_s == 300.0
    assert ModelBlock.model_validate(real("openai", timeout_s=45)).timeout_s == 45.0
    assert ModelBlock.model_validate(real("openai", timeout_s=0.5)).timeout_s == 0.5


@pytest.mark.parametrize("value", [0, -1, math.inf, math.nan, None, "soon"])
def test_bad_timeout_is_rejected(value: Any) -> None:
    rejected_at(ModelBlock, real("anthropic", timeout_s=value), "timeout_s")


def test_resolved_config_holds_every_field_of_a_real_block_and_reads_back() -> None:
    agents = real(
        "anthropic", temperature=1.0, timeout_s=120, extra={"thinking": {"type": "disabled"}}
    )
    judge = real("openai_compat", base_url="http://localhost:8000/v1")
    config = Config.model_validate(
        minimal(agent_model=agents, monitor_model=real("anthropic"), judge_model=judge)
    )

    dumped = json.loads(config.model_dump_json())

    assert Config.model_validate(dumped) == config
    assert dumped["agent_model"] == {
        "provider": "anthropic",
        "model": "some-model",
        "temperature": 1.0,
        "max_tokens": 100,
        "extra": {"thinking": {"type": "disabled"}},
        "script": None,
        "base_url": None,
        "api_key_env": "ANTHROPIC_API_KEY",  # the name of a variable, never a key
        "anthropic_version": "2023-06-01",
        "timeout_s": 120.0,
    }
    assert dumped["judge_model"]["base_url"] == "http://localhost:8000/v1"
    assert dumped["judge_model"]["anthropic_version"] is None


def spec_examples() -> list[dict[str, Any]]:
    """The model blocks that SPEC.md section 9 shows for the real providers."""
    spec = (REPO / "SPEC.md").read_text(encoding="utf-8")
    after = spec.split("A model block for each real provider looks like this.", 1)[1]
    fenced = after.split("```yaml\n", 1)[1].split("```", 1)[0]
    return [yaml.safe_load(chunk) for chunk in fenced.strip().split("\n\n")]


def test_the_examples_in_the_spec_are_valid_blocks() -> None:
    examples = [ModelBlock.model_validate(example) for example in spec_examples()]

    assert [example.provider for example in examples] == ["anthropic", "openai", "openai_compat"]
    openai = examples[1]
    assert openai.extra == {"store": False}  # or OpenAI keeps every response for 30 days
