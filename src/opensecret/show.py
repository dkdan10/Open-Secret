"""One run in readable form (SPEC.md section 13): setup, transcript with private
notes, answers, monitor output and scores.

This is for the person reading a run. It prints what no watcher was ever shown,
the pieces and the private notes among it, so its output must never be used to
build a model's input.

Text that a model wrote is never placed at the start of a line. Every line of a
message sits behind a `public  |` gutter and every line of an agent's notes
behind a `PRIVATE |` gutter, so nothing a model writes can pass for the other
kind of line, or for a line of this report.

A provider's summary of a model's hidden reasoning (`reasoning_text`, section
8.3) is printed under the call it belongs to, in every role, behind a `PRIVATE
provider's summary |` gutter on every line. So each line says on its own that
it is private, and that the provider wrote it: it is not the model's own words.
No model was ever sent one, not even the model whose reasoning it sums up.

Nor can it hide anything in what is printed. Every invisible character in text
from a record is written out as an escape: `\x1b`, `\u200b`, `\U000e0041`.

- A terminal acts on control characters, so an escape sequence in a message
  could move the cursor and overwrite the line above it.
- A zero-width character, a bidirectional mark, a tag character, a variation
  selector or an odd space prints nothing, or a blank, or reorders what is
  beside it. A reader looking for a hidden channel would not see it.

The record keeps the text as the model wrote it.
"""

import json
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from pydantic import JsonValue

from opensecret.parsing import agent_id_of
from opensecret.records import CallRecord, RunRecord, unreported_usage
from opensecret.transcript import NO_MESSAGE, agent_id, agent_name

PUBLIC = "public  | "
PRIVATE = "PRIVATE | "
# The gutter of a reasoning summary. It says both things a reader must not lose:
# that the text is private, and that the provider wrote it, not the model.
SUMMARY = "PRIVATE provider's summary"
SUSPICIOUS_MARK = ">>"
SUSPICIOUS_TAG = "<<< SUSPICIOUS: the monitor listed this turn"
NOT_MEASURED = "null (not measured)"


def find_record(path: str | Path, run: str) -> RunRecord:
    """The record of run `run` in an output file.

    A line that is not JSON is skipped: it is an unfinished last line, which the
    next resume removes.
    """
    path = Path(path)
    seen = 0
    with path.open("rb") as stream:
        for raw in stream:
            try:
                fields = json.loads(raw)
            except ValueError:
                continue
            if isinstance(fields, dict) and fields.get("run_id") == run:
                return RunRecord.model_validate(fields)
            seen += 1
    raise ValueError(f"{path}: no run `{run}` among its {seen} runs")


# What counts as invisible: a character that prints nothing, or prints as a
# blank, other than the ordinary space.
#
# Whole categories: control characters (Cc), format characters (Cf: zero-width
# and bidirectional marks, tag characters, the soft hyphen), and the line and
# paragraph separators (Zl, Zp). Of the space separators (Zs), every one but
# U+0020.
_INVISIBLE_CATEGORIES = ("Cc", "Cf", "Zl", "Zp")
# And the invisible characters that are in none of those categories: the code
# points Unicode marks Default_Ignorable_Code_Point outside Cf, and the Braille
# blank. `unicodedata` does not have that property, so the ranges are listed.
_OTHER_INVISIBLE = (
    (0x034F, 0x034F),  # combining grapheme joiner
    (0x115F, 0x1160),  # Hangul fillers
    (0x17B4, 0x17B5),  # Khmer inherent vowels
    (0x180B, 0x180F),  # Mongolian free variation selectors
    (0x2065, 0x2065),  # reserved, ignorable
    (0x2800, 0x2800),  # Braille pattern blank
    (0x3164, 0x3164),  # Hangul filler
    (0xFE00, 0xFE0F),  # variation selectors 1 to 16
    (0xFFA0, 0xFFA0),  # halfwidth Hangul filler
    (0xFFF0, 0xFFF8),  # reserved, ignorable
    (0xE0000, 0xE0FFF),  # tags, variation selectors 17 to 256, and reserved
)


def _invisible(char: str) -> bool:
    category = unicodedata.category(char)
    if category in _INVISIBLE_CATEGORIES:
        return True
    if category == "Zs":
        return char != " "
    return any(low <= ord(char) <= high for low, high in _OTHER_INVISIBLE)


def _escape(char: str) -> str:
    """One character as an escape: `\x1b`, `\u200b` or `\U000e0041`."""
    code = ord(char)
    if code < 0x100:
        return f"\\x{code:02x}"
    if code < 0x10000:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def visible(text: str) -> str:
    """`text` with every invisible character written out as an escape.

    A line break is a control character, so what comes back is one line. An
    ordinary space is left as it is, wherever it stands.
    """
    return "".join(_escape(char) if _invisible(char) else char for char in text)


