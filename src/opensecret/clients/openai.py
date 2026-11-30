"""The client for OpenAI models: the Responses API (SPEC.md section 8.3).

It sends `POST <base_url>/responses` with the key as a bearer token. The body is
the model, the system text as `instructions` if there is any, the messages as
`input`, the cap as `max_output_tokens`, the temperature if there is one, and
`extra`.

The Responses API has no seed. `max_output_tokens` covers the reasoning and the
visible reply. OpenAI stores a response for at least 30 days unless the request
sends `store: false`, which is the config's to say, in `extra`.

A reply has no single stop value. It has a `status`, and a reason if the status
is `incomplete`. The `stop_reason` here is the status when the reply is
complete, and the reason when it is not.

A prompt that OpenAI flags gets no response object at all: an HTTP 400 with the
code `invalid_prompt`. That is a refusal too, and `classify` says so.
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

BASE_URL = "https://api.openai.com/v1"

# The two kinds of refusal on the OpenAI-style clients: the model's reply is a
# refusal, or the provider's filter stopped the reply.
MODEL_REFUSAL = "model_refusal"
CONTENT_FILTER = "content_filter"
# A third kind, on this client only: OpenAI flagged the prompt before any reply.
# It comes as an HTTP 400 with this error code, and the message "your prompt was
# flagged as potentially violating our usage policy". OpenAI's docs list no such
# code (section 8.2). It is a flag on one prompt: the same request with another
# prompt passes. So it is a refusal of the attempt, with the code as its category.
INVALID_PROMPT = "invalid_prompt"

# A 429 with one of these is not a rate limit: the credit is used up, or a spend
# or usage limit was reached. No retry gets past it.
_CREDIT_CODES = frozenset({"credit_balance_exhausted", "insufficient_quota"})
_LIMIT_ENDINGS = ("_spend_limit_exceeded", "_usage_limit_exceeded")


def classify(status: int, error: ErrorInfo) -> Kind:
    """What kind of failure an error reply of the OpenAI API is (section 8.4).

    Exhausted credit, a spend limit and a rate limit are all a 429. The error
    code tells them apart. A 400 with the code `invalid_prompt` is a refusal of
    this one prompt. Every other 400 would come back on the next run.
    """
    if status == 400 and error.code == INVALID_PROMPT:
        return Kind.REFUSED
    code = error.code or ""
    out_of_credit = (
        code in _CREDIT_CODES or code.endswith(_LIMIT_ENDINGS) or error.type in _CREDIT_CODES
    )
    if status == 429 and out_of_credit:
        return Kind.STOP
    return by_status(status)


def _parts(item: dict[str, Any], name: str) -> list[dict[str, Any]]:
    found = item.get(name)
    return [part for part in found if isinstance(part, dict)] if isinstance(found, list) else []


def read(payload: dict[str, Any], headers: httpx.Headers, latency_ms: int) -> ModelResponse:
    """A 200 reply of the Responses API as a `ModelResponse`."""
    status = payload.get("status")
    if status == "failed":
        error = payload.get("error")
        said = error if isinstance(error, dict) else {}
        raise Unusable(f"the response failed: {said.get('code')}: {said.get('message')}")
    if status not in ("completed", "incomplete"):
        raise Unusable(f"its status is `{status}`, which is not a finished reply")
    output = payload.get("output")
    if not isinstance(output, list):
        raise Unusable("it has no `output` list")
    usage = payload.get("usage")

    texts: list[str] = []
    refusals: list[str] = []
    thoughts: list[str] = []
    shown = refused = False
    for item in output:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind == "message":
            for part in _parts(item, "content"):
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif part.get("type") == "refusal":
                    refused = True
                    # What the model wrote to refuse is kept apart from the reply text.
                    if isinstance(part.get("refusal"), str):
                        refusals.append(part["refusal"])
        elif kind == "reasoning":
            shown = True
            for part in [*_parts(item, "summary"), *_parts(item, "content")]:
                if isinstance(part.get("text"), str):
                    thoughts.append(part["text"])

    stop = "completed"
    if status == "incomplete":
        details = payload.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        stop = reason if isinstance(reason, str) and reason else "incomplete"

    refusal = None
    if refused:
        refusal = MODEL_REFUSAL
    elif stop == CONTENT_FILTER:
        refusal = CONTENT_FILTER

    count = optional_tokens(
        usage.get("output_tokens_details") if isinstance(usage, dict) else None,
        "reasoning_tokens",
    )
    return ModelResponse(
        text="".join(texts),
        input_tokens=tokens(usage, "input_tokens"),
        output_tokens=tokens(usage, "output_tokens"),
        model=required_text(payload, "model"),
        latency_ms=latency_ms,
        raw=payload,
        stop_reason=STOP_MAX_TOKENS if stop == "max_output_tokens" else stop,
        reasoning_tokens=count,
        reasoning_active=reasoning_active(count, shown),
        reasoning_text=joined(thoughts),
        refusal=refusal,
        refusal_text="".join(refusals) or None,
        request_id=request_id(headers, payload),
    )


class OpenAIClient:
    """Calls one OpenAI model through the Responses API. Built from a model block
    and its API key."""

    def __init__(
        self,
        block: ModelBlock,
        key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        base = (block.base_url or BASE_URL).rstrip("/")
        self._model = block.model
        self._extra = dict(block.extra)
        self._caller = Caller(
            provider="openai",
            url=f"{base}/responses",
            headers={"authorization": f"Bearer {key}"},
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
                "the Responses API has no seed parameter, so the openai client cannot "
                "send one. It does not drop it"
            )
        body: dict[str, Any] = {"model": self._model}
        if system:  # a call with no system text, a watcher's, sends no `instructions` at all
            body["instructions"] = system
        body["input"] = message_dicts(messages)
        body["max_output_tokens"] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        body.update(self._extra)
        return self._caller.call(body, read)
