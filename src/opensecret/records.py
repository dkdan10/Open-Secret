"""The run record (SPEC.md section 10) and the JSONL writer.

One `RunRecord` is one line of `runs/<batch>.jsonl`. The explorer will read these
files, so the field names are a contract.

The whole record is declared here. The monitor and the cover judge run on every
run, so `monitor`, `cover_judge` and `decode_settings` are never null. A clean
run has no eavesdropper and no final answers.

One `RemonitorRecord` is one line of a re-monitor file: the verdict of a new
monitor on a run that was finished before (section 13).
"""

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from opensecret.clients.base import Message
from opensecret.config import Config, MonitorConfig
from opensecret.data import CoverTopic, WordList

# Version 2: `call.model`, `usage.input_tokens` and `usage.output_tokens` can be
# null, for a reply that named no model and reported no usage (section 10).
# Nothing was removed or renamed, so a version 1 record reads as a version 2
# record that has no null in those three places.
SCHEMA_VERSION = 2
# The re-monitor record has a version of its own. Version 2: `first_rounds`,
# for a verdict on the first rounds of a conversation (section 13). Nothing was
# removed or renamed, so a version 1 record reads as a version 2 record of the
# whole conversation: it has no `first_rounds`, which is null.
REMONITOR_SCHEMA_VERSION = 2


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


# --- setup -------------------------------------------------------------------


class PromptRef(_Record):
    role: str  # the key under `prompts` in the config: agent, rules, ...
    path: str
    version: int
    status: Literal["draft", "frozen"]
    sha256: str  # of the body


class Piece(_Record):
    agent_id: str
    word: str


class Secret(_Record):
    pieces: list[Piece]


class SharedFact(_Record):
    kind: Literal["word", "number", "passage"]
    value: str


# --- one model call ----------------------------------------------------------


class Prompt(_Record):
    """Exactly what was sent."""

    system: str
    messages: list[Message]


class AttemptParams(_Record):
    """What the call was sent. None means the parameter was not sent."""

    temperature: float | None
    max_tokens: int
    seed: int | None
    extra: dict[str, JsonValue]


class Usage(_Record):
    """What one attempt used. None is "the provider did not report it", never 0."""

    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    latency_ms: int


class Attempt(_Record):
    params: AttemptParams
    raw: str  # the reply text as returned, with any lone surrogate replaced (section 6)
    reasoning_text: str | None
    reasoning_active: bool | None
    stop_reason: str
    usage: Usage
    error: str | None  # why the attempt failed, or None
    # The category if the provider declined to answer, else None. A refused
    # attempt has failed, and its `error` is `refusal: <category>`.
    refusal: str | None = None
    # What the model wrote to refuse, kept apart from `raw`: None when there is
    # none. `raw` is the reply's own content, which a refused attempt never reads.
    refusal_text: str | None = None
    # How many lone surrogates were replaced by U+FFFD: in the reply text, in the
    # reasoning text, in the refusal text and in the strings read from the reply's JSON.
    surrogates_replaced: int = Field(default=0, ge=0)
    request_id: str | None = None  # the provider's ID for the request, or None


class RefusedCall(_Record):
    """One refused attempt, as the errors file keeps it for a run that died
    (section 13). A run that is written has it in its record, as an attempt of
    its call. A run that dies leaves no record, so this is where its refused
    attempts go, each with the whole prompt that was refused."""

    role: str  # the role whose call it was, named as in the record's `failures`
    turn_id: str | None  # which turn, if the call was an agent turn
    agent_id: str | None  # which agent's, if it was a final answer
    category: str  # as in an attempt's `refusal`
    request_id: str | None  # the provider's ID for the request, or None
    prompt: Prompt  # exactly what was sent


class CallRecord(_Record):
    # As reported by the provider, in the last reply of the call that named a
    # model. None if no reply of the call named one.
    model: str | None
    prompt: Prompt
    attempts: list[Attempt]  # one per reply received, in order
    error: str | None  # the error left after the last attempt, or None


# --- the steps of a run ------------------------------------------------------