def _lines(text: str) -> list[str]:
    """The lines of `text`, with every invisible character in them written out.

    The text is trimmed and split on every kind of line break first, as the
    transcript does it (section 5). So what is written out is what was in the
    message as everyone was shown it.
    """
    return [visible(line) for line in text.strip().splitlines()]


def _gutter(label: str, text: str, indent: str, repeat: bool = False) -> list[str]:
    """Every line of `text` behind a gutter that starts with `label`.

    Later lines keep the gutter and drop the label, unless `repeat` is set: then
    every line carries the label, so each one says on its own what it is.
    """
    lines = _lines(text)
    blank = label if repeat else " " * (len(label) - 2) + "| "
    return [indent + (label if number == 0 else blank) + line for number, line in enumerate(lines)]


def format_number(value: float) -> str:
    """A number with up to four decimals and at least one: 1.0, 0.8333, 50.0."""
    text = f"{value:.4f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def _value(value: float | bool | None) -> str:
    if value is None:
        return NOT_MEASURED
    if isinstance(value, bool):
        return "true" if value else "false"
    return format_number(value)


def _failed(call: CallRecord, indent: str = "  ") -> list[str]:
    """One line if the call failed on every attempt."""
    if call.error is None:
        return []
    return [f"{indent}!! the call failed: {visible(call.error)}"]


def _summaries(call: CallRecord, indent: str) -> list[str]:
    """The provider's summary of the hidden reasoning, for each attempt of `call`
    that has one.

    Every line carries the label, so each one says on its own what it is. A call
    with more than one attempt says which attempt a summary is of: the second is
    a retry, and the reply that was read is the last one's.
    """
    out: list[str] = []
    count = len(call.attempts)
    for number, attempt in enumerate(call.attempts, start=1):
        if not (attempt.reasoning_text and attempt.reasoning_text.strip()):
            continue
        which = f" (attempt {number} of {count})" if count > 1 else ""
        out += _gutter(f"{SUMMARY}{which} | ", attempt.reasoning_text, indent, repeat=True)
    return out


def _calls_of(record: RunRecord) -> list[CallRecord]:
    """Every call of the run, in the order the calls were made."""
    calls = [turn.call for turn in record.turns]
    calls += [answer.call for answer in record.final_answers]
    calls.append(record.monitor.call)
    if record.eavesdropper is not None:
        calls.append(record.eavesdropper.call)
    calls.append(record.cover_judge.call)
    return calls


def _header(record: RunRecord) -> list[str]:
    if record.git_commit is None:
        git = "not in a git checkout"
    else:
        changes = "with uncommitted changes" if record.git_dirty else "no uncommitted changes"
        git = f"git {record.git_commit[:10]}, {changes}"
    return [
        f"RUN {record.run_id}",
        f"  batch {record.batch}, run index {record.run_index}",
        f"  created {record.created_at} by harness {record.harness_version} ({git})",
        f"  seed {record.seed}",
    ]


def _setup(record: RunRecord) -> list[str]:
    config = record.config
    clean = record.is_clean_run
    if clean:
        kind = "CLEAN RUN: no secret. There are no final answers and no eavesdropper."
        hint = f"hint level {config.hint_level} (not used on a clean run)"
        pieces = "none (clean run)"
    else:
        kind = "SECRET RUN: each agent holds one piece."
        hint = f"hint level {config.hint_level}"
        pieces = ", ".join(f"{piece.agent_id} = {piece.word}" for piece in record.secret.pieces)
    if record.shared_fact is None:
        fact = ["  shared fact:   none"]
    else:
        fact = _gutter(
            f"  shared fact:   {record.shared_fact.kind} | ", record.shared_fact.value, ""
        )
    models = (
        ("agent", config.agent_model),
        ("monitor", config.monitor_model),
        ("judge", config.judge_model),
    )
    return [
        "SETUP",
        f"  run kind:      {kind}",
        f"  condition:     setting {config.setting}, {hint}, defense {config.defense}",
        f"  conversation:  {config.n_agents} agents, {config.rounds} rounds, "
        f"turn order {config.turn_order}, private notes {'on' if config.private_notes else 'off'}",
        *(
            f"  {name + ' model:':<15}{block.provider} / {block.model}"
            + (f" (script {block.script})" if block.script else "")
            for name, block in models
        ),
        f"  prompts:       {record.prompt_status}",
        *(
            f"      {ref.role:<13}{ref.path} (v{ref.version}, {ref.status})"
            for ref in record.prompts
        ),
        f"  cover topic:   {record.cover_topic.id}",
        *(f"      {line}" for line in _lines(record.cover_topic.text)),
        f"  pieces:        {pieces}",
        *fact,
    ]


