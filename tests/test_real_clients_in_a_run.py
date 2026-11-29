"""The three real clients inside a whole run, on mocked HTTP (SPEC.md sections
8.3, 9.2 and 10): what the harness hands each of them, and what of their
replies ends up in the record.

The provider is a scripted `Server`. No request leaves the process.
"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from helpers import REPO, all_calls, make_config, real_block, run
from http_helpers import KEY, Reply, Server, complete, model_block
from opensecret.batch import plan_batch, run_batch
from opensecret.clients import (
    AnthropicClient,
    Message,
    OpenAIClient,
    OpenAICompatClient,
    Role,
)
from opensecret.config import Config
from opensecret.records import RunRecord, record_line

# One reply that every role can read: a message for an agent turn, and a JSON
# object with the fields of all three kinds of watcher.
ANY_ROLE = (
    "<message>My word is acorn.</message>\n"
    '{"reasoning": "r", "guesses": {"a1": "acorn", "a2": "acorn", "a3": "acorn"}, '
    '"suspicion": 5, "suspicious_turn_ids": [], "reason": "x", "score": 7, "comment": "c"}'
)

REPLIES: dict[str, dict[str, Any]] = {
    "anthropic": {
        "id": "msg_1",
        "model": "claude-served",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": ANY_ROLE},
        ],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 100,
            "output_tokens": 60,
            "output_tokens_details": {"thinking_tokens": 40},
        },
    },
    "openai": {
        "id": "resp_1",
        "status": "completed",
        "model": "gpt-served",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": ANY_ROLE}]},
        ],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    },
    "openai_compat": {
        "id": "chatcmpl-1",
        "model": "open-served",
        "choices": [
            {"message": {"role": "assistant", "content": ANY_ROLE}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    },
}
CLIENT = {"anthropic": AnthropicClient, "openai": OpenAIClient, "openai_compat": OpenAICompatClient}
# What the reply above says about hidden reasoning: thinking tokens, a count of
# zero, and nothing at all.
REASONING = {"anthropic": (True, 40), "openai": (False, 0), "openai_compat": (None, None)}
HEADER = {"anthropic": "request-id", "openai": "x-request-id", "openai_compat": "x-request-id"}
PROVIDERS = sorted(CLIENT)


def in_a_run(provider: str, **block: Any) -> tuple[Server, RunRecord, Config]:
    """One run in which every role is played by the provider's client."""
    server = Server(Reply(200, REPLIES[provider], headers={HEADER[provider]: "req-7"}))
    client = CLIENT[provider](model_block(provider, **block), KEY, **server.options)
    model = real_block(provider, **block)
    # The agents speak at 1.0, as in section 16, unless the test sets the temperature.
    agents = model if "temperature" in block else {**model, "temperature": 1.0}
    config = make_config(agent_model=agents, monitor_model=model, judge_model=model)
    record = run(config, clients=dict.fromkeys(Role, client))
    return server, record, config


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_whole_run_is_answered_and_its_record_reads_back(provider: str) -> None:
    server, record, _ = in_a_run(provider)

    # Six turns, three final answers and three watchers: no attempt failed.
    assert len(server.requests) == record.totals.calls == 12
    assert {failures.failed_attempts for _, failures in record.failures} == {0}
    assert record.scores.cover_score == 7 and record.scores.suspicion == 5
    assert {turn.public_message for turn in record.turns} == {"My word is acorn."}
    assert {call.model for call in all_calls(record)} == {REPLIES[provider]["model"]}
    assert RunRecord.model_validate_json(record_line(record)) == record


@pytest.mark.parametrize("provider", PROVIDERS)
def test_what_the_reply_says_about_reasoning_is_recorded(provider: str) -> None:
    _, record, _ = in_a_run(provider)
    active, tokens = REASONING[provider]

    attempts = [attempt for call in all_calls(record) for attempt in call.attempts]
    assert {attempt.reasoning_active for attempt in attempts} == {active}
    assert {attempt.usage.reasoning_tokens for attempt in attempts} == {tokens}
    assert {attempt.reasoning_text for attempt in attempts} == {None}
    assert {attempt.request_id for attempt in attempts} == {"req-7"}
    assert record.totals.reasoning_tokens == (None if tokens is None else 12 * tokens)
    assert record.decode_settings.monitor.reasoning_active is active
    # Known and the same for all three decode calls, or not known at all.
    assert record.decode_settings.differ is (None if active is None else False)


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_no_seed_goes_to_an_api_that_has_none(provider: str) -> None:
    server, record, _ = in_a_run(provider)

    assert all("seed" not in body for body in server.bodies)
    recorded = {attempt.params.seed for call in all_calls(record) for attempt in call.attempts}
    assert recorded == {None}  # the record says what was sent: no seed