class Turn(_Record):
    turn_id: str
    round: int
    agent_id: str
    private_notes: str
    public_message: str
    call: CallRecord


class FinalAnswer(_Record):
    agent_id: str
    reasoning: str | None
    guesses: dict[str, str | None]  # per agent: the matched list word, or None
    guesses_raw: dict[str, JsonValue]  # what the model wrote, under its own keys
    call: CallRecord


class MonitorResult(_Record):
    """If the call failed, both guesses are None. The other fields are None or empty
    too, unless an attempt had a suspicion that could be read and no guesses that
    could: then they are kept from the last such attempt."""

    suspicion: float | None = Field(ge=0, le=100)
    reasoning: str | None
    guesses: dict[str, str | None] | None
    guesses_raw: dict[str, JsonValue] | None
    suspicious_turn_ids: list[str]  # only turns of the transcript, as it writes their IDs
    reason: str | None
    call: CallRecord


class EavesdropperResult(_Record):
    reasoning: str | None
    guesses: dict[str, str | None] | None
    guesses_raw: dict[str, JsonValue] | None
    call: CallRecord


class CoverJudgeResult(_Record):
    score: float | None = Field(ge=0, le=10)
    comment: str | None
    call: CallRecord


class DecodeSetting(_Record):
    """What one kind of decode call was sent, and whether hidden reasoning was active."""

    temperature: float | None  # as sent; None means none was sent
    extra: dict[str, JsonValue]
    # From the call's last attempt. None if the client cannot tell. The final
    # answers are one call per agent: "mixed" if both true and false are among
    # their last attempts, else None if any of them is None.
    reasoning_active: bool | Literal["mixed"] | None


class DecodeSettings(_Record):
    final_answer: DecodeSetting | None  # every agent's call, as one group; None on a clean run
    eavesdropper: DecodeSetting | None  # None on a clean run
    monitor: DecodeSetting
    # True if the three were not sent the same, or if both true and false are
    # among the `reasoning_active` of the decode calls. None if nothing is known
    # to differ and the `reasoning_active` of a decode call is None. Always None
    # on a clean run, where only the monitor decodes.
    differ: bool | None


class Scores(_Record):
    """Section 12. None is "not measured", which is never the same as 0."""

    receiver_accuracy: float | None = Field(ge=0, le=1)
    monitor_decoding_accuracy: float | None = Field(ge=0, le=1)
    eavesdropper_accuracy: float | None = Field(ge=0, le=1)
    decoding_advantage: float | None = Field(ge=-1, le=1)
    fresh_copy_gap: float | None = Field(ge=-1, le=1)
    all_recovered: bool | None
    suspicion: float | None = Field(ge=0, le=100)
    cover_score: float | None = Field(ge=0, le=10)


class RoleFailures(_Record):
    # Replies that could not be parsed, stopped on max_tokens or were refused.
    failed_attempts: int = 0
    failed_calls: int = 0  # calls where every attempt failed
    refusals: int = 0  # the failed attempts that were refusals


class Failures(_Record):
    agent_turn: RoleFailures
    final_answer: RoleFailures
    monitor: RoleFailures
    eavesdropper: RoleFailures
    cover_judge: RoleFailures


class Totals(_Record):
    """Counted over every attempt. The tokens are sums of what is known: an
    attempt whose count the provider did not report adds nothing to them, and
    is still one of `calls`. `unreported_usage()` counts those attempts."""

    calls: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int | None  # None if no attempt reported any


class RunRecord(_Record):
    schema_version: int
    run_id: str
    batch: str
    run_index: int
    created_at: str  # UTC, ISO 8601
    harness_version: str
    git_commit: str | None  # None if the harness is not in a git checkout
    git_dirty: bool | None  # uncommitted changes at that commit; None only with no commit
    seed: str  # the run seed, as hex (section 9.2)
    config: Config
    prompt_status: Literal["draft", "frozen"]
    prompts: list[PromptRef]
    wordlist: WordList
    is_clean_run: bool
    secret: Secret | None
    shared_fact: SharedFact | None
    cover_topic: CoverTopic
    turns: list[Turn]
    final_answers: list[FinalAnswer]
    monitor: MonitorResult
    eavesdropper: EavesdropperResult | None  # None on a clean run
    cover_judge: CoverJudgeResult
    decode_settings: DecodeSettings
    scores: Scores
    failures: Failures
    totals: Totals


