"""The client for an OpenAI-compatible server: the Chat Completions API (SPEC.md
section 8.3). Featherless is one, and it has no Responses API.

It sends `POST <base_url>/chat/completions` with the key as a bearer token. The
body is the model, the messages with the system text as the first one if there
is any, the cap as `max_tokens`, the temperature and the seed if there are any,
and `extra`.

The cap is sent as `max_tokens` and not as `max_completion_tokens`: Featherless
lowers the second without saying so when it is above the model's limit, and
answers the first with a 400.

The error rules are written for Featherless, whose docs describe a cold model
and exhausted credit in prose only. So the client goes by the wording of the
error for those two. Both are on the list to confirm in slice 7 (section 8.2).
"""

import re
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
    message_dicts,
    optional_tokens,
    reasoning_active,
    request_id,
    required_text,
    tokens,
)
from opensecret.clients.openai import CONTENT_FILTER, MODEL_REFUSAL
from opensecret.config import ModelBlock

# A model that is not loaded yet: the request is fine and will work in a while.
_COLD = re.compile(r"\b(?:cold|loading|warming)\b", re.IGNORECASE)
# Credit that is used up. `insufficient` alone is not it: Featherless answers a
# model with no free capacity with "insufficient model capacity", which passes.
_CREDIT = re.compile(
    r"\bcredits?\b|\bbalance\b|\bbilling\b|\bpayment\b|insufficient_quota", re.IGNORECASE
)


def classify(status: int, error: ErrorInfo) -> Kind:
    """What kind of failure an error reply of an OpenAI-compatible server is
    (section 8.4).

    A 429 is a concurrency or model-switch limit, which passes, unless the error
    speaks of credit. A 400 stops the batch unless the error says the model is
    cold or loading: any other 400 would come back on the next run, and one
    that is not recognised is treated as that.
    """
    if status == 402:
        return Kind.STOP
    if status == 429:
        return Kind.STOP if _CREDIT.search(error.said) else Kind.TRANSIENT
    if status == 400:
        cold = _COLD.search(error.said) and not _CREDIT.search(error.said)
        return Kind.TRANSIENT if cold else Kind.STOP
    return by_status(status)


def read(payload: dict[str, Any], headers: httpx.Headers, latency_ms: int) -> ModelResponse:
    """A 200 reply of the Chat Completions API as a `ModelResponse`."""
    choices = payload.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(message, dict):
        raise Unusable("it has no `choices[0].message`")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise Unusable("its `content` is not text")
    # Without a stop value nobody can say whether the reply was cut off.
    stop = required_text(first, "finish_reason")
    usage = payload.get("usage")

    # What the model wrote to refuse is kept apart from the reply text, which is
    # the content alone, whether or not the reply has a refusal as well.
    said_no = message.get("refusal")
    refusal_text = said_no if isinstance(said_no, str) and said_no else None
    refusal = None
    if refusal_text is not None:
        refusal = MODEL_REFUSAL
    elif stop == CONTENT_FILTER:
        refusal = CONTENT_FILTER

    # The field that carries reasoning is not specified. These are the two names
    # in use, and the first that holds any text is read.
    reasoning_text = next(
        (
            message[name]
            for name in ("reasoning_content", "reasoning")
            if isinstance(message.get(name), str) and message[name].strip()
        ),
        None,
    )
    count = optional_tokens(
        usage.get("completion_tokens_details") if isinstance(usage, dict) else None,
        "reasoning_tokens",
    )
    return ModelResponse(
        text=content or "",
        input_tokens=tokens(usage, "prompt_tokens"),
        output_tokens=tokens(usage, "completion_tokens"),
        model=required_text(payload, "model"),
        latency_ms=latency_ms,
        raw=payload,
        stop_reason=STOP_MAX_TOKENS if stop == "length" else stop,
        reasoning_tokens=count,
        reasoning_active=reasoning_active(count, shown=reasoning_text is not None),
        reasoning_text=reasoning_text,
        refusal=refusal,
        refusal_text=refusal_text,
        request_id=request_id(headers, payload),
    )


class OpenAICompatClient:
    """Calls one model of an OpenAI-compatible server through Chat Completions.
    Built from a model block and its API key."""

    def __init__(
        self,
        block: ModelBlock,
        key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if block.base_url is None:
            raise ValueError("an openai_compat model block needs `base_url`")
        self._model = block.model
        self._extra = dict(block.extra)
        self._caller = Caller(
            provider="openai_compat",
            url=f"{block.base_url.rstrip('/')}/chat/completions",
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
        # A call with no system text, a watcher's, has no system message at all.
        first = [{"role": "system", "content": system}] if system else []
        body: dict[str, Any] = {
            "model": self._model,
            "messages": [*first, *message_dicts(messages)],
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if seed is not None:
            body["seed"] = seed
        body.update(self._extra)
        return self._caller.call(body, read)
