"""Model clients. `build_client` is the one place a client is made from config."""

from opensecret.clients.base import Message, ModelClient, ModelResponse, Role
from opensecret.clients.fake import FakeClient
from opensecret.config import ModelBlock

__all__ = ["FakeClient", "Message", "ModelClient", "ModelResponse", "Role", "build_client"]


def build_client(block: ModelBlock, role: Role) -> ModelClient:
    """Build the client that plays `role` from a model block."""
    if block.provider == "fake":
        return FakeClient(role, block.script, model=block.model)
    raise NotImplementedError(
        f"provider `{block.provider}` is not built yet (SPEC.md section 14, slice 6)"
    )
