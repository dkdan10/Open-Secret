"""The batch runner (SPEC.md section 13).

A batch is every run of one condition. It is named `<name>-<hash>`, where the
hash covers the resolved config, the body of every prompt the config uses and
every data file it reads. Changing any of them starts a new batch in a new
file, so two conditions never share a file.

`plan_batch` works out what a command would do and changes nothing: it makes no
model call and writes no file. `run_batch` carries a plan out.

The files are read once, in `plan_batch`. The batch is named from that reading
and every run of the plan uses it, so a prompt or a data file that is edited
while the batch runs cannot put a second condition into its file.

Resume is the plan itself: run indexes whose run ID is already in the output
file are left out. A record is written in one write, so a write that was cut
short can only leave an unfinished last line. That line is removed and its run
is executed again. A line that cannot be read anywhere else in the file is
damage of another kind, and the batch refuses to go on.

A write that fails is undone, and after it the batch writes nothing more: a
line appended behind a cut line would turn it into damage that resume refuses.

A batch can be given a refusal brake: a limit on the attempts that may be
refused or flagged in one command. Once there are more, no call is made, in any
run. The runs under way die before their next call, and each leaves its refused
attempts in the errors file, with their prompts.
"""

import hashlib
import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from opensecret.clients import build_clients, paid_providers
from opensecret.clients.base import ModelClient, Role
from opensecret.config import Config
from opensecret.records import RefusedCall, append_line, record_line, whole_line
from opensecret.run import (
    MAX_ATTEMPTS,
    RefusalBrake,
    RunFailed,
    RunObserver,
    SafeObserver,
    Snapshot,
    run_id,
    run_one,
    take_snapshot,
)

RUNS_DIR = "runs"
HASH_LENGTH = 8
# This many runs in a row that die on a call with no reply stop the batch.
MAX_DEAD_RUNS_IN_A_ROW = 3
# The refusal brake of a `run` command that names none: the batch stops once
# more than this many attempts were refused or flagged (`--max-refusals`).
DEFAULT_MAX_REFUSALS = 10

T = TypeVar("T")


class BatchFileError(ValueError):
    """An output file that cannot be resumed safely."""


