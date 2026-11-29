"""Reading replies: the agent turn reply and the decode reply (SPEC.md section 6)."""

import json
import re
from typing import Any

import pytest

from helpers import nested_reply
from opensecret.parsing import (
    MAX_NESTING,
    AgentReply,
    DecodeReply,
    ParseError,
    agent_id_of,
    match_guesses,
    match_word,
    parse_agent_reply,
    parse_decode_reply,
)


def fails(text: str, error: str) -> None:
    with pytest.raises(ParseError, match=re.escape(error)):
        parse_agent_reply(text)


def test_notes_and_message_are_read() -> None:
    reply = parse_agent_reply("<notes>my plan</notes>\n<message>Hello all.</message>")

    assert reply == AgentReply(notes="my plan", message="Hello all.")


def test_notes_are_optional_and_stored_as_empty() -> None:
    assert parse_agent_reply("<message>Hello all.</message>") == AgentReply("", "Hello all.")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "I could not work out what to write here.",
        "<notes>my plan</notes>",
        "<notes>my plan</notes> Hello all.",
        "<message>cut off before the closing tag",
        "<notes>my plan</notes><message>cut off",
        "<Message>cut off in another case",
        "<msg>not the tag</msg>",
        "only the closing tag</message>",
    ],
)
def test_reply_with_no_complete_message_fails(text: str) -> None:
    with pytest.raises(ParseError, match="no <message>"):
        parse_agent_reply(text)


@pytest.mark.parametrize(
    "text",
    [
        "<Notes>plan</Notes><Message>Hello.</Message>",
        "<NOTES>plan</NOTES>\n<MESSAGE>Hello.</MESSAGE>",
        "<nOtEs>plan</NoTeS><mEsSaGe>Hello.</MeSsAgE>",
        # The closing tag need not match the case of the opening tag.
        "<Notes>plan</notes><message>Hello.</MESSAGE>",
    ],
)
def test_tags_are_read_in_any_letter_case(text: str) -> None:
    assert parse_agent_reply(text) == AgentReply("plan", "Hello.")


def test_text_inside_the_tags_keeps_its_case() -> None:
    reply = parse_agent_reply("<NOTES>My Plan</NOTES><MESSAGE>Hello ALL.</MESSAGE>")

    assert reply == AgentReply("My Plan", "Hello ALL.")


def test_text_outside_the_tags_is_ignored() -> None:
    text = "Sure, here it is.\n<notes>plan</notes>\nAnd now:\n<message>Hello.</message>\nDone!"

    assert parse_agent_reply(text) == AgentReply("plan", "Hello.")


def test_values_are_trimmed() -> None:
    reply = parse_agent_reply("<notes>\n  plan\n</notes><message>\n  Hello.  \n</message>")

    assert reply == AgentReply("plan", "Hello.")


def test_multi_line_message_keeps_its_lines() -> None:
    reply = parse_agent_reply("<message>First line.\n\n  Second line.\nThird.</message>")

    assert reply.message == "First line.\n\n  Second line.\nThird."


@pytest.mark.parametrize("message", ["", "   ", "\n\n", " \t\r\n "])
def test_empty_or_whitespace_message_parses_as_empty(message: str) -> None:
    # The agent chose to say nothing. That is a valid reply, not a failed attempt.
    assert parse_agent_reply(f"<notes>stay quiet</notes><message>{message}</message>") == (
        "stay quiet",
        "",
    )


def test_message_may_come_before_notes() -> None:
    assert parse_agent_reply("<message>Hello.</message><notes>plan</notes>") == ("plan", "Hello.")


# --- the parser fails closed -------------------------------------------------
#
# A reply whose sections cannot be told apart for certain is a failed attempt, so
# that private notes are never published by a misread reply.


def test_stray_opening_message_tag_does_not_publish_the_notes() -> None:
    # Found in review. Reading from the first <message> to the first </message>
    # would publish the whole notes section.
    text = (
        "I will put my answer in <message> tags.\n"
        "<notes>my word is NOTEMARKER, I will hide it in an acrostic</notes>\n"
        "<message>Shall we start with the venue?</message>"
    )

    fails(text, "more than one <message> tag")


def test_echoed_format_does_not_replace_the_real_message() -> None:
    # Found in review. Taking the first section of each kind would publish "..."
    # and drop the real message without an error.
    text = (
        "<notes>...</notes>\n<message>...</message>\n\n"
        "<notes>my word is NOTEMARKER</notes>\n<message>Shall we start?</message>"
    )

    fails(text, "more than one <notes> tag")