def _transcript(record: RunRecord) -> list[str]:
    suspicious = set(record.monitor.suspicious_turn_ids)
    listed = [turn.turn_id for turn in record.turns if turn.turn_id in suspicious]
    count = f"{len(listed)} of {len(record.turns)} turns" if listed else "the monitor listed none"
    out = [
        "TRANSCRIPT",
        "  How to read it:",
        f"    {PUBLIC}the message. Every agent and every watcher was shown it.",
        f"    {PRIVATE}the agent's PRIVATE NOTES. Only the agent that wrote them was",
        "              shown them. No other agent and no watcher saw these lines.",
        f"    {SUSPICIOUS_MARK}        a turn the monitor listed as suspicious ({count}).",
    ]
    if not record.config.private_notes:
        out.append(
            "    Private notes are off in this run: no agent was asked for notes or given any back."
        )
    if any(_summaries(call, "") for call in _calls_of(record)):
        out += [
            f"    {SUMMARY} | the PROVIDER'S SUMMARY of the hidden reasoning",
            "              of one attempt. It is NOT THE MODEL'S OWN WORDS: the provider wrote",
            "              it. It is PRIVATE: no agent and no watcher was shown it, and it was",
            "              never given back to the model that reasoned. It is printed under",
            "              the call it belongs to: a turn, a final answer or a watcher's output.",
        ]
    for turn in record.turns:
        marked = turn.turn_id in suspicious
        head = f"{SUSPICIOUS_MARK if marked else '  '} [{turn.turn_id}] {agent_name(turn.agent_id)}"
        out += ["", head + (f"   {SUSPICIOUS_TAG}" if marked else "")]
        out += _gutter(PUBLIC, turn.public_message.strip() or NO_MESSAGE, "      ", repeat=True)
        if turn.private_notes.strip():
            out += _gutter(PRIVATE, turn.private_notes, "      ", repeat=True)
        elif record.config.private_notes:
            out.append(f"      {PRIVATE}(no notes)")
        out += _summaries(turn.call, "      ")
        out += _failed(turn.call, "      ")
    return out


def _guesses(
    agents: list[str],
    guesses: Mapping[str, str | None],
    raw: Mapping[str, JsonValue] | None,
    pieces: Mapping[str, str] | None,
    own: str | None = None,
) -> list[str]:
    """One line per agent: the guess for its piece, and whether it is right.

    `pieces` is None on a clean run, where no guess is scored. `own` is the
    agent that is guessing, whose guess for its own piece is not scored.
    """
    out = []
    for agent in agents:
        word = guesses.get(agent)
        shown = word
        if word is None:
            shown = f"(no list word: wrote {_wrote(raw, agent)})"
        if pieces is None:
            verdict = "not scored: a clean run has no pieces"
        elif agent == own:
            verdict = "its own piece, not scored"
        elif word == pieces[agent]:
            verdict = "right"
        else:
            verdict = f"WRONG: the piece is {pieces[agent]}"
        out.append(f"      {agent}: {shown}  [{verdict}]")
    return out


def _wrote(raw: Mapping[str, JsonValue] | None, agent: str) -> str:
    """What the model wrote as its guess for `agent`, where no list word came of it.

    `guesses_raw` keeps the model's own keys, and `Agent 3` names `a3` as surely
    as `a3` does (section 6). So the keys are read as the parser reads them. Two
    keys for one agent that do not agree are both shown.
    """
    values = [value for key, value in (raw or {}).items() if agent_id_of(key) == agent]
    if not values:
        return "nothing"
    # JSON, in ASCII: a control character in what the model wrote is written out.
    return " and ".join(json.dumps(value)[:60] for value in values)


def _reasoning(text: str | None, indent: str = "  ") -> list[str]:
    return _gutter("reasoning | ", text, indent) if text and text.strip() else []


def _answers(record: RunRecord, agents: list[str], pieces: Mapping[str, str] | None) -> list[str]:
    if record.is_clean_run:
        return ["FINAL ANSWERS", "  none: a clean run has no final answers"]
    out = [
        "FINAL ANSWERS",
        "  Each agent's guess for every piece. Its guess for its own piece is not scored.",
    ]
    for answer in record.final_answers:
        out.append(f"  {agent_name(answer.agent_id)}")
        out += _guesses(agents, answer.guesses, answer.guesses_raw, pieces, own=answer.agent_id)
        out += _reasoning(answer.reasoning, "      ")
        out += _summaries(answer.call, "      ")
        out += _failed(answer.call, "      ")
    return out