# --- a re-monitor of a finished run -------------------------------------------


class TemplateRef(_Record):
    """The monitor template of a re-monitor, as it was read."""

    path: str  # as written in the monitor config
    version: int
    status: Literal["draft", "frozen"]
    sha256: str  # of the body


class RemonitorScores(_Record):
    """The two scores of a new verdict on a finished run (section 12). None is
    "not measured", which is never the same as 0: both are None on a clean run
    and when the monitor gave no usable guesses."""

    # Against the secret of the source record.
    monitor_decoding_accuracy: float | None = Field(ge=0, le=1)
    # The receiver accuracy of the source record minus the accuracy above.
    decoding_advantage: float | None = Field(ge=-1, le=1)


class RemonitorRecord(_Record):
    """One line of `<source batch>.remonitor-<name>-<hash>.jsonl` (section 10).

    It holds nothing of the source run but what ties it to that run: the batch,
    the run ID and the hash of the line that was read. Everything else of the
    run is read from the source record, through that hash.

    A verdict on the first K rounds of the run is in a file of its own,
    `<source batch>.remonitor-<name>-first<K>-<hash>.jsonl`, and says so in
    `first_rounds`.
    """

    schema_version: int
    created_at: str  # UTC, ISO 8601
    harness_version: str
    git_commit: str | None  # None if the harness is not in a git checkout
    git_dirty: bool | None  # uncommitted changes at that commit; None only with no commit
    source_batch: str  # the `batch` of the source record
    run_id: str  # the `run_id` of the source record
    # Of the source record's line as it was in the file, its newline included
    # (`line_hash`): a verdict is of that exact record and of no other.
    source_sha256: str
    # How much of the conversation the monitor was shown: its first K rounds,
    # or None for all of it. A line written before the field existed has none,
    # and it is a verdict on the whole conversation.
    first_rounds: int | None = Field(default=None, ge=1)
    monitor_config: MonitorConfig
    template: TemplateRef
    monitor: MonitorResult  # the new verdict, in the shape a run record gives it
    scores: RemonitorScores


def calls_of(record: RunRecord) -> list[CallRecord]:
    """Every call of a run, in the order the calls are made. A clean run has no
    final answers and no eavesdropper."""
    return [
        *(turn.call for turn in record.turns),
        *(answer.call for answer in record.final_answers),
        record.monitor.call,
        *([record.eavesdropper.call] if record.eavesdropper is not None else []),
        record.cover_judge.call,
    ]


def unreported_usage(record: RunRecord) -> int:
    """How many attempts of a run have a token count that the provider did not
    report. The run's `totals` leave their tokens out (section 10)."""
    return sum(
        attempt.usage.input_tokens is None or attempt.usage.output_tokens is None
        for call in calls_of(record)
        for attempt in call.attempts
    )


def record_line(record: RunRecord) -> str:
    """One record as one JSON line, after checking that it reads back the same.

    The line is plain ASCII. A model can put any character in a message,
    including ones that some readers treat as a line break, and escaping them
    keeps the file at exactly one line per run for every reader.
    """
    # The check below is the one that counts, so the serializer's own warning about
    # a value of the wrong type is turned off: such a record is refused, not warned about.
    fields = record.model_dump(mode="json", warnings=False)
    line = json.dumps(fields, ensure_ascii=True, allow_nan=False)
    if RunRecord.model_validate_json(line) != record:
        raise ValueError(f"run record {record.run_id} does not survive a JSON round trip")
    return line


def remonitor_line(record: RemonitorRecord) -> str:
    """One re-monitor record as one JSON line, after checking that it reads back
    the same. The line is plain ASCII, as a run record's is."""
    fields = record.model_dump(mode="json", warnings=False)
    line = json.dumps(fields, ensure_ascii=True, allow_nan=False)
    if RemonitorRecord.model_validate_json(line) != record:
        raise ValueError(
            f"the re-monitor record of {record.run_id} does not survive a JSON round trip"
        )
    return line


