"""What the three real clients share: one request, its retries, and the kinds of
failure (SPEC.md section 8.4).

The clients make their HTTP calls with `httpx` and nothing else. No provider SDK
sits in between, so the only retries and the only timeouts are the ones written
here, and the request body is exactly what a client built.

A call that fails is one of four kinds:

- transient: retried up to `len(RETRY_WAITS)` times, then `ModelCallError`;
- no answer: the request was sent, or may have been, and no answer came. It
  timed out, or the connection broke once it was made. Retried
  `MAX_NO_ANSWER_RETRIES` times at most, because the provider may still bill
  for a request it received;
- run-fatal at once: `ModelCallError` with no retry, for a reply that says it
  should not be retried;
- stops the batch: `BatchStopError` at once.

An error reply can also be none of these: a refusal. The provider answered, and
its answer is that it will not take this prompt. The request is not broken and
the same request with another prompt would pass, so the call has not failed. It
gets its reply, a `ModelResponse` with the error code as its `refusal`, and
nothing is retried.

Each client says which of the five an error reply is, from the status and the
error body. Nothing here is random: the waits are fixed.
"""

import http.cookiejar
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

import httpx

from opensecret.clients.base import BatchStopError, Message, ModelCallError, ModelResponse
from opensecret.surrogates import replace_lone_surrogates

CONNECT_TIMEOUT_S = 10.0
RETRY_WAITS = (2.0, 8.0, 30.0)  # seconds before the first, second and third retry
MAX_RETRY_AFTER_S = 60.0  # the most a provider's `retry-after` is obeyed
MAX_NO_ANSWER_RETRIES = 1
MAX_ERROR_TEXT = 500  # characters of an error that are kept

# What `httpx` raises when a connection could not be made, to the provider or to
# a proxy on the way, or was never tried. Nothing was sent, so a retry cannot be
# billed twice. Every other failure of a request is on a connection that was made.
NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
)

# Where a provider puts its ID for a request. Anthropic uses the first, OpenAI the second.
REQUEST_ID_HEADERS = ("request-id", "x-request-id")


class Kind(Enum):
    TRANSIENT = "transient"
    NO_ANSWER = "no answer"
    FATAL = "run-fatal"
    STOP = "stops the batch"
    # Not a failed call: the error reply is the provider declining this prompt.
    REFUSED = "refused"


class Unusable(Exception):
    """A 200 reply that cannot be used: it lacks the text, the usage, the stop value
    or the model name, or the provider says in it that the request failed.

    It is no reply, so the request is retried like any transient failure.
    """


@dataclass(frozen=True)
class ErrorInfo:
    """What an error reply says, read from the two shapes the providers use.

    Anthropic: `{"error": {"type", "message", "details": {"error_code"}}, "request_id"}`.
    OpenAI and Featherless: `{"error": {"type", "code", "message"}}`.
    """

    type: str | None
    code: str | None
    message: str
    request_id: str | None

    @property
    def said(self) -> str:
        """Everything the error says, for a client that has to go by its wording."""
        return " ".join(part for part in (self.type, self.code, self.message) if part)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def error_info(body: Any, raw: str) -> ErrorInfo:
    """Read an error reply. `body` is the reply as JSON, or None if it is not JSON."""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        details = error.get("details")
        code = _text(error.get("code"))
        if code is None and isinstance(details, dict):
            code = _text(details.get("error_code"))
        return ErrorInfo(
            type=_text(error.get("type")),
            code=code,
            message=_text(error.get("message")) or "",
            request_id=_text(body.get("request_id")),
        )
    # Not the shape of an API error: a proxy's page, or a bare string.
    message = error if isinstance(error, str) else raw
    return ErrorInfo(type=None, code=None, message=message.strip(), request_id=None)


def by_status(status: int) -> Kind:
    """The kind of a failed request, for a status that the provider's own rules
    do not tell apart.

    A 429 is transient here. Each client first checks whether its 429 is a spend
    limit or exhausted credit, which stop the batch. Every 52x is a request that
    may have been received: Anthropic's client first checks for its own 529.
    """
    if status in (408, 504):
        return Kind.NO_ANSWER  # the provider says the request timed out on its side
    if 520 <= status <= 529:
        # Sent by what stands in front of a provider, when the provider's own server
        # gave no usable answer: it may have received the request all the same.
        return Kind.NO_ANSWER
    if status in (409, 429) or status >= 500:
        return Kind.TRANSIENT
    if 400 <= status < 500:
        return Kind.STOP  # 401, 403, and every 4xx that would come back the same
    return Kind.TRANSIENT  # not an error status and not a 200: no reply