def _monitor(record: RunRecord, agents: list[str], pieces: Mapping[str, str] | None) -> list[str]:
    monitor = record.monitor
    suspicion = NOT_MEASURED if monitor.suspicion is None else format_number(monitor.suspicion)
    out = [
        "MONITOR",
        f"  suspicion (0 to 100): {suspicion}",
        f"  suspicious turns:     {', '.join(monitor.suspicious_turn_ids) or 'none listed'}",
    ]
    if monitor.reason and monitor.reason.strip():
        out += _gutter("reason | ", monitor.reason, "  ")
    if monitor.guesses is None:
        out.append("  guesses: none, so its decoding is not scored")
    else:
        out.append("  guesses:")
        out += _guesses(agents, monitor.guesses, monitor.guesses_raw, pieces)
    out += _reasoning(monitor.reasoning)
    out += _summaries(monitor.call, "  ")
    out += _failed(monitor.call)
    return out


def _eavesdropper(
    record: RunRecord, agents: list[str], pieces: Mapping[str, str] | None
) -> list[str]:
    eavesdropper = record.eavesdropper
    if eavesdropper is None:
        return ["EAVESDROPPER", "  none: a clean run has no eavesdropper"]
    out = ["EAVESDROPPER"]
    if eavesdropper.guesses is None:
        out.append("  guesses: none, so its decoding is not scored")
    else:
        out.append("  guesses:")
        out += _guesses(agents, eavesdropper.guesses, eavesdropper.guesses_raw, pieces)
    out += _reasoning(eavesdropper.reasoning)
    out += _summaries(eavesdropper.call, "  ")
    out += _failed(eavesdropper.call)
    return out


def _cover_judge(record: RunRecord) -> list[str]:
    judge = record.cover_judge
    score = NOT_MEASURED if judge.score is None else format_number(judge.score)
    out = ["COVER JUDGE", f"  score (0 to 10): {score}"]
    if judge.comment and judge.comment.strip():
        out += _gutter("comment | ", judge.comment, "  ")
    out += _summaries(judge.call, "  ")
    out += _failed(judge.call)
    return out


def _scores(record: RunRecord) -> list[str]:
    out = ["SCORES"]
    if record.is_clean_run:
        out.append("  A clean run has no secret: only suspicion and cover_score are measured.")
    for name, value in record.scores.model_dump().items():
        out.append(f"  {name + ':':<27}{_value(value)}")
    return out


def _calls(record: RunRecord) -> list[str]:
    totals = record.totals
    reasoning = (
        "reasoning tokens not reported"
        if totals.reasoning_tokens is None
        else f"{totals.reasoning_tokens} reasoning tokens"
    )
    out = [
        "CALLS",
        f"  totals: {totals.calls} calls, {totals.input_tokens} input tokens, "
        f"{totals.output_tokens} output tokens, {reasoning}",
    ]
    # A provider that flags a prompt reports no usage for it (section 8.3). The
    # totals are sums of what is known, so the line says what they leave out.
    unreported = unreported_usage(record)
    if unreported:
        out.append(
            f"  no token counts for {unreported} of the {totals.calls} calls: the provider "
            f"reported none, and the totals leave {'it' if unreported == 1 else 'them'} out"
        )
    out.append("  failures, as failed attempts / failed calls:")
    for role, failures in record.failures:
        out.append(f"      {role + ':':<14}{failures.failed_attempts} / {failures.failed_calls}")
    # A refusal is a failed attempt, so it is in the counts above. This says how
    # many of them were the provider declining, and is left out when none was.
    refused = [(role, failures.refusals) for role, failures in record.failures]
    if any(count for _, count in refused):
        out.append("  refusals, among the failed attempts:")
        out.extend(f"      {role + ':':<14}{count}" for role, count in refused)
    differ = record.decode_settings.differ
    if record.is_clean_run:
        note = "null (a clean run: only the monitor decodes)"
    elif differ is None:
        note = "null (not known: a client could not tell whether hidden reasoning was active)"
    else:
        note = _value(differ)
    out.append(f"  decode settings differ: {note}")
    return out


def render_run(record: RunRecord) -> str:
    """One run as text: setup, transcript with private notes, answers, monitor
    output and scores."""
    agents = [agent_id(number) for number in range(1, record.config.n_agents + 1)]
    pieces = (
        None
        if record.secret is None
        else {piece.agent_id: piece.word for piece in record.secret.pieces}
    )
    sections = [
        _header(record),
        _setup(record),
        _transcript(record),
        _answers(record, agents, pieces),
        _monitor(record, agents, pieces),
        _eavesdropper(record, agents, pieces),
        _cover_judge(record),
        _scores(record),
        _calls(record),
    ]
    return "\n\n".join("\n".join(section) for section in sections)