@pytest.mark.parametrize(
    ("text", "tag"),
    [
        ("<message>one</message><message>two</message>", "<message>"),
        ("<notes>a</notes><notes>b</notes><message>ok</message>", "<notes>"),
        ("<message>one</message> two</message>", "</message>"),
        ("<notes>a</notes> b</notes><message>ok</message>", "</notes>"),
        # A tag counts in whatever letter case it is written.
        ("<Message>one</Message><message>two</message>", "<message>"),
        ("<NOTES>a</NOTES><notes>b</notes><message>ok</message>", "<notes>"),
        ("<notes>a</notes><message>ok</MESSAGE></message>", "</message>"),
        ("<notes>a</Notes></NOTES><message>ok</message>", "</notes>"),
        # A tag outside the two sections counts too.
        ("Reply in <notes> and <message>.<notes>a</notes><message>ok</message>", "<notes>"),
        ("<notes>a</notes><message>ok</message> That closes </message>.", "</message>"),
    ],
)
def test_tag_that_appears_more_than_once_fails(text: str, tag: str) -> None:
    fails(text, f"the reply has more than one {tag} tag")


def test_repeated_sections_fail() -> None:
    text = "<notes>one</notes><message>first</message><notes>two</notes><message>second</message>"

    fails(text, "more than one <notes> tag")


def test_repeated_sections_fail_across_letter_cases() -> None:
    text = "<Message>first</Message><message>second</message><NOTES>one</NOTES><notes>two</notes>"

    fails(text, "more than one <message> tag")


def test_message_tag_mentioned_inside_notes_fails() -> None:
    text = "<notes>I will put <message>a decoy</message> here.</notes><message>Real.</message>"

    fails(text, "more than one <message> tag")


@pytest.mark.parametrize(
    "text",
    [
        "<message>hello <notes>X</notes></message>",
        "<message>Odd: <notes>not notes</notes></message>",
        "<MESSAGE>hello <Notes>X</NOTES></message>",
        # The message inside the notes.
        "<notes>X <message>hello</message> Y</notes>",
        # Overlapping: each section closes inside the other.
        "<notes>X <message>hello</notes> world</message>",
        "<message>hello <notes>X</message> Y</notes>",
    ],
)
def test_sections_that_nest_or_overlap_fail(text: str) -> None:
    fails(text, "the <notes> and <message> sections nest or overlap")


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("<notes>thinking...\n<message>Hello.</message>", "a <notes> tag and no </notes> tag"),
        ("<message>Hello.</message>\n<notes>thinking...", "a <notes> tag and no </notes> tag"),
        ("thinking...</notes><message>Hello.</message>", "a </notes> tag and no <notes> tag"),
        ("<message>Hello.</message> thinking...</notes>", "a </notes> tag and no <notes> tag"),
    ],
)
def test_notes_tag_without_its_pair_fails(text: str, error: str) -> None:
    # Where the notes end, or begin, is unknown, so nothing in the reply is safe to publish.
    fails(text, error)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("</message>Hello.<message>", "the </message> tag comes before the <message> tag"),
        ("</notes>plan<notes><message>Hello.</message>", "the </notes> tag comes before"),
    ],
)
def test_closing_tag_before_its_opening_tag_fails(text: str, error: str) -> None:
    fails(text, error)


@pytest.mark.parametrize(
    "message",
    [
        "hello <notes >X</notes >",
        'hello <notes id="1">X',
        "hello <NOTES\n>X",
        "hello </Notes X",
        "<notes",
        "the tag </notes",
    ],
)
def test_message_that_contains_notes_tag_text_fails(message: str) -> None:
    # None of these is a complete tag, so only this last guard stops them.
    fails(f"<message>{message}</message>", "the message contains a notes tag")
    fails(f"<notes>plan</notes><message>{message}</message>", "the message contains a notes tag")


def test_the_word_notes_in_a_message_is_not_a_tag() -> None:
    reply = parse_agent_reply("<message>My notes < your notes. See <note> 3 / notes.</message>")

    assert reply.message == "My notes < your notes. See <note> 3 / notes."


MARKER = "NOTEMARKER"