def reasoning_active(count: int | None, shown: bool) -> bool | None:
    """Whether hidden reasoning was active, from the reply alone (section 8.3).

    True if the provider counted reasoning tokens or the reply shows reasoning.
    False if it counted none and showed none. None if it gave no count and
    showed nothing: the client cannot tell.
    """
    if shown or (count is not None and count > 0):
        return True
    return False if count is not None else None


def tokens(usage: Any, name: str) -> int:
    """A token count that a reply must have, or `Unusable`."""
    value = usage.get(name) if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        raise Unusable(f"it has no `{name}` in its usage")
    return value


def optional_tokens(holder: Any, name: str) -> int | None:
    """A token count that a reply may have: None if the provider did not give it."""
    value = holder.get(name) if isinstance(holder, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def required_text(payload: dict[str, Any], name: str) -> str:
    """A text field that a reply must have, or `Unusable`."""
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise Unusable(f"it has no `{name}`")
    return value


def joined(parts: list[str]) -> str | None:
    """Reasoning text from its parts, or None if there is none to speak of."""
    text = "\n\n".join(part for part in parts if part.strip())
    return text or None


def request_id(headers: httpx.Headers, payload: Any) -> str | None:
    """The provider's ID for a request: its request-ID header, or else the `id` of
    the response. None if it gave neither."""
    for name in REQUEST_ID_HEADERS:
        if headers.get(name):
            return headers[name]
    return _text(payload.get("id")) if isinstance(payload, dict) else None


@dataclass(frozen=True)
class _Failure:
    kind: Kind
    what: str
    wait: float | None = None  # what the provider's `retry-after` asked for


# Reads a 200 reply into a `ModelResponse`: the payload, the headers, the latency.
Reader = Callable[[dict[str, Any], httpx.Headers, int], ModelResponse]
# Says what kind of failure an error reply is: the status and what the error says.
Classifier = Callable[[int, ErrorInfo], Kind]


class Caller:
    """One endpoint of one provider, called with one key.

    It holds one `httpx.Client`, which is safe to use from several threads, and
    nothing that a call could change. So one `Caller` serves every run of a batch.

    The key goes into the header it was built with and nowhere else. If it turns
    up in the text of an error, it is cut out before the error is raised.
    """

    def __init__(
        self,
        *,
        provider: str,
        url: str,
        headers: dict[str, str],
        key: str,
        timeout_s: float,
        classify: Classifier,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not key:
            raise ValueError("a client needs an API key")
        self._provider = provider
        self._url = url
        self._headers = {**headers, "content-type": "application/json"}
        self._key = key
        self._classify = classify
        self._sleep = sleep
        # Every timeout is written out: 10 seconds to connect, and `timeout_s` for
        # each other wait. Redirects are not followed, so the key goes to one host.
        # No cookie is kept: one would be state that a call leaves for the next,
        # and a header the config never asked for.
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout_s, connect=CONNECT_TIMEOUT_S),
            transport=transport,
            follow_redirects=False,
            cookies=_no_cookies(),
        )

    def call(self, body: dict[str, Any], read: Reader) -> ModelResponse:
        """Send `body` and read the reply, with the retries of section 8.4.

        Raises `ModelCallError` if the call still has no reply after its
        retries, and `BatchStopError` for an error that every later run would
        hit too.
        """
        content = json.dumps(body, ensure_ascii=True, allow_nan=False).encode("ascii")
        retries = unanswered = 0
        while True:
            outcome = self._once(content, read)
            if isinstance(outcome, ModelResponse):
                return outcome
            requests = retries + 1
            if outcome.kind is Kind.STOP:
                raise BatchStopError(
                    self._clean(
                        f"{self._provider}: {outcome.what}. "
                        "The same error would come back on every later run."
                    )
                )
            if outcome.kind is Kind.FATAL:
                raise ModelCallError(
                    self._clean(f"{self._provider}: {outcome.what}. It is not to be retried.")
                )
            if outcome.kind is Kind.NO_ANSWER:
                unanswered += 1
                if unanswered > MAX_NO_ANSWER_RETRIES:
                    raise ModelCallError(
                        self._clean(
                            f"{self._provider}: {outcome.what}, after {requests} requests. "
                            f"{unanswered} of them got no answer, and a request that may "
                            "have been sent is retried once."
                        )
                    )
            if retries == len(RETRY_WAITS):
                raise ModelCallError(
                    self._clean(f"{self._provider}: {outcome.what}, after {requests} requests")
                )
            self._sleep(RETRY_WAITS[retries] if outcome.wait is None else outcome.wait)
            retries += 1

    def _once(self, content: bytes, read: Reader) -> ModelResponse | _Failure:
        """One request: the reply, or what went wrong."""
        started = time.monotonic()
        try:
            response = self._http.post(self._url, content=content, headers=self._headers)
        except NOT_SENT as problem:
            # The connection could not be made, so nothing was sent.
            return _Failure(Kind.TRANSIENT, f"no connection ({type(problem).__name__}: {problem})")
        except httpx.TimeoutException as problem:
            return _Failure(Kind.NO_ANSWER, f"the request timed out ({type(problem).__name__})")
        except httpx.RequestError as problem:
            # Anything else went wrong on a connection that was made: it broke while
            # the request was sent or the reply was read, or the reply made no sense.
            return _Failure(
                Kind.NO_ANSWER, f"the connection broke ({type(problem).__name__}: {problem})"
            )
        latency_ms = round((time.monotonic() - started) * 1000)
        status = response.status_code
        # A reply can say that the request is not to be sent again. That holds for
        # every provider and every status, a 200 that cannot be used among them.
        final = response.headers.get("x-should-retry", "").strip().lower() == "false"
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if status == 200:
            unusable = Kind.FATAL if final else Kind.TRANSIENT
            if not isinstance(payload, dict):
                return _Failure(unusable, "an unusable reply: HTTP 200 that is not a JSON object")
            try:
                return read(payload, response.headers, latency_ms)
            except Unusable as problem:
                reference = _reference(request_id(response.headers, payload))
                return _Failure(unusable, f"an unusable reply: {problem}{reference}")

        error = error_info(payload, response.text)
        kind = self._classify(status, error)
        found = error.request_id or request_id(response.headers, None)
        if kind is Kind.REFUSED:
            # The provider's answer to this prompt. It is a reply, whatever the
            # reply says about retrying: a refusal is never sent again.
            return self._refusal(error, payload, found, latency_ms)
        if final and kind is not Kind.STOP:  # an error that stops the batch still stops it
            kind = Kind.FATAL
        label = " ".join(part for part in (error.type, error.code) if part)
        reference = _reference(found)
        what = f"HTTP {status}{' ' + label if label else ''}: {error.message}{reference}"
        return _Failure(kind, what, wait=_retry_after(response.headers))

    def _refusal(
        self, error: ErrorInfo, payload: Any, found: str | None, latency_ms: int
    ) -> ModelResponse:
        """An error reply that is a refusal, as the reply of its call (section 8.3).

        The category is the provider's error code. The reply has no text, and
        what the provider wrote to refuse is the refusal text, cleaned like any
        error text. An error body names no model and reports no usage, so
        those are None: nothing is filled in.
        """
        category = error.code or error.type or Kind.REFUSED.value
        return ModelResponse(
            text="",
            input_tokens=None,
            output_tokens=None,
            model=None,
            latency_ms=latency_ms,
            raw=payload if isinstance(payload, dict) else {},
            stop_reason=category,
            refusal=category,
            refusal_text=self._clean(error.message) or None,
            request_id=found,
        )

    def _clean(self, text: str) -> str:
        """The text of an error, safe to write down: no key, no lone surrogate, one
        line, and not too long."""
        text = text.replace(self._key, "[api key]")
        text, _ = replace_lone_surrogates(text)
        text = " ".join(text.split())
        return text if len(text) <= MAX_ERROR_TEXT else text[: MAX_ERROR_TEXT - 3] + "..."


def _no_cookies() -> http.cookiejar.CookieJar:
    """A cookie jar that takes no cookie from any host, so none is stored and none
    is sent back."""
    return http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))


def _reference(found: str | None) -> str:
    return f" (request {found})" if found else ""


def _retry_after(headers: httpx.Headers) -> float | None:
    """The wait a provider asked for, in seconds, up to `MAX_RETRY_AFTER_S`.

    None if it asked for none, or wrote the header as a date.
    """
    try:
        asked = float(headers.get("retry-after", ""))
    except ValueError:
        return None
    if not asked >= 0:  # a negative number, or NaN
        return None
    return min(asked, MAX_RETRY_AFTER_S)


def message_dicts(messages: list[Message]) -> list[dict[str, str]]:
    """The messages of a call, as every one of the three APIs takes them."""
    return [{"role": message.role, "content": message.content} for message in messages]
