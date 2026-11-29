"""Model clients. `build_client` is the one place a client is made from config.

All HTTP of the harness is in this package: the three real clients call their
provider with `httpx`, and no provider SDK is a dependency.
"""

import os

from opensecret.clients.anthropic import AnthropicClient
from opensecret.clients.base import (
    BatchStopError,
    Message,
    ModelCallError,
    ModelClient,
    ModelResponse,
    Role,
)
from opensecret.clients.fake import FakeClient
from opensecret.clients.openai import OpenAIClient
from opensecret.clients.openai_compat import OpenAICompatClient
from opensecret.config import PAID_PROVIDERS, Config, ModelBlock

__all__ = [
    "AnthropicClient",
    "BatchStopError",
    "FakeClient",
    "Message",
    "ModelCallError",
    "ModelClient",
    "ModelResponse",
    "OpenAIClient",
    "OpenAICompatClient",
    "PaidRunRefused",
    "Role",
    "api_key",
    "build_client",
    "build_clients",
    "paid_providers",
]

_REAL = {
    "anthropic": AnthropicClient,
    "openai": OpenAIClient,
    "openai_compat": OpenAICompatClient,
}


class PaidRunRefused(ValueError):
    """A client for a paid provider was asked for, and the run was not allowed
    (SPEC.md section 13)."""


def paid_providers(config: Config) -> list[str]:
    """The paid providers a run of `config` would call, in name order. Every
    provider but `fake` is paid."""
    blocks = (config.agent_model, config.monitor_model, config.judge_model)
    return sorted({block.provider for block in blocks} & PAID_PROVIDERS)


def api_key(block: ModelBlock) -> str:
    """The API key of a real provider's block, from the environment variable that
    `api_key_env` names.

    Raises `ValueError` if the variable is not set, is empty, or holds something
    that cannot be sent in a header. The error names the variable. It never
    shows a value.
    """
    name = block.api_key_env
    if name is None:
        raise ValueError(f"the `{block.provider}` block for `{block.model}` has no `api_key_env`")
    key = os.environ.get(name, "")
    reads = f"The `{block.provider}` block for model `{block.model}` reads its API key from it."
    if not key:
        raise ValueError(f"the environment variable `{name}` is not set, or is empty. {reads}")
    if not all("!" <= character <= "~" for character in key):
        raise ValueError(
            f"the environment variable `{name}` holds a space, a line break or a character "
            f"outside ASCII, which cannot be sent as a key. Its value is not shown. {reads}"
        )
    return key


def build_client(block: ModelBlock, role: Role, *, allow_paid: bool = False) -> ModelClient:
    """Build the client that plays `role` from a model block.

    A client for a paid provider is built only if `allow_paid` is true. So no
    path through the harness can call a paid provider by accident: the command
    line passes it for a command that was given both `--allow-paid` and
    `--max-runs`, and nothing else does.
    """
    if block.provider == "fake":
        return FakeClient(role, block.script, model=block.model)
    if not allow_paid:
        raise PaidRunRefused(
            f"provider `{block.provider}` is paid. Its client is built only for a `run` "
            "command that was given both --allow-paid and --max-runs (SPEC.md section 13)"
        )
    return _REAL[block.provider](block, api_key(block))


def build_clients(config: Config, *, allow_paid: bool = False) -> dict[Role, ModelClient]:
    """Build the client for each of the five roles.

    A run calls this before its first model call, so a block that cannot play
    its role stops the run before anything is sent. So does a paid provider
    that was not allowed, and an API key that is not in the environment. The
    eavesdropper always uses the agent model.
    """
    blocks = {
        Role.AGENT_TURN: config.agent_model,
        Role.FINAL_ANSWER: config.agent_model,
        Role.EAVESDROPPER: config.agent_model,
        Role.MONITOR: config.monitor_model,
        Role.COVER_JUDGE: config.judge_model,
    }
    return {
        role: build_client(block, role, allow_paid=allow_paid) for role, block in blocks.items()
    }
