"""The progress display of the `run` command (SPEC.md section 13).

A real batch runs for minutes between the lines it prints. This shows that it
is alive: how many runs and model calls are finished, how long it has taken and
when a reply last came in.

It goes to stderr and takes one of two forms. On a terminal it is one status
line, redrawn in place once a second by a timer thread. Anywhere else it is one
plain line per finished run, with no carriage return and no thread.

A batch that is stopping can still wait minutes for the runs under way. Both
forms say so: the status line right after the percent, and anywhere else one
plain line, once.

On a terminal that is too narrow for the status line, the line leaves parts
out until it fits. It is cut only when that is not enough.

`Progress` is the observer that `run_batch` and `run_one` report to. It is
given run IDs, counts, and the step and error of a run that died. It shows
those and times, and nothing else: it never sees a prompt, a reply or a record.

Nothing here can stop a batch. An event only counts, under a lock, and on a
terminal no event writes: the timer does. So a terminal that has stopped taking
output holds up the timer and not the runs. A stream that cannot be written to
is given up on, and the batch goes on without a display. And if an event
raises all the same, the batch closes the display and goes on without it
(`SafeObserver` in `opensecret.run`).
"""

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import TextIO

from opensecret.show import visible

BAR_WIDTH = 20
TICK_S = 1.0  # how often the status line is redrawn
# No time left is shown until this many calls have finished in this session and
# this many seconds have passed: before that the rate is a guess.
ESTIMATE_AFTER_CALLS = 5
ESTIMATE_AFTER_S = 10.0
MAX_ERROR_TEXT = 200  # characters of a dead run's error that its line keeps
# What a status line that is wider than the terminal leaves out, in this order,
# until it fits: the config's name, the bar, the runs under way, the time the
# command has run and the time left.
LEFT_OUT = ("name", "bar", "running", "elapsed", "left")
FALLBACK_COLUMNS = 80  # the width of a terminal that does not say how wide it is


@dataclass(frozen=True)
class State:
    """What the status line is drawn from, at one moment."""

    name: str  # the config's name
    runs: int  # the whole batch
    finished: int  # runs that are over: written, dead, or in the file from the start
    running: int  # runs under way now
    failed: int  # runs that died in this session
    retries: int  # second attempts made in this session
    calls: int  # model calls finished, of the whole batch
    calls_total: int  # the calls the whole batch is expected to make
    session_calls: int  # calls that returned in this session: what the rate is taken from
    started_at: float  # the clock when the command started
    last_reply_at: float | None  # the clock when a reply last came in, None before the first
    stopping: bool = False  # no run will be started from here on: the batch is on its way out


def clock_time(seconds: float) -> str:
    """A length of time as a clock shows it: `12:40`, or `1:02:40` from an hour on."""
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def short(seconds: float) -> str:
    """A length of time in a few characters: `4s`, `5m12s` or `1h05m`."""
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


def time_left(state: State, now: float) -> float | None:
    """The seconds the rest of the batch will take at the rate of this session.

    The rate is the calls that returned in this session over the time since it
    started. None while there is too little to take a rate from, and None when
    no call is left.
    """
    elapsed = now - state.started_at
    left = state.calls_total - state.calls
    if left <= 0 or state.session_calls < ESTIMATE_AFTER_CALLS or elapsed < ESTIMATE_AFTER_S:
        return None
    return left * elapsed / state.session_calls


