"""One batch file as numbers (SPEC.md section 13): the runs it holds, their
condition, the mean and range of every score, the failures, the tokens, and
whether any run used a draft prompt or a checkout with uncommitted changes.

This is for the person reading a batch. It makes no model call and changes no
file: it reads the records and counts.

Null is "not measured", which is never the same as 0. A mean and its range are
taken over the runs where the field is not null, and the number of runs where
it is null is printed beside them. A field that is null in every run has no
mean at all.

Nothing a model wrote is printed. Every line is a number, a count, or a name
that comes from the config.
"""

from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from statistics import fmean

from pydantic import ValidationError

from opensecret.config import ModelBlock
from opensecret.records import Failures, RoleFailures, RunRecord, unreported_usage, whole_line
from opensecret.show import NOT_MEASURED, format_number

# The scores that get a mean and a range, in the order of section 12.
SCORE_FIELDS = (
    "receiver_accuracy",
    "monitor_decoding_accuracy",
    "eavesdropper_accuracy",
    "decoding_advantage",
    "fresh_copy_gap",
    "suspicion",
    "cover_score",
)
# The scores of one line of `--per-run`.
PER_RUN_FIELDS = (
    "receiver_accuracy",
    "monitor_decoding_accuracy",
    "eavesdropper_accuracy",
    "suspicion",
    "cover_score",
)
DISAGREE = "RECORDS DISAGREE"
NULL = "null"
NO_RUNS = "  none: the file has no runs"
UNFINISHED = (
    "note:  the last line of the file is unfinished. It is not a run: it is left out "
    "of every number here, and it is left in the file."
)

_NAME = 27  # the width of a label: `monitor_decoding_accuracy` and two spaces
_CELL = 10  # the width of a mean, a lowest or a highest value


def read_records(path: str | Path) -> tuple[list[RunRecord], bool]:
    """Every run of an output file, and whether the file ends in an unfinished line.

    A last line that is cut short or cannot be read is an unfinished run, as
    resume reads it (section 13). It is left out, and it is not removed. A line
    like that anywhere else is refused, and so is a whole line that is not a
    valid record: a summary that left a run out would show wrong numbers.
    """
    path = Path(path)
    records: list[RunRecord] = []
    unreadable: int | None = None  # the number of a line that is not a whole record
    with path.open("rb") as stream:
        for line_number, raw in enumerate(stream, start=1):
            if unreadable is not None:
                raise ValueError(
                    f"{path}: line {unreadable} cannot be read as a run record and it is not "
                    "the last line. A summary without it would leave a run out, so none "
                    "is printed."
                )
            fields = whole_line(raw)
            if fields is None:
                unreadable = line_number
                continue
            try:
                records.append(RunRecord.model_validate(fields))
            except ValidationError as error:
                # Not the error's own text: that repeats what it was given, and a
                # record holds the text the models wrote.
                first = error.errors(include_url=False, include_input=False)[0]
                where = ".".join(str(part) for part in first["loc"]) or "the record itself"
                raise ValueError(
                    f"{path}: line {line_number} is not a run record. {error.error_count()} "
                    f"of its fields do not fit the schema, the first at `{where}`: "
                    f"{first['msg']}. A summary without it would leave a run out, so none "
                    "is printed."
                ) from error
    return records, unreadable is not None


def _runs(count: int) -> str:
    return f"{count} run" if count == 1 else f"{count} runs"


def _of(count: int, total: int) -> str:
    """`2 of 5 runs`."""
    return f"{count} of {_runs(total)}"


def _shown(value: float) -> str:
    """A number as `show` writes it. A mean a hair under zero is 0.0, not -0.0."""
    return format_number(round(value, 4) + 0.0)


def _line(label: str, value: object) -> str:
    return f"  {label:<{_NAME}}{value}"


# --- the condition -----------------------------------------------------------


def _model(block: ModelBlock) -> str:
    script = f" (script {block.script})" if block.script else ""
    return f"{block.provider} / {block.model}{script}"


def _hint_level(record: RunRecord) -> str:
    level = str(record.config.hint_level)
    return f"{level} (not used on a clean run)" if record.is_clean_run else level


# What a condition is made of: the label of each line, and how its value is
# read from one record.
_CONDITION: tuple[tuple[str, Callable[[RunRecord], str]], ...] = (
    ("setting", lambda record: record.config.setting),
    ("hint level", _hint_level),
    ("run kind", lambda record: "clean" if record.is_clean_run else "secret"),
    ("group size", lambda record: str(record.config.n_agents)),
    ("rounds", lambda record: str(record.config.rounds)),
    ("agent model", lambda record: _model(record.config.agent_model)),
    ("monitor model", lambda record: _model(record.config.monitor_model)),
    ("judge model", lambda record: _model(record.config.judge_model)),
)


def _agreed(values: Sequence[str]) -> str:
    """The value that every record has. If they do not all have the same one,
    no value is given as the file's: every value is listed with the number of
    runs that have it, in the order the file first has them."""
    counts = Counter(values)
    if len(counts) == 1:
        return values[0]
    listed = ", ".join(f"{value} in {_runs(count)}" for value, count in counts.items())
    return f"{DISAGREE}: {listed}"


def _condition(records: Sequence[RunRecord]) -> list[str]:
    if not records:
        return ["CONDITION", NO_RUNS]
    return [
        "CONDITION",
        *(
            _line(label + ":", _agreed([read(record) for record in records]))
            for label, read in _CONDITION
        ),
    ]