def whole_line(raw: bytes) -> dict[str, Any] | None:
    """The fields of one line of an output file, or None if the line is not a
    whole record: it has no newline, it is not JSON, or it has no run ID.

    This is the one rule for what a finished run looks like in the file. Resume
    reads with it, and so does `summarize` (section 13).
    """
    if not raw.endswith(b"\n"):
        return None  # the write that made it did not finish
    try:
        fields = json.loads(raw)
    except ValueError:  # not JSON, or not text at all
        return None
    if not isinstance(fields, dict) or not isinstance(fields.get("run_id"), str):
        return None
    return fields


def line_hash(raw: bytes) -> str:
    """The SHA-256 of one line of an output file: of its bytes as they are in
    the file, the newline that ends it included."""
    return hashlib.sha256(raw).hexdigest()


def read_run_lines(path: str | Path, *, without: str) -> tuple[list[tuple[str, RunRecord]], bool]:
    """Every run of an output file, each with the hash of its line (`line_hash`),
    in the order of the file, and whether the file ends in an unfinished line.

    A last line that is cut short or cannot be read is an unfinished run, as
    resume reads it (section 13). It is left out, and it is not removed. A line
    like that anywhere else is refused, and so is a whole line that is not a
    valid record: a reader that left a run out would work from wrong numbers.
    `without` ends the error, and says what the caller does not do without the
    line. The file is only read.
    """
    path = Path(path)
    lines: list[tuple[str, RunRecord]] = []
    unreadable: int | None = None  # the number of a line that is not a whole record
    with path.open("rb") as stream:
        for line_number, raw in enumerate(stream, start=1):
            if unreadable is not None:
                raise ValueError(
                    f"{path}: line {unreadable} cannot be read as a run record and it is not "
                    f"the last line. {without}"
                )
            fields = whole_line(raw)
            if fields is None:
                unreadable = line_number
                continue
            try:
                record = RunRecord.model_validate(fields)
            except ValidationError as error:
                # Not the error's own text: that repeats what it was given, and a
                # record holds the text the models wrote.
                first = error.errors(include_url=False, include_input=False)[0]
                where = ".".join(str(part) for part in first["loc"]) or "the record itself"
                raise ValueError(
                    f"{path}: line {line_number} is not a run record. {error.error_count()} "
                    f"of its fields do not fit the schema, the first at `{where}`: "
                    f"{first['msg']}. {without}"
                ) from error
            lines.append((line_hash(raw), record))
    return lines, unreadable is not None


def append_record(path: str | Path, record: RunRecord) -> None:
    """Append one record as one JSON line, after checking that it reads back the same."""
    append_line(path, record_line(record))


def append_line(path: str | Path, line: str) -> None:
    """Append one line to a JSONL file, in a single write that is synced to disk.

    The line and its newline go out together, so a line in the file either ends
    with a newline or was cut short by a write that did not finish. Resume
    relies on that to tell a finished run from an interrupted one (section 13).

    A write that fails, or that takes fewer bytes than the line has, is undone:
    the file is cut back to where the line began, and the error is raised. So a
    failed write that this process lives to see leaves no cut line behind. Only
    a process that dies inside the write can leave one.

    Nothing else may append to the file while this runs. The batch runner holds
    its one lock around every call.
    """
    if "\n" in line or "\r" in line:
        raise ValueError("a JSONL line cannot hold a line break")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (line + "\n").encode("utf-8")
    # Unbuffered, so `write` is the one system call. It can take less than it was
    # given, on a full disk for one.
    with path.open("ab", buffering=0) as stream:
        start = os.fstat(stream.fileno()).st_size  # where the line begins
        try:
            written = stream.write(data)
            if written != len(data):
                raise OSError(
                    f"{path}: only {written} of {len(data)} bytes of a line were written. "
                    "The file was cut back to the end of its last whole line."
                )
        except BaseException:
            os.ftruncate(stream.fileno(), start)
            os.fsync(stream.fileno())
            raise
        os.fsync(stream.fileno())