def _about(seconds: float) -> str:
    """A time left, to the minute: `45s`, `23m` or `1h05m`."""
    if seconds < 60:
        return f"{int(seconds)}s"
    hours, minutes = divmod(int(seconds) // 60, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def _waiting(runs: int) -> str:
    return f"waiting for {runs} {'run' if runs == 1 else 'runs'}"


def stopping_line(running: int) -> str:
    """The plain line of a batch that is stopping with `running` runs under way."""
    return f"stopping: {_waiting(running)}"


def status_line(state: State, now: float, width: int) -> str:
    """The status line for `state` at the time `now`, in at most `width` characters.

    The bar and the percent follow the calls. They are rounded down, so they
    read 100% only when every call is in, and they never pass it.

    A batch that is stopping says so right after the percent, with the runs it
    waits for while there are any. It has no time left to show: the calls that
    are left will not be made.

    A line that is wider than `width` leaves parts out until it fits, in the
    order of `LEFT_OUT`. The parts that remain keep their order. Only a line
    that still does not fit is cut from the right.
    """
    total = state.calls_total
    done = max(0, min(state.calls, total))
    filled = done * BAR_WIDTH // total if total else BAR_WIDTH
    percent = done * 100 // total if total else 100
    bar = "#" * filled + "." * (BAR_WIDTH - filled)
    # Each piece of the line beside what leaves it out, or None if nothing does.
    head = [("name", f"{state.name}  "), ("bar", f"[{bar}] "), (None, f"{percent}%  ")]
    parts: list[tuple[str | None, str]] = []
    if state.stopping:
        parts.append((None, "stopping"))
        if state.running:
            parts.append((None, _waiting(state.running)))
    parts += [
        (None, f"runs {state.finished}/{state.runs}"),
        ("running", f"{state.running} running"),
        (None, f"calls {done}/{total}"),
    ]
    if state.failed:
        parts.append((None, f"{state.failed} failed"))
    if state.retries:
        parts.append((None, f"{state.retries} {'retry' if state.retries == 1 else 'retries'}"))
    parts.append(("elapsed", f"{clock_time(now - state.started_at)} elapsed"))
    left = None if state.stopping else time_left(state, now)
    if left is not None:
        parts.append(("left", f"~{_about(left)} left"))
    if state.last_reply_at is None:
        parts.append((None, "no reply yet"))
    else:
        parts.append((None, f"last reply {short(now - state.last_reply_at)} ago"))

    line = ""
    for count in range(len(LEFT_OUT) + 1):
        out = LEFT_OUT[:count]
        line = "".join(text for key, text in head if key not in out) + " · ".join(
            text for key, text in parts if key not in out
        )
        if len(line) <= width:
            return line
    return line[: max(0, width)]


def run_line(number: int, runs: int, run: str, *, took: float, problem: str | None) -> str:
    """The plain line of one finished run. `problem` is what a dead run died of."""
    if problem is None:
        return f"run {number}/{runs} written  {run}  {short(took)}"
    return f"run {number}/{runs} FAILED   {run}  {problem}"


def terminal_columns(stream: TextIO) -> int:
    """How wide the terminal behind `stream` is, or 80 if it does not say."""
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
    except (OSError, ValueError, AttributeError):
        return FALLBACK_COLUMNS
    return columns if columns > 0 else FALLBACK_COLUMNS


@dataclass
class _UnderWay:
    started_at: float
    calls: int = 0  # the calls of this run that are over


class Progress:
    """Counts what a batch reports and shows it on `stream`.

    `runs` is the size of the whole batch and `finished` the runs that were in
    the output file when the command started. With `terminal` it draws the
    status line, from `start()` to `close()`. Without, it prints a line per
    finished run, and one when the batch is stopping with runs under way.
    `clock` gives the time in seconds and `columns` the width of
    the terminal: both are passed in so that a test needs no terminal and never
    waits.

    Use it as a context manager, or call `close()` on every way out: that stops
    the timer and clears the line. After it nothing is written.

    Two locks. `_lock` is held around every read and change of the counts, and
    never while anything is written. `_io` is held around every write, and it is
    always taken first.
    """

    def __init__(
        self,
        *,
        name: str,
        runs: int,
        finished: int,
        calls_per_run: int,
        stream: TextIO,
        terminal: bool,
        clock: Callable[[], float] = time.monotonic,
        columns: Callable[[], int] | None = None,
        tick_s: float = TICK_S,
    ) -> None:
        # A config may name itself anything. Whatever it is, it goes out as one
        # line of visible characters.
        self._name = visible(name)
        self._runs = runs
        self._calls_per_run = calls_per_run
        self._stream = stream
        self._terminal = terminal
        self._clock = clock
        self._columns = columns if columns is not None else lambda: terminal_columns(stream)
        self._tick_s = tick_s

        self._lock = threading.Lock()
        self._finished = finished
        self._failed = 0
        self._retries = 0
        # A run that is in the file made all of its calls.
        self._calls = finished * calls_per_run
        self._session_calls = 0
        self._under_way: dict[str, _UnderWay] = {}
        self._started_at = clock()
        self._last_reply_at: float | None = None
        self._stopping = False

        self._io = threading.Lock()
        self._drawn = 0  # the length of the status line that is on the terminal
        self._closed = False
        self._stop = threading.Event()
        self._timer: threading.Thread | None = None

    # --- the display -------------------------------------------------------------------

    def __enter__(self) -> "Progress":
        self.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def start(self) -> None:
        """On a terminal: draw the line and start the timer that keeps it up to date."""
        if not self._terminal or self._timer is not None:
            return
        self.redraw()
        self._timer = threading.Thread(target=self._tick, name="opensecret-progress", daemon=True)
        self._timer.start()

    def close(self) -> None:
        """Stop the timer and clear the line. Safe to call twice, and with no `start()`."""
        self._stop.set()
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.join()
        with self._io:
            if self._closed:
                return
            if self._drawn:
                self._write("\r" + " " * self._drawn + "\r")
                self._drawn = 0
            self._closed = True

    def redraw(self) -> None:
        """Draw the status line as it is now, over the one that is there."""
        if not self._terminal:
            return
        with self._io:
            if self._closed:
                return
            # One column is left free: a line that fills the last column makes
            # some terminals move to the next line.
            line = status_line(self.state(), self._clock(), self._columns() - 1)
            self._write("\r" + line + " " * max(0, self._drawn - len(line)))
            self._drawn = len(line)

    def state(self) -> State:
        """The counts as they are now."""
        with self._lock:
            return State(
                name=self._name,
                runs=self._runs,
                finished=self._finished,
                running=len(self._under_way),
                failed=self._failed,
                retries=self._retries,
                calls=self._calls,
                calls_total=self._runs * self._calls_per_run,
                session_calls=self._session_calls,
                started_at=self._started_at,
                last_reply_at=self._last_reply_at,
                stopping=self._stopping,
            )

    def _tick(self) -> None:
        while not self._stop.wait(self._tick_s):
            self.redraw()

    def _write(self, text: str) -> None:
        """Write to the stream, with `_io` held. A stream that cannot be written
        to is given up on: the display is there to be looked at, and a batch
        must not die of it."""
        try:
            self._stream.write(text)
            self._stream.flush()
        except (OSError, ValueError):
            self._closed = True

    # --- what the batch reports ----------------------------------------------------------

    def run_started(self, run: str) -> None:
        with self._lock:
            self._under_way[run] = _UnderWay(started_at=self._clock())

    def reply_received(self, run: str) -> None:
        with self._lock:
            self._last_reply_at = self._clock()

    def call_finished(self, run: str, attempts: int) -> None:
        with self._lock:
            self._calls += 1
            self._session_calls += 1
            self._retries += max(0, attempts - 1)
            if run in self._under_way:
                self._under_way[run].calls += 1

    def run_written(self, run: str) -> None:
        self._ended(run, None)

    def run_failed(self, run: str, step: str, error: str) -> None:
        problem = visible(f"{step}: {error}")
        if len(problem) > MAX_ERROR_TEXT:
            problem = problem[: MAX_ERROR_TEXT - 3] + "..."
        self._ended(run, problem)

    def run_dropped(self, run: str) -> None:
        # It left nothing, so it is not finished: the next command runs it again.
        with self._lock:
            self._under_way.pop(run, None)

    def batch_stopping(self) -> None:
        if self._terminal:
            with self._lock:
                self._stopping = True
            return
        # Held from the count to the write, as for a finished run: the line
        # names the runs whose lines are still to come.
        with self._io:
            with self._lock:
                first, self._stopping = not self._stopping, True
                running = len(self._under_way)
            if first and running and not self._closed:
                self._write(stopping_line(running) + "\n")

    def _ended(self, run: str, problem: str | None) -> None:
        if self._terminal:
            self._count_end(run, problem)
            return
        # Held from the count to the write, so the lines come in the order of
        # their numbers.
        with self._io:
            number, took = self._count_end(run, problem)
            if not self._closed:
                line = run_line(number, self._runs, visible(run), took=took, problem=problem)
                self._write(line + "\n")

    def _count_end(self, run: str, problem: str | None) -> tuple[int, float]:
        """Count a run that is over. Returns its number among the finished runs
        and how long it took.

        A run that died made fewer calls than a run makes. The calls it never
        made are counted as finished: nothing is left to wait for, so a batch
        that runs to its end reads 100%.
        """
        with self._lock:
            run_state = self._under_way.pop(run, None)
            self._finished += 1
            self._failed += problem is not None
            if run_state is None:
                return self._finished, 0.0
            self._calls += max(0, self._calls_per_run - run_state.calls)
            return self._finished, self._clock() - run_state.started_at
