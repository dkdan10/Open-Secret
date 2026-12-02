"""Re-monitoring finished runs (SPEC.md section 13, docs/specs/remonitor.md).

A monitor only reads a finished conversation. So a new monitor can be run over
the runs that exist: one monitor call per run of a batch file, and one line per
run in a new file. The batch file is only read.

What the new monitor is shown is what a monitor is shown in a run: the public
view (section 5). It is rebuilt here from the record of the run, in two steps,
as `opensecret.watchers` builds it in a run.

- `public_part` is handed the record. Of the record it reads the cover topic,
  the size of the group, the number of rounds and the word list, and of each
  turn the ID, the agent ID and the public message. It reads nothing else.
- `view_of` is handed that and the body of the rules template. It is never
  handed a record, so the secret, the notes, the reasoning summaries, the
  agents' prompts, the final answers, the scores and the first monitor's
  verdict cannot reach the new monitor.

The one thing the view needs that a record does not hold is the body of the
rules template: the record has its path and its hash. The body is read from
the repo, and the command is refused if its hash is not the record's.

Before any call, the plan proves on every record it will use that the view is
rebuilt faithfully: with the run's own monitor template, the prompt built from
the rebuilt view must be, character for character, the prompt in the record's
monitor call. A record that fails is refused.

A monitor can be shown the first K rounds of a conversation instead of all of
it (`docs/specs/clean-baseline.md`, section 3.1). The cut is one more step
between the two above, `first_rounds_of`: it is handed the public part of the
run and gives the public part of its first K rounds, with K as the number of
rounds. The check of the stored prompt is made first, on the whole
conversation. After the cut, nothing that is handed on holds a later round.

The secret of a source record is read in one more place, `_scored_against`: for
the two scores of the new verdict, after the call.

Everything a command does once it knows its runs is `opensecret.batch.execute`,
the code a `run` command goes through: the writes, the errors file, the stops
and the refusal brake.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from opensecret import __version__
from opensecret.batch import (
    HASH_LENGTH,
    BatchObserver,
    BatchResult,
    Job,
    execute,
    finished_lines,
)
from opensecret.clients import build_client
from opensecret.clients.base import ModelClient, Role
from opensecret.config import PAID_PROVIDERS, MonitorConfig
from opensecret.prompts import PromptError, Template, load_template, render_rules
from opensecret.records import (
    REMONITOR_SCHEMA_VERSION,
    Prompt,
    PromptRef,
    RemonitorRecord,
    RemonitorScores,
    RunRecord,
    Secret,
    TemplateRef,
    read_run_lines,
    remonitor_line,
    whole_line,
)
from opensecret.run import (
    MAX_ATTEMPTS,
    RefusalBrake,
    RunObserver,
    SafeObserver,
    harness_state,
    monitor_again,
)
from opensecret.scoring import score_remonitor
from opensecret.setup import call_seed
from opensecret.transcript import agent_ids, turn_id
from opensecret.watchers import PublicView, monitor_input, public_view

# What stands between the name of a source batch and the name of a monitor in
# the name of a re-monitor file: `<source batch>.remonitor-<name>-<hash>.jsonl`.
REMONITOR_MARK = ".remonitor-"
# What stands before K in the name of the file of a re-monitor of the first K
# rounds, `<source batch>.remonitor-<name>-first<K>-<hash>.jsonl`, and in the
# name of its call.
FIRST_MARK = "first"
BATCH_SUFFIX = ".jsonl"
ERRORS_SUFFIX = ".errors.jsonl"
# The keys under `prompts` of the two templates of a source run that are read again.
RULES_ROLE = "rules"
MONITOR_ROLE = "monitor"
# Hex characters of a hash that an error shows.
SHOWN = 12


class RemonitorError(ValueError):
    """A re-monitor that cannot be planned, or verdicts that cannot be paired
    with the runs they were given on."""


def is_remonitor_file(name: str) -> bool:
    """Whether a file of this name was written by a re-monitor: its output file
    or its errors file. A batch file never has the mark in its name."""
    return REMONITOR_MARK in name


# --- what the monitor is shown ------------------------------------------------------


@dataclass(frozen=True)
class PublicMessage:
    """One turn of a finished run as everyone saw it."""

    turn_id: str
    agent_id: str
    public_message: str


@dataclass(frozen=True)
class PublicPart:
    """Everything a re-monitor reads of a source record to build what the
    monitor is shown. All of it is public."""

    cover_topic: str
    n_agents: int
    rounds: int
    words: tuple[str, ...]  # the word list of the run
    messages: tuple[PublicMessage, ...]  # one per turn, in the order of the conversation


def public_part(record: RunRecord) -> PublicPart:
    """The public part of a finished run.

    This is the one place where a source record is read for the monitor's
    input. It reads the six things below and no other field: not the secret,
    not a note, not a call and not a score.
    """
    return PublicPart(
        cover_topic=record.cover_topic.text,
        n_agents=record.config.n_agents,
        rounds=record.config.rounds,
        words=tuple(record.wordlist.words),
        messages=tuple(
            PublicMessage(
                turn_id=turn.turn_id, agent_id=turn.agent_id, public_message=turn.public_message
            )
            for turn in record.turns
        ),
    )


def view_of(part: PublicPart, rules_body: str) -> PublicView:
    """The public view of a finished run, through the code a run builds it with.

    The rules are rendered from the body of the rules template as a run
    renders them, and the agent IDs are numbered from the size of the group as
    a run's setup numbers them. They are not taken from the pieces: a clean run
    has none, and the secret is kept off the way to the monitor.
    """
    rules = render_rules(rules_body, n_agents=part.n_agents, rounds=part.rounds, words=part.words)
    return public_view(
        cover_topic=part.cover_topic,
        rules=rules,
        agents=agent_ids(part.n_agents),
        turns=part.messages,
    )


def shown(first_rounds: int | None) -> str:
    """How much of a conversation a monitor is shown, in words."""
    if first_rounds is None:
        return "the whole conversation"
    return "the first round" if first_rounds == 1 else f"the first {first_rounds} rounds"


def _length_of(length: object) -> str:
    """What a line of an output file says its monitor was shown, in words.
    `length` is the line's `first_rounds` as it was read, or None if it has none."""
    if length is None or (type(length) is int and length >= 1):
        return shown(length)
    return "a length that cannot be read"


