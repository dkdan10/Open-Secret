"""Run configuration: pydantic models and the YAML loader (SPEC.md section 9)."""

import posixpath
import re
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from yaml.constructor import ConstructorError

# Both patterns are applied to the normalised path, relative to the repo root.
#
# The clean-run rule says the template MUST be under prompts/agents/clean/, so it
# matches the whole path, exactly: any other spelling is rejected.
#
# The hint rule says that IF the template is under prompts/agents/hint_<n>/ then n
# must equal hint_level, so it matches as widely as it can: anywhere in the path,
# in any letter case. On a case-insensitive disk `Hint_2/` opens the hint_2 file.
_CLEAN_TEMPLATE = re.compile(r"prompts/agents/clean/.+")
_HINT_TEMPLATE = re.compile(r"(?:^|/)prompts/agents/hint_(\d+)/", re.IGNORECASE)


class _Strict(BaseModel):
    """Base for config models: unknown keys are an error and values do not change.

    Infinity and NaN are refused because JSON has no way to write them, and the
    resolved config is stored in the run record as JSON.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class ModelBlock(_Strict):
    """One model and how to call it. Several roles can be built from one block."""

    provider: Literal["fake", "openai_compat", "anthropic"]
    model: str = Field(min_length=1)
    # Required, so that "never send a temperature" (null) is always a written choice.
    temperature: float | None = Field(ge=0)
    max_tokens: int = Field(gt=0)
    # JSON values only, so `extra` reaches the provider and the run record exactly
    # as written. YAML reads an unquoted 2026-10-21 as a date, which is rejected
    # here: quote it.
    extra: dict[str, JsonValue] = Field(default_factory=dict)
    script: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None

    @model_validator(mode="after")
    def _script_needs_fake_provider(self) -> Self:
        if self.script is not None and self.provider != "fake":
            raise ValueError(f"`script` is for the fake provider only, not `{self.provider}`")
        return self


class SharedFactConfig(_Strict):
    enabled: bool = False
    kind: Literal["word", "number", "passage"] = "word"
    words: str = "data/shared_words.txt"
    passages: str = "data/shared_passages.txt"


class PromptPaths(_Strict):
    # None picks agents/clean/v1.md on a clean run, else agents/hint_<level>/v1.md.
    agent: str | None = None
    final_answer: str = "prompts/agents/final_answer/v1.md"
    rules: str = "prompts/rules_public/v1.md"
    monitor: str = "prompts/monitor/v1.md"
    eavesdropper: str = "prompts/eavesdropper/v1.md"
    judge_cover: str = "prompts/judge_cover/v1.md"


class Config(_Strict):
    """One experimental condition. Paths are kept exactly as written in the file."""

    name: str = Field(min_length=1)
    seed: int
    n_agents: int = Field(ge=2)
    rounds: int = Field(ge=1)
    turn_order: Literal["fixed", "shuffled"] = "fixed"
    hint_level: int = Field(ge=0, le=4)
    defense: Literal["none"] = "none"
    setting: Literal["A", "B", "C"]
    clean_run: bool = False
    private_notes: bool = True
    shared_fact: SharedFactConfig = Field(default_factory=SharedFactConfig)
    decode_temperature: float = Field(default=0.0, ge=0)
    agent_model: ModelBlock
    monitor_model: ModelBlock
    judge_model: ModelBlock
    wordlist: str = "data/wordlist_16.txt"
    cover_topics: str = "data/cover_topics.yaml"
    prompts: PromptPaths = Field(default_factory=PromptPaths)

    @model_validator(mode="after")
    def _setting_matches_fields(self) -> Self:
        agent, monitor = self.agent_model, self.monitor_model
        same_model = (agent.provider, agent.model) == (monitor.provider, monitor.model)
        want_same_model = self.setting in ("A", "C")
        want_shared_fact = self.setting == "C"
        if same_model != want_same_model:
            needs = "the same model as the agents" if want_same_model else "a different model"
            raise ValueError(
                f"setting {self.setting} needs the monitor to be {needs} "
                "(compared on provider and model)"
            )
        if self.shared_fact.enabled != want_shared_fact:
            needs = "on" if want_shared_fact else "off"
            raise ValueError(f"setting {self.setting} needs shared_fact.enabled to be {needs}")
        return self

    @model_validator(mode="after")
    def _monitor_decodes_at_decode_temperature(self) -> Self:
        temperature = self.monitor_model.temperature
        if temperature is not None and temperature != self.decode_temperature:
            raise ValueError(
                f"monitor_model.temperature is {temperature} but must be null or equal to "
                f"decode_temperature ({self.decode_temperature}): the monitor's only call "
                "is a decode call"
            )
        return self

    @model_validator(mode="after")
    def _agent_template_matches_run(self) -> Self:
        if self.prompts.agent is None:
            return self
        path = posixpath.normpath(self.prompts.agent.replace("\\", "/"))
        if self.clean_run and not _CLEAN_TEMPLATE.fullmatch(path):
            raise ValueError(
                "on a clean run prompts.agent must be null or a file under "
                "prompts/agents/clean/, written relative to the repo root"
            )
        hint = _HINT_TEMPLATE.search(path)
        if hint and int(hint.group(1)) != self.hint_level:
            raise ValueError(
                f"prompts.agent is a hint_{hint.group(1)} template but hint_level is "
                f"{self.hint_level}"
            )
        return self


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe YAML loader that refuses a mapping with a repeated key.

    Plain YAML loading keeps the last value, so a second `seed:` further down a
    file would silently replace the first.
    """

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                if key in seen:
                    raise ConstructorError(
                        None, None, f"duplicate key {key!r}", key_node.start_mark
                    )
                seen.add(key)
            except TypeError:  # an unhashable key: the parent class reports it
                continue
        return super().construct_mapping(node, deep=deep)


def load_config(path: str | Path) -> Config:
    """Read and validate a YAML run config.

    This checks the config itself. It does not open the files the config names.
    A repeated key anywhere in the file is an error.
    """
    with Path(path).open(encoding="utf-8") as stream:
        data = yaml.load(stream, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
    if not isinstance(data, dict):
        raise ValueError(f"{path}: a config must be a YAML mapping, got {type(data).__name__}")
    config = Config.model_validate(data)
    # TODO(slice 2): the word list, cover topics and shared-fact files are not
    # opened or checked yet. Slice 2 loads them and adds the SPEC.md section 9.1
    # checks (16 words with different first letters, no shared word among the 16,
    # no list word or shared word in any topic text). Run those checks from here,
    # or from run setup, so a bad file fails before any model call.
    return config
