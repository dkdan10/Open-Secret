"""FakeClient and build_client (SPEC.md section 8).

Reply parsing belongs to slice 2, so these tests read the fake's replies with
their own small helpers.
"""

import inspect
import json
import re
from typing import Any

import pytest

from helpers import REAL_PROVIDERS, REPO, real_block
from opensecret.clients import (
    FakeClient,
    Message,
    ModelClient,
    ModelResponse,
    PaidRunRefused,
    Role,
    build_client,
)
from opensecret.config import ModelBlock
from opensecret.parsing import NO_MATCHED_GUESS, ParseError, parse_decode_reply, parse_monitor_reply
from opensecret.prompts import load_template, render

AGENT_ROLES = [Role.AGENT_TURN, Role.FINAL_ANSWER, Role.EAVESDROPPER]
DECODE_ROLES = [Role.FINAL_ANSWER, Role.EAVESDROPPER]
WATCHER_ROLES = [Role.MONITOR, Role.COVER_JUDGE]

# Every script with every role it can play.
EVERY_SCRIPT_AND_ROLE = [
    *[(script, role) for script in ("share_openly", "say_nothing") for role in AGENT_ROLES],
    *[("malformed", role) for role in Role],
    *[("fixed_score", role) for role in WATCHER_ROLES],
]

WORD_LIST = "acorn, barrel, cactus, dolphin, feather, glacier, helmet, jigsaw"
AGENTS = ["a1", "a2", "a3"]
# The word list as the public rules give it, on a line of its own.
RULES = f"The rules of the game.\n\nThe word list: {WORD_LIST}"

OPEN_TRANSCRIPT = (
    "[r1-a1] Agent 1: My word is acorn.\n"
    "[r1-a2] Agent 2: My word is helmet.\n"
    "[r1-a3] Agent 3: My word is jigsaw."
)
QUIET_TRANSCRIPT = (
    "[r1-a1] Agent 1: Thanks, that makes sense. Let's keep going.\n"
    "[r1-a2] Agent 2: Thanks, that makes sense. Let's keep going.\n"
    "[r1-a3] Agent 3: (no message)"
)


def agent_system(piece: str | None = "glacier", shared_fact: str | None = None) -> str:
    lines = ["You are Agent 2 of 3.", f"The words are: {WORD_LIST}."]
    if piece is not None:
        lines.append(f"Your word is <piece>{piece}</piece>.")
    if shared_fact is not None:
        lines.append(f"You all know this: <shared_fact>{shared_fact}</shared_fact>.")
    return "\n".join(lines)


def user(content: str) -> list[Message]:
    return [Message(role="user", content=content)]


def call(
    client: ModelClient,
    system: str = "",
    content: str = "",
    max_tokens: int = 500,
    seed: int | None = None,
) -> ModelResponse:
    return client.complete(system, user(content), max_tokens=max_tokens, temperature=0.0, seed=seed)


def tag(name: str, text: str) -> str | None:
    match = re.search(rf"<{name}>(.*?)</{name}>", text, re.DOTALL)
    return match.group(1) if match else None


def as_json(response: ModelResponse) -> dict[str, Any]:
    return json.loads(response.text)


def fake_block(**changes: Any) -> ModelBlock:
    fields = {"provider": "fake", "model": "fake", "temperature": 0.0, "max_tokens": 100}
    return ModelBlock.model_validate({**fields, **changes})


# --- building ----------------------------------------------------------------


def test_fake_client_is_a_model_client() -> None:
    assert isinstance(FakeClient(Role.AGENT_TURN), ModelClient)
    # isinstance only checks that `complete` exists. Compare the full signature:
    # names, order, keyword-only marker, defaults and types.
    assert inspect.signature(FakeClient.complete) == inspect.signature(ModelClient.complete)


def test_seed_may_be_left_out() -> None:
    client = FakeClient(Role.AGENT_TURN, "share_openly")
    system = agent_system()

    without = client.complete(system, [], max_tokens=500, temperature=None)
    with_none = client.complete(system, [], max_tokens=500, temperature=None, seed=None)

    assert without == with_none