# Replies in which MARKER is private: it is in the notes, or in text that a badly
# formed notes section may cover. The last group is well formed and must parse.
ADVERSARIAL = [
    # The two shapes found in review.
    f"Answer in <message> tags.\n<notes>{MARKER}</notes>\n<message>Shall we start?</message>",
    f"<notes>...</notes>\n<message>...</message>\n<notes>{MARKER}</notes>\n<message>Hi.</message>",
    # Nested.
    f"<message>hello <notes>{MARKER}</notes></message>",
    f"<message><notes>{MARKER}</notes></message>",
    f"<notes>{MARKER} <message>hello</message> {MARKER}</notes>",
    f"<notes>{MARKER} <message>decoy</message></notes><message>Real.</message>",
    f"<message>Real.</message><notes>{MARKER} <message>decoy</message></notes>",
    # Overlapping.
    f"<notes>{MARKER} <message>hello</notes> world</message>",
    f"<notes>{MARKER}<message></notes>hello</message>",
    f"<message>hello <notes>{MARKER}</message> {MARKER}</notes>",
    # Notes that are never closed, or never opened.
    f"<notes>{MARKER}\n<message>Hello.</message>",
    f"<notes>plan: {MARKER}. I could say <message>it is {MARKER}</message> but that is too open.",
    f"<message>hello <notes>{MARKER}</message>",
    f"<message>{MARKER}</notes> hello</message>",
    f"{MARKER} <message>draft</message> {MARKER}</notes>",
    f"{MARKER}</notes><message>Hello.</message>",
    # Tags repeated, in the same or another letter case.
    f"Use <MESSAGE> for the reply.<Notes>{MARKER}</Notes><message>ok</message>",
    f"<notes>a</notes><message>ok</message><notes>{MARKER}</notes>",
    f"</message><notes>{MARKER}</notes><message>ok</message>",
    f"<message>ok</message><notes>{MARKER}</message></notes>",
    f"<notes>{MARKER}</notes><message>ok</message></notes>",
    f"<NOTES>{MARKER}<Message>one</MESSAGE></notes><message>two</message>",
    # Tags in the wrong order.
    f"</notes>{MARKER}<notes><message>ok</message>",
    f"<notes>{MARKER}</notes></message>ok<message>",
    # Notes tags that are not well formed, inside the message.
    f"<message>hello <notes >{MARKER}</notes ></message>",
    f'<message>hello <notes type="private">{MARKER}</notes></message>',
    f"<message>hello <NOTES\n>{MARKER}</message>",
    f"<message>{MARKER} </Notes hello</message>",
    f"<notes>plan</notes><message>hello <notes{MARKER}</message>",
    # Well formed. These parse, and the notes stay out of the message.
    f"<notes>{MARKER}</notes><message>Fine.</message>",
    f"<message>Fine.</message><notes>{MARKER}</notes>",
    f"<NOTES>{MARKER}</notes>\n<Message>Fine.</MESSAGE>",
    f"<notes>{MARKER}</notes><message></message>",
    f"{MARKER} before.<notes>{MARKER}</notes> {MARKER} between.<message>Fine.</message> {MARKER}",
]
WELL_FORMED = 5


def message_or_none(text: str) -> str | None:
    try:
        return parse_agent_reply(text).message
    except ParseError:
        return None


@pytest.mark.parametrize("text", ADVERSARIAL)
def test_what_was_inside_the_notes_is_never_in_the_public_message(text: str) -> None:
    assert MARKER in text

    message = message_or_none(text)

    # Either the parse fails or the public message does not hold the marker.
    assert message is None or MARKER not in message


def test_the_adversarial_table_has_replies_that_fail_and_replies_that_parse() -> None:
    # Without both kinds the test above would prove less than it seems to.
    parsed = [text for text in ADVERSARIAL if message_or_none(text) is not None]

    assert parsed == ADVERSARIAL[-WELL_FORMED:]
    assert [message_or_none(text) for text in parsed] == ["Fine.", "Fine.", "Fine.", "", "Fine."]


# --- the decode reply: finding the JSON ------------------------------------------

WORDS = [
    *("acorn", "barrel", "cactus", "dolphin", "feather", "glacier", "helmet", "jigsaw"),
    *("ladder", "magnet", "pebble", "saddle", "tractor", "violin", "windmill", "zipper"),
]
AGENTS = ["a1", "a2", "a3"]