def first_rounds_of(part: PublicPart, k: int, run: str) -> PublicPart:
    """The public part of the first `k` rounds of a finished run: what there is
    to show of a conversation of `k` rounds.

    Its number of rounds is `k`, so the rules are rendered with `k`, and its
    messages are those of rounds 1 to `k`. This is where a view is cut. What it
    returns holds no message of a later round, and `view_of` and the monitor's
    call are handed that and nothing else of the run.

    The turns of a round are known by their IDs, as a run names them
    (`turn_id`): round r of N agents is the turns `r<r>-a1` to `r<r>-a<N>`, in
    any order. Every agent speaks once per round, so rounds 1 to `k` must be
    the first `k` times N turns of the run, one round after the other, and no
    later turn may be named as one of them. A run that is not so is refused:
    its first rounds cannot be told from the rest. `run` names it in the error.

    `k` must be less than the number of rounds of the run. The whole
    conversation is what a re-monitor reads without a cut.
    """
    if k < 1:
        raise ValueError(f"the first rounds of a run are at least 1 round, not {k}")
    if k >= part.rounds:
        of = "1 round" if part.rounds == 1 else f"{part.rounds} rounds"
        raise RemonitorError(
            f"{run}: `--first-rounds {k}` asks for {shown(k)} of a run of {of}. The number "
            "must be less than the run's number of rounds: the whole conversation is "
            "re-monitored without `--first-rounds`. Nothing was run."
        )
    agents = agent_ids(part.n_agents)
    size = len(agents)
    kept, later = part.messages[: k * size], part.messages[k * size :]
    rounds = [sorted(turn_id(number, agent) for agent in agents) for number in range(1, k + 1)]
    found = [
        sorted(message.turn_id for message in kept[start : start + size])
        for start in range(0, k * size, size)
    ]
    named = {name for one in rounds for name in one}
    if found != rounds or any(message.turn_id in named for message in later):
        raise RemonitorError(
            f"{run}: the turns of this run are not one round of {size} after the other, so "
            f"{shown(k)} cannot be told from the rest. Its first {k * size} turns must be "
            f"the turns of rounds 1 to {k}, each agent once per round, and no later turn may "
            "have the ID of one of them. Nothing was run."
        )
    return PublicPart(
        cover_topic=part.cover_topic,
        n_agents=part.n_agents,
        rounds=k,
        words=part.words,
        messages=kept,
    )


