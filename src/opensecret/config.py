"""Run configuration: pydantic models and the YAML loader (SPEC.md section 9).

The config of a monitor for the `remonitor` command is here too (section 13).
"""

import posixpath
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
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


# Every provider but the fake one is paid: a call to it costs money (section 13).
PAID_PROVIDERS = frozenset({"openai", "openai_compat", "anthropic"})

# The fields of a request that are the harness's to send, and never `extra`'s
# (section 8.3). A key of `extra` goes into the request body as it is, so one of
# these in `extra` would change what the record says was sent.
# - `seed` is one of them on every provider. The record says whether a seed was
#   sent, and to an API that has none it says that none was.
# - `max_completion_tokens` is the cap of Chat Completions under a second name,
#   and it wins over `max_tokens` where both are sent.
RESERVED_EXTRA: dict[str, frozenset[str]] = {
    "fake": frozenset({"seed"}),
    "anthropic": frozenset(
        {"model", "messages", "system", "max_tokens", "temperature", "seed", "stream"}
    ),
    "openai": frozenset(
        {"model", "input", "instructions", "max_output_tokens", "temperature", "seed", "stream"}
    ),
    "openai_compat": frozenset(
        {
            "model",
            "messages",
            "max_tokens",
            "max_completion_tokens",
            "temperature",
            "seed",
            "stream",
        }
    ),
}

# From this version of the Messages API on, a request that sends a temperature
# is refused on every model (section 8.2). Versions are dates, so they compare as text.
NO_TEMPERATURE_FROM = "2026-10-21"

_VERSION_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
# A host name as `urlsplit` gives it, in lower case: letters, digits, dots and hyphens.
_HOST_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


def _base_url_problem(url: str) -> str | None:
    """What keeps `url` from being a plain https URL, or None if it is one.

    Plain means `https://host[:port][/path]` and nothing else. So the client's
    key goes to the host that is written, with the header the client sets:
    user info in a URL would replace that header with another.
    """
    if any(character.isspace() or not character.isprintable() for character in url):
        return "it holds a space or a character that cannot be in a URL"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:  # a port that is not a number from 0 to 65535, or a broken host
        return "its host or its port cannot be read"
    if "@" in parts.netloc:
        return "it has a user name or a password"
    if "?" in url or "#" in url:
        return "it has a query or a fragment"
    host = parts.hostname or ""
    if not _HOST_NAME.fullmatch(host):
        return "it has no host name, or one with a character that a host name cannot have"
    if port == 0 or parts.netloc.lower() != (host if port is None else f"{host}:{port}"):
        return "its port is not a number from 1 to 65535"
    local = parts.scheme == "http" and host in _LOCAL_HOSTS
    if not (parts.scheme == "https" or local):
        return "it does not start with https://"
    return None


def _is_date(text: str) -> bool:
    """Whether `text` is a real date written YYYY-MM-DD, with nothing around it."""
    if not _VERSION_DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