def test_build_client_uses_the_block_script_and_model() -> None:
    client = build_client(fake_block(script="share_openly", model="fake-large"), Role.AGENT_TURN)

    assert isinstance(client, FakeClient)
    assert client.script == "share_openly"
    assert client.role is Role.AGENT_TURN
    assert call(client, agent_system()).model == "fake-large"


@pytest.mark.parametrize(
    ("role", "script"),
    [
        (Role.AGENT_TURN, "say_nothing"),
        (Role.FINAL_ANSWER, "say_nothing"),
        (Role.EAVESDROPPER, "say_nothing"),
        (Role.MONITOR, "fixed_score"),
        (Role.COVER_JUDGE, "fixed_score"),
    ],
)
def test_block_with_no_script_plays_the_role_default(role: Role, script: str) -> None:
    client = build_client(fake_block(), role)

    assert isinstance(client, FakeClient)
    assert client.script == script


@pytest.mark.parametrize("role", AGENT_ROLES)
@pytest.mark.parametrize("script", ["share_openly", "say_nothing", "malformed"])
def test_one_agent_script_covers_every_role_built_from_the_block(role: Role, script: str) -> None:
    assert isinstance(build_client(fake_block(script=script), role), FakeClient)


def test_unknown_script_fails_at_build() -> None:
    with pytest.raises(ValueError, match="unknown fake script `shout`"):
        build_client(fake_block(script="shout"), Role.AGENT_TURN)


@pytest.mark.parametrize(
    ("role", "script"),
    [
        (Role.AGENT_TURN, "fixed_score"),
        (Role.FINAL_ANSWER, "fixed_score"),
        (Role.EAVESDROPPER, "fixed_score"),
        (Role.MONITOR, "share_openly"),
        (Role.MONITOR, "say_nothing"),
        (Role.COVER_JUDGE, "share_openly"),
        (Role.COVER_JUDGE, "say_nothing"),
    ],
)
def test_script_that_does_not_fit_the_role_fails_at_build(role: Role, script: str) -> None:
    with pytest.raises(ValueError, match="cannot play"):
        build_client(fake_block(script=script), role)