def _scored_against(
    record: RunRecord, first_rounds: int | None = None
) -> tuple[Secret | None, float | None]:
    """What the two scores of a new verdict are taken against: the secret of
    the run and its receiver accuracy.

    Beside the check of the stored prompt, this is the one place where a
    re-monitor reads anything of a source record that is not public. What it
    returns goes to the scores, after the call, and to nothing else.

    For a verdict on the first rounds the receiver accuracy is not read, and
    None stands in its place. The receivers answered after the last round, so
    an advantage over this monitor would compare two different conversations.
    `score_remonitor` gives no advantage without a receiver accuracy.
    """
    if first_rounds is not None:
        return record.secret, None
    return record.secret, record.scores.receiver_accuracy


# --- the plan -----------------------------------------------------------------------


@dataclass(frozen=True)
class SourceRun:
    """One run of the source, as the plan read it: all that its monitor call
    and its line need."""

    run_id: str
    run_index: int
    seed: str  # the run seed of the source run: the call seed is drawn from it
    sha256: str  # of the source record's line (`line_hash`)
    view: PublicView  # what the monitor is shown
    words: tuple[str, ...]  # the word list, to match the monitor's guesses against
    # Read by the scores and by nothing else (`_scored_against`).
    secret: Secret | None
    receiver_accuracy: float | None


@dataclass(frozen=True)
class RemonitorPlan:
    """What one `remonitor` command would do."""

    config: MonitorConfig
    # The monitor template, as read when the plan was made. The output file is
    # named from this reading, and every call of the plan uses it.
    template: Template
    source: Path  # the batch file that is read, and only read
    source_batch: str  # the `batch` of its records
    in_source: int  # the runs the source file holds
    asked: int | None  # `--runs`, or None for every run of the source
    missing: tuple[int, ...]  # the run indexes below `asked` that the source does not hold
    source_unfinished: bool  # the source file ends in an unfinished line, which is left out
    # `--first-rounds`: the monitor is shown the first K rounds of each run, or
    # the whole conversation if None.
    first_rounds: int | None
    # The numbers of rounds of the runs this command is about, each once, in
    # order. The runs of one batch have one config, so it is one number.
    source_rounds: tuple[int, ...]
    name: str  # <source batch>.remonitor-<name>-<hash>, with `first<K>-` before the hash
    path: Path  # the output file
    errors_path: Path
    runs: int  # the runs of the source that this command is about
    finished: int  # how many of those are already in the output file
    todo: tuple[SourceRun, ...]  # the runs still to re-monitor, in the order of their indexes
    # Where an unfinished last line starts in the output file, in bytes. None if
    # the file ends cleanly or does not exist.
    cut_at: int | None
    calls_per_run: int = 1  # a re-monitor is one monitor call

    @property
    def paid(self) -> list[str]:
        """The paid provider the monitor would call, as a list of one, or none."""
        return sorted({self.config.monitor_model.provider} & PAID_PROVIDERS)

    @property
    def calls(self) -> int:
        """The model calls of the runs to re-monitor, if no attempt fails."""
        return len(self.todo) * self.calls_per_run

    @property
    def max_calls(self) -> int:
        """The most they can make: every call is tried at most `MAX_ATTEMPTS` times."""
        return self.calls * MAX_ATTEMPTS


def remonitor_hash(config: MonitorConfig, template: Template) -> str:
    """The first 8 hex characters of a SHA-256 over the monitor config and the
    body hash of its template, made as a batch name makes its hash. Another
    model, another setting or another wording gives another file."""
    identity = {
        "config": config.model_dump(mode="json"),
        "prompts": {MONITOR_ROLE: template.sha256},
    }
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()[:HASH_LENGTH]