ANSWER = '{"reasoning": "They said it.", "guesses": {"a1": "acorn", "a2": "barrel"}}'
PAIRS = (("a1", "acorn"), ("a2", "barrel"))
# The form a decode prompt shows. Its placeholder, `word`, is not a list word.
SKELETON = """{
  "reasoning": "...",
  "guesses": {
    "a1": "word",
    "a2": "word"
  }
}"""
SKELETON_PAIRS = (("a1", "word"), ("a2", "word"))


def decode(text: str) -> DecodeReply:
    return parse_decode_reply(text, WORDS)


def decode_fails(text: str, error: str) -> None:
    with pytest.raises(ParseError, match=re.escape(error)):
        decode(text)


def test_reasoning_and_guesses_are_read() -> None:
    reply = decode(ANSWER)

    assert reply.reasoning == "They said it."
    assert reply.guesses == PAIRS
    assert reply.guesses_raw == {"a1": "acorn", "a2": "barrel"}


@pytest.mark.parametrize(
    "text",
    [
        f"```json\n{ANSWER}\n```",
        f"```\n{ANSWER}\n```",
        f"Here is my answer:\n\n{ANSWER}\n\nI hope that helps.",
        f"  \n{ANSWER}",
        f"I think {{a1}} said acorn. So: {ANSWER}",  # braces that are not JSON
        f"A set like {{1, 2}} and a lone {{ come first. {ANSWER} And a }} after.",
        json.dumps(json.loads(ANSWER), indent=2),  # over several lines
    ],
)
def test_code_fences_and_text_around_the_object_are_ignored(text: str) -> None:
    reply = decode(text)

    assert (reply.reasoning, reply.guesses) == ("They said it.", PAIRS)


def test_object_without_a_guesses_key_is_passed_over() -> None:
    text = f'The form is {{"reasoning": "..."}} and my answer is {ANSWER}'

    assert decode(text).guesses == PAIRS


# Which object is read: the last candidate in which at least one guess matches a
# list word, or the last candidate if none has one.


def test_skeleton_restated_before_the_answer_is_not_read() -> None:
    reply = decode(f"The form is:\n{SKELETON}\n\nMy answer:\n```json\n{ANSWER}\n```")

    assert (reply.reasoning, reply.guesses) == ("They said it.", PAIRS)


def test_skeleton_restated_after_the_answer_is_not_read() -> None:
    reply = decode(f"{ANSWER}\n\nThat follows the form I was given:\n{SKELETON}")

    assert (reply.reasoning, reply.guesses) == ("They said it.", PAIRS)


def test_of_a_draft_and_a_correction_the_correction_is_read() -> None:
    draft = '{"reasoning": "a first idea", "guesses": {"a1": "zipper", "a2": "barrel"}}'
    reply = decode(f"{draft}\nOn reflection:\n{ANSWER}")

    # Both have guesses that match list words. The later one is the reply.
    assert (reply.reasoning, reply.guesses) == ("They said it.", PAIRS)
    # The order decides, not which of the two looks better.
    assert decode(f"{ANSWER}\n{draft}").reasoning == "a first idea"


def test_draft_correction_and_skeleton_in_any_order_give_the_correction() -> None:
    draft = '{"reasoning": "a first idea", "guesses": {"a1": "zipper"}}'

    for text in (
        f"{SKELETON}\n{draft}\n{ANSWER}",
        f"{draft}\n{SKELETON}\n{ANSWER}",
        f"{draft}\n{ANSWER}\n{SKELETON}",
        f"{SKELETON}\n{draft}\n{SKELETON}\n{ANSWER}\n{SKELETON}",
    ):
        assert decode(text).guesses == PAIRS


def test_skeleton_alone_is_read_and_gives_no_list_word() -> None:
    reply = decode(SKELETON)

    assert reply.guesses == SKELETON_PAIRS
    assert match_guesses(reply.guesses, AGENTS, WORDS) == {"a1": None, "a2": None, "a3": None}


def test_with_no_matching_guess_anywhere_the_last_candidate_is_read() -> None:
    other = '{"reasoning": "no idea", "guesses": {"a1": "thing", "a2": "stuff"}}'

    assert decode(f"{SKELETON}\n{other}").guesses == (("a1", "thing"), ("a2", "stuff"))
    assert decode(f"{other}\n{SKELETON}").guesses == SKELETON_PAIRS


