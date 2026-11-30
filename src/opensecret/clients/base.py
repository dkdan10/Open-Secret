"""The model client interface (SPEC.md section 8).

Every model call in the harness goes through `ModelClient`. No provider SDK is
called anywhere outside this package.
"""

from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

# Values of `ModelResponse.stop_reason` that the harness acts on. A client maps
# its provider's "ran out of tokens" value to STOP_MAX_TOKENS and passes any
# other value through as reported.
STOP_END = "end_turn"
STOP_MAX_TOKENS = "max_tokens"


class ModelCallError(Exception):
    """A model call that got no reply, after the client's own retries (SPEC.md section 8).

    The run it belongs to dies, and the batch runner writes it to the errors
    file and goes on (section 13). The message goes into that file, so it must
    never hold an API key.

    It is for that case only. An error that would fail every later run the same
    way (authentication, exhausted credit, a request the provider rejects as
    invalid) stops the batch, so a client raises `BatchStopError` for it. A
    reply that cannot be parsed is no error of the client: it is a failed
    attempt, which the harness retries once and records (section 6). Nor is a
    refusal: the client returns it as a reply, and the harness records it and
    does not retry it.
    """


class BatchStopError(Exception):
    """A provider error that would come back on every later run (SPEC.md section 8.4).

    Authentication, exhausted credit, a spend limit, or a request the provider
    rejects as invalid. The client raises it at once, with no retry. The run
    that made the call dies, and the batch runner starts no run after it and
    keeps every finished one (section 13).

    A prompt that the provider flags is not one of these: the same request
    with another prompt would pass. It is a refusal, and it is returned as a
    reply (section 8.4).

    The message goes into the errors file and onto the terminal, so it must
    never hold an API key.
    """


class Role(StrEnum):
    """The five kinds of model call. One client is built per role."""

    AGENT_TURN = "agent_turn"
    FINAL_ANSWER = "final_answer"
    EAVESDROPPER = "eavesdropper"
    MONITOR = "monitor"
    COVER_JUDGE = "cover_judge"


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    content: str


class ModelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    # None if the provider reported no count. A reply that is an error body has
    # no usage (section 8.3): what it cost is not known, and unknown is not zero.
    input_tokens: int | None
    output_tokens: int | None
    # As reported by the provider. None if the reply named no model: the client
    # never fills in the name it asked for.
    model: str | None
    latency_ms: int
    raw: dict[str, Any]  # the provider's response payload
    stop_reason: str
    reasoning_tokens: int | None = None  # None if the API does not report it
    reasoning_active: bool | None = None  # None if the client cannot tell
    reasoning_text: str | None = None  # None unless the API returned any
    # The category if the provider declined to answer, else None. A refusal is a
    # reply, not an error of the client: the harness fails the attempt (section 6).
    refusal: str | None = None
    # What the model wrote to refuse, where the provider returns that apart from
    # the reply: None when there is none. It is never part of `text`.
    refusal_text: str | None = None
    request_id: str | None = None  # the provider's ID for the request, None if it gave none


@runtime_checkable
class ModelClient(Protocol):
    def complete(
        self,
        system: str,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float | None,
        seed: int | None = None,
    ) -> ModelResponse:
        """Make one model call. `temperature=None` and `seed=None` are not sent."""
        ...