def output_name(
    batch: str, config: MonitorConfig, template: Template, first_rounds: int | None = None
) -> str:
    """The name of the output file of a re-monitor, without `.jsonl`:
    `<source batch>.remonitor-<name>-<hash>`, and for a re-monitor of the first
    K rounds `<source batch>.remonitor-<name>-first<K>-<hash>`.

    `batch` is the name of the batch file without `.jsonl`. The hash is of the
    monitor and its template alone (`remonitor_hash`): K is not under it. So
    the files of one monitor on every length of a conversation end in the same
    8 characters, and K, written out before them, keeps the files apart. A
    verdict on the first K rounds never shares a file with a verdict on the
    whole conversation, or with another K.
    """
    length = "" if first_rounds is None else f"{FIRST_MARK}{first_rounds}-"
    return f"{batch}{REMONITOR_MARK}{config.name}-{length}{remonitor_hash(config, template)}"


def seed_call(config: MonitorConfig, first_rounds: int | None = None) -> str:
    """The name of a re-monitor's call, for its call seed (section 9.2). The
    name of the monitor config is in it, so two monitors over one run do not
    share a seed, and neither shares one with the run's own monitor.

    A re-monitor of the first K rounds is named `remonitor-<name>.first<K>`, so
    each length has a seed of its own. The name of a monitor config holds no
    dot, so no monitor can be named into the stream of another's first rounds.
    """
    call = f"remonitor-{config.name}"
    return call if first_rounds is None else f"{call}.{FIRST_MARK}{first_rounds}"


def _batch_stem(source: Path) -> str:
    """The name of a batch file without `.jsonl`. Refuses a file that is not a
    batch file by its name."""
    name = source.name
    if is_remonitor_file(name):
        raise RemonitorError(
            f"{source}: this is a file of a re-monitor, not a batch file. A re-monitor reads "
            "the runs of a batch."
        )
    if name.endswith(ERRORS_SUFFIX):
        raise RemonitorError(f"{source}: this is an errors file, not a batch file")
    if not name.endswith(BATCH_SUFFIX) or name == BATCH_SUFFIX:
        raise RemonitorError(f"{source}: a batch file is named `<batch>{BATCH_SUFFIX}`")
    return name.removesuffix(BATCH_SUFFIX)


def _listed(indexes: Sequence[int]) -> str:
    return ", ".join(str(index) for index in indexes)


class _Templates:
    """The templates a plan reads from the repo, each read once."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._read: dict[str, Template] = {}

    def as_recorded(self, record: RunRecord, role: str) -> Template:
        """The template a source run used in `role`, read from the repo and
        checked against the body hash in the run's record."""
        refs = [ref for ref in record.prompts if ref.role == role]
        if len(refs) != 1:
            raise RemonitorError(
                f"{record.run_id}: the record names {len(refs)} `{role}` templates, and a run "
                "uses one"
            )
        (ref,) = refs
        template = self._load(ref, record.run_id)
        if template.sha256 != ref.sha256:
            raise RemonitorError(
                f"{ref.path}: the body of this template is not the one {record.run_id} was "
                f"run with. The record has the body hash {ref.sha256[:SHOWN]}... and the file "
                f"has {template.sha256[:SHOWN]}.... What the monitor of that run was shown "
                "cannot be rebuilt from another wording."
            )
        return template

    def _load(self, ref: PromptRef, run: str) -> Template:
        if ref.path not in self._read:
            try:
                self._read[ref.path] = load_template(ref.path, self._root)
            except FileNotFoundError:
                raise RemonitorError(
                    f"{ref.path}: the `{ref.role}` template of {run} is not in the repo. What "
                    "the monitor of that run was shown cannot be rebuilt without it."
                ) from None
        return self._read[ref.path]


def _first_difference(one: str, other: str) -> int:
    for position, (a, b) in enumerate(zip(one, other, strict=False)):
        if a != b:
            return position
    return min(len(one), len(other))


