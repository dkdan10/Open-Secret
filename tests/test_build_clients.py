"""Building the clients of a run (SPEC.md sections 8, 9 and 13): the API key comes
from the environment and from nowhere else, and no client of a paid provider is
built unless the run was allowed.

No test here makes a call. A real client that is built opens no connection.
"""

import re
import tomllib
from pathlib import Path

import pytest

from helpers import REAL_PROVIDERS, REPO, block, make_config, real_block
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import (
    AnthropicClient,
    FakeClient,
    OpenAIClient,
    OpenAICompatClient,
    PaidRunRefused,
    Role,
    api_key,
    build_client,
    build_clients,
    paid_providers,
)
from opensecret.config import Config, ModelBlock
from opensecret.run import run_one

KEY = "sk-test-0123456789abcdef"
CLIENT_OF = {
    "anthropic": AnthropicClient,
    "openai": OpenAIClient,
    "openai_compat": OpenAICompatClient,
}
PROVIDERS = sorted(REAL_PROVIDERS)


def paid_block(provider: str) -> ModelBlock:
    return ModelBlock.model_validate(real_block(provider))


def variable_of(provider: str) -> str:
    return REAL_PROVIDERS[provider]["api_key_env"]


def paid_config(provider: str = "anthropic") -> Config:
    """Setting A on a real provider: the agents and the monitor are the same model."""
    model = real_block(provider)
    return make_config(agent_model={**model, "temperature": 1.0}, monitor_model=model)


# --- the API key ---------------------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_key_is_read_from_the_variable_the_block_names(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(variable_of(provider), KEY)

    assert api_key(paid_block(provider)) == KEY


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("value", [None, ""])
def test_missing_or_empty_variable_is_refused_by_name(
    provider: str, value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = variable_of(provider)
    monkeypatch.delenv(name, raising=False)
    if value is not None:
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError) as refused:
        api_key(paid_block(provider))

    text = str(refused.value)
    assert f"the environment variable `{name}` is not set, or is empty" in text
    assert f"The `{provider}` block for model `some-model` reads its API key from it" in text


@pytest.mark.parametrize(
    "value",
    [
        f"{KEY}\n",  # the usual way to get one: a file that ends in a line break
        f" {KEY}",
        f"{KEY} trailing",
        f"{KEY}\ttab",
        "ключ-secret-value",
        "sk-\x7fsecret-value",
    ],
)
def test_key_that_cannot_be_sent_is_refused_and_never_shown(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = variable_of("openai")
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError) as refused:
        api_key(paid_block("openai"))

    text = str(refused.value)
    assert f"`{name}`" in text and "Its value is not shown" in text
    assert KEY not in text and "secret-value" not in text


def test_other_variables_are_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # The config names the variable. The names the SDKs use by default mean nothing here.
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "FEATHERLESS_API_KEY"):
        monkeypatch.setenv(name, "a-real-looking-key")
    for provider in PROVIDERS:
        monkeypatch.delenv(variable_of(provider), raising=False)

        with pytest.raises(ValueError, match="is not set"):
            build_client(paid_block(provider), Role.AGENT_TURN, allow_paid=True)


def test_no_file_named_env_is_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    name = variable_of("anthropic")
    (tmp_path / ".env").write_text(f"{name}={KEY}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValueError, match="is not set"):
        build_client(paid_block("anthropic"), Role.AGENT_TURN, allow_paid=True)


def test_the_harness_names_no_dotenv_loader() -> None:
    source = "\n".join(path.read_text(encoding="utf-8") for path in (REPO / "src").rglob("*.py"))

    assert "dotenv" not in source and '".env"' not in source


# --- the paid-run guard, where the clients are built ----------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_allowed_run_gets_the_client_of_its_provider(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(variable_of(provider), KEY)

    client = build_client(paid_block(provider), Role.MONITOR, allow_paid=True)

    assert type(client) is CLIENT_OF[provider]


def test_fake_client_needs_no_leave_and_no_key() -> None:
    assert type(build_client(ModelBlock.model_validate(block()), Role.MONITOR)) is FakeClient
    assert set(build_clients(make_config())) == set(Role)


def test_every_provider_but_fake_is_paid() -> None:
    assert paid_providers(make_config()) == []
    assert paid_providers(paid_config("openai")) == ["openai"]
    mixed = make_config(
        setting="B",
        agent_model={**real_block("openai_compat"), "temperature": 1.0},
        monitor_model=real_block("anthropic"),
        judge_model=real_block("openai"),
    )
    assert paid_providers(mixed) == ["anthropic", "openai", "openai_compat"]


def test_a_paid_judge_alone_makes_the_run_paid(monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_config(judge_model=real_block("openai"))
    monkeypatch.setenv(variable_of("openai"), KEY)

    assert paid_providers(config) == ["openai"]
    with pytest.raises(PaidRunRefused):
        build_clients(config)
    clients = build_clients(config, allow_paid=True)
    assert type(clients[Role.COVER_JUDGE]) is OpenAIClient
    assert type(clients[Role.AGENT_TURN]) is FakeClient


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_guard_is_asked_before_the_key(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(variable_of(provider), raising=False)

    with pytest.raises(PaidRunRefused, match="--allow-paid and --max-runs"):
        build_clients(paid_config(provider))


def test_a_run_builds_no_paid_client_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(variable_of("anthropic"), KEY)

    with pytest.raises(PaidRunRefused):
        run_one(paid_config(), 0, batch="test", root=REPO)


def test_a_batch_builds_no_paid_client_on_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(variable_of("anthropic"), KEY)
    plan = plan_batch(paid_config(), 2, root=REPO, runs_dir=tmp_path / "out")

    with pytest.raises(PaidRunRefused):
        run_batch(plan)

    assert not (tmp_path / "out").exists()  # refused before anything was written


# --- where the HTTP is, and what it is made with ------------------------------------


def sources(under: str) -> dict[str, str]:
    return {
        str(path.relative_to(REPO)): path.read_text(encoding="utf-8")
        for path in (REPO / under).rglob("*.py")
    }


def test_all_http_stays_inside_the_clients_package() -> None:
    reaches_out = re.compile(
        r"^\s*(?:import|from)\s+(?:httpx|socket|urllib\.request|http\.client)\b", re.M
    )

    found = sorted(name for name, text in sources("src").items() if reaches_out.search(text))

    assert found == [
        "src/opensecret/clients/anthropic.py",
        "src/opensecret/clients/http.py",
        "src/opensecret/clients/openai.py",
        "src/opensecret/clients/openai_compat.py",
    ]


def test_no_provider_sdk_is_imported_or_depended_on() -> None:
    sdk = re.compile(r"^\s*(?:import|from)\s+(?:anthropic|openai|featherless)\b", re.M)
    assert [name for name, text in sources("src").items() if sdk.search(text)] == []

    declared = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names = {re.split(r"[<>=!~ \[]", line, maxsplit=1)[0] for line in declared["dependencies"]}
    assert names == {"httpx", "pydantic", "pyyaml"}