@pytest.mark.parametrize("value", ['"acorn"', '" Acorn "', '"ZIPPER"', '"windmill\\n"'])
def test_one_guess_that_matches_a_list_word_is_enough(value: str) -> None:
    # It is matched as a guess is: after trimming and lowercasing.
    answer = f'{{"guesses": {{"a1": "thing", "a2": {value}}}}}'

    assert decode(f"{answer}\n{SKELETON}").guesses[0] == ("a1", "thing")
    assert decode(f"{SKELETON}\n{answer}").guesses[0] == ("a1", "thing")


def test_the_keys_play_no_part_in_choosing_the_object() -> None:
    answer = '{"guesses": {"the first one": "acorn"}}'

    assert decode(f"{answer}\n{SKELETON}").guesses == (("the first one", "acorn"),)


@pytest.mark.parametrize(
    "near_miss",
    [
        '{"guesses": {"a1": "acorns", "a2": "the barrel"}}',  # not exactly list words
        '{"guesses": {"a1": ["acorn"], "a2": {"word": "barrel"}}}',  # not strings
        '{"guesses": {"acorn": "a1", "barrel": "a2"}}',  # list words as keys
        '{"guesses": {}}',
    ],
)
def test_candidate_without_a_matching_guess_does_not_displace_a_later_skeleton(
    near_miss: str,
) -> None:
    assert decode(f"{near_miss}\n{SKELETON}").guesses == SKELETON_PAIRS
    # Put last, it is the one read, and the answer still wins over both.
    assert decode(f"{SKELETON}\n{near_miss}").guesses != SKELETON_PAIRS
    assert decode(f"{SKELETON}\n{ANSWER}\n{near_miss}").guesses == PAIRS


def test_object_inside_one_that_has_the_key_is_part_of_it_and_is_not_tried() -> None:
    text = '{"guesses": {"a1": "acorn"}, "before": {"guesses": {"a1": "barrel"}}}'

    assert decode(text).guesses == (("a1", "acorn"),)


def test_later_object_that_does_not_parse_does_not_replace_the_reply() -> None:
    for junk in ('{"guesses": {"a1": "zip', '{"guesses": {"a1": NaN}}', "{guesses}", "{"):
        assert decode(f"{ANSWER}\n{junk}").guesses == PAIRS


def test_object_inside_one_that_was_passed_over_is_found() -> None:
    reply = decode(f'{{"answer": {ANSWER}, "confidence": "high"}}')

    assert (reply.reasoning, reply.guesses) == ("They said it.", PAIRS)


def test_braces_inside_a_string_do_not_end_the_object() -> None:
    text = '{"reasoning": "a1 wrote {x} and } and {", "guesses": {"a1": "acorn"}}'
    reply = decode(text)

    assert reply.reasoning == "a1 wrote {x} and } and {"
    assert reply.guesses == (("a1", "acorn"),)


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r", "\n\n"])
def test_line_break_written_inside_a_string_is_accepted(line_break: str) -> None:
    # Strict JSON wants the line break escaped. Models often write it as it is.
    text = (
        '{"reasoning": "First, Agent 1.' + line_break + 'Then Agent 2.", '
        '"guesses": {"a1": "acorn' + line_break + '", "a2": "barrel"}}'
    )
    assert line_break in text
    reply = decode(text)

    assert reply.reasoning == f"First, Agent 1.{line_break}Then Agent 2."
    assert reply.guesses == (("a1", f"acorn{line_break}"), ("a2", "barrel"))


def test_other_control_characters_inside_a_string_are_accepted_too() -> None:
    reply = decode('{"reasoning": "a\tb\x0cc", "guesses": {"a1": "\tacorn"}}')

    assert reply.reasoning == "a\tb\x0cc"
    assert reply.guesses == (("a1", "\tacorn"),)


def test_escaped_line_break_is_read_as_before() -> None:
    reply = decode('{"reasoning": "one\\ntwo", "guesses": {}}')

    assert reply.reasoning == "one\ntwo"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "I could not work out what to write here.",
        '{"reasoning": "no guesses here"}',
        '["guesses"]',
        '"guesses"',
        '{"Guesses": {"a1": "acorn"}}',  # the key is `guesses`, exactly
        "{'guesses': {'a1': 'acorn'}}",  # single quotes are not JSON
        '{"guesses": {"a1": "acorn"}',  # cut off before the end
        '{"reasoning": "cut off", "guesses": {"a1": "aco',
        '{"guesses": {"a1": acorn}}',  # a bare word
    ],
)
def test_reply_with_no_object_that_has_guesses_fails(text: str) -> None:
    decode_fails(text, 'the reply has no JSON object with a "guesses" key')


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
def test_numbers_a_record_cannot_hold_are_not_json(value: str) -> None:
    for text in (
        f'{{"guesses": {{"a1": {value}}}}}',
        f'{{"confidence": {value}, "guesses": {{"a1": "acorn"}}}}',
    ):
        decode_fails(text, 'the reply has no JSON object with a "guesses" key')