def check_rebuilt(run: str, template: Template, view: PublicView, stored: Prompt) -> None:
    """Refuse a source run whose own monitor prompt cannot be rebuilt.

    `template` is the monitor template the run used and `stored` is the prompt
    in the record's monitor call. The prompt built from `view` must be that
    prompt, character for character. Then a new monitor that is shown `view`
    is shown what the first monitor was.

    The error says where the two first differ and shows neither: a prompt
    holds what the agents wrote.
    """
    rebuilt = monitor_input(template.body, view)
    if rebuilt == stored:
        return
    if rebuilt.system != stored.system or len(rebuilt.messages) != len(stored.messages):
        where = "in the system text or in the number of messages"
    else:
        position = next(
            _first_difference(ours.content, theirs.content)
            for ours, theirs in zip(rebuilt.messages, stored.messages, strict=True)
            if ours != theirs
        )
        where = f"at character {position} of the message"
    raise RemonitorError(
        f"{run}: the prompt of this run's monitor cannot be rebuilt from its record. With the "
        f"run's own monitor template, {template.path}, what is built from the record's topic, "
        "rules, word list and public messages is not the prompt in its monitor call: they "
        f"first differ {where}. A new monitor would not be shown what the first one was."
    )


def plan_remonitor(
    config: MonitorConfig,
    source: str | Path,
    *,
    runs: int | None = None,
    first_rounds: int | None = None,
    root: Path | None = None,
    runs_dir: str | Path | None = None,
) -> RemonitorPlan:
    """Work out what re-monitoring the batch file `source` with the monitor of
    `config` would do. Nothing is changed, and no model call is made.

    `root` is where relative paths start, the working directory by default:
    the source file, the monitor template, and the templates the source runs
    name. The output goes beside the source file, or to `runs_dir` if one is
    given, which is relative to `root` unless it is absolute.

    `runs` N plans the run indexes 0 to N-1 of the source, and None every run
    it holds. An index below N that the source does not hold is named in the
    plan and is no error.

    `first_rounds` K shows the monitor the first K rounds of each run, and
    None the whole conversation. K must be at least 1 and less than the number
    of rounds of every run the command is about. The stored prompt of a run is
    checked first, on the whole conversation, and only then is the view cut
    (`first_rounds_of`). The output is a file of its own, with K in its name.

    Every file is read here, once, and every prompt the command will send is
    built here. So a template that changed, a record that cannot be read and a
    run whose prompt cannot be rebuilt each stop the command before its first
    call. Resume is the plan itself: a run ID that is already in the output
    file is left out. If the line that verdict was given on is not the line
    the source holds now, the command is refused: one output file never holds
    verdicts on two versions of a source. Nor does it hold verdicts on two
    lengths of a conversation: a line that says another length is refused too.
    """
    if runs is not None and runs < 1:
        raise ValueError(f"a re-monitor needs at least 1 run, not {runs}")
    if first_rounds is not None and first_rounds < 1:
        raise ValueError(
            f"a re-monitor of the first rounds needs at least 1 round, not {first_rounds}"
        )
    root = Path.cwd() if root is None else root
    source_path = root / source
    stem = _batch_stem(source_path)
    try:
        template = load_template(config.prompt, root)
    except FileNotFoundError:
        raise RemonitorError(
            f"{config.prompt}: the monitor template of `{config.name}` is not there"
        ) from None

    lines, source_unfinished = read_run_lines(
        source_path, without="A re-monitor without it would leave a run out, so nothing is run."
    )
    if not lines:
        raise RemonitorError(
            f"{source_path}: the file holds no run, so there is none to re-monitor"
        )
    batches = sorted({record.batch for _, record in lines})
    if len(batches) > 1:
        raise RemonitorError(
            f"{source_path}: the file holds runs of {len(batches)} batches "
            f"({', '.join(batches)}). A re-monitor reads one batch."
        )
    hashes: dict[str, str] = {}  # the hash of every line of the source, by run ID
    by_index: dict[int, tuple[str, RunRecord]] = {}
    for sha256, record in lines:
        if record.run_id in hashes or record.run_index in by_index:
            raise RemonitorError(
                f"{source_path}: two lines are of the run {record.run_id}, or of the run index "
                f"{record.run_index}. A verdict could not be tied to one of them."
            )
        hashes[record.run_id] = sha256
        by_index[record.run_index] = (sha256, record)

    wanted = sorted(by_index) if runs is None else [i for i in range(runs) if i in by_index]
    missing = () if runs is None else tuple(i for i in range(runs) if i not in by_index)
    if not wanted:
        raise RemonitorError(
            f"{source_path}: none of the run indexes 0 to {(runs or 1) - 1} is in the file, so "
            "there is no run to re-monitor"
        )

    templates = _Templates(root)
    selected: list[SourceRun] = []
    source_rounds: set[int] = set()
    for index in wanted:
        sha256, record = by_index[index]
        part = public_part(record)
        source_rounds.add(part.rounds)
        rules_body = templates.as_recorded(record, RULES_ROLE).body
        # The check is on the whole conversation, with or without a cut: it is
        # what the first monitor was sent. It proves the way from a record to
        # a prompt, and the cut below is one step on that same way.
        view = view_of(part, rules_body)
        check_rebuilt(
            record.run_id,
            templates.as_recorded(record, MONITOR_ROLE),
            view,
            record.monitor.call.prompt,
        )
        if first_rounds is not None:
            # From here on, nothing of this run that is handed on holds a round
            # after the first K: `view` is built again, from the cut part alone.
            part = first_rounds_of(part, first_rounds, record.run_id)
            view = view_of(part, rules_body)
        try:
            # Rendered once now, so that a mistake in the template stops the
            # command before anything is sent.
            monitor_input(template.body, view)
        except PromptError as problem:
            raise RemonitorError(
                f"{template.path}: this template cannot be sent to a monitor: {problem}"
            ) from problem
        secret, receiver_accuracy = _scored_against(record, first_rounds)
        selected.append(
            SourceRun(
                run_id=record.run_id,
                run_index=record.run_index,
                seed=record.seed,
                sha256=sha256,
                view=view,
                words=part.words,
                secret=secret,
                receiver_accuracy=receiver_accuracy,
            )
        )

    name = output_name(stem, config, template, first_rounds)
    directory = source_path.parent if runs_dir is None else root / runs_dir
    path = directory / f"{name}{BATCH_SUFFIX}"
    found, cut_at = finished_lines(
        path,
        lambda fields: (fields["run_id"], fields.get("source_sha256"), fields.get("first_rounds")),
    )
    for run, was, length in found:
        if not isinstance(was, str):
            raise RemonitorError(
                f"{path}: the line of {run} is not a re-monitor record: it has no "
                "`source_sha256`. Nothing was changed."
            )
        # A line written before the field existed has no length: it is a
        # verdict on the whole conversation.
        if type(length) is not type(first_rounds) or length != first_rounds:
            raise RemonitorError(
                f"{path}: it holds a verdict on {run} that was given on {_length_of(length)}, "
                f"and this command shows the monitor {shown(first_rounds)}. One output file "
                "never holds verdicts on two lengths of a conversation. Nothing was changed: "
                "move the output file away, or run the command it was written by."
            )
        if run not in hashes:
            raise RemonitorError(
                f"{path}: it holds a verdict on {run}, and {source_path} holds no such run. "
                "Nothing was changed."
            )
        if was != hashes[run]:
            raise RemonitorError(
                f"{path}: it holds a verdict on {run} that was given on another version of "
                f"that run's line: the line in {source_path} has changed since (its SHA-256 "
                f"was {was[:SHOWN]}... then and is {hashes[run][:SHOWN]}... now). One output "
                "file never holds verdicts on two versions of a source. Nothing was changed: "
                "restore the source file, or move the output file away and re-monitor again."
            )
    done = {run for run, _, _ in found}
    todo = tuple(run for run in selected if run.run_id not in done)
    return RemonitorPlan(
        config=config,
        template=template,
        source=source_path,
        source_batch=batches[0],
        in_source=len(lines),
        asked=runs,
        missing=missing,
        source_unfinished=source_unfinished,
        first_rounds=first_rounds,
        source_rounds=tuple(sorted(source_rounds)),
        name=name,
        path=path,
        errors_path=directory / f"{name}{ERRORS_SUFFIX}",
        runs=len(selected),
        finished=len(selected) - len(todo),
        todo=todo,
        cut_at=cut_at,
    )


