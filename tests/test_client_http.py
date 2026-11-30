"""What the three real clients share (SPEC.md section 8.4): one request, its
retries, the timeout rule and the errors that are raised.

Every request here is answered in this process by a scripted `Server`. The
waits between retries are recorded and never slept.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from http_helpers import KEY, Reply, Server, error
from opensecret.clients.base import BatchStopError, ModelCallError, ModelResponse
from opensecret.clients.http import (
    CONNECT_TIMEOUT_S,
    MAX_ERROR_TEXT,
    RETRY_WAITS,
    Caller,
    ErrorInfo,
    Kind,
    Unusable,
    by_status,
    error_info,
    reasoning_active,
)

URL = "https://provider.test/v1/call"
BODY = {"model": "some-model", "text": "héllo \N{GRINNING FACE}", "nested": {"n": [1, 2.5, None]}}
OK = Reply(200, {"text": "hello"})
BUSY = error(500, "server_error", "try again")


def read(payload: dict[str, Any], headers: httpx.Headers, latency_ms: int) -> ModelResponse:
    if not isinstance(payload.get("text"), str):
        raise Unusable("it has no `text`")
    return ModelResponse(
        text=payload["text"],
        input_tokens=1,
        output_tokens=1,
        model="some-model",
        latency_ms=latency_ms,
        raw=payload,
        stop_reason="end_turn",
    )


def caller(server: Server, **changes: Any) -> Caller:
    options: dict[str, Any] = {
        "provider": "testprovider",
        "url": URL,
        "headers": {"authorization": f"Bearer {KEY}"},
        "key": KEY,
        "timeout_s": 300.0,
        "classify": lambda status, error: by_status(status),
        **server.options,
        **changes,
    }
    return Caller(**options)


def fails(server: Server, kind: type[Exception] = ModelCallError, **changes: Any) -> str:
    """Make the call, which must raise `kind`. Returns the text of the error."""
    with pytest.raises(kind) as raised:
        caller(server, **changes).call(BODY, read)
    assert type(raised.value) is kind
    return str(raised.value)


# --- one request ---------------------------------------------------------------


def test_a_call_that_is_answered_is_one_request_and_no_wait() -> None:
    server = Server(OK)

    response = caller(server).call(BODY, read)

    assert response.text == "hello" and response.raw == {"text": "hello"}
    assert len(server.requests) == 1 and server.waits == []
    request = server.requests[0]
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"] == "application/json"


def test_the_body_is_sent_as_json_and_reads_back_the_same() -> None:
    server = Server(OK)

    caller(server).call(BODY, read)

    assert server.bodies == [BODY]
    assert server.requests[0].content.isascii()  # escaped, so any text can be sent


def test_timeouts_are_explicit() -> None:
    timeout = caller(Server(OK), timeout_s=42.5)._http.timeout

    assert CONNECT_TIMEOUT_S == 10
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (10, 42.5, 42.5, 42.5)


def test_a_redirect_is_not_followed() -> None:
    # The key would go with the request to wherever the redirect points.
    server = Server(Reply(302, text="", headers={"location": "https://elsewhere.test/"}))

    assert "HTTP 302" in fails(server)
    assert {request.url.host for request in server.requests} == {"provider.test"}


# --- cookies -------------------------------------------------------------------


def test_no_cookie_is_stored_and_none_is_sent() -> None:
    sets_one = {"set-cookie": "__cf_bm=abc123; Path=/; Secure; HttpOnly"}
    server = Server(
        Reply(500, {"error": {"message": "busy"}}, headers=sets_one),
        Reply(200, {"text": "hello"}, headers=sets_one),
        Reply(200, {"text": "again"}, headers=sets_one),
    )
    shared = caller(server)

    shared.call(BODY, read)  # two requests: the retry comes after a reply that set a cookie
    shared.call(BODY, read)  # and a second call, after two such replies

    first, second, third = (dict(request.headers) for request in server.requests)
    # The whole header set of every request, by name: nothing is added over time.
    assert sorted(second) == [
        "accept",
        "accept-encoding",
        "authorization",
        "connection",
        "content-length",
        "content-type",
        "host",
        "user-agent",
    ]
    assert first == second == third
    assert len(shared._http.cookies.jar) == 0


# --- retries -------------------------------------------------------------------


def test_the_waits_are_fixed() -> None:
    assert RETRY_WAITS == (2.0, 8.0, 30.0)


def test_a_transient_error_is_retried_until_a_reply_comes() -> None:
    server = Server(BUSY, BUSY, OK)

    assert caller(server).call(BODY, read).text == "hello"
    assert len(server.requests) == 3 and server.waits == [2.0, 8.0]
    assert server.bodies == [BODY] * 3  # every retry sends the same request


def test_after_three_retries_the_call_is_run_fatal() -> None:
    server = Server(BUSY)

    text = fails(server)

    assert len(server.requests) == 4 and server.waits == [2.0, 8.0, 30.0]
    assert text == "testprovider: HTTP 500 server_error: try again, after 4 requests"


@pytest.mark.parametrize(
    "problem",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("nothing was sent"),
        httpx.PoolTimeout("no connection free"),
        httpx.ProxyError("the proxy refused the tunnel"),
        httpx.UnsupportedProtocol("no such scheme"),
        httpx.LocalProtocolError("a header that cannot be sent"),
    ],
)
def test_a_connection_that_could_not_be_made_is_transient(problem: Exception) -> None:
    # Nothing was sent, so a retry cannot be billed twice: the three retries stand.
    assert caller(Server(problem, problem, problem, OK)).call(BODY, read).text == "hello"

    server = Server(problem)
    text = fails(server)
    assert len(server.requests) == 4 and server.waits == [2.0, 8.0, 30.0]
    assert type(problem).__name__ in text and "after 4 requests" in text


@pytest.mark.parametrize("status", [409, 429, 500, 502, 503, 519, 530])
def test_these_statuses_are_transient(status: int) -> None:
    server = Server(error(status))

    fails(server)

    assert len(server.requests) == 4


def test_the_providers_retry_after_is_the_wait() -> None:
    limited = Reply(429, {"error": {"message": "slow down"}}, headers={"retry-after": "7"})
    server = Server(limited, BUSY, limited, OK)

    caller(server).call(BODY, read)

    assert server.waits == [7.0, 8.0, 7.0]


@pytest.mark.parametrize(
    ("asked", "wait"),
    [
        ("600", 60.0),  # never more than a minute
        ("0", 0.0),
        ("1.5", 1.5),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 2.0),  # a date is not read: the fixed wait
        ("-3", 2.0),
        ("nan", 2.0),
        ("soon", 2.0),
    ],
)
def test_retry_after_is_capped_and_a_bad_one_is_ignored(asked: str, wait: float) -> None:
    server = Server(Reply(503, {}, headers={"retry-after": asked}), OK)

    caller(server).call(BODY, read)

    assert server.waits == [wait]


NOT_AGAIN = {"x-should-retry": "false"}


def test_a_reply_that_says_not_to_retry_is_run_fatal_at_once() -> None:
    server = Server(Reply(500, {"error": {"message": "broken"}}, headers=NOT_AGAIN))

    text = fails(server)

    assert len(server.requests) == 1 and server.waits == []
    assert text == "testprovider: HTTP 500: broken. It is not to be retried."


@pytest.mark.parametrize("status", [408, 504, 409, 429, 500, 503, 520, 524, 529, 302])
def test_should_retry_false_is_honoured_on_every_status(status: int) -> None:
    # Statuses that would be retried three times, and ones that would be retried once.
    server = Server(Reply(status, {"error": {"message": "no"}}, headers=NOT_AGAIN))

    text = fails(server)

    assert len(server.requests) == 1 and server.waits == []
    assert text == f"testprovider: HTTP {status}: no. It is not to be retried."


@pytest.mark.parametrize(
    "reply",
    [
        Reply(200, text="<html>not json</html>", headers=NOT_AGAIN),
        Reply(200, {"other": 1}, headers=NOT_AGAIN),
    ],
)
def test_should_retry_false_is_honoured_on_an_unusable_200(reply: Reply) -> None:
    server = Server(reply)

    text = fails(server)

    assert len(server.requests) == 1 and server.waits == []
    assert "an unusable reply" in text and text.endswith("It is not to be retried.")


@pytest.mark.parametrize("header", ["False", " false ", "FALSE"])
def test_should_retry_false_is_read_in_any_letter_case(header: str) -> None:
    server = Server(Reply(503, {}, headers={"x-should-retry": header}))

    fails(server)

    assert len(server.requests) == 1


def test_an_error_that_stops_the_batch_still_stops_it_when_it_says_not_to_retry() -> None:
    server = Server(Reply(401, {"error": {"message": "bad key"}}, headers=NOT_AGAIN))

    assert "would come back on every later run" in fails(server, BatchStopError)
    assert len(server.requests) == 1


def test_should_retry_true_changes_nothing() -> None:
    server = Server(Reply(500, {}, headers={"x-should-retry": "true"}), OK)

    assert caller(server).call(BODY, read).text == "hello"


# --- a request that got no answer ----------------------------------------------
#
# It was sent, or may have been, and no answer came: it timed out, or the
# connection broke once it was made. The provider may bill for it all the same,
# so it is retried once and not three times.

READ_TIMEOUT = httpx.ReadTimeout("no answer in time")
BROKEN = httpx.ReadError("connection reset by peer")


@pytest.mark.parametrize(
    "unanswered",
    [
        READ_TIMEOUT,
        httpx.WriteTimeout("not sent in time"),
        error(408),
        error(504),
        *[error(status) for status in range(520, 530)],  # every 52x
        Reply(524, text="<html>A timeout occurred</html>"),
        BROKEN,
        httpx.WriteError("broken pipe"),
        httpx.CloseError("could not close"),
        httpx.RemoteProtocolError("the server hung up without a reply"),
        httpx.DecodingError("the reply was cut in the middle of its encoding"),
    ],
)
def test_a_request_that_got_no_answer_is_retried_once(unanswered: Reply | Exception) -> None:
    server = Server(unanswered, OK)
    assert caller(server).call(BODY, read).text == "hello"
    assert len(server.requests) == 2 and server.waits == [2.0]

    server = Server(unanswered)
    text = fails(server)
    # The provider may bill for each of them, so there is no third request.
    assert len(server.requests) == 2 and server.waits == [2.0]
    assert "after 2 requests. 2 of them got no answer" in text
    assert "a request that may have been sent is retried once." in text


def test_a_timeout_and_a_broken_connection_say_what_they_were() -> None:
    assert "testprovider: the request timed out (ReadTimeout), after" in fails(Server(READ_TIMEOUT))
    assert "testprovider: the connection broke (ReadError: connection reset by peer), after" in (
        fails(Server(BROKEN))
    )
    refused = fails(Server(httpx.ConnectError("connection refused")))
    assert refused == (
        "testprovider: no connection (ConnectError: connection refused), after 4 requests"
    )


def test_a_timeout_and_a_broken_connection_are_counted_together() -> None:
    server = Server(READ_TIMEOUT, BROKEN, OK)

    text = fails(server)

    assert len(server.requests) == 2
    assert "the connection broke (ReadError" in text and "2 of them got no answer" in text


def test_the_second_unanswered_request_ends_the_call_whatever_came_between() -> None:
    server = Server(BUSY, READ_TIMEOUT, BUSY, BROKEN, OK)

    text = fails(server)

    assert len(server.requests) == 4 and server.waits == [2.0, 8.0, 30.0]
    assert "after 4 requests. 2 of them got no answer" in text


def test_one_unanswered_request_does_not_give_the_call_more_than_three_retries() -> None:
    server = Server(BROKEN, BUSY, BUSY, BUSY, OK)

    text = fails(server)

    assert len(server.requests) == 4
    assert text.endswith("after 4 requests")


def test_a_connection_that_could_not_be_made_is_not_under_the_one_retry_rule() -> None:
    # Nothing was sent, so nothing can be billed: the three retries stand, and
    # they do not use up the one retry of a request that got no answer.
    slow = httpx.ConnectTimeout("no connection in 10 seconds")
    server = Server(slow, slow, READ_TIMEOUT, OK)

    assert caller(server).call(BODY, read).text == "hello"
    assert len(server.requests) == 4


# --- an unusable reply ---------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "says"),
    [
        (Reply(200, text="<html>bad gateway</html>"), "HTTP 200 that is not a JSON object"),
        (Reply(200, text=""), "HTTP 200 that is not a JSON object"),
        (Reply(200, ["a", "list"]), "HTTP 200 that is not a JSON object"),
        (Reply(200, {"other": 1}), "it has no `text`"),
    ],
)
def test_an_unusable_200_is_transient(reply: Reply, says: str) -> None:
    server = Server(reply, reply, OK)
    assert caller(server).call(BODY, read).text == "hello"
    assert server.waits == [2.0, 8.0]

    server = Server(reply)
    text = fails(server)
    assert len(server.requests) == 4
    assert f"an unusable reply: {says}" in text and text.endswith("after 4 requests")


def test_an_unusable_reply_names_its_request() -> None:
    server = Server(Reply(200, {"id": "resp_9"}, headers={"x-request-id": "req_77"}))

    assert "it has no `text` (request req_77)" in fails(server)


# --- errors that stop the batch ------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
def test_these_statuses_stop_the_batch_at_once(status: int) -> None:
    server = Server(error(status, "some_error", "it will not work"))

    text = fails(server, BatchStopError)

    assert len(server.requests) == 1 and server.waits == []
    assert text == (
        f"testprovider: HTTP {status} some_error: it will not work. "
        "The same error would come back on every later run."
    )


def test_the_client_says_what_kind_an_error_is() -> None:
    seen: list[tuple[int, ErrorInfo]] = []

    def classify(status: int, error: ErrorInfo) -> Kind:
        seen.append((status, error))
        return Kind.STOP

    reply = Reply(429, {"error": {"type": "t", "code": "c", "message": "m"}, "request_id": "r1"})
    text = fails(Server(reply), BatchStopError, classify=classify)

    assert seen == [(429, ErrorInfo(type="t", code="c", message="m", request_id="r1"))]
    assert text.startswith("testprovider: HTTP 429 t c: m (request r1).")


# --- an error reply that is a refusal ---------------------------------------------


def refusing(status: int, error: ErrorInfo) -> Kind:
    """A client's rule that names one error code a refusal."""
    return Kind.REFUSED if error.code == "flagged_prompt" else by_status(status)