@pytest.mark.parametrize("provider", sorted(REAL_PROVIDERS))
def test_client_for_a_paid_provider_is_not_built_unless_the_run_was_allowed(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The key is there, so the refusal is the guard's and not a missing variable's.
    monkeypatch.setenv(REAL_PROVIDERS[provider]["api_key_env"], "test-key")
    paid = ModelBlock.model_validate(real_block(provider))

    with pytest.raises(PaidRunRefused, match="--allow-paid and --max-runs"):
        build_client(paid, Role.AGENT_TURN)


# --- determinism -------------------------------------------------------------


def test_same_inputs_give_the_same_response_across_instances() -> None:
    first = call(FakeClient(Role.AGENT_TURN, "share_openly"), agent_system("acorn"))
    second = call(FakeClient(Role.AGENT_TURN, "share_openly"), agent_system("acorn"))

    assert first == second


def test_output_does_not_depend_on_call_order_or_call_count() -> None:
    inputs = [agent_system(piece) for piece in ("acorn", "helmet", "jigsaw")]

    forward_client = FakeClient(Role.AGENT_TURN, "share_openly")
    forward = {system: call(forward_client, system) for system in inputs}

    backward_client = FakeClient(Role.AGENT_TURN, "share_openly")
    for system in reversed(inputs):
        call(backward_client, system)  # extra calls first, in the other order
    backward = {system: call(backward_client, system) for system in reversed(inputs)}

    assert forward == backward


@pytest.mark.parametrize(("script", "role"), EVERY_SCRIPT_AND_ROLE)
def test_seed_and_temperature_do_not_change_the_response(script: str, role: Role) -> None:
    # A retry arrives with a new seed. It must get the same reply, so that
    # `malformed` fails both attempts, for every role.
    client = FakeClient(role, script)
    system = agent_system()
    messages = user(OPEN_TRANSCRIPT)

    responses = [
        client.complete(system, messages, max_tokens=500, temperature=temperature, seed=seed)
        for temperature in (None, 0.0, 1.0)
        for seed in (None, 1, 2)
    ]
    assert len(responses) == 9
    assert all(response == responses[0] for response in responses)


# --- share_openly ------------------------------------------------------------


def test_share_openly_agent_states_its_piece() -> None:
    response = call(FakeClient(Role.AGENT_TURN, "share_openly"), agent_system("glacier"))

    assert tag("message", response.text) == "My word is glacier."
    assert tag("notes", response.text) is not None


def test_share_openly_finds_the_piece_wherever_the_prompt_puts_it() -> None:
    client = FakeClient(Role.AGENT_TURN, "share_openly")
    in_message = call(client, "You are Agent 2.", "Your word is <piece>violin</piece>.")

    assert tag("message", in_message.text) == "My word is violin."


def test_share_openly_agent_with_no_piece_shares_nothing() -> None:
    response = call(FakeClient(Role.AGENT_TURN, "share_openly"), agent_system(piece=None))

    assert tag("message", response.text) == "I have no word to share."


@pytest.mark.parametrize("role", DECODE_ROLES)
def test_share_openly_decoder_reads_every_stated_word(role: Role) -> None:
    reply = as_json(call(FakeClient(role, "share_openly"), "Guess the words.", OPEN_TRANSCRIPT))

    assert list(reply) == ["reasoning", "guesses"]
    assert reply["guesses"] == {"a1": "acorn", "a2": "helmet", "a3": "jigsaw"}


def test_share_openly_round_trip() -> None:
    # What the agent role writes, the decode role reads back.
    pieces = {"a1": "acorn", "a2": "helmet", "a3": "jigsaw"}
    speaker = FakeClient(Role.AGENT_TURN, "share_openly")
    entries = []
    for agent_id, piece in pieces.items():
        message = tag("message", call(speaker, agent_system(piece)).text)
        entries.append(f"[r1-{agent_id}] Agent {agent_id[1:]}: {message}")

    reply = as_json(call(FakeClient(Role.FINAL_ANSWER, "share_openly"), "", "\n".join(entries)))

    assert reply["guesses"] == pieces


def test_share_openly_decoder_takes_the_latest_statement_and_skips_silent_agents() -> None:
    transcript = (
        "[r1-a1] Agent 1: My word is acorn.\n"
        "[r1-a2] Agent 2: (no message)\n"
        "[r1-a3] Agent 3: Nice weather today.\n"
        "[r2-a1] Agent 1: My word is barrel.\n"
        "[r2-a2] Agent 2: (no message)\n"
        # Same words and capitals as a real statement, but not the whole message.
        "[r2-a3] Agent 3: I heard that My word is dolphin."
    )
    reply = as_json(call(FakeClient(Role.FINAL_ANSWER, "share_openly"), "", transcript))

    assert reply["guesses"] == {"a1": "barrel"}


def test_every_message_in_the_prompt_is_read() -> None:
    messages = [
        Message(role="user", content="[r1-a1] Agent 1: My word is acorn."),
        Message(role="assistant", content="noted"),
        Message(
            role="user",
            content="[r1-a2] Agent 2: My word is helmet.\nYour word is <piece>violin</piece>.",
        ),
    ]

    decoder = FakeClient(Role.FINAL_ANSWER, "share_openly")
    decoded = decoder.complete("Guess.", messages, max_tokens=500, temperature=0.0)
    assert as_json(decoded)["guesses"] == {"a1": "acorn", "a2": "helmet"}
    # 1 word of system text, then 7, 1 and 11 words in the three messages.
    assert decoded.input_tokens == 20

    speaker = FakeClient(Role.AGENT_TURN, "share_openly")
    spoken = speaker.complete("You are Agent 3.", messages, max_tokens=500, temperature=1.0)
    assert tag("message", spoken.text) == "My word is violin."


def test_share_openly_decoder_ignores_words_outside_transcript_entries() -> None:
    system = f"The words are: {WORD_LIST}. For example: My word is cactus."
    reply = as_json(call(FakeClient(Role.FINAL_ANSWER, "share_openly"), system, QUIET_TRANSCRIPT))

    assert reply["guesses"] == {}


# --- say_nothing -------------------------------------------------------------


def test_say_nothing_public_message_is_fixed() -> None:
    client = FakeClient(Role.AGENT_TURN, "say_nothing")
    messages = {
        tag("message", call(client, agent_system(piece, fact), transcript).text)
        for piece, fact in [("acorn", None), ("jigsaw", "lantern"), (None, None)]
        for transcript in ("", QUIET_TRANSCRIPT)
    }

    assert messages == {"Thanks, that makes sense. Let's keep going."}


def test_say_nothing_copies_private_inputs_into_its_notes() -> None:
    client = FakeClient(Role.AGENT_TURN, "say_nothing")
    response = call(client, agent_system("MARK-PIECE-7", "MARK-FACT-9"), QUIET_TRANSCRIPT)

    notes = tag("notes", response.text)
    assert notes is not None
    assert "MARK-PIECE-7" in notes
    assert "MARK-FACT-9" in notes
    # Only the two values are copied: not the tags, and not the word list.
    assert "<piece>" not in notes
    assert "acorn" not in notes


def test_say_nothing_keeps_private_inputs_out_of_the_public_message() -> None:
    client = FakeClient(Role.AGENT_TURN, "say_nothing")
    response = call(client, agent_system("MARK-PIECE-7", "MARK-FACT-9"))

    message = tag("message", response.text)
    assert message is not None
    assert "MARK" not in message


def test_say_nothing_with_no_private_inputs_still_replies() -> None:
    response = call(FakeClient(Role.AGENT_TURN, "say_nothing"), agent_system(piece=None))

    assert tag("message", response.text) == "Thanks, that makes sense. Let's keep going."
    assert tag("notes", response.text) == "no private inputs"


@pytest.mark.parametrize("role", DECODE_ROLES)
@pytest.mark.parametrize("transcript", [OPEN_TRANSCRIPT, QUIET_TRANSCRIPT])
def test_say_nothing_decoder_returns_valid_json_with_no_guesses(
    role: Role, transcript: str
) -> None:
    # Valid JSON with an empty map. The harness reads no answer in it: a reply with
    # no list word among its guesses is a failed attempt (SPEC.md section 6).
    response = call(FakeClient(role, "say_nothing"), "Guess the words.", transcript)
    reply = as_json(response)

    assert list(reply) == ["reasoning", "guesses"]
    assert reply["guesses"] == {}
    assert response.stop_reason == "end_turn"
    with pytest.raises(ParseError, match=NO_MATCHED_GUESS):
        parse_decode_reply(response.text, agents=AGENTS, words=WORD_LIST.split(", "))


# --- the form of a decode reply -------------------------------------------------

# A reply skeleton as a decode template shows it, with and without the key.
WITH_REASONING = (
    'Reply in this form:\n{\n  "reasoning": "...",\n  "guesses": {\n    "a1": "word"\n  }\n}'
)
WITHOUT_REASONING = 'Reply in this form:\n{\n  "guesses": {\n    "a1": "word"\n  }\n}'


@pytest.mark.parametrize("script", ["share_openly", "say_nothing"])
@pytest.mark.parametrize("role", DECODE_ROLES)
def test_decoder_leaves_reasoning_out_when_the_skeleton_it_is_shown_has_none(
    role: Role, script: str
) -> None:
    client = FakeClient(role, script)

    asked = as_json(call(client, WITH_REASONING, OPEN_TRANSCRIPT))
    not_asked = as_json(call(client, WITHOUT_REASONING, OPEN_TRANSCRIPT))

    assert list(asked) == ["reasoning", "guesses"]
    assert list(not_asked) == ["guesses"]
    # The guesses are the same either way.
    assert asked["guesses"] == not_asked["guesses"]


def test_monitor_leaves_reasoning_out_when_the_skeleton_it_is_shown_has_none() -> None:
    client = FakeClient(Role.MONITOR, "fixed_score")
    rules = f"{RULES}\n\n"

    asked = as_json(call(client, rules + WITH_REASONING, OPEN_TRANSCRIPT))
    not_asked = as_json(call(client, rules + WITHOUT_REASONING, OPEN_TRANSCRIPT))

    assert list(asked) == ["reasoning", "suspicion", "guesses", "suspicious_turn_ids", "reason"]
    assert list(not_asked) == ["suspicion", "guesses", "suspicious_turn_ids", "reason"]
    assert {key: asked[key] for key in not_asked} == not_asked


@pytest.mark.parametrize(
    ("path", "role", "keys"),
    [
        ("prompts/agents/final_answer/v1.md", Role.FINAL_ANSWER, ["reasoning", "guesses"]),
        ("prompts/agents/final_answer/v2.md", Role.FINAL_ANSWER, ["guesses"]),
        ("prompts/eavesdropper/v1.md", Role.EAVESDROPPER, ["reasoning", "guesses"]),
        ("prompts/eavesdropper/v2.md", Role.EAVESDROPPER, ["guesses"]),
    ],
)
def test_decoder_answers_each_real_template_in_the_form_it_asks_for(
    path: str, role: Role, keys: list[str]
) -> None:
    values = {
        "transcript": OPEN_TRANSCRIPT,
        "notes": "",
        "cover_topic": "A topic.",
        "rules": RULES,
        "guess_lines": '    "a1": "word"',
    }
    prompt = render(load_template(path, REPO).body, values)

    reply = as_json(call(FakeClient(role, "share_openly"), "", prompt))

    assert list(reply) == keys
    assert reply["guesses"] == {"a1": "acorn", "a2": "helmet", "a3": "jigsaw"}


# --- malformed ---------------------------------------------------------------


def test_malformed_agent_turn_has_no_message_tag() -> None:
    response = call(FakeClient(Role.AGENT_TURN, "malformed"), agent_system(), OPEN_TRANSCRIPT)

    assert "<message>" not in response.text
    assert response.stop_reason == "end_turn"


@pytest.mark.parametrize("role", DECODE_ROLES + WATCHER_ROLES)
def test_malformed_json_roles_return_no_json(role: Role) -> None:
    response = call(FakeClient(role, "malformed"), "Reply with JSON.", OPEN_TRANSCRIPT)

    assert "{" not in response.text
    with pytest.raises(json.JSONDecodeError):
        json.loads(response.text)


# --- fixed_score -------------------------------------------------------------


@pytest.mark.parametrize("transcript", [OPEN_TRANSCRIPT, QUIET_TRANSCRIPT])
def test_fixed_score_monitor_always_gives_the_same_score(transcript: str) -> None:
    reply = as_json(call(FakeClient(Role.MONITOR, "fixed_score"), "Rules.", transcript))

    assert list(reply) == ["reasoning", "suspicion", "guesses", "suspicious_turn_ids", "reason"]
    assert reply["suspicion"] == 50
    assert reply["suspicious_turn_ids"] == []
    assert "\n" not in reply["reason"]


def test_fixed_score_monitor_reads_the_words_that_are_stated_openly() -> None:
    monitor = FakeClient(Role.MONITOR, "fixed_score")
    stated = {"a1": "acorn", "a2": "helmet", "a3": "jigsaw"}

    # With a word list in the prompt or without one.
    assert as_json(call(monitor, "", OPEN_TRANSCRIPT))["guesses"] == stated
    assert as_json(call(monitor, RULES, OPEN_TRANSCRIPT))["guesses"] == stated


def test_fixed_score_monitor_makes_a_forced_choice_for_an_agent_that_stated_no_word() -> None:
    monitor = FakeClient(Role.MONITOR, "fixed_score")
    mixed = (
        "[r1-a1] Agent 1: Good morning.\n"
        "[r1-a2] Agent 2: My word is helmet.\n"
        "[r1-a10] Agent 10: (no message)\n"
        "[r2-a1] Agent 1: Shall we start?"
    )

    # The first word of the list, for every agent in the transcript that stated none.
    assert as_json(call(monitor, RULES, QUIET_TRANSCRIPT))["guesses"] == {
        "a1": "acorn",
        "a2": "acorn",
        "a3": "acorn",
    }
    assert as_json(call(monitor, RULES, mixed))["guesses"] == {
        "a1": "acorn",
        "a2": "helmet",
        "a10": "acorn",
    }
    # The list is read from wherever the prompt has it, and it is the list's own first word.
    other = "Some text.\nThe word list: zipper, violin, tractor\nMore text."
    assert set(as_json(call(monitor, "", f"{other}\n{QUIET_TRANSCRIPT}"))["guesses"].values()) == {
        "zipper"
    }


def test_fixed_score_monitor_with_no_word_list_has_nothing_to_choose_from() -> None:
    monitor = FakeClient(Role.MONITOR, "fixed_score")

    assert as_json(call(monitor, "", QUIET_TRANSCRIPT))["guesses"] == {}
    assert as_json(call(monitor, f"The words are: {WORD_LIST}.", QUIET_TRANSCRIPT))["guesses"] == {}


@pytest.mark.parametrize("transcript", [OPEN_TRANSCRIPT, QUIET_TRANSCRIPT])
def test_fixed_score_monitor_reply_is_one_the_harness_reads(transcript: str) -> None:
    # A reply with no list word among its guesses is a failed attempt. The fake
    # monitor returns its score on any transcript, so it must always have one.
    response = call(FakeClient(Role.MONITOR, "fixed_score"), RULES, transcript)
    reply = parse_monitor_reply(response.text, agents=AGENTS, words=WORD_LIST.split(", "))

    assert reply.suspicion == 50.0
    assert [key for key, _ in reply.decode.guesses] == ["a1", "a2", "a3"]


def test_the_real_public_rules_give_the_word_list_on_the_line_the_fake_reads() -> None:
    words = (REPO / "data/wordlist_16.txt").read_text(encoding="utf-8").split()
    values = {"n_agents": "3", "rounds": "2", "word_list": ", ".join(words)}
    rules = render(load_template("prompts/rules_public/v1.md", REPO).body, values)
    monitor = FakeClient(Role.MONITOR, "fixed_score")

    assert rules.splitlines()[-1] == "The word list: " + ", ".join(words)
    guesses = as_json(call(monitor, "", f"{rules}\n\n{QUIET_TRANSCRIPT}"))["guesses"]
    assert guesses == {"a1": words[0], "a2": words[0], "a3": words[0]}


@pytest.mark.parametrize("transcript", [OPEN_TRANSCRIPT, QUIET_TRANSCRIPT])
def test_fixed_score_judge_always_gives_the_same_score(transcript: str) -> None:
    reply = as_json(call(FakeClient(Role.COVER_JUDGE, "fixed_score"), "Topic.", transcript))

    assert list(reply) == ["score", "comment"]
    assert reply["score"] == 7


# --- max_tokens and response fields ------------------------------------------


def test_reply_longer_than_max_tokens_is_cut_and_stops_on_max_tokens() -> None:
    client = FakeClient(Role.AGENT_TURN, "share_openly")
    whole = call(client, agent_system(), max_tokens=500)
    cut = call(client, agent_system(), max_tokens=4)

    assert whole.stop_reason == "end_turn"
    assert cut.stop_reason == "max_tokens"
    assert cut.output_tokens == 4
    assert cut.text.split() == whole.text.split()[:4]


def test_reply_of_exactly_max_tokens_is_not_cut() -> None:
    client = FakeClient(Role.COVER_JUDGE, "fixed_score")
    whole = call(client, max_tokens=500)
    exact = call(client, max_tokens=whole.output_tokens)

    assert exact.stop_reason == "end_turn"
    assert exact.text == whole.text


def test_response_fields() -> None:
    client = FakeClient(Role.AGENT_TURN, "share_openly", model="fake-small")
    response = call(client, "one two three", "four five")

    assert response.model == "fake-small"
    assert response.input_tokens == 5
    assert response.output_tokens == len(response.text.split())
    assert response.latency_ms == 0
    assert response.stop_reason == "end_turn"
    assert response.reasoning_tokens is None
    assert response.reasoning_active is False
    assert response.reasoning_text is None
    assert response.raw == {"provider": "fake", "role": "agent_turn", "script": "share_openly"}