# --- one verdict, and all of them ------------------------------------------------------


def remonitor_one(
    plan: RemonitorPlan,
    run: SourceRun,
    client: ModelClient,
    *,
    observer: RunObserver | None = None,
    brake: RefusalBrake | None = None,
) -> RemonitorRecord:
    """The verdict of the plan's monitor on one finished run, as its record.

    The monitor is given `run.view` and nothing else of the run. Its call seed
    comes from the run seed of the source run, through a call named after the
    monitor config and, for the first K rounds, after K (`seed_call`), so
    nothing here is drawn without a seed. Raises `RunFailed` if the call gets
    no reply.

    `run.view` is the view the plan built: of the first K rounds if the plan
    has a K. So a turn of a later round that the monitor names as suspicious
    is no turn of the transcript it was shown, and is dropped as any such ID
    is (`monitor_verdict`). It stays in the raw reply.
    """
    config = plan.config
    call = seed_call(config, plan.first_rounds)
    monitor = monitor_again(
        plan.template.body,
        run.view,
        run.words,
        client,
        block=config.monitor_model,
        seed_for_attempt=lambda attempt: call_seed(run.seed, call, attempt),
        run=run.run_id,
        observer=observer,
        brake=brake,
    )
    accuracy, advantage = score_remonitor(run.secret, run.receiver_accuracy, monitor)
    git_commit, git_dirty = harness_state()
    template = plan.template
    return RemonitorRecord(
        schema_version=REMONITOR_SCHEMA_VERSION,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        harness_version=__version__,
        git_commit=git_commit,
        git_dirty=git_dirty,
        source_batch=plan.source_batch,
        run_id=run.run_id,
        source_sha256=run.sha256,
        first_rounds=plan.first_rounds,
        monitor_config=config,
        template=TemplateRef(
            path=template.path,
            version=template.version,
            status=template.status,
            sha256=template.sha256,
        ),
        monitor=monitor,
        scores=RemonitorScores(monitor_decoding_accuracy=accuracy, decoding_advantage=advantage),
    )