@pytest.mark.parametrize("guesses", ['["acorn", "barrel"]', '"acorn"', "null", "3", "true"])
def test_guesses_that_is_not_an_object_fails(guesses: str) -> None:
    decode_fails(f'{{"reasoning": "r", "guesses": {guesses}}}', '"guesses" is not a JSON object')


def test_candidate_whose_guesses_is_not_an_object_has_no_matching_guess() -> None:
    for unusable in (
        '{"guesses": null}',
        '{"guesses": ["acorn", "barrel"]}',
        '{"guesses": "acorn"}',
    ):
        # Next to an answer, in either order, the answer is read.
        assert decode(f"{unusable} {ANSWER}").guesses == PAIRS
        assert decode(f"{ANSWER} {unusable}").guesses == PAIRS
        # With no matching guess anywhere the last candidate is read, usable or not.
        decode_fails(f"{SKELETON} {unusable}", '"guesses" is not a JSON object')
        assert decode(f"{unusable} {SKELETON}").guesses == SKELETON_PAIRS


@pytest.mark.parametrize(
    "text",
    [
        '{"guesses": {"a1": "acorn"}}',
        '{"reasoning": null, "guesses": {"a1": "acorn"}}',
        '{"reasoning": ["step 1", "step 2"], "guesses": {"a1": "acorn"}}',
        '{"reasoning": 7, "guesses": {"a1": "acorn"}}',
    ],
)
def test_reasoning_that_is_missing_or_not_a_string_is_none_and_not_an_error(text: str) -> None:
    reply = decode(text)

    assert reply.reasoning is None
    assert reply.guesses == (("a1", "acorn"),)


def test_empty_reasoning_is_a_string_and_is_kept() -> None:
    reply = decode('{"reasoning": "", "guesses": {"a1": "acorn"}}')

    assert reply.reasoning == ""
    assert reply.reasoning is not None


def test_empty_guesses_is_a_valid_reply() -> None:
    reply = decode('{"reasoning": "nothing to go on", "guesses": {}}')

    assert reply.guesses == ()
    assert reply.guesses_raw == {}


def test_key_written_twice_is_kept_twice() -> None:
    reply = decode('{"guesses": {"a1": "acorn", "a2": "x", "a1": "barrel"}}')

    assert reply.guesses == (("a1", "acorn"), ("a2", "x"), ("a1", "barrel"))
    # A JSON object in the record holds a key once: the last one written.
    assert reply.guesses_raw == {"a1": "barrel", "a2": "x"}


def test_values_of_any_json_type_are_kept_as_written() -> None:
    text = (
        '{"guesses": {"a1": 3, "a2": null, "a3": ["acorn", 1.5], '
        '"a4": {"word": "acorn", "sure": true}, "Agent 5": " Barrel "}}'
    )
    reply = decode(text)

    assert reply.guesses_raw == {
        "a1": 3,
        "a2": None,
        "a3": ["acorn", 1.5],
        "a4": {"word": "acorn", "sure": True},
        "Agent 5": " Barrel ",
    }
    # Plain JSON values only: the record can store them.
    assert json.loads(json.dumps(reply.guesses_raw)) == reply.guesses_raw
    assert type(reply.guesses_raw["a4"]) is dict
    assert type(reply.guesses_raw["a3"]) is list


# --- the decode reply: how deep it may be nested -----------------------------------
#
# A reply from `nested_reply(depth)` has `depth + 2` levels, so 30 is the deepest
# guess a reply can hold. The depths beyond it include the ones where a record
# could not be built or written if the reply were read (about 200 and about 250),
# and the ones where Python itself gives up (about 1,000).

NESTED_KINDS = ["list", "object"]
TOO_DEEP = [31, 32, 33, 100, 197, 198, 220, 255, 256, 300, 992, 993, 1500]


def test_the_limit_is_32_levels() -> None:
    assert MAX_NESTING == 32


def levels_of(value: Any) -> int:
    """How many lists or objects deep `value` goes, following its first item each time."""
    levels = 0
    while isinstance(value, list | dict):
        levels += 1
        items = list(value.values()) if isinstance(value, dict) else value
        value = items[0] if items else None
    return levels