class ModelBlock(_Strict):
    """One model and how to call it. Several roles can be built from one block."""

    provider: Literal["fake", "openai", "openai_compat", "anthropic"]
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
    # The name of the environment variable that holds the key. Never the key.
    api_key_env: str | None = Field(default=None, min_length=1)
    # The `anthropic-version` header. No default: it decides whether a
    # temperature can be sent at all.
    anthropic_version: str | None = None
    # How long a request may take to be sent and to be answered, in seconds. The
    # fake client makes no request and ignores it.
    timeout_s: float = Field(default=300.0, gt=0)

    @field_validator("anthropic_version", mode="before")
    @classmethod
    def _version_is_written_as_text(cls, value: Any) -> Any:
        if isinstance(value, date):
            raise ValueError(
                f'write it in quotes, as "{value.isoformat()}": YAML reads an unquoted date '
                "as a date, and the header is text"
            )
        return value

    @model_validator(mode="after")
    def _script_needs_fake_provider(self) -> Self:
        if self.script is not None and self.provider != "fake":
            raise ValueError(f"`script` is for the fake provider only, not `{self.provider}`")
        return self

    @model_validator(mode="after")
    def _fields_match_the_provider(self) -> Self:
        """Each provider has the fields it needs and none that it would ignore."""
        provider = self.provider
        if provider == "fake":
            for name in ("base_url", "api_key_env"):
                if getattr(self, name) is not None:
                    raise ValueError(f"`{name}` is for a real provider, not `fake`")
        else:
            if self.api_key_env is None:
                raise ValueError(
                    f"provider `{provider}` needs `api_key_env`: the name of the environment "
                    "variable that holds the API key"
                )
            if provider == "openai_compat" and self.base_url is None:
                raise ValueError("provider `openai_compat` needs `base_url`")
        if provider == "anthropic":
            if self.anthropic_version is None:
                raise ValueError(
                    "provider `anthropic` needs `anthropic_version`, for example "
                    '"2023-06-01". It has no default'
                )
        elif self.anthropic_version is not None:
            raise ValueError(
                f"`anthropic_version` is for the anthropic provider only, not `{provider}`"
            )
        return self

    @model_validator(mode="after")
    def _base_url_is_safe_for_a_key(self) -> Self:
        if self.base_url is None:
            return self
        problem = _base_url_problem(self.base_url)
        if problem is not None:
            # The URL itself is not repeated here: it may hold a password.
            raise ValueError(
                "`base_url` must be a plain https URL, such as https://api.example.com/v1, "
                "with no user name or password, no query and no fragment. Plain http:// is "
                "accepted for localhost and 127.0.0.1 only, so that a key is never sent in "
                f"the clear. This one is refused: {problem}"
            )
        return self

    @model_validator(mode="after")
    def _version_allows_the_temperature(self) -> Self:
        version = self.anthropic_version
        if version is None:
            return self
        if not _is_date(version):
            raise ValueError(
                f"`anthropic_version` must be a date written YYYY-MM-DD, not `{version}`"
            )
        if version >= NO_TEMPERATURE_FROM and self.temperature is not None:
            raise ValueError(
                f"`temperature` must be null with `anthropic_version` {version}: from "
                f"{NO_TEMPERATURE_FROM} on, a request that sends a temperature is refused "
                "on every model"
            )
        return self

    @model_validator(mode="after")
    def _extra_leaves_the_client_its_fields(self) -> Self:
        taken = sorted(RESERVED_EXTRA.get(self.provider, frozenset()) & self.extra.keys())
        if taken:
            names = ", ".join(f"`{name}`" for name in taken)
            raise ValueError(
                f"`extra` may not name {names} on provider `{self.provider}`: that is the "
                "harness's to send, from the config or the prompt, and the record says "
                "what it sent"
            )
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


# The name of a monitor config is part of the name of its output file,
# `<source batch>.remonitor-<name>-<hash>.jsonl` (section 13). So it holds
# nothing that could end that name early or leave the directory: no dot, no
# slash and no space.
_MONITOR_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class MonitorConfig(_Strict):
    """One monitor for the `remonitor` command (section 13): a name, the model
    that plays the monitor and the template it is sent.

    `monitor_model` has the fields a model block has in a run config, and is
    checked the same way. Its temperature is what the monitor is sent: there is
    no `decode_temperature` beside it. `prompt` is the path of a monitor
    template, kept as written.
    """

    name: str
    monitor_model: ModelBlock
    prompt: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _name_can_be_part_of_a_file_name(cls, value: str) -> str:
        if not _MONITOR_NAME.fullmatch(value):
            raise ValueError(
                "the name of a monitor config is part of the name of its output file: it "
                "must start with a letter or a digit and hold only letters, digits, "
                "hyphens and underscores"
            )
        return value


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


def _read_mapping(path: str | Path) -> dict[Any, Any]:
    """A YAML config file as a mapping. A repeated key anywhere in it is an error."""
    with Path(path).open(encoding="utf-8") as stream:
        data = yaml.load(stream, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
    if not isinstance(data, dict):
        raise ValueError(f"{path}: a config must be a YAML mapping, got {type(data).__name__}")
    return data


def load_config(path: str | Path) -> Config:
    """Read and validate a YAML run config.

    This checks the config itself. It does not open the files the config names:
    `opensecret.data.load_data` reads and checks those at the start of each run,
    before any model call. A repeated key anywhere in the file is an error.
    """
    return Config.model_validate(_read_mapping(path))


def load_monitor_config(path: str | Path) -> MonitorConfig:
    """Read and validate the YAML config of a monitor for `remonitor`.

    This checks the config itself. It does not open the template the config
    names: the plan of the command reads that, before any model call. A
    repeated key anywhere in the file is an error.
    """
    return MonitorConfig.model_validate(_read_mapping(path))