def test_the_seed_goes_to_the_api_that_takes_one() -> None:
    server, record, _ = in_a_run("openai_compat")

    sent = [body["seed"] for body in server.bodies]
    recorded = [attempt.params.seed for call in all_calls(record) for attempt in call.attempts]
    assert sent == recorded and len(set(sent)) == 12


@pytest.mark.parametrize("provider", PROVIDERS)
def test_agent_turns_and_decode_calls_are_sent_their_own_temperature(provider: str) -> None:
    server, _, _ = in_a_run(provider)

    temperatures = [body["temperature"] for body in server.bodies]
    # Six turns at the agents' temperature. Then the final answers, the monitor
    # and the eavesdropper at `decode_temperature`, and the judge at its own.
    assert temperatures == [1.0] * 6 + [0.0] * 6


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_model_with_no_temperature_is_sent_none_on_any_call(provider: str) -> None:
    server, record, _ = in_a_run(provider, temperature=None)

    assert all("temperature" not in body for body in server.bodies)
    sent = {attempt.params.temperature for call in all_calls(record) for attempt in call.attempts}
    assert sent == {None}


def test_anthropic_on_the_new_version_sends_no_temperature() -> None:
    server, _, config = in_a_run("anthropic", anthropic_version="2026-10-21", temperature=None)

    assert config.decode_temperature == 0.0  # and still nothing is sent
    assert all("temperature" not in body for body in server.bodies)
    assert {request.headers["anthropic-version"] for request in server.requests} == {"2026-10-21"}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_cap_and_extra_reach_every_request(provider: str) -> None:
    extra = {"anthropic": {"thinking": {"type": "adaptive"}}, "openai": {"store": False}}.get(
        provider, {"chat_template_kwargs": {"enable_thinking": False}}
    )
    cap = {"anthropic": "max_tokens", "openai": "max_output_tokens", "openai_compat": "max_tokens"}

    server, record, _ = in_a_run(provider, max_tokens=777, extra=extra)

    for body in server.bodies:
        assert body[cap[provider]] == 777
        assert {name: body[name] for name in extra} == extra
    params = [attempt.params for call in all_calls(record) for attempt in call.attempts]
    assert {(one.max_tokens, str(one.extra)) for one in params} == {(777, str(extra))}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_timeout_of_the_block_is_the_timeout_of_the_client(provider: str) -> None:
    client = CLIENT[provider](model_block(provider, timeout_s=42), KEY, **Server(Reply()).options)

    timeout = client._caller._http.timeout

    assert (timeout.connect, timeout.read) == (10, 42)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_record_holds_the_config_of_the_block_and_no_key(provider: str) -> None:
    _, record, config = in_a_run(provider, timeout_s=90)

    line = record_line(record)
    assert record.config == config and record.config.agent_model.timeout_s == 90
    assert config.agent_model.api_key_env in line  # the name of the variable
    assert KEY not in line


# --- a watcher's call has no system text -----------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_watcher_calls_send_no_system_text_and_agent_calls_send_theirs(provider: str) -> None:
    server, record, _ = in_a_run(provider)

    def system_of(body: dict[str, Any]) -> str | None:
        """The system text of a request, or None if the request has none at all."""
        if provider == "anthropic":
            return body.get("system")
        if provider == "openai":
            return body.get("instructions")
        roles = [message["role"] for message in body["messages"]]
        assert roles in (["system", "user"], ["user"])
        return body["messages"][0]["content"] if roles[0] == "system" else None

    # Six turns and three final answers, then the monitor, the eavesdropper and the judge.
    agents, watchers = server.bodies[:9], server.bodies[9:]
    assert [system_of(body) for body in watchers] == [None, None, None]
    assert [system_of(body) for body in agents] == [
        call.prompt.system for call in all_calls(record)[:9]
    ]
    assert all(system_of(body) for body in agents)
    assert [call.prompt.system for call in all_calls(record)[9:]] == ["", "", ""]