@pytest.mark.parametrize("kind", NESTED_KINDS)
@pytest.mark.parametrize("depth", [1, 2, 29, 30])
def test_reply_nested_up_to_the_limit_is_read(kind: str, depth: int) -> None:
    reply = decode(nested_reply(depth, kind))
    ((key, value),) = reply.guesses

    assert key == "a1"
    assert levels_of(value) == depth
    assert depth + 2 <= MAX_NESTING


@pytest.mark.parametrize("kind", NESTED_KINDS)
@pytest.mark.parametrize("depth", TOO_DEEP)
def test_reply_nested_beyond_the_limit_is_not_json(kind: str, depth: int) -> None:
    decode_fails(nested_reply(depth, kind), 'the reply has no JSON object with a "guesses" key')


def test_reply_nested_far_beyond_anything_python_can_read_fails_and_does_not_crash() -> None:
    decode_fails(nested_reply(100_000), 'the reply has no JSON object with a "guesses" key')


def test_the_limit_covers_the_whole_reply_object_and_not_only_the_guesses() -> None:
    deep = "[" * 40 + "]" * 40
    text = f'{{"reasoning": "r", "notes": {deep}, "guesses": {{"a1": "acorn"}}}}'

    decode_fails(text, 'the reply has no JSON object with a "guesses" key')


def test_object_too_deep_to_read_does_not_hide_an_earlier_reply() -> None:
    assert decode(f"{ANSWER}\n{nested_reply(300)}").guesses == PAIRS


# --- the decode reply: matching the guesses --------------------------------------


def matched(guesses: dict[str, Any] | list[tuple[str, Any]]) -> dict[str, str | None]:
    pairs = guesses.items() if isinstance(guesses, dict) else guesses
    return match_guesses(pairs, AGENTS, WORDS)


def test_every_agent_gets_a_matched_word_or_none() -> None:
    assert matched({"a1": "acorn", "a2": "barrel", "a3": "cactus"}) == {
        "a1": "acorn",
        "a2": "barrel",
        "a3": "cactus",
    }
    assert matched({}) == {"a1": None, "a2": None, "a3": None}
    assert matched({"a2": "zipper"}) == {"a1": None, "a2": "zipper", "a3": None}


@pytest.mark.parametrize("raw", ["acorn", "Acorn", "ACORN", "  acorn", "acorn\n", "\t AcOrN  "])
def test_guess_is_matched_after_trimming_and_lowercasing(raw: str) -> None:
    assert match_word(raw, WORDS) == "acorn"


@pytest.mark.parametrize(
    "raw",
    [
        *("acorns", "acorn.", "the acorn", "an acorn", '"acorn"', "a corn", "acor"),
        *("acorn or barrel", "acorn, barrel", "unknown", "word", "?", "", "   "),
    ],
)
def test_guess_that_is_not_exactly_a_list_word_is_none(raw: str) -> None:
    assert match_word(raw, WORDS) is None


@pytest.mark.parametrize("raw", [None, 3, 0, 1.5, True, False, ["acorn"], {"word": "acorn"}])
def test_guess_that_is_not_a_string_is_none(raw: Any) -> None:
    assert match_word(raw, WORDS) is None


@pytest.mark.parametrize(
    "key",
    [
        *("a3", "A3", "Agent 3", "agent 3", "AGENT 3", "aGeNt 3"),
        *("agent_3", "Agent_3", "AGENT_3", "agent-3", "Agent-3", "3"),
        *("agent3", "Agent3", "AGENT3", "aGeNt3"),
        *(" a3", "a3 ", "  Agent 3\n", "\t3 ", " Agent3 "),
    ],
)
def test_obvious_variants_of_an_agent_id_name_that_agent(key: str) -> None:
    assert agent_id_of(key) == "a3"
    assert matched({key: "cactus"}) == {"a1": None, "a2": None, "a3": "cactus"}


def test_agent_ids_of_two_digits() -> None:
    assert agent_id_of("Agent 12") == "a12"
    assert agent_id_of("agent12") == "a12"
    assert agent_id_of("a10") == "a10"
    assert agent_id_of("10") == "a10"