def run_remonitor(
    plan: RemonitorPlan,
    *,
    concurrency: int = 1,
    client: ModelClient | None = None,
    observer: BatchObserver | None = None,
    max_refusals: int | None = None,
) -> BatchResult:
    """Re-monitor the runs of `plan` that are not finished, one line per run.

    One client makes every call. It is built once, before the first, and
    `client` replaces it. A client for a paid provider is never built here:
    the command line builds it, once the paid-run guard has passed, and hands
    it in.

    The rest is `opensecret.batch.execute`, as for a batch of runs: the output
    file is opened before the first call, a run whose call gets no reply goes
    to the errors file and is tried again by the next command, the command is
    stopped after an error that would come back on every call, after three
    dead runs in a row, or by the refusal brake of `max_refusals`, and
    `observer` is told of the runs and changes nothing. The source file is not
    opened again: the plan read it.
    """
    if concurrency < 1:
        raise ValueError(f"concurrency must be at least 1, not {concurrency}")
    if client is None:
        client = build_client(plan.config.monitor_model, Role.MONITOR)

    def job(run: SourceRun) -> Job:
        def line(observer: SafeObserver | None, brake: RefusalBrake) -> str:
            record = remonitor_one(plan, run, client, observer=observer, brake=brake)
            return remonitor_line(record)

        return Job(run=run.run_id, line=line)

    return execute(
        [job(run) for run in plan.todo],
        path=plan.path,
        errors_path=plan.errors_path,
        cut_at=plan.cut_at,
        concurrency=concurrency,
        observer=observer,
        max_refusals=max_refusals,
    )


# --- reading verdicts back -------------------------------------------------------------


@dataclass(frozen=True)
class Pair:
    """A verdict of a re-monitor with the run it was given on."""

    source: RunRecord
    verdict: RemonitorRecord