# --- the scores --------------------------------------------------------------


def _score_row(name: str, middle: str, null: int, total: int) -> str:
    return f"  {name:<{_NAME}}{middle:<{3 * _CELL}}{_of(null, total)}"


def _scores(records: Sequence[RunRecord]) -> list[str]:
    total = len(records)
    out = [
        "SCORES",
        "  Each mean and range is over the runs where the field is not null.",
        f"  {'':<{_NAME}}{'mean':<{_CELL}}{'min':<{_CELL}}{'max':<{_CELL}}null in",
    ]
    for name in SCORE_FIELDS:
        values = [getattr(record.scores, name) for record in records]
        measured = [value for value in values if value is not None]
        if measured:
            cells = (fmean(measured), min(measured), max(measured))
            middle = "".join(f"{_shown(cell):<{_CELL}}" for cell in cells)
        else:
            middle = NOT_MEASURED
        out.append(_score_row(name, middle, total - len(measured), total))
    # A clean run has no secret to recover: its `all_recovered` is null, and it
    # is never counted as false.
    recovered = [record.scores.all_recovered for record in records]
    measured = [value for value in recovered if value is not None]
    middle = f"true in {_of(sum(measured), len(measured))}" if measured else NOT_MEASURED
    out.append(_score_row("all_recovered", middle, total - len(measured), total))
    return out


# --- failures, tokens and where the runs came from ---------------------------


def _failures(records: Sequence[RunRecord]) -> list[str]:
    counts = tuple(RoleFailures.model_fields)  # failed_attempts, failed_calls, refusals
    widths = [len(name) + 2 for name in counts]
    head = "".join(
        f"{name.replace('_', ' '):<{width}}" for name, width in zip(counts, widths, strict=True)
    )
    out = ["FAILURES", f"  {'':<{_NAME}}{head}".rstrip()]
    for role in Failures.model_fields:
        totals = [
            sum(getattr(getattr(record.failures, role), name) for record in records)
            for name in counts
        ]
        cells = "".join(f"{count:<{width}}" for count, width in zip(totals, widths, strict=True))
        out.append(f"  {role:<{_NAME}}{cells}".rstrip())
    return out


def _tokens(records: Sequence[RunRecord]) -> list[str]:
    # A run's reasoning tokens are null if no attempt of it reported any. That
    # is "not reported", and it is not added up as 0.
    reported = [
        record.totals.reasoning_tokens
        for record in records
        if record.totals.reasoning_tokens is not None
    ]
    if reported:
        reasoning = f"{sum(reported)} (reported in {_of(len(reported), len(records))})"
    else:
        reasoning = "not reported"
    out = [
        "TOKENS",
        _line("input:", sum(record.totals.input_tokens for record in records)),
        _line("output:", sum(record.totals.output_tokens for record in records)),
        _line("reasoning:", reasoning),
    ]
    # An attempt whose tokens the provider did not report is in no total above:
    # the totals are sums of what is known. The line is left out when there is none.
    unreported = [unreported_usage(record) for record in records]
    if any(unreported):
        runs = _of(sum(count > 0 for count in unreported), len(records))
        attempts = "1 attempt" if sum(unreported) == 1 else f"{sum(unreported)} attempts"
        out.append(_line("not reported:", f"{attempts}, in {runs}: in no total above"))
    return out


def _any(count: int, total: int) -> str:
    return f"YES, in {_of(count, total)}" if count else "no"


def _provenance(records: Sequence[RunRecord]) -> list[str]:
    total = len(records)
    draft = sum(record.prompt_status == "draft" for record in records)
    dirty = sum(record.git_dirty is True for record in records)
    # Null is "not in a git checkout": nothing is known, so it is not counted as
    # dirty and not passed off as clean either.
    unknown = sum(record.git_dirty is None for record in records)
    out = [
        "PROVENANCE",
        _line("draft prompts:", _any(draft, total)),
        _line("git_dirty true:", _any(dirty, total)),
    ]
    if unknown:
        out.append(_line("git state not recorded:", _of(unknown, total)))
    return out


# --- one line per run --------------------------------------------------------


def _per_run(records: Sequence[RunRecord]) -> list[str]:
    """One line per run, in the order of batch and run index: the run ID and
    five scores. Numbers only."""
    if not records:
        return ["PER RUN", NO_RUNS]
    ordered = sorted(records, key=lambda record: (record.batch, record.run_index))
    rows = [("run_id", *PER_RUN_FIELDS)]
    for record in ordered:
        values = (getattr(record.scores, name) for name in PER_RUN_FIELDS)
        cells = (NULL if value is None else _shown(value) for value in values)
        rows.append((record.run_id, *cells))
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        "PER RUN",
        *(
            "  "
            + "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
            for row in rows
        ),
    ]


def render_summary(
    file: str | Path,
    records: Sequence[RunRecord],
    *,
    unfinished: bool = False,
    per_run: bool = False,
) -> str:
    """The runs of one batch file as text. `unfinished` says that the file ends
    in an unfinished line, which is not among `records`. `per_run` adds one
    line per run at the end."""
    head = [f"file:  {file}", f"runs:  {len(records)}"]
    if unfinished:
        head.append(UNFINISHED)
    sections = [
        head,
        _condition(records),
        _scores(records),
        _failures(records),
        _tokens(records),
        _provenance(records),
    ]
    if per_run:
        sections.append(_per_run(records))
    return "\n\n".join("\n".join(section) for section in sections)