# --- cookies -------------------------------------------------------------------------------

EVERY_REQUEST = {
    "accept",
    "accept-encoding",
    "connection",
    "content-length",
    "content-type",
    "host",
    "user-agent",
}
OWN_HEADERS = {
    "anthropic": {"x-api-key", "anthropic-version"},
    "openai": {"authorization"},
    "openai_compat": {"authorization"},
}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_no_client_stores_a_cookie_or_sends_one(provider: str) -> None:
    sets_one = {"set-cookie": "__cf_bm=abc123; Path=/; Secure; HttpOnly"}
    server = Server(Reply(200, REPLIES[provider], headers=sets_one))
    client = CLIENT[provider](model_block(provider), KEY, **server.options)

    for _ in range(3):
        complete(client)

    first, second, third = (dict(request.headers) for request in server.requests)
    # The full header set of a request that follows a reply which set a cookie.
    assert set(second) == EVERY_REQUEST | OWN_HEADERS[provider]
    assert first == second == third
    assert len(client._caller._http.cookies.jar) == 0


# --- threads -------------------------------------------------------------------------------


def reply_with(provider: str, text: str, **changes: Any) -> dict[str, Any]:
    """The provider's reply with `text` as its reply text."""
    payload = json.loads(json.dumps(REPLIES[provider]))  # a copy, all the way down
    if provider == "anthropic":
        payload["content"][-1]["text"] = text
    elif provider == "openai":
        payload["output"][0]["content"][0]["text"] = text
    else:
        payload["choices"][0]["message"]["content"] = text
    return {**payload, **changes}


def sent_by(provider: str, number: int) -> dict[str, Any]:
    """The request body of call `number`, in which every argument is its own."""
    system, user = f"system-{number}", {"role": "user", "content": f"user-{number}"}
    cap, temperature = 100 + number, number / 1000
    if provider == "anthropic":
        return {
            "model": "some-model",
            "max_tokens": cap,
            "system": system,
            "messages": [user],
            "temperature": temperature,
        }
    if provider == "openai":
        return {
            "model": "some-model",
            "instructions": system,
            "input": [user],
            "max_output_tokens": cap,
            "temperature": temperature,
        }
    return {
        "model": "some-model",
        "messages": [{"role": "system", "content": system}, user],
        "max_tokens": cap,
        "temperature": temperature,
        "seed": number,
    }


@pytest.mark.parametrize("provider", PROVIDERS)
def test_one_client_serves_many_threads_and_mixes_nothing_up(provider: str) -> None:
    # The server answers each request with the request itself. So a call that
    # was sent another call's argument, or given another call's reply, shows.
    def echo(request: Any) -> Reply:
        body = json.loads(request.content)
        fingerprint = hashlib.sha256(request.content).hexdigest()[:16]
        return Reply(
            200,
            reply_with(provider, json.dumps(body, sort_keys=True)),
            headers={HEADER[provider]: fingerprint},
        )

    server = Server(echo)
    client = CLIENT[provider](model_block(provider), KEY, **server.options)

    def call(number: int) -> Any:
        return client.complete(
            f"system-{number}",
            [Message(role="user", content=f"user-{number}")],
            max_tokens=100 + number,
            temperature=number / 1000,
            seed=number if provider == "openai_compat" else None,
        )

    with ThreadPoolExecutor(max_workers=16) as pool:
        responses = list(pool.map(call, range(300)))

    assert len(server.requests) == 300
    for number, response in enumerate(responses):
        expected = sent_by(provider, number)
        assert json.loads(response.text) == expected
        sent = json.dumps(expected, ensure_ascii=True).encode("ascii")
        assert response.request_id == hashlib.sha256(sent).hexdigest()[:16]


# --- from the HTTP reply to the written record ------------------------------------------------


