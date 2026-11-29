"""Shared by every test: no test may reach a real server.

The real clients are tested on `httpx.MockTransport`, which answers a request in
this process. Anything that tried to open a connection would fail here, with a
message that says so, before a byte was sent.
"""

import socket
from typing import Any

import httpx
import pytest


@pytest.fixture(autouse=True)
def no_real_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_request(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a test tried to send a real request to {request.url.host}")

    def refuse_connection(self: socket.socket, address: Any) -> None:
        raise AssertionError(f"a test tried to open a real connection to {address!r}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse_request)
    monkeypatch.setattr(socket.socket, "connect", refuse_connection)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse_connection)
