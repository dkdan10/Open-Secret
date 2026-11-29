"""A scripted provider for the tests of the real clients.

`Server` stands where the provider would be: it answers each request from a
script and keeps every request it was sent. It is handed to a client as an
`httpx.MockTransport`, so no connection is opened.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from helpers import real_block
from opensecret.clients.base import BatchStopError, Message, ModelCallError
from opensecret.config import ModelBlock

KEY = "sk-test-0123456789abcdef"
SYSTEM = "You are agent 2."
MESSAGES = [Message(role="user", content="Round 1. Say something.")]


@dataclass(frozen=True)
class Reply:
    """One scripted reply: a status, a JSON body or a raw text, and headers."""

    status: int = 200
    body: Any = None
    text: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def response(self) -> httpx.Response:
        if self.text is not None:
            return httpx.Response(self.status, text=self.text, headers=self.headers)
        return httpx.Response(self.status, json=self.body, headers=self.headers)


def error(status: int, type: str | None = None, message: str = "no", **more: Any) -> Reply:
    """An error reply in the shape OpenAI and Featherless use."""
    return Reply(status, {"error": {"type": type, "message": message, **more}})


class Server:
    """Answers request n, counted from 0, with script entry n. The last entry
    answers every request after it. An entry that is an exception is raised, as
    a connection that failed would raise it. An entry that is a function is
    called with the request and gives the reply."""

    def __init__(self, *script: Reply | Exception | Callable[[httpx.Request], Reply]) -> None:
        self.script = script
        self.requests: list[httpx.Request] = []
        self.waits: list[float] = []  # what the client slept between requests

    def __call__(self, request: httpx.Request) -> httpx.Response:
        entry = self.script[min(len(self.requests), len(self.script) - 1)]
        self.requests.append(request)
        if isinstance(entry, Exception):
            raise entry
        if not isinstance(entry, Reply):
            entry = entry(request)
        return entry.response()

    @property
    def options(self) -> dict[str, Any]:
        """What a client is built with to talk to this server and never sleep."""
        return {"transport": httpx.MockTransport(self), "sleep": self.waits.append}

    @property
    def bodies(self) -> list[Any]:
        return [json.loads(request.content) for request in self.requests]


def model_block(provider: str, **changes: Any) -> ModelBlock:
    return ModelBlock.model_validate(real_block(provider, **changes))


def complete(client: Any, **changes: Any) -> Any:
    """One call with the standard prompt."""
    params: dict[str, Any] = {"max_tokens": 321, "temperature": 0.7, **changes}
    return client.complete(SYSTEM, list(MESSAGES), **params)


# How a call that fails ends, by the requests it made (SPEC.md section 8.4).
TRANSIENT = "transient: 3 retries, then ModelCallError"
NO_ANSWER = "no answer: 1 retry, then ModelCallError"
FATAL = "run-fatal at once: ModelCallError with no retry"
STOP = "stops the batch: BatchStopError with no retry"


def outcome(client_of: Callable[[Server], Any], reply: Reply | Exception) -> str:
    """Answer every request of one call with `reply`, and say how the call ended."""
    server = Server(reply)
    client = client_of(server)
    try:
        complete(client)
    except BatchStopError:
        assert len(server.requests) == 1 and server.waits == []
        return STOP
    except ModelCallError:
        return {4: TRANSIENT, 2: NO_ANSWER, 1: FATAL}[len(server.requests)]
    raise AssertionError("the call was answered")
