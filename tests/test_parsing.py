"""The agent turn reply (SPEC.md section 6)."""

import re

import pytest

from opensecret.parsing import AgentReply, ParseError, parse_agent_reply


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
