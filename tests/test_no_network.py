"""The guard in `conftest.py`: a test that reaches for a real server fails, before
anything is sent. Without it a client built with no mock transport would call
its provider from a test.
"""

import socket

import httpx
import pytest

from http_helpers import KEY, complete, model_block
from opensecret.clients import AnthropicClient, OpenAIClient, OpenAICompatClient


def test_a_real_request_fails_the_test() -> None:
    with pytest.raises(AssertionError, match="a real request to provider.test"):
        httpx.Client().post("https://provider.test/v1/call", json={})


def test_a_real_connection_fails_the_test() -> None:
    with pytest.raises(AssertionError, match="a real connection"):
        socket.create_connection(("127.0.0.1", 9), timeout=1)


@pytest.mark.parametrize(
    ("provider", "client"),
    [
        ("anthropic", AnthropicClient),
        ("openai", OpenAIClient),
        ("openai_compat", OpenAICompatClient),
    ],
)
def test_a_real_client_with_no_mock_transport_cannot_call_its_provider(
    provider: str, client: type
) -> None:
    built = client(model_block(provider), KEY, sleep=lambda seconds: None)

    with pytest.raises(AssertionError, match="a real request to"):
        complete(built)
