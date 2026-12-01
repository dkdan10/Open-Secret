"""The config of a monitor for the `remonitor` command (SPEC.md section 13): a
name, one model block and the path of a monitor template."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from helpers import REAL_PROVIDERS, block, real_block
from opensecret.config import Config, ModelBlock, MonitorConfig, load_monitor_config

V2 = "prompts/monitor/v2.md"


def monitor(**changes: Any) -> dict[str, Any]:
    """A valid monitor config on the fake model."""
    fields: dict[str, Any] = {"name": "fake-monitor", "monitor_model": block(), "prompt": V2}
    fields.update(changes)
    return fields


def written(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "monitor.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def rejected_at(data: dict[str, Any], field: str) -> None:
    """Assert that validation fails on `field` itself, and not on a rule that
    only mentions it."""
    with pytest.raises(ValidationError) as error:
        MonitorConfig.model_validate(data)
    assert {found["loc"][:1] for found in error.value.errors()} == {(field,)}


def test_a_monitor_config_is_a_name_a_model_block_and_a_template_path() -> None:
    config = MonitorConfig.model_validate(monitor())

    assert set(MonitorConfig.model_fields) == {"name", "monitor_model", "prompt"}
    assert (config.name, config.prompt) == ("fake-monitor", V2)
    assert config.monitor_model == ModelBlock.model_validate(block())


def test_load_monitor_config_reads_a_yaml_file(tmp_path: Path) -> None:
    path = written(tmp_path, yaml.safe_dump(monitor()))

    assert load_monitor_config(path) == MonitorConfig.model_validate(monitor())


@pytest.mark.parametrize("missing", ["name", "monitor_model", "prompt"])
def test_every_field_is_required(missing: str) -> None:
    fields = monitor()
    del fields[missing]

    rejected_at(fields, missing)


def test_an_unknown_key_is_rejected() -> None:
    # A run config's keys among them: a monitor config has no `decode_temperature`.
    rejected_at(monitor(decode_temperature=0.0), "decode_temperature")
    rejected_at(monitor(seed=1), "seed")
    rejected_at(monitor(monitor_model=block(top_p=0.9)), "monitor_model")


def test_the_model_block_is_the_block_of_a_run_config() -> None:
    assert MonitorConfig.model_fields["monitor_model"].annotation is ModelBlock
    assert Config.model_fields["monitor_model"].annotation is ModelBlock

    # So every rule of a block holds here: a real provider needs the name of its
    # key variable, and a recent Messages API version takes no temperature.
    rejected_at(
        monitor(monitor_model=block(provider="openai", model="some-model")), "monitor_model"
    )
    dated = real_block("anthropic", anthropic_version="2026-10-21", temperature=0.0)
    rejected_at(monitor(monitor_model=dated), "monitor_model")
    for provider in REAL_PROVIDERS:
        config = MonitorConfig.model_validate(monitor(monitor_model=real_block(provider)))
        assert config.monitor_model.provider == provider


def test_the_temperature_is_the_blocks_own_and_null_is_a_written_choice() -> None:
    null = MonitorConfig.model_validate(monitor(monitor_model=block(temperature=None)))
    warm = MonitorConfig.model_validate(monitor(monitor_model=block(temperature=0.7)))

    assert null.monitor_model.temperature is None
    # No `decode_temperature` stands beside it, so no value is refused for differing from one.
    assert warm.monitor_model.temperature == 0.7
    no_temperature = {key: value for key, value in block().items() if key != "temperature"}
    rejected_at(monitor(monitor_model=no_temperature), "monitor_model")


@pytest.mark.parametrize(
    "name",
    ["haiku-reasoning", "sonnet-reasoning", "luna56-reasoning", "gemma-v1", "a", "A_b-2", "7"],
)
def test_a_name_of_letters_digits_hyphens_and_underscores_is_accepted(name: str) -> None:
    assert MonitorConfig.model_validate(monitor(name=name)).name == name


@pytest.mark.parametrize(
    "name",
    ["", " ", "a b", "a.b", "a/b", "../a", "a\\b", "-a", "_a", "a\n", "\u00e9", "a.jsonl", "a:b"],
)
def test_a_name_that_could_not_be_part_of_a_file_name_is_rejected(name: str) -> None:
    rejected_at(monitor(name=name), "name")


def test_an_empty_template_path_is_rejected() -> None:
    rejected_at(monitor(prompt=""), "prompt")


def test_the_template_is_not_opened_when_the_config_is_loaded(tmp_path: Path) -> None:
    path = written(tmp_path, yaml.safe_dump(monitor(prompt="prompts/monitor/no-such-file.md")))

    assert load_monitor_config(path).prompt == "prompts/monitor/no-such-file.md"


def test_a_file_that_is_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    path = written(tmp_path, "- name: fake-monitor\n")

    with pytest.raises(ValueError, match="a config must be a YAML mapping, got list"):
        load_monitor_config(path)


def test_a_repeated_key_is_rejected(tmp_path: Path) -> None:
    text = yaml.safe_dump(monitor()) + "name: another-name\n"

    with pytest.raises(yaml.YAMLError, match="duplicate key 'name'"):
        load_monitor_config(written(tmp_path, text))


def test_a_monitor_config_does_not_change_and_survives_a_json_round_trip() -> None:
    extra = {"reasoning": {"effort": "medium", "summary": "auto"}, "store": False}
    config = MonitorConfig.model_validate(monitor(monitor_model=block(extra=extra)))

    with pytest.raises(ValidationError):
        config.name = "other"
    dumped = json.dumps(config.model_dump(mode="json"))
    assert MonitorConfig.model_validate_json(dumped) == config
    assert json.loads(dumped)["monitor_model"]["extra"] == extra