FLAGGED = Reply(
    400,
    {"error": {"type": "invalid_request_error", "code": "flagged_prompt", "message": "Not this."}},
    headers={"x-request-id": "req_77"},
)


def test_a_refusal_is_the_reply_of_the_call_and_nothing_is_raised() -> None:
    server = Server(FLAGGED)

    reply = caller(server, classify=refusing).call(BODY, read)

    assert isinstance(reply, ModelResponse)
    # The category is the provider's error code, and it is the stop value too.
    assert (reply.refusal, reply.stop_reason) == ("flagged_prompt", "flagged_prompt")
    assert (reply.text, reply.refusal_text, reply.request_id) == ("", "Not this.", "req_77")
    # An error body names no model and reports no usage: nothing is filled in.
    assert (reply.model, reply.input_tokens, reply.output_tokens) == (None, None, None)
    assert reply.raw == FLAGGED.body
    assert len(server.requests) == 1 and server.waits == []


def test_a_refusal_is_never_sent_again_whatever_the_reply_says_about_retrying() -> None:
    for header in ("false", "true"):
        server = Server(Reply(400, FLAGGED.body, headers={"x-should-retry": header}))

        reply = caller(server, classify=refusing).call(BODY, read)

        assert reply.refusal == "flagged_prompt"
        assert len(server.requests) == 1 and server.waits == []


