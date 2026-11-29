"""The client for Claude models: Anthropic's Messages API (SPEC.md section 8.3).

It sends `POST <base_url>/v1/messages` with the key in `x-api-key` and the
`anthropic-version` the config names. The body is the model, `max_tokens`, the
system text if there is any, the messages, the temperature if there is one,
and `extra`.

The Messages API has no seed. Thinking counts against `max_tokens`, and the raw
reasoning is never returned: a `thinking` block holds a summary, or nothing.
"""

import time
from collections.abc import Callable
from typing import Any

import httpx

from opensecret.clients.base import STOP_MAX_TOKENS, Message, ModelResponse
from opensecret.clients.http import (
    Caller,
    ErrorInfo,
    Kind,
    Unusable,
    by_status,
    joined,
    message_dicts,
    optional_tokens,
    reasoning_active,
    request_id,
    required_text,
    tokens,
)
from opensecret.config import ModelBlock

BASE_URL = "https://api.anthropic.com"

# The stop reasons of a reply that ran out of room: the cap of the request, or
# the context window of the model.
_CUT_OFF = frozenset({"max_tokens", "model_context_window_exceeded"})
# The code a 429 carries when it is a spend cap, which no retry gets past.
_SPEND_CODES = frozenset({"enforced_spend_limit_reached"})
NO_CATEGORY = "uncategorised"  # a refusal that the provider put in no category


def classify(status: int, error: ErrorInfo) -> Kind:
    """What kind of failure an error reply of the Messages API is (section 8.4).

    A 429 is a rate limit unless its error code says it is a spend cap. A 402 is
    a billing problem and every 400 would come back: an invalid request, or a
    spend limit set in the Console.
    """
    if status == 429 and error.code in _SPEND_CODES:
        return Kind.STOP
    if error.type == "timeout_error":
        return Kind.NO_ANSWER
    if status == 529 and error.type == "overloaded_error":
        # Anthropic's own 529: it is overloaded and did not take the request. Any
        # other 52x, a 529 that does not say this among them, may have been received.
        return Kind.TRANSIENT
    return by_status(status)


def read(payload: dict[str, Any], headers: httpx.Headers, latency_ms: int) -> ModelResponse:
    """A 200 reply of the Messages API as a `ModelResponse`."""
    content = payload.get("content")
    if not isinstance(content, list):
        raise Unusable("it has no `content` list")
    stop = required_text(payload, "stop_reason")
    usage = payload.get("usage")

    texts: list[str] = []
    thoughts: list[str] = []
    shown = False
    for block in content:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "thinking":
            shown = True
            if isinstance(block.get("thinking"), str):
                thoughts.append(block["thinking"])
        elif kind == "redacted_thinking":
            shown = True

    refusal = None
    if stop == "refusal":
        details = payload.get("stop_details")
        category = details.get("category") if isinstance(details, dict) else None
        refusal = category if isinstance(category, str) and category else NO_CATEGORY

    # The input is these three counts together: a prompt that was read from the
    # cache, or written to it, is not in `input_tokens`.
    cached = sum(
        optional_tokens(usage, name) or 0
        for name in ("cache_creation_input_tokens", "cache_read_input_tokens")
    )
    count = optional_tokens(
        usage.get("output_tokens_details") if isinstance(usage, dict) else None, "thinking_tokens"
    )
    return ModelResponse(
        text="".join(texts),
        input_tokens=tokens(usage, "input_tokens") + cached,
        output_tokens=tokens(usage, "output_tokens"),
        model=required_text(payload, "model"),
        latency_ms=latency_ms,
        raw=payload,
        stop_reason=STOP_MAX_TOKENS if stop in _CUT_OFF else stop,
        reasoning_tokens=count,
        reasoning_active=reasoning_active(count, shown),
        reasoning_text=joined(thoughts),
        refusal=refusal,
        request_id=request_id(headers, payload),
    )


class AnthropicClient:
    """Calls one Claude model. Built from a model block and its API key."""

    def __init__(
        self,
        block: ModelBlock,
        key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if block.anthropic_version is None:
            raise ValueError("an anthropic model block needs `anthropic_version`")
        base = (block.base_url or BASE_URL).rstrip("/")
        self._model = block.model
        self._extra = dict(block.extra)
        self._caller = Caller(
            provider="anthropic",
            url=f"{base}/v1/messages",
            headers={"x-api-key": key, "anthropic-version": block.anthropic_version},
            key=key,
            timeout_s=block.timeout_s,
            classify=classify,
            transport=transport,
            sleep=sleep,
        )

    def complete(
        self,
        system: str,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float | None,
        seed: int | None = None,
    ) -> ModelResponse:
        if seed is not None:
            raise ValueError(
                "the Messages API has no seed parameter, so the anthropic client cannot "
                "send one. It does not drop it"
            )
        body: dict[str, Any] = {"model": self._model, "max_tokens": max_tokens}
        if system:  # a call with no system text, a watcher's, sends no `system` at all
            body["system"] = system
        body["messages"] = message_dicts(messages)
        if temperature is not None:
            body["temperature"] = temperature
        body.update(self._extra)
        return self._caller.call(body, read)