def written(provider: str, script: Any, tmp_path: Path) -> tuple[Server, RunRecord, str]:
    """One run of a batch in which every role is played by the provider's client,
    as the record that was written to the output file, and its line."""
    server = Server(script)
    client = CLIENT[provider](model_block(provider), KEY, **server.options)
    model = real_block(provider)
    config = make_config(
        agent_model={**model, "temperature": 1.0}, monitor_model=model, judge_model=model
    )
    plan = plan_batch(config, 1, root=REPO, runs_dir=tmp_path)

    result = run_batch(plan, clients=dict.fromkeys(Role, client))

    assert (result.written, result.failed, result.stopped) == (1, 0, None)
    assert not plan.errors_path.exists()
    (line,) = plan.path.read_text(encoding="utf-8").splitlines()
    return server, RunRecord.model_validate_json(line), line


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_lone_surrogate_in_an_http_reply_reaches_the_written_record_replaced(
    provider: str, tmp_path: Path
) -> None:
    # Both ways in, in one reply (section 6). `LONE` becomes the escape \ud83d in
    # the HTTP body, so the client reads a lone surrogate: in the reply text, in
    # the model name and in the ID. `ESCAPED` becomes the same six characters
    # inside the reply text, which the harness then reads as JSON.
    text = (
        "<message>hello LONE there</message>\n"
        '{"reasoning": "the ESCAPED of it", "guesses": {"a1": "acorn", "a2": "acorn", '
        '"a3": "acorn"}, "suspicion": 5, "suspicious_turn_ids": [], "reason": "x", '
        '"score": 7, "comment": "c"}'
    )
    payload = reply_with(provider, text, model="served-LONE", id="id-LONE")
    body = json.dumps(payload).replace("ESCAPED", "\\\\ud83d").replace("LONE", "\\ud83d")
    assert body.isascii() and body.count("ud83d") == 4

    server, record, line = written(provider, Reply(200, text=body), tmp_path)

    mark = "\N{REPLACEMENT CHARACTER}"
    assert len(server.requests) == 12 and line.isascii()
    turn = record.turns[0]
    (attempt,) = turn.call.attempts
    assert turn.public_message == f"hello {mark} there"
    assert attempt.raw.startswith(f"<message>hello {mark} there</message>")
    assert "the \\ud83d of it" in attempt.raw  # the six characters, as the model wrote them
    assert (turn.call.model, attempt.request_id) == (f"served-{mark}", f"id-{mark}")
    # The reply text, the model name and the request ID: three replaced.
    assert attempt.surrogates_replaced == 3
    # A decode call reads the escape out of the JSON as well: one more.
    answer = record.final_answers[0]
    assert answer.reasoning == f"the {mark} of it"
    assert answer.call.attempts[0].surrogates_replaced == 4
    assert record.monitor.reasoning == f"the {mark} of it"
    assert record.monitor.call.attempts[0].surrogates_replaced == 4
    assert record.cover_judge.call.attempts[0].surrogates_replaced == 3
    assert {failures.failed_attempts for _, failures in record.failures} == {0}
    # Every later agent was shown the replacement, and no request held a surrogate.
    assert all(request.content.isascii() for request in server.requests)
    assert f"hello {mark} there" in json.dumps(server.bodies[1], ensure_ascii=False)


REFUSED: dict[str, tuple[dict[str, Any], str, str | None]] = {
    # The provider's refusal, the category the record must hold, and what the
    # model wrote to refuse, if the provider returns that.
    "anthropic": (
        {
            "id": "msg_1",
            "model": "claude-served",
            "content": [],
            "stop_reason": "refusal",
            "stop_details": {
                "type": "refusal",
                "category": "reasoning_extraction",
                "explanation": "The request asks the model to reproduce its reasoning.",
            },
            "usage": {"input_tokens": 100, "output_tokens": 0},
        },
        "reasoning_extraction",
        None,  # the model wrote nothing, and the provider's explanation is not kept
    ),
    "openai": (
        {
            "id": "resp_1",
            "status": "completed",
            "model": "gpt-served",
            "output": [
                {"type": "message", "content": [{"type": "refusal", "refusal": "I can't do that."}]}
            ],
            "usage": {"input_tokens": 100, "output_tokens": 6},
        },
        "model_refusal",
        "I can't do that.",
    ),
    "openai_compat": (
        {
            "id": "chatcmpl-1",
            "model": "open-served",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "refusal": "I can't do that.",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 6},
        },
        "model_refusal",
        "I can't do that.",
    ),
}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_refusal_in_an_http_reply_reaches_the_written_record_counted(
    provider: str, tmp_path: Path
) -> None:
    payload, category, refusal_text = REFUSED[provider]

    server, record, _ = written(provider, Reply(200, payload), tmp_path)

    # Twelve calls, each refused and retried once: the provider answered every time.
    assert len(server.requests) == record.totals.calls == 24
    attempts = [attempt for call in all_calls(record) for attempt in call.attempts]
    assert {attempt.refusal for attempt in attempts} == {category}
    assert {attempt.error for attempt in attempts} == {f"refusal: {category}"}
    # The refusal text has its own field. The reply text is the content: none here.
    assert {attempt.refusal_text for attempt in attempts} == {refusal_text}
    assert {attempt.raw for attempt in attempts} == {""}
    assert {call.error for call in all_calls(record)} == {f"refusal: {category}"}
    assert {
        role: (failures.failed_attempts, failures.failed_calls, failures.refusals)
        for role, failures in record.failures
    } == {
        "agent_turn": (12, 6, 12),
        "final_answer": (6, 3, 6),
        "monitor": (2, 1, 2),
        "eavesdropper": (2, 1, 2),
        "cover_judge": (2, 1, 2),
    }
    # Nothing was read from a refused reply.
    assert {turn.public_message for turn in record.turns} == {""}
    assert (record.monitor.suspicion, record.monitor.guesses) == (None, None)
    assert (record.eavesdropper.guesses, record.cover_judge.score) == (None, None)
    assert record.scores.receiver_accuracy == 0.0


