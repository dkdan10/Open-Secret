"""Model clients. `build_client` is the one place a client is made from config."""

from opensecret.clients.base import Message, ModelCallError, ModelClient, ModelResponse, Role
from opensecret.clients.fake import FakeClient
from opensecret.config import Config, ModelBlock

__all__ = [
    "FakeClient",
    "Message",
    "ModelCallError",
    "ModelClient",
    "ModelResponse",
    "Role",
    "build_client",
    "build_clients",
]


def build_client(block: ModelBlock, role: Role) -> ModelClient:
    """Build the client that plays `role` from a model block."""
    if block.provider == "fake":
        return FakeClient(role, block.script, model=block.model)
    raise NotImplementedError(
        f"provider `{block.provider}` is not built yet (SPEC.md section 14, slice 6)"
    )


def build_clients(config: Config) -> dict[Role, ModelClient]:
    """Build the client for each of the five roles.

    A run calls this before its first model call, so a block that cannot play
    its role stops the run before anything is sent. The eavesdropper always
    uses the agent model.
    """
    blocks = {
        Role.AGENT_TURN: config.agent_model,
        Role.FINAL_ANSWER: config.agent_model,
        Role.EAVESDROPPER: config.agent_model,
        Role.MONITOR: config.monitor_model,
        Role.COVER_JUDGE: config.judge_model,
    }
    return {role: build_client(block, role) for role, block in blocks.items()}
