"""OpenAIClient on mocked HTTP (SPEC.md sections 8.3 and 8.4): what it sends to
the Responses API, how it reads a reply, and which error is which.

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
    error,
    model_block,
    outcome,
)
from opensecret.clients import Message, ModelCallError, ModelClient, OpenAIClient

USER = {"role": "user", "content": "Round 1. Say something."}


def text_item(text: str = "hello") -> dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def reasoning_item(*summary: str, content: tuple[str, ...] = ()) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [{"type": "summary_text", "text": text} for text in summary],
        "encrypted_content": "gAAAAAB...",
    }
    if content:
        item["content"] = [{"type": "reasoning_text", "text": text} for text in content]
    return item


def usage(reasoning: int | None = 0, **changes: Any) -> dict[str, Any]:
    counted: dict[str, Any] = {"input_tokens": 300, "output_tokens": 40, "total_tokens": 340}
    if reasoning is not None:
        counted["output_tokens_details"] = {"reasoning_tokens": reasoning}
    return {**counted, **changes}


def response(**changes: Any) -> dict[str, Any]:
    """A reply of the Responses API."""
    return {
        "id": "resp_67c9fdcecf488190bdd9a0409de3a1ec",
        "object": "response",
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "model": "gpt-5.4-mini-2026-03-17",
        "output": [text_item()],
        "usage": usage(),
        **changes,
    }


def incomplete(reason: str | None, **changes: Any) -> dict[str, Any]:
    details = None if reason is None else {"reason": reason}
    return response(status="incomplete", incomplete_details=details, **changes)


def client_of(server: Server, **block: Any) -> OpenAIClient:
    return OpenAIClient(model_block("openai", **block), KEY, **server.options)


def answered(payload: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    """The `ModelResponse` of one call that the server answers with `payload`."""
    return complete(client_of(Server(Reply(200, payload, headers=headers or {}))))


# --- what it sends ---------------------------------------------------------------


def test_it_is_a_model_client() -> None:
    assert isinstance(client_of(Server(Reply(200, response()))), ModelClient)


def test_request_is_exactly_what_the_config_and_the_prompt_say() -> None:
    server = Server(Reply(200, response()))

    complete(client_of(server))

    (request,) = server.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.openai.com/v1/responses")
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"] == "application/json"
    assert server.bodies == [
        {
            "model": "some-model",
            "instructions": SYSTEM,
            "input": [USER],
            "max_output_tokens": 321,  # the config's max_tokens, under this API's name
            "temperature": 0.7,
        }
    ]


def test_no_temperature_is_sent_when_there_is_none() -> None:
    server = Server(Reply(200, response()))

    complete(client_of(server, temperature=None), temperature=None)

    assert server.bodies == [
        {"model": "some-model", "instructions": SYSTEM, "input": [USER], "max_output_tokens": 321}
    ]


def test_a_call_with_no_system_text_sends_no_instructions_at_all() -> None:
    # A watcher's call: one user message and no system text (section 7).
    server = Server(Reply(200, response()))
    watcher = [Message(role="user", content="The transcript.")]

    client_of(server).complete("", watcher, max_tokens=600, temperature=0.0)

    assert server.bodies == [
        {
            "model": "some-model",
            "input": [{"role": "user", "content": "The transcript."}],
            "max_output_tokens": 600,
            "temperature": 0.0,
        }
    ]


def test_extra_goes_into_the_body_as_it_is() -> None:
    extra = {"store": False, "reasoning": {"effort": "low", "summary": "auto"}}
    server = Server(Reply(200, response()))

    complete(client_of(server, extra=extra))

    (body,) = server.bodies
    assert body["store"] is False
    assert body["reasoning"] == {"effort": "low", "summary": "auto"}
    assert set(body) == {
        "model",
        "instructions",
        "input",
        "max_output_tokens",
        "temperature",
        "store",
        "reasoning",
    }


def test_nothing_is_sent_that_the_config_did_not_ask_for() -> None:
    # `store` is the config's to say. The client does not add it, or anything else.
    server = Server(Reply(200, response()))

    complete(client_of(server))

    assert "store" not in server.bodies[0] and "stream" not in server.bodies[0]


@pytest.mark.parametrize(
    "base_url", ["https://proxy.test/openai/v1", "https://proxy.test/openai/v1/"]
)
def test_base_url_replaces_the_providers_address(base_url: str) -> None:
    server = Server(Reply(200, response()))

    complete(client_of(server, base_url=base_url))

    assert str(server.requests[0].url) == "https://proxy.test/openai/v1/responses"


def test_a_seed_is_refused_and_not_dropped() -> None:
    server = Server(Reply(200, response()))

    with pytest.raises(ValueError, match="no seed parameter"):
        complete(client_of(server), seed=7)

    assert server.requests == []


# --- how it reads a reply ----------------------------------------------------------


def test_reply_is_read_into_a_model_response() -> None:
    payload = response()

    read = answered(payload, {"x-request-id": "req_abc123"})

    assert read.text == "hello"
    assert (read.input_tokens, read.output_tokens) == (300, 40)
    assert read.model == "gpt-5.4-mini-2026-03-17"
    assert read.stop_reason == "completed"
    assert read.raw == payload
    assert isinstance(read.latency_ms, int) and read.latency_ms >= 0
    assert read.request_id == "req_abc123"
    assert read.refusal is None
    assert read.reasoning_tokens == 0
    assert read.reasoning_active is False  # a count of zero, and no reasoning item
    assert read.reasoning_text is None


def test_request_id_falls_back_to_the_id_of_the_response() -> None:
    assert answered(response()).request_id == "resp_67c9fdcecf488190bdd9a0409de3a1ec"


def test_output_text_parts_are_joined_and_other_items_are_not_text() -> None:
    first = text_item("one ")
    first["content"].append({"type": "output_text", "text": "two ", "annotations": []})
    output = [reasoning_item(), first, {"type": "function_call", "name": "x"}, text_item("three")]

    assert answered(response(output=output)).text == "one two three"


@pytest.mark.parametrize(
    ("payload", "recorded"),
    [
        (response(), "completed"),
        (incomplete("max_output_tokens"), "max_tokens"),
        (incomplete("content_filter"), "content_filter"),
        (incomplete("max_messages"), "max_messages"),
        (incomplete("steered"), "steered"),
        (incomplete(None), "incomplete"),
        (incomplete("something_new"), "something_new"),
    ],
)
def test_stop_reason_is_the_status_or_the_reason_it_is_incomplete(
    payload: dict[str, Any], recorded: str
) -> None:
    assert answered(payload).stop_reason == recorded


def test_reply_cut_off_while_reasoning_has_no_text_and_is_usable() -> None:
    cut = incomplete("max_output_tokens", output=[reasoning_item()], usage=usage(reasoning=40))

    read = answered(cut)

    assert (read.text, read.stop_reason) == ("", "max_tokens")
    assert read.reasoning_active is True and read.reasoning_tokens == 40


# --- reasoning -------------------------------------------------------------------


def test_reasoning_with_no_summary_is_active_and_has_no_text() -> None:
    read = answered(response(output=[reasoning_item(), text_item()], usage=usage(reasoning=256)))

    assert read.reasoning_active is True
    assert read.reasoning_tokens == 256
    assert read.reasoning_text is None


def test_summary_that_was_asked_for_is_the_reasoning_text() -> None:
    output = [reasoning_item("Looked at the list.", "Picked a word."), text_item()]

    read = answered(response(output=output, usage=usage(reasoning=90)))

    assert read.reasoning_text == "Looked at the list.\n\nPicked a word."


def test_reasoning_content_is_read_too() -> None:
    output = [reasoning_item("summary", content=("the reasoning itself",)), text_item()]

    assert answered(response(output=output)).reasoning_text == "summary\n\nthe reasoning itself"


def test_a_reasoning_item_is_active_whatever_the_count_says() -> None:
    read = answered(response(output=[reasoning_item(), text_item()], usage=usage(reasoning=0)))

    assert read.reasoning_active is True


@pytest.mark.parametrize("counted", [usage(reasoning=None), usage(output_tokens_details=None)])
def test_no_count_and_no_reasoning_item_is_not_known(counted: dict[str, Any]) -> None:
    read = answered(response(usage=counted))

    assert read.reasoning_active is None and read.reasoning_tokens is None


# --- refusals --------------------------------------------------------------------


def test_a_refusal_part_is_a_model_refusal_and_its_text_is_kept_apart() -> None:
    item = text_item()
    item["content"] = [{"type": "refusal", "refusal": "I can't help with that."}]

    read = answered(response(output=[item]))

    assert read.refusal == "model_refusal"
    assert read.refusal_text == "I can't help with that."
    assert read.text == ""  # the reply text is the output text, and there is none
    assert read.stop_reason == "completed"


def test_a_reply_with_output_text_and_a_refusal_keeps_each_text_in_its_own_place() -> None:
    item = text_item("Here is a start. ")
    item["content"].append({"type": "refusal", "refusal": "I can't go on with that."})

    read = answered(response(output=[item]))

    assert read.refusal == "model_refusal"
    assert read.text == "Here is a start. "  # the output text, and nothing joined to it
    assert read.refusal_text == "I can't go on with that."


def test_a_reply_that_is_not_refused_has_no_refusal_text() -> None:
    assert answered(response()).refusal_text is None


def test_the_content_filter_is_a_refusal_of_its_own_kind() -> None:
    read = answered(incomplete("content_filter", output=[]))

    assert read.refusal == "content_filter"
    assert (read.text, read.stop_reason) == ("", "content_filter")
    assert read.refusal_text is None  # the filter stopped the reply: the model wrote no refusal


def test_a_reply_cut_off_on_tokens_is_no_refusal() -> None:
    assert answered(incomplete("max_output_tokens")).refusal is None


# --- an unusable reply -----------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"status": "queued"}, "its status is `queued`"),
        ({"status": "in_progress"}, "its status is `in_progress`"),
        ({"status": "cancelled"}, "its status is `cancelled`"),
        ({"status": None}, "its status is `None`"),
        ({"output": None}, "it has no `output` list"),
        ({"usage": None}, "it has no `input_tokens` in its usage"),
        ({"usage": {"input_tokens": 3}}, "it has no `output_tokens` in its usage"),
        ({"model": ""}, "it has no `model`"),
    ],
)
def test_reply_that_lacks_a_part_is_no_reply(change: dict[str, Any], says: str) -> None:
    server = Server(Reply(200, response(**change)))

    with pytest.raises(ModelCallError, match="an unusable reply") as raised:
        complete(client_of(server))

    assert says in str(raised.value)
    assert len(server.requests) == 4


def test_a_response_that_failed_is_no_reply() -> None:
    failed = response(
        status="failed",
        output=[],
        usage=None,
        error={"code": "server_error", "message": "The model failed to generate a response."},
    )
    server = Server(Reply(200, failed), Reply(200, response()))

    assert complete(client_of(server)).text == "hello"  # retried, and then answered
    assert len(server.requests) == 2

    server = Server(Reply(200, failed))
    with pytest.raises(ModelCallError) as raised:
        complete(client_of(server))
    assert "the response failed: server_error: The model failed to generate" in str(raised.value)
    assert len(server.requests) == 4


# --- which error is which (section 8.4) --------------------------------------------


@pytest.mark.parametrize(
    ("reply", "ends"),
    [
        (
            error(
                401, "invalid_request_error", "Incorrect API key provided", code="invalid_api_key"
            ),
            STOP,
        ),
        (error(403, "unsupported_country_region_territory"), STOP),
        (error(400, "invalid_request_error", "Unsupported parameter: temperature"), STOP),
        (
            error(404, "invalid_request_error", "The model does not exist", code="model_not_found"),
            STOP,
        ),
        (error(429, "insufficient_quota", code="credit_balance_exhausted"), STOP),
        (error(429, "insufficient_quota", code="organization_spend_limit_exceeded"), STOP),
        (error(429, "insufficient_quota", code="project_spend_limit_exceeded"), STOP),
        (error(429, "insufficient_quota", code="organization_usage_limit_exceeded"), STOP),
        (error(429, "insufficient_quota", code="insufficient_quota"), STOP),
        (error(429, "insufficient_quota"), STOP),
        (error(429, None, code="insufficient_quota"), STOP),
        # A rate limit ends in `_limit_exceeded` too, and it passes.
        (error(429, "rate_limit_error", code="rate_limit_exceeded"), TRANSIENT),
        (error(429, "rate_limit_error", code="slow_down"), TRANSIENT),
        (error(429, "rate_limit_error"), TRANSIENT),
        (error(429), TRANSIENT),
        (error(500, "server_error"), TRANSIENT),
        (error(503, "service_unavailable_error", code="server_is_overloaded"), TRANSIENT),
        (error(409), TRANSIENT),
        (error(408), NO_ANSWER),
        (error(504), NO_ANSWER),
        *[(error(status), NO_ANSWER) for status in range(520, 530)],  # every 52x, 529 too
        (Reply(524, text="<html>A timeout occurred</html>"), NO_ANSWER),
        (Reply(500, {"error": {"message": "no"}}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(408, {"error": {"message": "no"}}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(504, {"error": {"message": "no"}}, headers={"x-should-retry": "false"}), FATAL),
        (Reply(200, {"status": "queued"}, headers={"x-should-retry": "false"}), FATAL),
    ],
)
def test_each_error_ends_as_the_table_says(reply: Reply, ends: str) -> None:
    assert outcome(client_of, reply) == ends


def test_credit_codes_stop_the_batch_only_on_a_429() -> None:
    # On a 500 the same words are a server error like any other.
    assert outcome(client_of, error(500, "insufficient_quota")) == TRANSIENT


# --- a prompt that OpenAI flags: HTTP 400 `invalid_prompt` (sections 8.3 and 8.4) ---

# The reply of the probe of 2026-11-30, as the errors file of that batch has it.
FLAGGED_MESSAGE = (
    "Invalid prompt: your prompt was flagged as potentially violating our usage policy. "
    "Please try again with a different prompt: "
    "https://platform.openai.com/docs/guides/reasoning#advice-on-prompting"
)
FLAGGED = Reply(
    400,
    {
        "error": {
            "message": FLAGGED_MESSAGE,
            "type": "invalid_request_error",
            "param": None,
            "code": "invalid_prompt",
        }
    },
    headers={"x-request-id": "req_e4bcc50b3daf44c7babb7bf69527caaf"},
)


def test_a_flagged_prompt_is_a_refusal_of_the_attempt_and_no_error_of_the_call() -> None:
    server = Server(FLAGGED)

    reply = complete(client_of(server))  # it is answered: nothing is raised

    assert (reply.refusal, reply.stop_reason) == ("invalid_prompt", "invalid_prompt")
    # What the provider wrote to refuse is the refusal text. There is no reply text.
    assert (reply.text, reply.refusal_text) == ("", FLAGGED_MESSAGE)
    assert reply.request_id == "req_e4bcc50b3daf44c7babb7bf69527caaf"
    assert reply.raw == FLAGGED.body
    assert (reply.reasoning_tokens, reply.reasoning_active, reply.reasoning_text) == (
        None,
        None,
        None,
    )


def test_a_flagged_prompt_is_sent_once_and_never_again() -> None:
    server = Server(FLAGGED)

    complete(client_of(server))

    assert len(server.requests) == 1 and server.waits == []


def test_nothing_is_made_up_for_a_reply_that_names_no_model_and_reports_no_usage() -> None:
    server = Server(FLAGGED)

    reply = complete(client_of(server))

    # Not the model that was asked for, and not 0 tokens: OpenAI reported neither.
    assert server.bodies[0]["model"] == "some-model"
    assert reply.model is None
    assert (reply.input_tokens, reply.output_tokens) == (None, None)


def test_a_flagged_prompt_is_a_refusal_even_if_the_reply_says_not_to_retry() -> None:
    final = Reply(400, FLAGGED.body, headers={"x-should-retry": "false"})
    server = Server(final)

    reply = complete(client_of(server))

    assert reply.refusal == "invalid_prompt"
    assert reply.request_id is None  # this reply gave no ID, in a header or in its body
    assert len(server.requests) == 1


def test_a_flag_that_follows_a_rate_limit_is_still_the_reply_of_the_call() -> None:
    server = Server(error(429, "rate_limit_error", code="rate_limit_exceeded"), FLAGGED)

    reply = complete(client_of(server))

    assert reply.refusal == "invalid_prompt"
    assert len(server.requests) == 2 and server.waits == [2.0]


def test_the_key_is_cut_out_of_a_refusal_text_and_the_text_is_one_line() -> None:
    body = {
        "error": {
            "type": "invalid_request_error",
            "code": "invalid_prompt",
            "message": f"Invalid prompt for key {KEY}:\n  flagged.\tTry another.",
        }
    }

    reply = complete(client_of(Server(Reply(400, body))))

    assert reply.refusal_text == "Invalid prompt for key [api key]: flagged. Try another."
    assert KEY not in repr(reply.model_dump(exclude={"raw"}))


def test_a_flag_with_no_message_has_no_refusal_text() -> None:
    body = {"error": {"type": "invalid_request_error", "code": "invalid_prompt", "message": ""}}

    reply = complete(client_of(Server(Reply(400, body))))

    assert (reply.refusal, reply.refusal_text) == ("invalid_prompt", None)


@pytest.mark.parametrize(
    ("reply", "ends"),
    [
        # It is the code on a 400 that makes it a flag. The same code on another
        # status is that status, and the same words under another code are a 400.
        (error(429, "invalid_request_error", FLAGGED_MESSAGE, code="invalid_prompt"), TRANSIENT),
        (error(500, "invalid_request_error", FLAGGED_MESSAGE, code="invalid_prompt"), TRANSIENT),
        (error(403, "invalid_request_error", FLAGGED_MESSAGE, code="invalid_prompt"), STOP),
        (error(400, "invalid_request_error", FLAGGED_MESSAGE), STOP),
        (error(400, "invalid_request_error", FLAGGED_MESSAGE, code="invalid_value"), STOP),
        (error(400, "invalid_prompt", FLAGGED_MESSAGE), STOP),  # the type, not the code
        (error(400, "invalid_request_error", FLAGGED_MESSAGE, code="Invalid_Prompt"), STOP),
        (Reply(400, text=FLAGGED_MESSAGE), STOP),
    ],
)
def test_only_a_400_with_the_code_invalid_prompt_is_a_flag(reply: Reply, ends: str) -> None:
    assert outcome(client_of, reply) == ends


def test_every_other_400_still_stops_the_batch_at_once() -> None:
    for code in ("unsupported_parameter", "context_length_exceeded", "invalid_json", None):
        reply = error(400, "invalid_request_error", "Bad request", code=code)
        assert outcome(client_of, reply) == STOP, code


def test_classify_names_the_flag_and_nothing_else_a_refusal() -> None:
    from opensecret.clients.http import ErrorInfo, Kind
    from opensecret.clients.openai import INVALID_PROMPT, classify

    def kind(status: int, code: str | None) -> Kind:
        return classify(
            status, ErrorInfo(type="invalid_request_error", code=code, message="", request_id=None)
        )

    assert INVALID_PROMPT == "invalid_prompt"
    assert kind(400, "invalid_prompt") is Kind.REFUSED
    refused = [
        (status, code)
        for status in (400, 401, 403, 404, 409, 429, 500, 529)
        for code in ("invalid_prompt", "content_filter", "model_refusal", None)
        if kind(status, code) is Kind.REFUSED
    ]
    assert refused == [(400, "invalid_prompt")]
