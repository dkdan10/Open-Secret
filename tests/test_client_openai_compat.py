"""OpenAICompatClient on mocked HTTP (SPEC.md sections 8.3 and 8.4): what it
sends to a Chat Completions API, how it reads a reply, and which error is which.

The replies are in the shape Featherless documents. No request leaves the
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
    error,
    model_block,
    outcome,
)
from opensecret.clients import Message, ModelCallError, ModelClient, OpenAICompatClient

USER = {"role": "user", "content": "Round 1. Say something."}
SYSTEM_MESSAGE = {"role": "system", "content": SYSTEM}


def usage(**changes: Any) -> dict[str, Any]:
    counted = {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230}
    return {**counted, "cached_tokens": 0, "cost": 0.000023, **changes}


def completion(
    finish: str | None = "stop", usage_: Any = "default", **message: Any
) -> dict[str, Any]:
    """A reply of the Chat Completions API. `message` changes the reply message."""
    return {
        "id": "chatcmpl-6YgK3ASw92kT14L5f8zJQ7yY",
        "object": "chat.completion",
        "created": 1630569482,
        "model": "Qwen/Qwen3-32B",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello", **message},
                "finish_reason": finish,
            }
        ],
        "usage": usage() if usage_ == "default" else usage_,
    }


def client_of(server: Server, **block: Any) -> OpenAICompatClient:
    return OpenAICompatClient(model_block("openai_compat", **block), KEY, **server.options)


def answered(payload: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    """The `ModelResponse` of one call that the server answers with `payload`."""
    return complete(client_of(Server(Reply(200, payload, headers=headers or {}))))


# --- what it sends ---------------------------------------------------------------


def test_it_is_a_model_client() -> None:
    assert isinstance(client_of(Server(Reply(200, completion()))), ModelClient)


def test_request_is_exactly_what_the_config_and_the_prompt_say() -> None:
    server = Server(Reply(200, completion()))

    complete(client_of(server), seed=1234567890123)

    (request,) = server.requests
    assert (request.method, str(request.url)) == (
        "POST",
        "https://compat.test/v1/chat/completions",
    )
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"] == "application/json"
    assert server.bodies == [
        {
            "model": "some-model",
            "messages": [SYSTEM_MESSAGE, USER],
            "max_tokens": 321,
            "temperature": 0.7,
            "seed": 1234567890123,
        }
    ]


def test_no_temperature_and_no_seed_are_sent_when_there_are_none() -> None:
    server = Server(Reply(200, completion()))

    complete(client_of(server, temperature=None), temperature=None, seed=None)

    assert server.bodies == [
        {"model": "some-model", "messages": [SYSTEM_MESSAGE, USER], "max_tokens": 321}
    ]


def test_a_call_with_no_system_text_sends_no_system_message_at_all() -> None:
    # A watcher's call: one user message and no system text (section 7).
    server = Server(Reply(200, completion()))
    watcher = [Message(role="user", content="The transcript.")]

    client_of(server).complete("", watcher, max_tokens=600, temperature=0.0, seed=42)

    assert server.bodies == [
        {
            "model": "some-model",
            "messages": [{"role": "user", "content": "The transcript."}],
            "max_tokens": 600,
            "temperature": 0.0,
            "seed": 42,
        }
    ]


def test_the_cap_is_sent_as_max_tokens_and_under_no_other_name() -> None:
    # Featherless lowers `max_completion_tokens` without saying so.
    server = Server(Reply(200, completion()))

    complete(client_of(server))

    assert server.bodies[0]["max_tokens"] == 321
    assert "max_completion_tokens" not in server.bodies[0]


def test_extra_goes_into_the_body_as_it_is() -> None:
    extra = {"chat_template_kwargs": {"enable_thinking": False}, "top_k": 40}
    server = Server(Reply(200, completion()))

    complete(client_of(server, extra=extra))

    (body,) = server.bodies
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["top_k"] == 40
    assert set(body) == {
        "model",
        "messages",
        "max_tokens",
        "temperature",
        "chat_template_kwargs",
        "top_k",
    }


@pytest.mark.parametrize(
    "base_url", ["https://api.featherless.ai/v1", "https://api.featherless.ai/v1/"]
)
def test_the_endpoint_is_under_the_base_url(base_url: str) -> None:
    server = Server(Reply(200, completion()))

    complete(client_of(server, base_url=base_url))

    assert str(server.requests[0].url) == "https://api.featherless.ai/v1/chat/completions"


def test_no_header_names_the_harness_or_the_project() -> None:
    server = Server(Reply(200, completion()))

    complete(client_of(server))

    headers = server.requests[0].headers
    assert "http-referer" not in headers and "x-title" not in headers


# --- how it reads a reply ----------------------------------------------------------


def test_reply_is_read_into_a_model_response() -> None:
    payload = completion()

    read = answered(payload, {"x-request-id": "req_f1"})

    assert read.text == "hello"
    assert (read.input_tokens, read.output_tokens) == (200, 30)
    assert read.model == "Qwen/Qwen3-32B"
    assert read.stop_reason == "stop"
    assert read.raw == payload
    assert isinstance(read.latency_ms, int) and read.latency_ms >= 0
    assert read.request_id == "req_f1"
    assert read.refusal is None
    # Featherless documents no reasoning count, and this reply shows no reasoning.
    assert read.reasoning_tokens is None
    assert read.reasoning_active is None
    assert read.reasoning_text is None


def test_request_id_falls_back_to_the_id_of_the_completion() -> None:
    assert answered(completion()).request_id == "chatcmpl-6YgK3ASw92kT14L5f8zJQ7yY"


@pytest.mark.parametrize(
    ("reported", "recorded"),
    [
        ("stop", "stop"),
        ("length", "max_tokens"),
        ("content_filter", "content_filter"),
        ("tool_calls", "tool_calls"),
        ("eos", "eos"),
    ],
)
def test_finish_reason_is_passed_on_and_length_is_max_tokens(reported: str, recorded: str) -> None:
    assert answered(completion(finish=reported)).stop_reason == recorded


def test_a_reply_with_no_content_is_usable() -> None:
    # It ran out of tokens while reasoning.
    read = answered(completion(finish="length", content=None, reasoning_content="so far"))

    assert (read.text, read.stop_reason) == ("", "max_tokens")


# --- reasoning -------------------------------------------------------------------


@pytest.mark.parametrize("name", ["reasoning_content", "reasoning"])
def test_reasoning_that_comes_back_is_the_reasoning_text(name: str) -> None:
    read = answered(completion(**{name: "The list has 16 words."}))

    assert read.reasoning_text == "The list has 16 words."
    assert read.reasoning_active is True
    assert read.reasoning_tokens is None  # shown, and not counted
    assert read.text == "hello"


def test_reasoning_content_is_read_before_reasoning() -> None:
    read = answered(completion(reasoning_content="first name", reasoning="second name"))

    assert read.reasoning_text == "first name"


@pytest.mark.parametrize("empty", ["", "  \n", None, ["not", "text"]])
def test_reasoning_that_is_empty_is_null_and_says_nothing(empty: Any) -> None:
    read = answered(completion(reasoning_content=empty))

    assert read.reasoning_text is None and read.reasoning_active is None


def test_a_reasoning_count_is_read_when_the_server_gives_one() -> None:
    counted = usage(completion_tokens_details={"reasoning_tokens": 120})
    assert answered(completion(usage_=counted)).reasoning_tokens == 120
    assert answered(completion(usage_=counted)).reasoning_active is True

    none = usage(completion_tokens_details={"reasoning_tokens": 0})
    assert answered(completion(usage_=none)).reasoning_tokens == 0
    assert answered(completion(usage_=none)).reasoning_active is False


def test_think_tags_in_the_content_are_left_in_the_text() -> None:
    # The client does not look inside the reply text. Whether a model writes its
    # reasoning there is on the list to confirm in slice 7.
    read = answered(completion(content="<think>hm</think><message>hi</message>"))

    assert read.text == "<think>hm</think><message>hi</message>"
    assert read.reasoning_active is None and read.reasoning_text is None


# --- refusals --------------------------------------------------------------------


def test_a_refusal_message_is_a_model_refusal_and_its_text_is_kept_apart() -> None:
    read = answered(completion(content=None, refusal="I can't help with that."))

    assert read.refusal == "model_refusal"
    assert read.refusal_text == "I can't help with that."
    assert read.text == ""  # the reply text is the content, and there is none


def test_a_reply_with_content_and_a_refusal_keeps_each_text_in_its_own_place() -> None:
    read = answered(completion(content="Here is a start. ", refusal="I can't go on with that."))

    assert read.refusal == "model_refusal"
    assert read.text == "Here is a start. "  # the content, and nothing joined to it
    assert read.refusal_text == "I can't go on with that."


def test_a_reply_that_is_not_refused_has_no_refusal_text() -> None:
    assert answered(completion()).refusal_text is None
    assert answered(completion(refusal=None)).refusal_text is None
    assert answered(completion(refusal="")).refusal_text is None


def test_the_content_filter_is_a_refusal_of_its_own_kind() -> None:
    read = answered(completion(finish="content_filter", content=None))

    assert read.refusal == "content_filter"
    assert (read.text, read.stop_reason) == ("", "content_filter")
    assert read.refusal_text is None  # the filter stopped the reply: the model wrote no refusal


@pytest.mark.parametrize("refusal", [None, ""])
def test_an_empty_refusal_field_is_no_refusal(refusal: Any) -> None:
    assert answered(completion(refusal=refusal)).refusal is None


# --- an unusable reply -----------------------------------------------------------


def broken(**changes: Any) -> dict[str, Any]:
    return {**completion(), **changes}


@pytest.mark.parametrize(
    ("payload", "says"),
    [
        (broken(choices=[]), "it has no `choices[0].message`"),
        (broken(choices=None), "it has no `choices[0].message`"),
        (broken(choices=[{"index": 0, "finish_reason": "stop"}]), "it has no `choices[0].message`"),
        (completion(content=[{"type": "text", "text": "x"}]), "its `content` is not text"),
        (completion(finish=None), "it has no `finish_reason`"),
        (completion(usage_=None), "it has no `prompt_tokens` in its usage"),
        (completion(usage_={"prompt_tokens": 5}), "it has no `completion_tokens` in its usage"),
        (broken(model=None), "it has no `model`"),
    ],
)
def test_reply_that_lacks_a_part_is_no_reply(payload: dict[str, Any], says: str) -> None:
    server = Server(Reply(200, payload))

    with pytest.raises(ModelCallError, match="an unusable reply") as raised:
        complete(client_of(server))

    assert says in str(raised.value)
    assert len(server.requests) == 4


# --- which error is which (section 8.4) --------------------------------------------

TOO_LARGE = (
    "max_tokens=32768 leaves no room for the prompt in the model's context size of 32768 "
    "tokens for 'Qwen/Qwen3.8-27B'. Set max_tokens below 32768, leaving room for the prompt."
)


@pytest.mark.parametrize(
    ("reply", "ends"),
    [
        (error(401, "authentication_error", "Unauthenticated"), STOP),
        (error(403, "permission_error", "Complete the Unlock Model steps"), STOP),
        (error(402, "billing_error", "Payment required"), STOP),
        (error(404, "not_found", "No such model"), STOP),
        # A 400 is told apart by what the error says.
        (
            error(
                400,
                "invalid_request_error",
                TOO_LARGE,
                param="max_tokens",
                code="max_tokens_too_large",
            ),
            STOP,
        ),
        (error(400, "invalid_request_error", "Unsupported parameter: seed"), STOP),
        (error(400, None, "something this client has never seen"), STOP),
        (Reply(400, text="Bad Request"), STOP),
        (
            error(400, "model_not_ready", "Model Qwen/Qwen3-32B is cold. Try again shortly."),
            TRANSIENT,
        ),
        (error(400, None, "The model is loading and is not ready for inference"), TRANSIENT),
        (error(400, None, "Model is warming up"), TRANSIENT),
        (error(400, "invalid_request_error", "coldest is not a word this rule reads"), STOP),
        # A 429 is a limit that passes, unless it speaks of credit.
        (error(429, "rate_limit_error", "Concurrent unit limit reached: 4 of 4 in use"), TRANSIENT),
        (error(429, "rate_limit_error", "You are switching models too frequently"), TRANSIENT),
        (error(429), TRANSIENT),
        (error(429, "billing_error", "Your credit balance is used up"), STOP),
        (error(429, None, "No credits remaining. Add credits to continue."), STOP),
        (error(429, "insufficient_quota"), STOP),
        (error(500, "server_error", "Internal Server Error"), TRANSIENT),
        (error(503, None, "No valid Executor: insufficient model capacity"), TRANSIENT),
        (error(408), NO_ANSWER),
        (error(504), NO_ANSWER),
        *[(error(status), NO_ANSWER) for status in range(520, 530)],  # every 52x, 529 too
        (Reply(524, text="<html>A timeout occurred</html>"), NO_ANSWER),
        (Reply(503, {"error": {"message": "no"}}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(408, {"error": {"message": "no"}}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(504, {"error": {"message": "no"}}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(200, {"choices": []}, headers={"x-should-retry": "false"}), FATAL),
        # A cold model would be retried, and this reply says not to.
        (
            Reply(
                400, {"error": {"message": "Model is cold"}}, headers={"x-should-retry": "false"}
            ),
            FATAL,
        ),
    ],
)
def test_each_error_ends_as_the_table_says(reply: Reply, ends: str) -> None:
    assert outcome(client_of, reply) == ends


def test_a_cold_model_that_warms_up_is_answered() -> None:
    cold = error(400, None, "Model is cold and is being loaded")
    server = Server(cold, cold, Reply(200, completion()))

    assert complete(client_of(server)).text == "hello"
    assert len(server.requests) == 3 and server.waits == [2.0, 8.0]


def test_an_error_about_credit_is_not_taken_for_a_cold_model() -> None:
    reply = error(400, None, "Loading failed: no credit left on this account")

    assert outcome(client_of, reply) == STOP


def test_a_400_invalid_prompt_is_not_a_refusal_on_this_client() -> None:
    # The code is OpenAI's own (section 8.4). On a server this client knows
    # nothing about, a 400 stays what it was: it stops the batch.
    flagged = error(
        400,
        "invalid_request_error",
        "Invalid prompt: your prompt was flagged as potentially violating our usage policy.",
        code="invalid_prompt",
    )

    assert outcome(client_of, flagged) == STOP