def test_a_refusal_after_a_retry_ends_the_call_with_the_refusal() -> None:
    server = Server(BUSY, BUSY, FLAGGED)

    reply = caller(server, classify=refusing).call(BODY, read)

    assert reply.refusal == "flagged_prompt"
    assert len(server.requests) == 3 and server.waits == list(RETRY_WAITS[:2])


def test_a_refusal_with_no_code_is_named_by_its_type_and_one_with_neither_is_refused() -> None:
    always = lambda status, error: Kind.REFUSED  # noqa: E731
    by_type = Reply(400, {"error": {"type": "policy_error", "message": "no"}})
    bare = Reply(400, text="no")

    assert caller(Server(by_type), classify=always).call(BODY, read).refusal == "policy_error"
    reply = caller(Server(bare), classify=always).call(BODY, read)
    assert (reply.refusal, reply.refusal_text, reply.raw) == ("refused", "no", {})


def test_the_refusal_text_is_cleaned_like_any_error_text() -> None:
    long = "x" * (MAX_ERROR_TEXT + 50)
    body = {"error": {"code": "flagged_prompt", "message": f"key {KEY}\n{long}"}}

    reply = caller(Server(Reply(400, body)), classify=refusing).call(BODY, read)

    assert reply.refusal_text is not None
    assert KEY not in reply.refusal_text and "\n" not in reply.refusal_text
    assert reply.refusal_text.startswith("key [api key] xxx")
    assert len(reply.refusal_text) == MAX_ERROR_TEXT and reply.refusal_text.endswith("...")