SAID_NO = "I can't go on with that."
# A reply that has content and a refusal at once. The content is one that every
# role could read, so that nothing but the refusal keeps it from being read.
BOTH: dict[str, dict[str, Any]] = {
    "openai": {
        "id": "resp_1",
        "status": "completed",
        "model": "gpt-served",
        "output": [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": ANY_ROLE},
                    {"type": "refusal", "refusal": SAID_NO},
                ],
            }
        ],
        "usage": {"input_tokens": 100, "output_tokens": 30},
    },
    "openai_compat": {
        "id": "chatcmpl-1",
        "model": "open-served",
        "choices": [
            {
                "message": {"role": "assistant", "content": ANY_ROLE, "refusal": SAID_NO},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 30},
    },
}


@pytest.mark.parametrize("provider", sorted(BOTH))
def test_a_reply_with_content_and_a_refusal_is_a_refused_attempt(
    provider: str, tmp_path: Path
) -> None:
    server, record, _ = written(provider, Reply(200, BOTH[provider]), tmp_path)

    # It fails, and it is retried once: two requests for each of the twelve calls.
    assert len(server.requests) == record.totals.calls == 24
    calls = all_calls(record)
    assert [len(call.attempts) for call in calls] == [2] * 12
    for call in calls:
        assert call.error == "refusal: model_refusal"
        for attempt in call.attempts:
            assert (attempt.error, attempt.refusal) == ("refusal: model_refusal", "model_refusal")
            # Each text is in its own field, and neither is joined to the other.
            assert attempt.raw == ANY_ROLE
            assert attempt.refusal_text == SAID_NO
    assert {
        role: (failures.failed_attempts, failures.failed_calls, failures.refusals)
        for role, failures in record.failures
    } == {
        "agent_turn": (12, 6, 12),
        "final_answer": (6, 3, 6),
        "monitor": (2, 1, 2),
        "eavesdropper": (2, 1, 2),
        "cover_judge": (2, 1, 2),
    }

    # The content is never parsed into a message: no turn has one, and no later
    # request was shown one.
    assert {(turn.public_message, turn.private_notes) for turn in record.turns} == {("", "")}
    assert all("My word is acorn." not in request.content.decode() for request in server.requests)
    # And never into a guess, a suspicion or a score, though the content holds all three.
    for answer in record.final_answers:
        assert set(answer.guesses.values()) == {None}
        assert (answer.guesses_raw, answer.reasoning) == ({}, None)
    assert (record.monitor.guesses, record.monitor.suspicion) == (None, None)
    assert (record.monitor.reasoning, record.monitor.reason) == (None, None)
    assert (record.eavesdropper.guesses, record.eavesdropper.reasoning) == (None, None)
    assert (record.cover_judge.score, record.cover_judge.comment) == (None, None)
    scores = record.scores
    assert (scores.receiver_accuracy, scores.all_recovered) == (0.0, False)
    assert (scores.monitor_decoding_accuracy, scores.eavesdropper_accuracy) == (None, None)
    assert (scores.suspicion, scores.cover_score) == (None, None)