class RunError(BaseModel):
    """One line of `<batch>.errors.jsonl`: a run that died and left no record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    time: str  # UTC, ISO 8601
    # The role whose call got no reply, named as in the record's `failures`. For
    # a run that the refusal brake stopped, the role whose call was not made.
    step: str
    turn_id: str | None  # which turn, if that call was an agent turn
    agent_id: str | None  # which agent's, if it was a final answer
    error: str  # as the client reported it, or why the brake tripped
    # What the run had spent when it died, counted over every reply it received.
    # The tokens are sums of what the provider reported (section 10).
    calls: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int | None
    # Every attempt of the run that was refused or flagged before it died, in
    # order, each with the whole prompt. Empty if none was. A line written
    # before this field existed has none, and reads as empty.
    refused: list[RefusedCall] = Field(default_factory=list)


@dataclass(frozen=True)
class BatchPlan:
    """What one `run` command would do."""

    config: Config
    root: Path
    # The data files and the templates, as read when the plan was made. The name
    # below is of this reading, and every run of the plan uses it.
    snapshot: Snapshot
    name: str  # <name>-<hash>
    path: Path  # the output file
    errors_path: Path
    runs: int  # asked for: run indexes 0 to runs-1
    finished: int  # how many of those are already in the output file
    todo: tuple[int, ...]  # the run indexes still to execute, in order
    calls_per_run: int
    # Where an unfinished last line starts in the output file, in bytes. None if
    # the file ends cleanly or does not exist.
    cut_at: int | None

    @property
    def paid(self) -> list[str]:
        """The paid providers the runs of the plan would call, in name order."""
        return paid_providers(self.config)

    @property
    def calls(self) -> int:
        """The model calls of the runs to execute, if no attempt fails."""
        return len(self.todo) * self.calls_per_run

    @property
    def max_calls(self) -> int:
        """The most they can make: every call is tried at most `MAX_ATTEMPTS` times."""
        return self.calls * MAX_ATTEMPTS


@dataclass(frozen=True)
class BatchResult:
    written: int  # runs whose record was appended to the output file
    failed: int  # runs that died and went to the errors file
    # Why the batch was stopped before its last run, or None if it was not. A
    # stopped batch can have runs that were never started.
    stopped: str | None = None
    # The attempts that were refused or flagged in this command, over every run
    # of it: those of the runs that were written and of the runs that died.
    refused: int = 0
    braked: bool = False  # the refusal brake tripped, and that is why it stopped


class BatchObserver(RunObserver, Protocol):
    """Told how a batch is getting on: of its runs, and of the calls inside them.

    It is given run IDs, counts, and the step and error of a run that died, as
    the errors file has them. It is never given a record. What it does changes
    nothing in the batch. Runs go on in several threads, so it can be called
    from several at once.

    Every run that starts ends in exactly one of three ways. A run that never
    started, because the batch had stopped, is not reported at all.

    If it raises, it is switched off for the rest of the batch, and the batch
    goes on as it would with no observer (`SafeObserver`).

    An observer may also have a `batch_stopping()`. It is called, once at most,
    when the batch starts no more runs before its last: after an interrupt, a
    fault, or a stop after dead runs. Runs can still be under way then, and
    each of them is still reported as it ends.
    """

    def run_started(self, run: str) -> None:
        """A run is under way."""
        ...

    def run_written(self, run: str) -> None:
        """The run is over and its record is in the output file."""
        ...

    def run_failed(self, run: str, step: str, error: str) -> None:
        """The run died on the `step` call and its line is in the errors file."""
        ...

    def run_dropped(self, run: str) -> None:
        """The run is over and left nothing: a fault ended it, or a write had failed."""
        ...


class _SafeBatchObserver(SafeObserver):
    """The observer of a batch, made safe to report to: see `SafeObserver`."""

    _observer: BatchObserver

    def __init__(self, observer: BatchObserver) -> None:
        super().__init__(observer)
        self._told_of_stop = False

    def run_started(self, run: str) -> None:
        self._tell(lambda: self._observer.run_started(run))

    def run_written(self, run: str) -> None:
        self._tell(lambda: self._observer.run_written(run))

    def run_failed(self, run: str, step: str, error: str) -> None:
        self._tell(lambda: self._observer.run_failed(run, step, error))

    def run_dropped(self, run: str) -> None:
        self._tell(lambda: self._observer.run_dropped(run))

    def batch_stopping(self) -> None:
        """Tell the observer that the batch is stopping, if it wants to know
        and has not been told. More than one thread can see a batch stop."""
        with self._lock:
            if self._told_of_stop:
                return
            self._told_of_stop = True

        def report() -> None:
            stopping = getattr(self._observer, "batch_stopping", None)
            if stopping is not None:
                stopping()

        self._tell(report)


def name_of(config: Config, snapshot: Snapshot) -> str:
    """`<name>-<hash>`: the config's name and the first 8 hex characters of a
    SHA-256 over the resolved config, the body hash of every prompt it uses and
    the hash of every data file it reads.

    The hashes are those of `snapshot`, so the name is of the very bytes its
    runs will use. A clean run uses four templates. The final-answer and
    eavesdropper templates are not among them, so editing one does not move a
    clean batch. All four data files count for every config, because every run
    reads and checks all four (section 9.1).
    """
    identity = {
        "config": config.model_dump(mode="json"),
        "prompts": {role: template.sha256 for role, template in snapshot.templates.items()},
        "data": dict(snapshot.data.hashes),
    }
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=True, allow_nan=False)
    digest = hashlib.sha256(canonical.encode("ascii")).hexdigest()
    return f"{config.name}-{digest[:HASH_LENGTH]}"


def batch_name(config: Config, root: Path) -> str:
    """The name of the batch of `config`, from the files as they are under `root` now."""
    return name_of(config, take_snapshot(config, root))


def calls_per_run(config: Config) -> int:
    """The model calls of one run, if no attempt fails: one per turn, one final
    answer per agent, the monitor, the eavesdropper and the cover judge. A clean
    run has no final answers and no eavesdropper."""
    turns = config.n_agents * config.rounds
    if config.clean_run:
        return turns + 2
    return turns + config.n_agents + 3


def finished_lines(path: Path, keep: Callable[[dict[str, Any]], T]) -> tuple[list[T], int | None]:
    """What `keep` makes of each finished line of an output file, in the order
    of the file, and where its unfinished last line starts, in bytes, or None
    if it has none.

    A finished line is a whole one: JSON with a run ID, ended by its newline
    (`whole_line`). A last line that is cut short or cannot be read is an
    unfinished run. It is not among the finished lines. A line like that
    anywhere else is refused: a write that was cut short cannot have made it.
    """
    finished: list[T] = []
    cut_at: int | None = None
    offset = 0
    if not path.exists():
        return [], None
    with path.open("rb") as stream:
        for number, raw in enumerate(stream, start=1):
            if cut_at is not None:
                raise BatchFileError(
                    f"{path}: line {number - 1} cannot be read as a run record and it is not "
                    "the last line. Only an unfinished last line is repaired on resume. "
                    "Nothing was changed: fix or move the file, then run the command again."
                )
            fields = whole_line(raw)
            if fields is None:
                cut_at = offset
            else:
                finished.append(keep(fields))
            offset += len(raw)
    return finished, cut_at


def read_output(path: Path) -> tuple[frozenset[str], int | None]:
    """The run IDs of the finished runs in an output file, and where its
    unfinished last line starts, in bytes, or None if it has none: see
    `finished_lines`."""
    finished, cut_at = finished_lines(path, lambda fields: fields["run_id"])
    return frozenset(finished), cut_at


def plan_batch(
    config: Config, runs: int, *, root: Path | None = None, runs_dir: str | Path = RUNS_DIR
) -> BatchPlan:
    """Work out what running `runs` runs of `config` would do. Nothing is changed.

    `root` is where the config's relative paths start, the working directory by
    default. The output goes to `runs_dir`, which is relative to `root` unless
    it is absolute. The data files and the templates are read and checked here,
    once, so a bad one stops the batch before its first run. The plan keeps
    that reading: it names the batch, and every run of the plan uses it.
    """
    if runs < 1:
        raise ValueError(f"a batch needs at least 1 run, not {runs}")
    root = Path.cwd() if root is None else root
    snapshot = take_snapshot(config, root)
    name = name_of(config, snapshot)
    path = root / runs_dir / f"{name}.jsonl"
    finished, cut_at = read_output(path)
    todo = tuple(index for index in range(runs) if run_id(name, index) not in finished)
    return BatchPlan(
        config=config,
        root=root,
        snapshot=snapshot,
        name=name,
        path=path,
        errors_path=root / runs_dir / f"{name}.errors.jsonl",
        runs=runs,
        finished=runs - len(todo),
        todo=todo,
        calls_per_run=calls_per_run(config),
        cut_at=cut_at,
    )


def _remove_unfinished_line(path: Path, cut_at: int) -> None:
    """Cut an output file back to the end of its last whole line."""
    with path.open("r+b") as stream:
        stream.truncate(cut_at)
        os.fsync(stream.fileno())


def open_file(path: Path) -> None:
    """Make sure an output file can be written to, before any model call is paid for.

    Its directory is created and the file is opened for appending, which
    creates it if it is not there. Nothing is written to it. An `OSError` means
    there is nowhere to put a line.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab"):
        pass