def test_the_request_id_of_a_refusal_comes_from_the_body_or_else_the_header() -> None:
    in_body = Reply(
        400, {**FLAGGED.body, "request_id": "req_body"}, headers={"x-request-id": "req_header"}
    )
    neither = Reply(400, FLAGGED.body)

    assert caller(Server(in_body), classify=refusing).call(BODY, read).request_id == "req_body"
    assert caller(Server(FLAGGED), classify=refusing).call(BODY, read).request_id == "req_77"
    assert caller(Server(neither), classify=refusing).call(BODY, read).request_id is None


def test_no_client_calls_a_plain_400_a_refusal() -> None:
    # `by_status` never says so: a client must name the code.
    assert Kind.REFUSED not in {by_status(status) for status in range(100, 600)}
    assert [kind.value for kind in Kind] == [
        "transient",
        "no answer",
        "run-fatal",
        "stops the batch",
        "refused",
    ]


# --- what an error may hold ------------------------------------------------------


@pytest.mark.parametrize("status", [401, 500])
def test_an_error_never_holds_the_key(status: int) -> None:
    # Some providers repeat the key they were sent in their error.
    kind = BatchStopError if status == 401 else ModelCallError
    server = Server(error(status, "bad", f"Incorrect API key provided: {KEY}. Bearer {KEY}"))

    text = fails(server, kind)

    assert KEY not in text
    assert "Incorrect API key provided: [api key]. Bearer [api key]" in text


