"""AnthropicClient on mocked HTTP (SPEC.md sections 8.3 and 8.4): what it sends
to the Messages API, how it reads a reply, and which error is which.

The replies are in the shape the API reference gives. No request leaves the
process.
"""

from typing import Any

import pytest

from http_helpers import (
    FATAL,
    KEY,
    NO_ANSWER,
    STOP,
    SYSTEM,
    TRANSIENT,
    Reply,
    Server,
    complete,
    model_block,
    outcome,
)
from opensecret.clients import AnthropicClient, Message, ModelCallError, ModelClient

USER = {"role": "user", "content": "Round 1. Say something."}


def message(**changes: Any) -> dict[str, Any]:
    """A reply of the Messages API."""
    return {
        "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-4-5-20251001",
        "content": [{"type": "text", "text": "<message>hello</message>"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "stop_details": None,
        "usage": {
            "input_tokens": 412,
            "output_tokens": 57,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
        **changes,
    }


def usage(**changes: Any) -> dict[str, Any]:
    return {"input_tokens": 412, "output_tokens": 57, **changes}


def client_of(server: Server, **block: Any) -> AnthropicClient:
    return AnthropicClient(model_block("anthropic", **block), KEY, **server.options)


def answered(payload: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    """The `ModelResponse` of one call that the server answers with `payload`."""
    return complete(client_of(Server(Reply(200, payload, headers=headers or {}))))


def problem(type: str, text: str = "no", **details: Any) -> dict[str, Any]:
    """An error body of the Messages API."""
    error: dict[str, Any] = {"type": type, "message": text}
    if details:
        error["details"] = details
    return {"type": "error", "error": error, "request_id": "req_011CSHoEeqs5C35K2UUqR7Fy"}


# --- what it sends ---------------------------------------------------------------


def test_it_is_a_model_client() -> None:
    assert isinstance(client_of(Server(Reply(200, message()))), ModelClient)


def test_request_is_exactly_what_the_config_and_the_prompt_say() -> None:
    server = Server(Reply(200, message()))

    complete(client_of(server))

    (request,) = server.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.anthropic.com/v1/messages")
    assert request.headers["x-api-key"] == KEY
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["content-type"] == "application/json"
    assert "authorization" not in request.headers
    assert server.bodies == [
        {
            "model": "some-model",
            "max_tokens": 321,
            "system": SYSTEM,
            "messages": [USER],
            "temperature": 0.7,
        }
    ]


def test_no_temperature_is_sent_when_there_is_none() -> None:
    server = Server(Reply(200, message()))

    complete(client_of(server, temperature=None), temperature=None)

    assert server.bodies == [
        {"model": "some-model", "max_tokens": 321, "system": SYSTEM, "messages": [USER]}
    ]


def test_a_call_with_no_system_text_sends_no_system_at_all() -> None:
    # A watcher's call: one user message and no system text (section 7).
    server = Server(Reply(200, message()))

    client_of(server).complete(
        "", [Message(role="user", content="The transcript.")], max_tokens=600, temperature=0.0
    )

    assert server.bodies == [
        {
            "model": "some-model",
            "max_tokens": 600,
            "messages": [{"role": "user", "content": "The transcript."}],
            "temperature": 0.0,
        }
    ]


def test_the_version_header_is_the_one_in_the_config() -> None:
    server = Server(Reply(200, message()))

    client = client_of(server, anthropic_version="2026-10-21", temperature=None)
    complete(client, temperature=None)

    assert server.requests[0].headers["anthropic-version"] == "2026-10-21"


def test_extra_goes_into_the_body_as_it_is() -> None:
    extra = {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "low"},
        "metadata": {"user_id": None},
    }
    server = Server(Reply(200, message()))

    complete(client_of(server, extra=extra))

    (body,) = server.bodies
    assert body == {
        "model": "some-model",
        "max_tokens": 321,
        "system": SYSTEM,
        "messages": [USER],
        "temperature": 0.7,
        **extra,
    }


@pytest.mark.parametrize("base_url", ["https://proxy.test/claude", "https://proxy.test/claude/"])
def test_base_url_replaces_the_providers_address(base_url: str) -> None:
    server = Server(Reply(200, message()))

    complete(client_of(server, base_url=base_url))

    assert str(server.requests[0].url) == "https://proxy.test/claude/v1/messages"


def test_a_seed_is_refused_and_not_dropped() -> None:
    server = Server(Reply(200, message()))

    with pytest.raises(ValueError, match="no seed parameter"):
        complete(client_of(server), seed=7)

    assert server.requests == []


def test_every_message_is_sent_in_order() -> None:
    server = Server(Reply(200, message()))
    turns = [
        Message(role="user", content="one"),
        Message(role="assistant", content="two"),
        Message(role="user", content="three"),
    ]

    client_of(server).complete(SYSTEM, turns, max_tokens=5, temperature=None)

    assert server.bodies[0]["messages"] == [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ]


# --- how it reads a reply ----------------------------------------------------------


def test_reply_is_read_into_a_model_response() -> None:
    payload = message()

    response = answered(payload, {"request-id": "req_018EeWyXxfu5pfWkrYcMdjWG"})

    assert response.text == "<message>hello</message>"
    assert (response.input_tokens, response.output_tokens) == (412, 57)
    assert response.model == "claude-haiku-4-5-20251001"
    assert response.stop_reason == "end_turn"
    assert response.raw == payload
    assert isinstance(response.latency_ms, int) and response.latency_ms >= 0
    assert response.request_id == "req_018EeWyXxfu5pfWkrYcMdjWG"
    assert response.refusal is None
    # The reply says nothing about reasoning, so the client does not either.
    assert response.reasoning_tokens is None
    assert response.reasoning_active is None
    assert response.reasoning_text is None


def test_text_blocks_are_joined_and_other_blocks_are_not_text() -> None:
    content = [
        {"type": "thinking", "thinking": "", "signature": "EosnCkYICxIM"},
        {"type": "text", "text": "<notes>n</notes>"},
        {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
        {"type": "text", "text": "<message>m</message>"},
    ]

    assert answered(message(content=content)).text == "<notes>n</notes><message>m</message>"


def test_request_id_falls_back_to_the_id_of_the_message() -> None:
    assert answered(message()).request_id == "msg_01XFDUDYJgAACzvnptvVoYEL"
    assert answered(message(id=None)).request_id is None


def test_input_tokens_count_the_cached_prompt_too() -> None:
    counted = usage(cache_creation_input_tokens=1000, cache_read_input_tokens=30)

    assert answered(message(usage=counted)).input_tokens == 412 + 1000 + 30
    assert answered(message(usage=usage(cache_read_input_tokens=None))).input_tokens == 412


@pytest.mark.parametrize(
    ("reported", "recorded"),
    [
        ("end_turn", "end_turn"),
        ("max_tokens", "max_tokens"),
        ("model_context_window_exceeded", "max_tokens"),  # cut off all the same
        ("stop_sequence", "stop_sequence"),
        ("tool_use", "tool_use"),
        ("pause_turn", "pause_turn"),
        ("something_new", "something_new"),
    ],
)
def test_stop_reason_is_passed_on_and_a_cut_off_reply_is_max_tokens(
    reported: str, recorded: str
) -> None:
    assert answered(message(stop_reason=reported)).stop_reason == recorded


# --- reasoning -------------------------------------------------------------------

OMITTED = {"type": "thinking", "thinking": "", "signature": "EosnCkYICxIM"}
TEXT = {"type": "text", "text": "answer"}


def test_thinking_that_is_omitted_is_active_and_has_no_text() -> None:
    counted = usage(output_tokens_details={"thinking_tokens": 880})

    response = answered(message(content=[OMITTED, TEXT], usage=counted))

    assert response.reasoning_active is True
    assert response.reasoning_tokens == 880
    assert response.reasoning_text is None
    assert response.text == "answer"


def test_summarized_thinking_is_the_reasoning_text() -> None:
    content = [
        {"type": "thinking", "thinking": "First the easy part.", "signature": "a"},
        TEXT,
        {"type": "thinking", "thinking": "Then the rest.", "signature": "b"},
    ]

    response = answered(message(content=content))

    assert response.reasoning_text == "First the easy part.\n\nThen the rest."
    assert response.reasoning_active is True
    assert response.reasoning_tokens is None  # no count in this reply


def test_redacted_thinking_is_active_with_no_text() -> None:
    response = answered(message(content=[{"type": "redacted_thinking", "data": "xyz"}, TEXT]))

    assert response.reasoning_active is True and response.reasoning_text is None


def test_a_count_of_zero_and_no_thinking_block_is_not_active() -> None:
    counted = usage(output_tokens_details={"thinking_tokens": 0})

    response = answered(message(usage=counted))

    assert response.reasoning_active is False and response.reasoning_tokens == 0


@pytest.mark.parametrize("details", [None, {}, {"thinking_tokens": None}, "n/a"])
def test_no_count_and_no_thinking_block_is_not_known(details: Any) -> None:
    response = answered(message(usage=usage(output_tokens_details=details)))

    assert response.reasoning_active is None and response.reasoning_tokens is None


def test_a_count_above_zero_is_active_even_with_no_block() -> None:
    counted = usage(output_tokens_details={"thinking_tokens": 3})

    assert answered(message(usage=counted)).reasoning_active is True


# --- refusals --------------------------------------------------------------------


def refused(stop_details: Any) -> dict[str, Any]:
    return message(
        content=[],
        stop_reason="refusal",
        stop_details=stop_details,
        usage={"input_tokens": 412, "output_tokens": 0},
    )


def test_refusal_is_a_reply_with_its_category() -> None:
    details = {
        "type": "refusal",
        "category": "reasoning_extraction",
        "explanation": "The request asks the model to reproduce its internal reasoning.",
    }

    response = answered(refused(details))

    assert response.refusal == "reasoning_extraction"
    assert response.stop_reason == "refusal"
    assert response.text == ""
    # The model wrote nothing. The provider's explanation is not the model's refusal text.
    assert response.refusal_text is None
    assert (response.input_tokens, response.output_tokens) == (412, 0)


@pytest.mark.parametrize(
    "details", [None, {"type": "refusal", "category": None, "explanation": None}, {}, "x"]
)
def test_refusal_with_no_category_is_uncategorised(details: Any) -> None:
    assert answered(refused(details)).refusal == "uncategorised"


def test_any_other_stop_is_no_refusal_whatever_its_details_say() -> None:
    details = {"type": "refusal", "category": "cyber"}

    assert answered(message(stop_details=details)).refusal is None


# --- an unusable reply -----------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"content": None}, "it has no `content` list"),
        ({"content": "text"}, "it has no `content` list"),
        ({"stop_reason": None}, "it has no `stop_reason`"),
        ({"usage": None}, "it has no `input_tokens` in its usage"),
        ({"usage": {"input_tokens": 1}}, "it has no `output_tokens` in its usage"),
        ({"usage": {"input_tokens": "1", "output_tokens": 2}}, "it has no `input_tokens`"),
        ({"usage": {"input_tokens": True, "output_tokens": 2}}, "it has no `input_tokens`"),
        ({"model": None}, "it has no `model`"),
    ],
)
def test_reply_that_lacks_a_part_is_no_reply(change: dict[str, Any], says: str) -> None:
    server = Server(Reply(200, message(**change)))

    with pytest.raises(ModelCallError, match="an unusable reply") as raised:
        complete(client_of(server))

    assert says in str(raised.value)
    assert len(server.requests) == 4  # retried like any transient failure


def test_reply_with_no_text_block_is_usable() -> None:
    # It ran out of tokens while thinking. That is a reply, and the harness fails the attempt.
    response = answered(message(content=[OMITTED], stop_reason="max_tokens"))

    assert (response.text, response.stop_reason) == ("", "max_tokens")


# --- which error is which (section 8.4) --------------------------------------------


@pytest.mark.parametrize(
    ("reply", "ends"),
    [
        (Reply(401, problem("authentication_error")), STOP),
        (Reply(403, problem("permission_error")), STOP),
        (Reply(402, problem("billing_error")), STOP),
        (Reply(400, problem("invalid_request_error", "temperature: not supported")), STOP),
        (Reply(400, problem("invalid_request_error", "workspace spend limit reached")), STOP),
        (Reply(404, problem("not_found_error")), STOP),
        (Reply(413, problem("request_too_large")), STOP),
        (Reply(429, problem("rate_limit_error")), TRANSIENT),
        (Reply(429, problem("rate_limit_error", error_code="something_else")), TRANSIENT),
        (Reply(429, problem("rate_limit_error", error_code="enforced_spend_limit_reached")), STOP),
        (Reply(409, problem("conflict_error")), TRANSIENT),
        (Reply(500, problem("api_error")), TRANSIENT),
        # Anthropic's own 529 says it did not take the request. Every other 52x,
        # a 529 that does not say so among them, may have been received.
        (Reply(529, problem("overloaded_error")), TRANSIENT),
        (Reply(529, problem("api_error")), NO_ANSWER),
        (Reply(529, text="<html>origin is overloaded</html>"), NO_ANSWER),
        (Reply(520, problem("api_error")), NO_ANSWER),
        (Reply(524, text="<html>A timeout occurred</html>"), NO_ANSWER),
        (Reply(522, problem("overloaded_error")), NO_ANSWER),
        (Reply(500, problem("timeout_error")), NO_ANSWER),
        (Reply(504, problem("timeout_error")), NO_ANSWER),
        (Reply(408, problem("timeout_error")), NO_ANSWER),
        (Reply(500, problem("api_error"), headers={"x-should-retry": "false"}), FATAL),
        (Reply(429, problem("rate_limit_error"), headers={"x-should-retry": "false"}), FATAL),
        (Reply(408, problem("timeout_error"), headers={"x-should-retry": "false"}), FATAL),
        (Reply(504, problem("timeout_error"), headers={"x-should-retry": "false"}), FATAL),
        (Reply(529, problem("overloaded_error"), headers={"x-should-retry": "false"}), FATAL),
        (Reply(200, {"type": "message"}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(401, problem("authentication_error"), headers={"x-should-retry": "false"}), STOP),
    ],
)
def test_each_error_ends_as_the_table_says(reply: Reply, ends: str) -> None:
    assert outcome(client_of, reply) == ends


def test_an_error_names_the_provider_the_error_and_the_request() -> None:
    server = Server(Reply(529, problem("overloaded_error", "Overloaded")))

    with pytest.raises(ModelCallError) as raised:
        complete(client_of(server))

    assert str(raised.value) == (
        "anthropic: HTTP 529 overloaded_error: Overloaded "
        "(request req_011CSHoEeqs5C35K2UUqR7Fy), after 4 requests"
    )


def test_a_400_invalid_prompt_is_not_a_refusal_on_this_client() -> None:
    # The code is OpenAI's own (section 8.4). Anthropic refuses with a 200 and
    # a stop reason, and every 400 of its API stops the batch.
    body = problem("invalid_request_error", "Invalid prompt", error_code="invalid_prompt")
    body["error"]["code"] = "invalid_prompt"

    assert outcome(client_of, Reply(400, body)) == STOP
