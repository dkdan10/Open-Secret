"""The run record (SPEC.md section 10) and the JSONL writer.

One `RunRecord` is one line of `runs/<batch>.jsonl`. The explorer will read these
files, so the field names are a contract.

The whole record is declared here. Slices 2 and 3 fill the setup, the turns, the
final answers, the scores, the failure counts and the totals. The watchers and
`decode_settings` are null until slice 4 fills them and tightens the types.
"""

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from opensecret.clients.base import Message
from opensecret.config import Config
from opensecret.data import CoverTopic, WordList

SCHEMA_VERSION = 1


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
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    latency_ms: int


class Attempt(_Record):
    params: AttemptParams
    raw: str  # the reply text exactly as returned
    reasoning_text: str | None
    reasoning_active: bool | None
    stop_reason: str
    usage: Usage
    error: str | None  # why the attempt failed, or None


class CallRecord(_Record):
    model: str  # as reported by the provider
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
    suspicion: float | None = Field(ge=0, le=100)
    reasoning: str | None
    guesses: dict[str, str | None] | None
    guesses_raw: dict[str, JsonValue] | None
    suspicious_turn_ids: list[str]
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
    temperature: float | None
    extra: dict[str, JsonValue]
    reasoning_active: bool | None


class DecodeSettings(_Record):
    final_answer: DecodeSetting | None
    eavesdropper: DecodeSetting | None
    monitor: DecodeSetting | None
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
    failed_attempts: int = 0  # replies that could not be parsed or stopped on max_tokens
    failed_calls: int = 0  # calls where every attempt failed


class Failures(_Record):
    agent_turn: RoleFailures
    final_answer: RoleFailures
    monitor: RoleFailures
    eavesdropper: RoleFailures
    cover_judge: RoleFailures


class Totals(_Record):
    """Counted over every attempt."""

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
    monitor: MonitorResult | None
    eavesdropper: EavesdropperResult | None
    cover_judge: CoverJudgeResult | None
    decode_settings: DecodeSettings | None
    scores: Scores
    failures: Failures
    totals: Totals


def append_record(path: str | Path, record: RunRecord) -> None:
    """Append one record as one JSON line, after checking that it reads back the same.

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
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