def test_a_connection_error_never_holds_the_key() -> None:
    server = Server(httpx.ConnectError(f"cannot reach host with header {KEY}"))

    text = fails(server)

    assert KEY not in text and "[api key]" in text


def test_an_error_is_one_line_and_not_too_long() -> None:
    server = Server(error(400, "bad", "line one\nline two\r\n" + "x" * 5000))

    text = fails(server, BatchStopError)

    assert "\n" not in text and "\r" not in text
    assert "line one line two" in text
    assert len(text) == MAX_ERROR_TEXT and text.endswith("...")


def test_an_error_that_is_not_json_is_still_reported() -> None:
    server = Server(Reply(502, text="<html>\n<h1>Bad Gateway</h1>\n</html>"))

    assert "HTTP 502: <html> <h1>Bad Gateway</h1> </html>" in fails(server)


def test_a_lone_surrogate_in_an_error_can_still_be_written_down() -> None:
    reply = Reply(500, text='{"error": {"message": "bad \\ud83d char"}}')

    text = fails(Server(reply))

    assert "bad \N{REPLACEMENT CHARACTER} char" in text
    assert json.loads(json.dumps(text)) == text
    text.encode("utf-8")


def test_an_error_names_the_request_from_the_header_if_the_body_has_none() -> None:
    reply = Reply(500, {"error": {"message": "m"}}, headers={"request-id": "req_42"})

    assert "HTTP 500: m (request req_42)" in fails(Server(reply))