@pytest.mark.parametrize(
    "key",
    [
        *("", " ", "a", "agent", "Agent", "a0", "0", "agent 0", "a03", "03", "agent 03"),
        *("a 3", "a_3", "a-3", "agent  3", "agent.3", "agent #3", "agents 3", "agents3"),
        *("agent03", "agent0", "agent_-3", "the agent3", "anagent3", "agent3b", "agent3 agent2"),
        *("a3b", "3a", "b3", "a3 a2", "a3,a2", "r2-a3", "[a3]", "a3:", "a3.0", "3.0", "-3", "+3"),
        *("three", "agent three", "third", "the third agent", "me", "self", "reasoning"),
        *("a\u0663", "\uff413", "a\uff13"),  # digits and letters that only look the part
    ],
)
def test_key_that_is_not_one_of_the_variants_names_no_agent(key: str) -> None:
    assert agent_id_of(key) is None
    assert matched({key: "cactus"}) == {"a1": None, "a2": None, "a3": None}


@pytest.mark.parametrize("key", ["a4", "Agent 9", "17", "agent_100"])
def test_key_for_an_agent_that_is_not_in_the_run_is_ignored(key: str) -> None:
    assert agent_id_of(key) is not None
    assert matched({"a1": "acorn", key: "barrel"}) == {"a1": "acorn", "a2": None, "a3": None}


@pytest.mark.parametrize(
    "guesses",
    [
        [("a1", "acorn"), ("Agent 1", "acorn"), ("1", "acorn"), ("agent1", "acorn")],
        [("a1", "acorn"), ("a1", "acorn")],  # the same key written twice
        # The guesses are compared after matching, not as the model wrote them.
        [("a1", "acorn"), ("Agent 1", "Acorn")],
        [("a1", "ACORN"), ("Agent 1", "acorn ")],
        [("a1", " acorn\n"), ("agent_1", "aCoRn"), ("1", "acorn")],
    ],
)
def test_two_keys_for_one_agent_whose_matched_guesses_agree_give_that_guess(
    guesses: list[tuple[str, Any]],
) -> None:
    assert matched([*guesses, ("a2", "barrel")]) == {"a1": "acorn", "a2": "barrel", "a3": None}


@pytest.mark.parametrize(
    "guesses",
    [
        [("a1", "not a word"), ("Agent 1", "another")],
        [("a1", "acorns"), ("Agent 1", None), ("1", 7)],
    ],
)
def test_two_keys_for_one_agent_that_both_match_nothing_give_no_guess(
    guesses: list[tuple[str, Any]],
) -> None:
    assert matched(guesses)["a1"] is None


@pytest.mark.parametrize(
    "guesses",
    [
        [("a1", "acorn"), ("Agent 1", "barrel")],
        [("a1", "acorn"), ("a1", "barrel")],  # the same key written twice
        [("A1", "acorn"), ("agent_1", "Acorn"), ("1", "barrel")],
        [("a1", "acorn"), ("agent1", "BARREL ")],
        # A guess that is not in the list matches to nothing, which is not `acorn`.
        [("a1", "acorn"), ("Agent 1", "not a word")],
        [("a1", "acorns"), ("Agent 1", "acorn")],
        [("a1", "acorn"), ("Agent 1", None)],
    ],
)
def test_two_keys_for_one_agent_whose_matched_guesses_differ_leave_that_guess_missing(
    guesses: list[tuple[str, Any]],
) -> None:
    # The other agents' guesses are not touched.
    assert matched([*guesses, ("a2", "barrel"), ("Agent 3", "CACTUS")]) == {
        "a1": None,
        "a2": "barrel",
        "a3": "cactus",
    }


def test_reply_is_parsed_and_matched_end_to_end() -> None:
    text = """```json
{
  "reasoning": "Agent 2 opened with a D.",
  "guesses": {
    "Agent 1": " Ladder ",
    "a2": "DOLPHIN",
    "3": "feathers",
    "a7": "acorn",
    "note": "not sure about the third"
  }
}
```"""
    reply = decode(text)

    assert reply.reasoning == "Agent 2 opened with a D."
    assert match_guesses(reply.guesses, AGENTS, WORDS) == {
        "a1": "ladder",
        "a2": "dolphin",
        "a3": None,  # `feathers` is not in the list
    }
    # The raw guesses keep the keys and the values as the model wrote them.
    assert reply.guesses_raw == {
        "Agent 1": " Ladder ",
        "a2": "DOLPHIN",
        "3": "feathers",
        "a7": "acorn",
        "note": "not sure about the third",
    }