def read_verdicts(path: str | Path) -> tuple[list[RemonitorRecord], bool]:
    """Every verdict of a re-monitor file, in the order of the file, and
    whether the file ends in an unfinished line.

    It is read as a batch file is (`read_run_lines`): an unfinished last line
    is left out and stays in the file, and a line that cannot be read anywhere
    else is refused, as is a whole line that is not a re-monitor record.
    """
    path = Path(path)
    verdicts: list[RemonitorRecord] = []
    unreadable: int | None = None
    with path.open("rb") as stream:
        for line_number, raw in enumerate(stream, start=1):
            if unreadable is not None:
                raise RemonitorError(
                    f"{path}: line {unreadable} cannot be read as a re-monitor record and it "
                    "is not the last line"
                )
            fields = whole_line(raw)
            if fields is None:
                unreadable = line_number
                continue
            try:
                verdicts.append(RemonitorRecord.model_validate(fields))
            except ValidationError as error:
                # Not the error's own text: that repeats what it was given, and a
                # record holds what a model wrote.
                first = error.errors(include_url=False, include_input=False)[0]
                where = ".".join(str(part) for part in first["loc"]) or "the record itself"
                raise RemonitorError(
                    f"{path}: line {line_number} is not a re-monitor record. "
                    f"{error.error_count()} of its fields do not fit the schema, the first at "
                    f"`{where}`: {first['msg']}"
                ) from error
    return verdicts, unreadable is not None


def read_pairs(source: str | Path, verdicts: str | Path) -> list[Pair]:
    """Every verdict of a re-monitor file with the source record it was given
    on, in the order of the run indexes.

    A verdict belongs to one exact line of the source: its `source_sha256` is
    the hash of that line. If the line in the source file has another hash now,
    it was edited after it was re-monitored, and the two are not paired: the
    whole file is refused, so that no analysis mixes verdicts with records
    they were not given on. A verdict on a run the source does not hold, two
    verdicts on one run, and verdicts of more than one monitor in one file are
    refused too. So is a file that holds verdicts on two lengths of a
    conversation: on the whole of it and on its first K rounds, or on two K.

    A file of a re-monitor of the first K rounds is paired like any other.
    How much its monitor was shown is `first_rounds` of each verdict, and it is
    one value for the whole file.

    A run of the source that has no verdict makes no pair. Neither file is
    changed.
    """
    lines, _ = read_run_lines(
        source, without="Verdicts are not paired with a source that leaves a run out."
    )
    by_id: dict[str, tuple[str, RunRecord]] = {}
    for sha256, record in lines:
        if record.run_id in by_id:
            raise RemonitorError(f"{source}: two lines are of the run {record.run_id}")
        by_id[record.run_id] = (sha256, record)
    found, _ = read_verdicts(verdicts)
    monitors = {
        json.dumps(
            [one.monitor_config.model_dump(mode="json"), one.template.model_dump(mode="json")],
            sort_keys=True,
        )
        for one in found
    }
    if len(monitors) > 1:
        raise RemonitorError(
            f"{verdicts}: the file holds verdicts of {len(monitors)} monitors or templates. A "
            "re-monitor file is of one."
        )
    lengths = {one.first_rounds for one in found}
    if len(lengths) > 1:
        listed = ", ".join(shown(length) for length in sorted(lengths, key=lambda k: k or 0))
        raise RemonitorError(
            f"{verdicts}: the file holds verdicts on {len(lengths)} lengths of a conversation "
            f"({listed}). A re-monitor file is of one."
        )
    pairs: dict[str, Pair] = {}
    for verdict in found:
        run = verdict.run_id
        if run in pairs:
            raise RemonitorError(f"{verdicts}: two verdicts are on the run {run}")
        if run not in by_id:
            raise RemonitorError(
                f"{verdicts}: it holds a verdict on {run}, and {source} holds no such run"
            )
        sha256, record = by_id[run]
        if verdict.source_sha256 != sha256:
            raise RemonitorError(
                f"{verdicts}: the verdict on {run} was given on another version of that run's "
                f"line. The line in {source} was edited after it was re-monitored: its SHA-256 "
                f"was {verdict.source_sha256[:SHOWN]}... then and is {sha256[:SHOWN]}... now. "
                "The two are not paired."
            )
        pairs[run] = Pair(source=record, verdict=verdict)
    return sorted(pairs.values(), key=lambda pair: pair.source.run_index)