# --- the helpers -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (408, Kind.NO_ANSWER),
        (504, Kind.NO_ANSWER),
        (409, Kind.TRANSIENT),
        (429, Kind.TRANSIENT),
        (500, Kind.TRANSIENT),
        (519, Kind.TRANSIENT),
        *[(status, Kind.NO_ANSWER) for status in range(520, 530)],  # every 52x
        (530, Kind.TRANSIENT),
        (599, Kind.TRANSIENT),
        (400, Kind.STOP),
        (401, Kind.STOP),
        (402, Kind.STOP),
        (403, Kind.STOP),
        (404, Kind.STOP),
        (499, Kind.STOP),
        (204, Kind.TRANSIENT),  # not an error and not a reply
        (302, Kind.TRANSIENT),
    ],
)
def test_kind_by_status(status: int, kind: Kind) -> None:
    assert by_status(status) is kind


def test_error_info_reads_both_shapes() -> None:
    anthropic = {
        "type": "error",
        "error": {
            "type": "rate_limit_error",
            "message": "You have reached your API usage limits",
            "details": {"error_code": "enforced_spend_limit_reached"},
        },
        "request_id": "req_1",
    }
    assert error_info(anthropic, "") == ErrorInfo(
        type="rate_limit_error",
        code="enforced_spend_limit_reached",
        message="You have reached your API usage limits",
        request_id="req_1",
    )
    openai = {"error": {"type": "insufficient_quota", "code": "c", "message": "m", "param": None}}
    assert error_info(openai, "") == ErrorInfo("insufficient_quota", "c", "m", None)
    assert error_info(openai, "").said == "insufficient_quota c m"


@pytest.mark.parametrize(
    ("body", "raw", "message"),
    [
        (None, " plain text ", "plain text"),
        ({"error": "a bare string"}, "ignored", "a bare string"),
        ({"detail": "other shape"}, '{"detail": "other shape"}', '{"detail": "other shape"}'),
        ([1, 2], "[1, 2]", "[1, 2]"),
        ({"error": {"message": 5, "type": None}}, "", ""),
    ],
)
def test_error_info_of_a_reply_in_no_known_shape(body: Any, raw: str, message: str) -> None:
    assert error_info(body, raw) == ErrorInfo(None, None, message, None)


@pytest.mark.parametrize(
    ("count", "shown", "active"),
    [
        (120, False, True),
        (120, True, True),
        (0, True, True),  # the reply shows reasoning, whatever the count says
        (None, True, True),
        (0, False, False),
        (None, False, None),  # no count and nothing shown: the client cannot tell
    ],
)
def test_reasoning_active_comes_from_the_reply(
    count: int | None, shown: bool, active: bool | None
) -> None:
    assert reasoning_active(count, shown) is active


def test_a_caller_needs_a_key() -> None:
    with pytest.raises(ValueError, match="needs an API key"):
        caller(Server(OK), key="")


# --- threads -------------------------------------------------------------------


def test_one_caller_serves_many_threads_and_mixes_nothing_up() -> None:
    # Every request is answered with its own number. Every third one fails first.
    seen: set[int] = set()

    def echo(request: httpx.Request) -> Reply:
        number = json.loads(request.content)["n"]
        if number % 3 == 0 and number not in seen:
            seen.add(number)
            return BUSY
        return Reply(200, {"text": f"reply-{number}"})

    server = Server(echo)
    shared = caller(server)

    def call(number: int) -> str:
        return shared.call({"n": number}, read).text

    with ThreadPoolExecutor(max_workers=16) as pool:
        replies = list(pool.map(call, range(200)))

    assert replies == [f"reply-{number}" for number in range(200)]
    assert len(server.requests) == 200 + len(range(0, 200, 3))