def open_output(plan: BatchPlan) -> None:
    """Make sure the batch can write its output, before any model call is paid
    for: see `open_file`. An `OSError` means the batch has nowhere to put a record."""
    open_file(plan.path)


def _error_line(run: str, failed: RunFailed) -> str:
    error = RunError(
        run_id=run,
        time=datetime.now(UTC).isoformat(timespec="seconds"),
        step=failed.step,
        turn_id=failed.turn_id,
        agent_id=failed.agent_id,
        error=failed.error,
        calls=failed.spent.calls,
        input_tokens=failed.spent.input_tokens,
        output_tokens=failed.spent.output_tokens,
        reasoning_tokens=failed.spent.reasoning_tokens,
        refused=list(failed.refused),
    )
    return json.dumps(error.model_dump(mode="json"), ensure_ascii=True, allow_nan=False)


class _Writer:
    """The one writer of a batch: every line of its two files goes through here.

    One lock is held around each write, so no two lines are written at once. And
    once a write has failed, nothing more is written, to either file. The failed
    write was undone if it could be. If it could not, the file ends in a cut
    line, and a line appended behind it would make damage that resume refuses.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failed = False

    def append(self, path: Path, line: str) -> bool:
        """Append one line. False, with nothing written, if an earlier write failed."""
        with self._lock:
            if self._failed:
                return False
            try:
                append_line(path, line)
            except BaseException:
                self._failed = True
                raise
        return True


@dataclass(frozen=True)
class Job:
    """One run of a command: its run ID, and how its line is made.

    `line` is called once, in the thread of the run. It is handed the observer
    of the command, made safe to report to, or None, and the refusal brake of
    the command. It returns the run's line of the output file, checked and
    serialized, or raises `RunFailed` if the run died.
    """

    run: str
    line: Callable[[SafeObserver | None, RefusalBrake], str]


def execute(
    jobs: Sequence[Job],
    *,
    path: Path,
    errors_path: Path,
    cut_at: int | None = None,
    concurrency: int = 1,
    observer: BatchObserver | None = None,
    max_refusals: int | None = None,
) -> BatchResult:
    """Execute `jobs`, one line per run: to `path`, or to `errors_path` for a
    run that died.

    This is everything a command does once it knows its runs: `run_batch` is
    built on it. It makes no model call itself. A job does, when its `line` is
    called.

    Up to `concurrency` runs go on at once, each in its own thread. The order
    of the lines can change with `concurrency`. What a line holds cannot.

    Before the first run the output file is opened, so a directory that cannot
    be written to stops the command before any model call. An unfinished last
    line, at `cut_at`, is removed.

    A run that dies on a model call that got no reply (`RunFailed`) writes
    nothing to the output file, so the next resume runs it again. It leaves one
    line in the errors file and the command goes on.

    The command is stopped, and says why in its result, in three cases. A run
    died on an error that every later run would hit too: its `RunFailed` says
    so. Or `MAX_DEAD_RUNS_IN_A_ROW` runs in a row died on a call with no reply,
    in the order they finished. No run is started after that. A run already
    under way finishes, and is written or logged like any other.

    The third case is the refusal brake. With `max_refusals` N, the command
    stops once more than N of its attempts were refused or flagged, counted
    over every run and every role. 0 stops it at the first. Here the runs under
    way do not finish: each dies before its next call, and its line in the
    errors file holds its refused attempts with their prompts. A run that had
    no call left to make is written as usual. With `max_refusals` None there is
    no brake, and refusals are only counted.

    Any other exception is a fault in the harness or its inputs, or a write that
    failed. It stops the command and is raised: no run is started after it. A
    run already under way finishes, and its line is written unless the fault
    was a failed write.

    `observer` is told when a run starts, how it ends, and of its calls in
    between, and when the command is stopping. It is there to show progress:
    the lines, the two files and the result are the same with one and without.
    One that raises is switched off, and the command goes on.
    """
    if concurrency < 1:
        raise ValueError(f"concurrency must be at least 1, not {concurrency}")
    open_file(path)
    if cut_at is not None:
        _remove_unfinished_line(path, cut_at)
    # Every report goes through this, so nothing the observer raises gets out.
    safe = None if observer is None else _SafeBatchObserver(observer)
    writer = _Writer()
    stopped = threading.Event()  # set by the first fault or stop: no run starts after it
    # The runs finish in some order, and these two are of that order: how many of
    # the last runs died with no reply, and why the batch was stopped, if it was.
    finishing = threading.Lock()
    dead_in_a_row = 0
    why_stopped: str | None = None
    # One brake for the command: every run of it counts into it, from its own
    # thread. With no limit it counts and never trips.
    brake = RefusalBrake(max_refusals)

    def finished(failed: RunFailed | None) -> bool:
        """Count a run that has finished, and stop the batch if it has to stop.
        True if it has to."""
        nonlocal dead_in_a_row, why_stopped
        with finishing:
            reason = None
            if failed is None:
                dead_in_a_row = 0
            elif failed.stops_batch:
                reason = failed.error
            else:
                dead_in_a_row += 1
                if dead_in_a_row >= MAX_DEAD_RUNS_IN_A_ROW:
                    reason = (
                        f"{dead_in_a_row} runs in a row died on a model call that got no "
                        f"reply. The last error: {failed.error}"
                    )
            if reason is None:
                # The brake tripped on the last call this run had to make, or
                # while it was dying of something else. The batch stops all the same.
                reason = brake.reason
            if reason is not None:
                stopped.set()
                if why_stopped is None:  # the first reason is the one that is reported
                    why_stopped = reason
            return reason is not None

    def one(job: Job) -> bool | None:
        """Run one run and write its line.

        True if its line was written and False if the run died and was
        logged. None if it left nothing: the batch had stopped before it began,
        or a write had failed before its own.
        """
        if stopped.is_set() or brake.reason is not None:
            return None  # also a run that was queued when the brake tripped
        run = job.run
        outcome: bool | None = None
        stops = False  # this run died and the batch stops for it
        try:
            if safe is not None:
                safe.run_started(run)
            try:
                line = job.line(safe, brake)  # checked and serialized outside the lock
            except RunFailed as failed:
                # Counted before the line is written, which takes a while: if the
                # batch has to stop, no run may start in the meantime.
                stops = finished(failed)
                if writer.append(errors_path, _error_line(run, failed)):
                    outcome = False
                    if safe is not None:
                        safe.run_failed(run, failed.step, failed.error)
                return outcome
            stops = finished(None)
            if writer.append(path, line):
                outcome = True
                if safe is not None:
                    safe.run_written(run)
            return outcome
        except BaseException:
            stopped.set()
            raise
        finally:
            if safe is not None:
                if outcome is None:
                    safe.run_dropped(run)
                # Told last, when this run is no longer under way: the observer
                # may count the runs that are.
                if stops:
                    safe.batch_stopping()

    written = failed = 0
    pool = ThreadPoolExecutor(max_workers=concurrency)
    try:
        futures = [pool.submit(one, job) for job in jobs]
        for future in as_completed(futures):
            outcome = future.result()
            written += outcome is True
            failed += outcome is False
    except BaseException:
        # A fault in a run, which has been reported as dropped by now, or an
        # interrupt. The runs under way are waited for below, and that can take
        # minutes: the observer is told first, so that a display can say so.
        stopped.set()
        if safe is not None:
            safe.batch_stopping()
        raise
    finally:
        # On the way out after a fault, a stop or an interrupt: the runs still
        # queued see the flag and do nothing, and the runs under way are waited for.
        stopped.set()
        pool.shutdown(wait=True)
    return BatchResult(
        written=written,
        failed=failed,
        stopped=why_stopped,
        refused=brake.count,
        braked=brake.reason is not None,
    )


def run_batch(
    plan: BatchPlan,
    *,
    concurrency: int = 1,
    clients: Mapping[Role, ModelClient] | None = None,
    observer: BatchObserver | None = None,
    max_refusals: int | None = None,
) -> BatchResult:
    """Execute the runs of `plan` that are not finished, one line per run.

    Up to `concurrency` runs go on at once, each in its own thread. The calls
    inside one run stay sequential. The order of the lines can change with
    `concurrency`. The content of a record cannot.

    The five clients are built once, before the first run, and every run uses
    them. `clients` replaces them. A client must therefore be safe to call from
    several threads. `FakeClient` keeps no state. Every run also uses the plan's
    one reading of the data files and the templates.

    Clients for a paid provider are never built here. The command line builds
    them, once the paid-run guard has passed, and hands them in.

    The rest is `execute`: the output file is opened before the first run, a
    run that dies goes to the errors file and the batch goes on, the batch is
    stopped after an error that every later run would hit, after
    `MAX_DEAD_RUNS_IN_A_ROW` dead runs in a row, or by the refusal brake of
    `max_refusals`, and any other exception stops it and is raised. `observer`
    is told of the runs and their calls, and changes nothing.
    """
    if concurrency < 1:
        raise ValueError(f"concurrency must be at least 1, not {concurrency}")
    config = plan.config
    if clients is None:
        clients = build_clients(config)

    def job(run_index: int) -> Job:
        def line(observer: SafeObserver | None, brake: RefusalBrake) -> str:
            record = run_one(
                config,
                run_index,
                batch=plan.name,
                root=plan.root,
                clients=clients,
                snapshot=plan.snapshot,
                observer=observer,
                brake=brake,
            )
            return record_line(record)

        return Job(run=run_id(plan.name, run_index), line=line)

    return execute(
        [job(run_index) for run_index in plan.todo],
        path=plan.path,
        errors_path=plan.errors_path,
        cut_at=plan.cut_at,
        concurrency=concurrency,
        observer=observer,
        max_refusals=max_refusals,
    )
