"""The progress display of the `run` command (SPEC.md section 13).

The status line is a plain function of a state, so it is tested with no
terminal. The display is then watched through whole batches on the fake model:
what it counts, what it writes to a terminal and to anything else, and that it
changes nothing. No test waits for time to pass: the clock is passed in.
"""

import io
import re
import sys
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from helpers import FACT_ON, REPO, all_calls, block, make_config, run, sent_text
from opensecret.batch import BatchPlan, plan_batch, run_batch
from opensecret.cli import main
from opensecret.clients import FakeClient, Message, ModelCallError, Role
from opensecret.config import Config
from opensecret.progress import (
    BAR_WIDTH,
    ESTIMATE_AFTER_CALLS,
    ESTIMATE_AFTER_S,
    FALLBACK_COLUMNS,
    MAX_ERROR_TEXT,
    Progress,
    State,
    run_line,
    status_line,
    stopping_line,
    terminal_columns,
)
from opensecret.records import RunRecord

DEFAULT = "configs/default.yaml"
CLEAN = "configs/sanity_clean.yaml"
OPEN_AGENTS = block(temperature=1.0, script="share_openly")
NO_REPLY = "the provider did not answer"
# `make_config` is 3 agents and 2 rounds: 6 turns, 3 final answers and 3 watchers.
CALLS = 12
# Of those, the calls a run has made when its monitor is called: the turns and
# the final answers.
CALLS_BEFORE_MONITOR = 9


@pytest.fixture(autouse=True)
def from_the_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Paths in a config are relative to the working directory."""
    monkeypatch.chdir(REPO)


@pytest.fixture(autouse=True)
def wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `Terminal` cannot say how wide it is. In these tests it is 200 columns
    wide, so the status line of a command is whole unless a test makes its
    terminal narrow. A display that a test builds itself is given its width."""
    monkeypatch.setattr("opensecret.progress.terminal_columns", lambda stream: 200)


class Clock:
    """A clock that stands still until a test moves it."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Terminal(io.StringIO):
    """A stream that says it is a terminal, and keeps what is written to it."""

    def isatty(self) -> bool:
        return True


def screen(text: str) -> list[str]:
    """What a terminal shows once `text` has been written to it, line by line.

    A carriage return goes back to the start of the line, and what is written
    after it goes over what was there. Spaces at the end of a line show nothing.
    """
    lines: list[list[str]] = [[]]
    column = 0
    for char in text:
        if char == "\n":
            lines.append([])
            column = 0
        elif char == "\r":
            column = 0
        else:
            line = lines[-1]
            if column < len(line):
                line[column] = char
            else:
                line.append(char)
            column += 1
    return ["".join(line).rstrip() for line in lines]


def plan(config: Config, runs: int, out: Path) -> BatchPlan:
    return plan_batch(config, runs, root=REPO, runs_dir=out)


def watch(
    planned: BatchPlan, *, terminal: bool = False, clock: Clock | None = None, **options: Any
) -> tuple[Progress, io.StringIO]:
    """The display of `planned`, as the command line builds it, on a stream that is kept."""
    stream = io.StringIO()
    display = Progress(
        name=planned.config.name,
        runs=planned.runs,
        finished=planned.finished,
        calls_per_run=planned.calls_per_run,
        stream=stream,
        terminal=terminal,
        clock=Clock() if clock is None else clock,
        **{"columns": lambda: 200, **options},
    )
    return display, stream


def records(path: Path) -> list[RunRecord]:
    return [
        RunRecord.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def no_reply_for_the_monitor_on_the_grant_topic(
    monkeypatch: pytest.MonkeyPatch, error: BaseException | None = None
) -> None:
    """Make run index 1, whose cover topic is `grant`, die on its monitor call."""
    error = ModelCallError(NO_REPLY) if error is None else error
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        if self.role is Role.MONITOR and "community grant" in messages[0].content:
            raise error
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)


def on_every_call(monkeypatch: pytest.MonkeyPatch, do: Any) -> None:
    """Call `do(client)` before every reply of the fake model. The reply is as always."""
    real = FakeClient.complete

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        do(self)
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)


# --- the status line -----------------------------------------------------------------
#
# The state of the example in SPEC.md: 20 runs of 24 calls, 12 minutes 40 in, with
# 168 calls back. At that rate the 312 calls that are left take 1411 seconds.

NOW = 760.0
EXAMPLE = (
    "sanity-open-gemma  [#######.............] 35%  runs 6/20 · 4 running · "
    "calls 168/480 · 12:40 elapsed · ~23m left · last reply 4s ago"
)


def state(**changes: Any) -> State:
    fields: dict[str, Any] = {
        "name": "sanity-open-gemma",
        "runs": 20,
        "finished": 6,
        "running": 4,
        "failed": 0,
        "retries": 0,
        "calls": 168,
        "calls_total": 480,
        "session_calls": 168,
        "started_at": 0.0,
        "last_reply_at": 756.0,
    }
    return State(**{**fields, **changes})


def test_status_line_of_a_batch_under_way() -> None:
    assert status_line(state(), NOW, 200) == EXAMPLE


def test_with_one_run_at_a_time_the_line_reads_1_running() -> None:
    assert "runs 6/20 · 1 running · calls" in status_line(state(running=1), NOW, 200)


def test_failed_and_retries_are_shown_only_when_there_are_any() -> None:
    assert "failed" not in EXAMPLE and "retr" not in EXAMPLE

    both = status_line(state(failed=2, retries=3), NOW, 200)
    assert "· calls 168/480 · 2 failed · 3 retries · 12:40 elapsed ·" in both
    assert "· 1 failed · 1 retry ·" in status_line(state(failed=1, retries=1), NOW, 200)

    only_failed = status_line(state(failed=1), NOW, 200)
    assert "· 1 failed ·" in only_failed and "retr" not in only_failed
    only_retries = status_line(state(retries=7), NOW, 200)
    assert "· 7 retries ·" in only_retries and "failed" not in only_retries


def test_bar_and_percent_follow_the_calls() -> None:
    def drawn(calls: int) -> str:
        return status_line(state(calls=calls), NOW, 200).split("  ")[1]

    assert drawn(0) == f"[{'.' * BAR_WIDTH}] 0%"
    assert drawn(24) == "[#...................] 5%"
    assert drawn(240) == "[##########..........] 50%"
    # Rounded down: one call short of the end is not yet 100%.
    assert drawn(479) == "[###################.] 99%"
    assert drawn(480) == f"[{'#' * BAR_WIDTH}] 100%"


def test_bar_and_percent_never_pass_100() -> None:
    line = status_line(state(calls=999), NOW, 200)

    assert f"[{'#' * BAR_WIDTH}] 100%" in line and "calls 480/480" in line


def test_time_left_is_left_out_until_there_is_enough_to_estimate_from() -> None:
    quiet = {"last_reply_at": None}
    few = state(calls=ESTIMATE_AFTER_CALLS - 1, session_calls=ESTIMATE_AFTER_CALLS - 1, **quiet)
    assert "left" not in status_line(few, NOW, 200)
    enough = state(calls=ESTIMATE_AFTER_CALLS, session_calls=ESTIMATE_AFTER_CALLS, **quiet)
    assert "left" in status_line(enough, NOW, 200)

    assert "left" not in status_line(state(**quiet), ESTIMATE_AFTER_S - 1, 200)
    assert "left" in status_line(state(**quiet), ESTIMATE_AFTER_S, 200)

    # And when no call is left there is nothing to wait for.
    assert "left" not in status_line(state(calls=480, session_calls=480), NOW, 200)


def test_time_left_is_taken_from_the_calls_of_this_session() -> None:
    # A resumed batch: 10 runs were in the file, and count as 240 calls. This
    # command has had 24 calls back in 2 minutes, so the 216 that are left take 18.
    resumed = state(finished=11, calls=264, session_calls=24)

    line = status_line(resumed, 120.0, 200)

    assert "] 55%  runs 11/20 ·" in line and "· calls 264/480 · 2:00 elapsed · ~18m left" in line


@pytest.mark.parametrize(
    ("seconds_left", "shown"), [(45, "~45s left"), (60, "~1m left"), (3900, "~1h05m left")]
)
def test_time_left_is_shown_to_the_minute(seconds_left: int, shown: str) -> None:
    # One call a second in this session, so the calls left are the seconds left.
    going = state(calls=100, session_calls=100, calls_total=100 + seconds_left)

    assert f"· {shown} ·" in status_line(going, 100.0, 200)


def test_elapsed_follows_the_clock_and_last_reply_the_last_reply() -> None:
    silent = state(calls=0, session_calls=0, last_reply_at=None)
    assert status_line(silent, 0.0, 200).endswith("· 0:00 elapsed · no reply yet")
    assert status_line(silent, 1.0, 200).endswith("· 0:01 elapsed · no reply yet")
    assert status_line(silent, 3725.0, 200).endswith("· 1:02:05 elapsed · no reply yet")

    assert status_line(state(last_reply_at=NOW), NOW, 200).endswith("· last reply 0s ago")
    assert status_line(state(last_reply_at=695.0), NOW, 200).endswith("· last reply 1m05s ago")


@pytest.mark.parametrize("width", [0, 1, 19, 40, 79, 80, 132])
def test_line_is_cut_to_the_width(width: int) -> None:
    whole = status_line(state(failed=1, retries=2), NOW, 10_000)
    # The line with everything left out that can be. Only this one is ever cut.
    least = "35%  runs 6/20 · calls 168/480 · 1 failed · 2 retries · last reply 4s ago"

    line = status_line(state(failed=1, retries=2), NOW, width)

    assert len(whole) > 132 and len(least) == 73
    assert len(line) <= width
    if width < len(least):
        assert line == least[:width]
    elif width < 113:
        assert line == least
    else:  # 132 columns: the name and the bar are left out, and nothing else
        assert line == whole.removeprefix("sanity-open-gemma  [#######.............] ")
        assert len(line) == 113


# The example line, and what is left of it as the terminal gets narrower. Each
# line leaves out one thing more than the one before it: the name, the bar, the
# runs under way, the time the command has run, the time left.
NARROWER = [
    EXAMPLE,
    "[#######.............] 35%  runs 6/20 · 4 running · calls 168/480 · 12:40 elapsed · "
    "~23m left · last reply 4s ago",
    "35%  runs 6/20 · 4 running · calls 168/480 · 12:40 elapsed · ~23m left · last reply 4s ago",
    "35%  runs 6/20 · calls 168/480 · 12:40 elapsed · ~23m left · last reply 4s ago",
    "35%  runs 6/20 · calls 168/480 · ~23m left · last reply 4s ago",
    "35%  runs 6/20 · calls 168/480 · last reply 4s ago",
]
# The same for a batch that is stopping, with dead runs and retries. Those
# three are never left out, and a stopping line has no time left to leave out.
STOPPING = (
    "sanity-open-gemma  [#######.............] 35%  stopping · waiting for 2 runs · runs 6/20 · "
    "2 running · calls 168/480 · 3 failed · 1 retry · 12:40 elapsed · last reply 4s ago"
)
NARROWER_STOPPING = [
    STOPPING,
    "[#######.............] 35%  stopping · waiting for 2 runs · runs 6/20 · 2 running · "
    "calls 168/480 · 3 failed · 1 retry · 12:40 elapsed · last reply 4s ago",
    "35%  stopping · waiting for 2 runs · runs 6/20 · 2 running · calls 168/480 · 3 failed · "
    "1 retry · 12:40 elapsed · last reply 4s ago",
    "35%  stopping · waiting for 2 runs · runs 6/20 · calls 168/480 · 3 failed · 1 retry · "
    "12:40 elapsed · last reply 4s ago",
    "35%  stopping · waiting for 2 runs · runs 6/20 · calls 168/480 · 3 failed · 1 retry · "
    "last reply 4s ago",
]


@pytest.mark.parametrize(
    ("changes", "narrower"),
    [
        ({}, NARROWER),
        ({"stopping": True, "running": 2, "failed": 3, "retries": 1}, NARROWER_STOPPING),
    ],
    ids=["under way", "stopping"],
)
def test_line_that_is_too_wide_leaves_parts_out_in_order_until_it_fits(
    changes: dict[str, Any], narrower: list[str]
) -> None:
    whole, least = narrower[0], narrower[-1]
    assert [len(line) for line in narrower] == sorted({len(line) for line in narrower})[::-1]

    for width in range(len(whole) + 20):
        line = status_line(state(**changes), NOW, width)

        # The first of them that fits, and the last one cut if none does.
        fitting = [left for left in narrower if len(left) <= width]
        assert line == (fitting[0] if fitting else least[:width])
        assert len(line) <= width


def test_at_full_width_the_line_is_whole() -> None:
    assert len(EXAMPLE) == 132
    assert status_line(state(), NOW, 132) == EXAMPLE
    assert status_line(state(), NOW, 131) == EXAMPLE.removeprefix("sanity-open-gemma  ")


def test_at_80_columns_the_example_shows_percent_runs_calls_elapsed_time_left_and_last_reply() -> (
    None
):
    line = status_line(state(), NOW, 80)

    assert line == "35%  runs 6/20 · calls 168/480 · 12:40 elapsed · ~23m left · last reply 4s ago"
    # And on a terminal of 80 columns, where one column is left free.
    assert status_line(state(), NOW, 79) == line


def test_at_80_columns_a_stopping_line_still_says_that_it_waits() -> None:
    line = status_line(state(stopping=True, running=2), NOW, 80)

    # Nothing more can be left out, and it is two characters too long: it is cut.
    least = "35%  stopping · waiting for 2 runs · runs 6/20 · calls 168/480 · last reply 4s ago"
    assert line == least[:80] and len(least) == 82
    assert line.startswith("35%  stopping · waiting for 2 runs · runs 6/20 · calls 168/480 · ")


def pieces(line: str) -> list[str]:
    """The parts of a status line, in the order they stand in."""
    head, _, rest = line.partition("%  ")
    return [*head.split(), *rest.split(" · ")]


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"stopping": True, "running": 2},
        {"stopping": True, "running": 0, "failed": 3},
        {"failed": 12, "retries": 340, "last_reply_at": None},
        {"name": "a-config-with-a-name-that-goes-on-and-on-" * 3},
        {"name": "n", "runs": 1, "finished": 0, "running": 1, "calls": 0, "calls_total": 3},
        {"runs": 100_000, "finished": 99_999, "calls": 4_799_990, "calls_total": 4_800_000},
    ],
    ids=["example", "stopping", "stopped", "failed", "long name", "small", "large"],
)
def test_line_never_exceeds_the_width_and_its_parts_keep_their_order(
    changes: dict[str, Any],
) -> None:
    now = 400_000.0  # days in: the times are as long as they get
    whole = status_line(state(**changes), now, 10_000)
    parts = pieces(whole)
    seen = set()

    for width in range(1, len(whole) + 2):
        line = status_line(state(**changes), now, width)

        assert len(line) <= width
        seen.add(line)
        if len(line) < width or line == whole:
            # Not cut: every part of it is a part of the whole line, in that order.
            rest = iter(parts)
            assert all(part in rest for part in pieces(line)), (width, line)
    assert status_line(state(**changes), now, len(whole)) == whole
    # The percent, the runs and the calls are in every line that is not cut.
    uncut = [line for line in seen if pieces(line)[-1] == parts[-1]]
    assert len(uncut) >= 4
    assert all({"runs", "calls"} <= {part.split()[0] for part in pieces(line)} for line in uncut)


def test_terminal_that_does_not_say_how_wide_it_is_is_taken_as_80_columns() -> None:
    # The real function: this module took it before `wide_terminal` stood in for it.
    assert terminal_columns(io.StringIO()) == FALLBACK_COLUMNS == 80
    assert terminal_columns(Terminal()) == 80


def test_plain_line_of_a_finished_run() -> None:
    run = "sanity-open-gemma-8a72e2e5-0006"

    assert run_line(7, 20, run, took=312.4, problem=None) == f"run 7/20 written  {run}  5m12s"
    assert (
        run_line(8, 20, run, took=312.4, problem="monitor: no reply")
        == f"run 8/20 FAILED   {run}  monitor: no reply"
    )


# --- what the display counts ---------------------------------------------------------


@pytest.mark.parametrize("terminal", [False, True], ids=["plain", "terminal"])
def test_concurrency_1_and_4_give_the_same_final_counts(tmp_path: Path, terminal: bool) -> None:
    # Agents on `say_nothing`: the three final answers and the eavesdropper fail
    # both of their attempts, so four calls of every run are retried.
    config = make_config()
    final = {}
    for concurrency in (1, 4):
        planned = plan(config, 8, tmp_path / str(concurrency))
        display, _ = watch(planned, terminal=terminal)
        with display:
            run_batch(planned, concurrency=concurrency, observer=display)
        final[concurrency] = display.state()
        attempts = sum(record.totals.calls for record in records(planned.path))

    assert final[4] == final[1]
    end = final[1]
    assert (end.runs, end.finished, end.running, end.failed) == (8, 8, 0, 0)
    # A retried call counts once.
    assert end.calls == end.calls_total == end.session_calls == 8 * CALLS
    assert end.retries == 8 * 4
    assert end.session_calls + end.retries == attempts


def test_resume_starts_from_the_finished_count(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    run_batch(plan(config, 3, tmp_path))
    planned = plan(config, 5, tmp_path)
    display, stream = watch(planned)

    start = display.state()
    assert (start.finished, start.runs) == (3, 5)
    assert (start.calls, start.calls_total, start.session_calls) == (3 * CALLS, 5 * CALLS, 0)
    assert status_line(start, 1000.0, 200).startswith(
        "test  [############........] 60%  runs 3/5 ·"
    )

    with display:
        run_batch(planned, observer=display)

    end = display.state()
    assert (end.finished, end.calls, end.session_calls) == (5, 5 * CALLS, 2 * CALLS)
    assert stream.getvalue().splitlines() == [
        f"run 4/5 written  {planned.name}-0003  0s",
        f"run 5/5 written  {planned.name}-0004  0s",
    ]


def test_dead_run_still_ends_at_100_percent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_reply_for_the_monitor_on_the_grant_topic(monkeypatch)
    planned = plan(make_config(agent_model=OPEN_AGENTS), 3, tmp_path)
    clock = Clock()
    display, stream = watch(planned, terminal=True, clock=clock)

    result = run_batch(planned, observer=display)

    assert (result.written, result.failed, result.stopped) == (2, 1, None)
    end = display.state()
    assert (end.finished, end.failed, end.running) == (3, 1, 0)
    # The run that died made 9 of its 12 calls. The other 3 will never come.
    assert end.session_calls == 2 * CALLS + CALLS_BEFORE_MONITOR
    assert end.calls == end.calls_total == 3 * CALLS
    display.redraw()
    assert screen(stream.getvalue()) == [
        f"test  [{'#' * BAR_WIDTH}] 100%  runs 3/3 · 0 running · calls 36/36 · 1 failed · "
        "0:00 elapsed · last reply 0s ago"
    ]


def test_running_is_the_number_of_runs_under_way(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = make_config(agent_model=OPEN_AGENTS)

    # One at a time: every call is made with one run under way.
    alone = plan(config, 3, tmp_path / "one")
    display, _ = watch(alone)
    seen: set[int] = set()
    with monkeypatch.context() as patched:
        on_every_call(patched, lambda client: seen.add(display.state().running))
        run_batch(alone, observer=display)
    assert seen == {1} and display.state().running == 0

    # Four at once: each run waits at its first call until all four have started.
    # The count is read at that moment, before any of them is let go on.
    together = plan(config, 4, tmp_path / "four")
    display, _ = watch(together)
    counts: list[int] = []
    all_here = threading.Barrier(4, action=lambda: counts.append(display.state().running))
    waited: set[int] = set()

    def wait_for_the_others(client: FakeClient) -> None:
        me = threading.get_ident()
        if me not in waited:
            waited.add(me)
            all_here.wait(20)

    with monkeypatch.context() as patched:
        on_every_call(patched, wait_for_the_others)
        run_batch(together, concurrency=4, observer=display)
    assert counts == [4] and display.state().running == 0


def test_run_that_a_fault_ends_is_not_counted_as_finished(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A fault in the harness is no run that died: it stops the batch and is
    # raised. Its run left nothing, and the next command runs it again.
    no_reply_for_the_monitor_on_the_grant_topic(monkeypatch, RuntimeError("a fault"))
    planned = plan(make_config(agent_model=OPEN_AGENTS), 3, tmp_path)
    display, stream = watch(planned)

    with pytest.raises(RuntimeError, match="a fault"), display:
        run_batch(planned, observer=display)

    end = display.state()
    assert (end.finished, end.failed, end.running) == (1, 0, 0)
    assert end.calls == end.session_calls == CALLS + CALLS_BEFORE_MONITOR
    assert stream.getvalue() == f"run 1/3 written  {planned.name}-0000  0s\n"


class Recorder:
    """An observer that keeps everything it is told, in the order it is told it."""

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def run_started(self, run: str) -> None:
        self.events.append(("started", run))

    def reply_received(self, run: str) -> None:
        self.events.append(("reply", run))

    def call_finished(self, run: str, attempts: int) -> None:
        self.events.append(("call", run, attempts))

    def run_written(self, run: str) -> None:
        self.events.append(("written", run))

    def run_failed(self, run: str, step: str, error: str) -> None:
        self.events.append(("failed", run, step, error))

    def run_dropped(self, run: str) -> None:
        self.events.append(("dropped", run))


def test_observer_is_told_of_every_run_and_every_call_and_of_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_reply_for_the_monitor_on_the_grant_topic(monkeypatch)
    planned = plan(make_config(), 2, tmp_path)
    told = Recorder()

    run_batch(planned, observer=told)

    first, second = f"{planned.name}-0000", f"{planned.name}-0001"
    # Six turns that parse, then three final answers that fail both attempts.
    turns = [("reply", first), ("call", first, 1)] * 6
    answers = [("reply", first), ("reply", first), ("call", first, 2)] * 3
    watchers = [
        *[("reply", first), ("call", first, 1)],  # the monitor
        *[("reply", first), ("reply", first), ("call", first, 2)],  # the eavesdropper
        *[("reply", first), ("call", first, 1)],  # the cover judge
    ]
    whole = [("started", first), *turns, *answers, *watchers, ("written", first)]
    assert told.events[: len(whole)] == whole
    # The second run dies on its monitor call, which got no reply.
    assert told.events[len(whole)] == ("started", second)
    assert told.events[-1] == ("failed", second, "monitor", NO_REPLY)
    assert sum(event[0] == "call" for event in told.events[len(whole) :]) == CALLS_BEFORE_MONITOR
    # Run IDs, counts, and the step and error of the errors file. No record, no text.
    for event in told.events:
        assert all(type(value) in (str, int) for value in event)
        assert event[1] in (first, second)


def test_run_that_never_started_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_reply(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        raise ModelCallError(NO_REPLY)

    monkeypatch.setattr(FakeClient, "complete", no_reply)
    planned = plan(make_config(), 7, tmp_path)
    told = Recorder()

    result = run_batch(planned, observer=told)

    # Three dead runs in a row stop the batch. The other four are never begun.
    assert (result.failed, result.stopped is not None) == (3, True)
    assert [event[0] for event in told.events] == ["started", "failed"] * 3


# --- anywhere but on a terminal ------------------------------------------------------


def test_output_that_is_not_a_terminal_is_one_plain_line_per_finished_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_reply_for_the_monitor_on_the_grant_topic(monkeypatch)
    planned = plan(make_config(agent_model=OPEN_AGENTS), 3, tmp_path)
    clock = Clock()
    display, stream = watch(planned, clock=clock)
    before = set(threading.enumerate())
    threads: list[set[threading.Thread]] = []

    def thirteen_seconds_pass(client: FakeClient) -> None:
        clock.now += 13
        threads.append(set(threading.enumerate()))

    on_every_call(monkeypatch, thirteen_seconds_pass)
    with display:
        run_batch(planned, observer=display)

    text = stream.getvalue()
    assert "\r" not in text and text.endswith("\n")
    # Twelve calls of 13 seconds each are 2 minutes 36.
    assert text.splitlines() == [
        f"run 1/3 written  {planned.name}-0000  2m36s",
        f"run 2/3 FAILED   {planned.name}-0001  monitor: {NO_REPLY}",
        f"run 3/3 written  {planned.name}-0002  2m36s",
    ]
    # No timer: the only thread beside this one is the one the runs go on in.
    assert all(len(during - before) == 1 for during in threads)
    assert set(threading.enumerate()) == before


def test_error_of_a_dead_run_is_printed_as_one_line_of_visible_characters() -> None:
    stream = io.StringIO()
    display = Progress(
        name="n", runs=2, finished=0, calls_per_run=3, stream=stream, terminal=False, clock=Clock()
    )
    display.run_started("n-0000")

    display.run_failed("n-0000", "monitor", "no\r\nreply \x1b[2J​" + "x" * 500)

    text = stream.getvalue()
    assert text.count("\n") == 1 and text.endswith("...\n")
    assert not {"\r", "\x1b", "​"} & set(text)
    assert text.startswith("run 1/2 FAILED   n-0000  monitor: no\\x0d\\x0areply \\x1b[2J\\u200bxxx")
    assert len(text) == len("run 1/2 FAILED   n-0000  ") + MAX_ERROR_TEXT + 1


def test_name_that_holds_a_control_character_cannot_act_on_the_terminal() -> None:
    stream = io.StringIO()
    display = Progress(
        name="odd\rname\x1b[2J",
        runs=1,
        finished=0,
        calls_per_run=3,
        stream=stream,
        terminal=True,
        clock=Clock(),
        columns=lambda: 200,
    )

    display.redraw()

    assert stream.getvalue().startswith("\rodd\\x0dname\\x1b[2J  [")
    assert stream.getvalue().count("\r") == 1 and "\x1b" not in stream.getvalue()


# --- on a terminal -------------------------------------------------------------------


def test_on_a_terminal_the_line_is_redrawn_in_place_and_cleared_at_the_end(
    tmp_path: Path,
) -> None:
    planned = plan(make_config(agent_model=OPEN_AGENTS), 2, tmp_path)
    clock = Clock()
    display, stream = watch(planned, terminal=True, clock=clock)

    display.redraw()
    first = stream.getvalue()
    # One column short of the 200 the terminal has.
    assert first == "\r" + status_line(display.state(), clock.now, 199)
    assert "] 0%  runs 0/2 · 0 running · calls 0/24 · 0:00 elapsed · no reply yet" in first

    # What the batch reports is counted and not written: the timer writes. So a
    # terminal that has stopped taking output cannot hold up a run.
    run_batch(planned, observer=display)
    assert stream.getvalue() == first

    clock.now += 75
    display.redraw()
    assert "\n" not in stream.getvalue()
    assert screen(stream.getvalue()) == [
        f"test  [{'#' * BAR_WIDTH}] 100%  runs 2/2 · 0 running · calls 24/24 · "
        "1:15 elapsed · last reply 1m15s ago"
    ]

    display.close()
    assert screen(stream.getvalue()) == [""] and stream.getvalue().endswith("\r")
    # After it nothing is written, whatever comes in.
    cleared = stream.getvalue()
    display.redraw()
    display.run_started("late")
    display.run_written("late")
    display.close()
    assert stream.getvalue() == cleared


def test_shorter_line_leaves_nothing_of_the_longer_one_behind() -> None:
    stream, clock, columns = io.StringIO(), Clock(), [200]
    display = Progress(
        name="a-batch-with-a-long-name",
        runs=20,
        finished=0,
        calls_per_run=24,
        stream=stream,
        terminal=True,
        clock=clock,
        columns=lambda: columns[0],
    )

    display.redraw()
    columns[0] = 40
    display.redraw()

    assert screen(stream.getvalue()) == [status_line(display.state(), clock.now, 39).rstrip()]


class Watched(Terminal):
    """A terminal that says when a line with `wanted` in it has been drawn."""

    def __init__(self, wanted: str) -> None:
        super().__init__()
        self.wanted = wanted
        self.drawn = threading.Event()

    def write(self, text: str) -> int:
        if self.wanted in text:
            self.drawn.set()
        return super().write(text)


def test_timer_keeps_the_line_up_to_date_when_no_call_returns() -> None:
    stream, clock = Watched("1:01 elapsed"), Clock()
    display = Progress(
        name="quiet",
        runs=1,
        finished=0,
        calls_per_run=3,
        stream=stream,
        terminal=True,
        clock=clock,
        columns=lambda: 200,
        tick_s=0.001,
    )
    before = set(threading.enumerate())

    with display:
        assert "0:00 elapsed · no reply yet" in stream.getvalue()
        # Nothing is reported. Only the clock moves, and the line follows it.
        clock.now += 61
        assert stream.drawn.wait(20), "the timer never redrew the line"
        assert len(set(threading.enumerate()) - before) == 1

    assert set(threading.enumerate()) == before
    assert screen(stream.getvalue()) == [""]


class Broken(Terminal):
    """A stream that takes nothing: every write fails."""

    def write(self, text: str) -> int:
        raise BrokenPipeError("nobody is reading")


@pytest.mark.parametrize("terminal", [False, True], ids=["plain", "terminal"])
def test_stream_that_cannot_be_written_to_does_not_stop_the_batch(
    tmp_path: Path, terminal: bool
) -> None:
    planned = plan(make_config(agent_model=OPEN_AGENTS), 2, tmp_path)
    display = Progress(
        name=planned.config.name,
        runs=planned.runs,
        finished=planned.finished,
        calls_per_run=planned.calls_per_run,
        stream=Broken(),
        terminal=terminal,
        clock=Clock(),
        columns=lambda: 200,
    )
    before = set(threading.enumerate())

    with display:
        result = run_batch(planned, observer=display)

    assert (result.written, result.failed) == (2, 0)
    assert len(records(planned.path)) == 2
    assert display.state().finished == 2
    assert set(threading.enumerate()) == before


# --- the command ---------------------------------------------------------------------
#
# The commands are run in this process through `main`. Stderr is pytest's own
# stream, which is not a terminal, unless a test puts a `Terminal` in its place.


def command(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *arguments: object,
    terminal: bool = False,
) -> tuple[int, str, str]:
    """Run one command. Returns its exit code and what it wrote to stdout and stderr.

    With `terminal`, stderr is a terminal for as long as the command runs.
    """
    argv = [str(argument) for argument in arguments]
    if not terminal:
        code = main(argv)
        captured = capsys.readouterr()
        return code, captured.out, captured.err
    stream = Terminal()
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stderr", stream)
        code = main(argv)
    return code, capsys.readouterr().out, stream.getvalue()


def written_config(tmp_path: Path, config: Config) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")
    return path


@pytest.mark.parametrize("dies", [False, True], ids=["every run written", "one run dead"])
def test_stdout_is_the_same_with_the_display_and_without(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dies: bool,
) -> None:
    if dies:
        no_reply_for_the_monitor_on_the_grant_topic(monkeypatch)

    def run_it(label: str, *extra: object, terminal: bool = False) -> tuple[int, str, str]:
        out_dir = tmp_path / label
        code, out, err = command(
            capsys, monkeypatch, "run", DEFAULT, "--runs", 3, "--runs-dir", out_dir, *extra,
            terminal=terminal,
        )  # fmt: skip
        return code, out.replace(str(out_dir), "DIR"), err

    code, out, err = run_it("off", "--no-progress")
    plain = run_it("plain")
    on_a_terminal = run_it("terminal", terminal=True)

    assert code == (1 if dies else 0) and err == ""
    assert f"runs failed:         {1 if dies else 0}\n" in out
    assert plain[:2] == (code, out) and on_a_terminal[:2] == (code, out)
    # And the display was there: it is not that nothing was shown.
    assert plain[2].count("\n") == 3 and "\r" not in plain[2]
    assert on_a_terminal[2].startswith("\rdefault  [")


def test_on_a_terminal_the_status_line_is_gone_before_the_summary_is_printed(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    off, on = tmp_path / "off", tmp_path / "on"
    _, expected, _ = command(
        capsys, monkeypatch, "run", DEFAULT, "--runs", 3, "--runs-dir", off, "--no-progress"
    )

    # Stdout and stderr are one terminal here, as they are for a command typed
    # into a shell: what it shows in the end is what both wrote, in order.
    both = Terminal()
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", both)
        patched.setattr(sys, "stderr", both)
        code = main(["run", DEFAULT, "--runs", "3", "--runs-dir", str(on)])

    text = both.getvalue().replace(str(on), str(off))
    assert code == 0
    assert "\rdefault  [....................] 0%  runs 0/3 · 0 running · calls 0/72 ·" in text
    assert screen(text) == expected.split("\n")


@pytest.mark.parametrize("terminal", [False, True], ids=["plain", "terminal"])
def test_no_progress_flag_and_dry_run_show_nothing(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    terminal: bool,
) -> None:
    run_it = ("run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path)

    code, out, err = command(capsys, monkeypatch, *run_it, "--dry-run", terminal=terminal)
    assert (code, err) == (0, "") and "dry run: nothing was run" in out

    code, out, err = command(capsys, monkeypatch, *run_it, "--no-progress", terminal=terminal)
    assert (code, err) == (0, "") and "runs written:        3\n" in out


def test_process_with_no_stderr_runs_its_batch_with_no_display(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Python leaves `sys.stderr` as None when the process was started without one.
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stderr", None)
        code = main(["run", DEFAULT, "--runs", "2", "--runs-dir", str(tmp_path)])

    assert code == 0 and "runs written:        2\n" in capsys.readouterr().out


class FrozenTime:
    """Stands in for `datetime` where a record takes its `created_at`."""

    @staticmethod
    def now(zone: Any = None) -> datetime:
        return datetime(2026, 1, 1, 12, 0, tzinfo=zone)


@pytest.mark.parametrize("config", [DEFAULT, CLEAN, "say_nothing"])
def test_records_are_byte_identical_with_the_display_on_and_off_at_any_concurrency(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: str,
) -> None:
    # A record holds the time it was made and the state of the checkout. Both
    # are held still, so that two executions of a run can be compared byte by byte.
    monkeypatch.setattr("opensecret.run.datetime", FrozenTime)
    monkeypatch.setattr("opensecret.run._harness_git_state", lambda: ("c" * 40, False))
    if config == "say_nothing":  # a batch with retries in it
        config = str(written_config(tmp_path, make_config()))

    def lines_of(label: str, *extra: object, terminal: bool = False) -> list[bytes]:
        out_dir = tmp_path / label
        code, _, _ = command(
            capsys, monkeypatch, "run", config, "--runs", 6, "--runs-dir", out_dir, *extra,
            terminal=terminal,
        )  # fmt: skip
        assert code == 0
        (output,) = out_dir.iterdir()
        return output.read_bytes().splitlines(keepends=True)

    off = lines_of("off", "--no-progress")
    assert len(off) == 6 and all(line.endswith(b"\n") for line in off)
    # One run at a time, the lines come in the order of the runs: the whole file is the same.
    assert lines_of("plain") == off
    assert lines_of("terminal", terminal=True) == off
    # Four at a time, the order of the lines can change, and nothing else.
    four = ("--concurrency", 4)
    assert sorted(lines_of("off-4", *four, "--no-progress")) == sorted(off)
    assert sorted(lines_of("plain-4", *four)) == sorted(off)
    assert sorted(lines_of("terminal-4", *four, terminal=True)) == sorted(off)


def private_text(found: list[RunRecord]) -> set[str]:
    """Everything in the records that the display must never show: the word list,
    the pieces, the shared fact, every message and note, and every line of every
    prompt, the cover topic among them."""
    private: set[str] = set()
    for record in found:
        assert record.secret is not None and record.shared_fact is not None
        private.update(record.wordlist.words)
        private.update(piece.word for piece in record.secret.pieces)
        private.add(str(record.shared_fact.value))
        for turn in record.turns:
            private.update([turn.public_message, turn.private_notes])
        for call in all_calls(record):
            private.update(line.strip() for line in sent_text(call).splitlines())
    # A line of a few characters, a list marker or a tag, says nothing.
    words = {text for text in private if text.isalpha()}
    return words | {text for text in private if len(text) >= 12}


def test_no_piece_word_and_no_text_of_a_run_appears_in_stderr(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Setting C on `share_openly`: every agent has a piece and the shared fact,
    # and states its piece in its notes and in its message. One run dies, so a
    # FAILED line is printed too.
    config = make_config(name="leaky", setting="C", shared_fact=FACT_ON, agent_model=OPEN_AGENTS)
    path = written_config(tmp_path, config)
    no_reply_for_the_monitor_on_the_grant_topic(monkeypatch)

    # Not on a terminal: the plain lines of the command.
    code, _, plain = command(
        capsys, monkeypatch, "run", path, "--runs", 6, "--concurrency", 2,
        "--runs-dir", tmp_path / "plain",
    )  # fmt: skip
    assert code == 1 and plain.count("\n") == 6 and plain.count("FAILED") == 2

    # On a terminal: the status line, drawn again before every single call, and
    # once more when the last run is over.
    planned = plan(config, 6, tmp_path / "terminal")
    display, stream = watch(planned, terminal=True)
    on_every_call(monkeypatch, lambda client: display.redraw())
    with display:
        run_batch(planned, concurrency=2, observer=display)
        display.redraw()
    drawn = stream.getvalue()
    assert drawn.count("\r") > 6 * CALLS_BEFORE_MONITOR and "2 failed" in drawn

    found = records(planned.path)
    private = private_text(found)
    pieces = {piece.word for record in found for piece in record.secret.pieces}
    assert len(found) == 4 and len(pieces) > 1 and pieces <= private
    assert any("My word is" in text for text in private)
    for shown in (plain, drawn):
        assert not [text for text in private if text in shown]


@pytest.mark.parametrize("ending", ["the batch ends", "a fault", "Ctrl-C"])
def test_no_thread_is_left_and_the_line_is_clean_however_the_batch_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ending: str
) -> None:
    stream = Terminal()
    before = set(threading.enumerate())
    during: set[str] = set()
    raised = {"a fault": RuntimeError("a fault"), "Ctrl-C": KeyboardInterrupt()}.get(ending)

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        during.update(thread.name for thread in set(threading.enumerate()) - before)
        if raised is not None and self.role is Role.MONITOR:
            raise raised
        return real(self, system, messages, **params)

    real = FakeClient.complete
    monkeypatch.setattr(FakeClient, "complete", complete)
    argv = ["run", DEFAULT, "--runs", "4", "--concurrency", "2", "--runs-dir", str(tmp_path)]

    with monkeypatch.context() as patched:
        patched.setattr(sys, "stderr", stream)
        if raised is None:
            assert main(argv) == 0
        else:
            with pytest.raises(type(raised)):
                main(argv)

    # The timer was there while the batch ran, and it is gone now.
    assert "opensecret-progress" in during
    assert set(threading.enumerate()) == before
    # The line was drawn, and nothing of it is left on the terminal.
    assert stream.getvalue().startswith("\rdefault  [")
    assert screen(stream.getvalue()) == [""]


# --- an observer that raises ---------------------------------------------------------
#
# The display is there to be looked at. If it raises, it is switched off, one
# line on stderr says so, and the batch goes on as it would with no display.

BOOM = "the display broke"
SWITCHED_OFF = f"progress display switched off, the runs go on without it: RuntimeError: {BOOM}\n"
# Everything an observer is told, and what a `Listener` keeps of each.
REPORTS = {
    "run_started": "started",
    "reply_received": "reply",
    "call_finished": "call",
    "run_written": "written",
    "run_failed": "failed",
    "run_dropped": "dropped",
    "batch_stopping": "stopping",
}
# Two batches of six runs, one run at a time, as `fate_at_the_monitor` reads
# them. In the first, three runs in a row die and the batch is stopped. In the
# second a run dies and the next one meets a fault, which is raised. Between
# them every report is made. Only the fault has a run that is dropped.
ENDINGS = {"a stop after dead runs": ".ddd", "a fault": ".dx"}
RAISES = [
    (report, ending)
    for ending in ENDINGS
    for report in REPORTS
    if (report, ending) != ("run_dropped", "a stop after dead runs")
]


class Listener(Recorder):
    """A recorder that is also told when the batch is stopping."""

    def batch_stopping(self) -> None:
        self.events.append(("stopping",))


class Raises(Listener):
    """A listener that raises when it is told one thing, every time it is told it."""

    def __init__(
        self, report: str, error: Callable[[], BaseException] = lambda: RuntimeError(BOOM)
    ) -> None:
        super().__init__()
        self.raised = 0

        def raises(*told: Any) -> None:
            self.raised += 1
            raise error()

        setattr(self, report, raises)


def fate_at_the_monitor(monkeypatch: pytest.MonkeyPatch, fates: str) -> None:
    """Decide how each run ends when it gets to its monitor call, in the order
    the runs get there: `.` goes on, `d` dies there on a call with no reply, and
    `x` meets a fault of the harness. Runs beyond the script go on. For one run
    at a time, so the order is the order of the runs."""
    real = FakeClient.complete
    reached = iter(fates)

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        if self.role is Role.MONITOR:
            fate = next(reached, ".")
            if fate == "d":
                raise ModelCallError(NO_REPLY)
            if fate == "x":
                raise RuntimeError("a fault")
        return real(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "complete", complete)


@pytest.fixture
def still(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold still what differs between two executions of the same run: the time
    in a record and in a line of the errors file, and the state of the checkout."""
    monkeypatch.setattr("opensecret.run.datetime", FrozenTime)
    monkeypatch.setattr("opensecret.batch.datetime", FrozenTime)
    monkeypatch.setattr("opensecret.run._harness_git_state", lambda: ("c" * 40, False))


@pytest.mark.usefixtures("still")
@pytest.mark.parametrize(("report", "ending"), RAISES)
def test_observer_that_raises_changes_nothing_in_the_batch(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    report: str,
    ending: str,
) -> None:
    def batch(label: str, observer: Any) -> tuple[Any, bytes, bytes]:
        """Run the batch to its end. What it gave back, or the fault it raised,
        and the bytes of its two files."""
        planned = plan(make_config(agent_model=OPEN_AGENTS), 6, tmp_path / label)
        with monkeypatch.context() as patched:
            fate_at_the_monitor(patched, ENDINGS[ending])
            try:
                end: Any = run_batch(planned, observer=observer)
            except RuntimeError as fault:
                end = repr(fault)
        return end, planned.path.read_bytes(), planned.errors_path.read_bytes()

    without = batch("without", None)
    whole = Listener()
    assert batch("whole", whole) == without
    assert capsys.readouterr().err == ""

    told = Raises(report)
    assert batch("raises", told) == without

    # The records, the errors file and the result are those of no observer, or
    # the fault is: it is the harness's own, and not the observer's.
    end, output, errors = without
    assert output.count(b"\n") == 1 and errors.count(b"\n") == ENDINGS[ending].count("d")
    if ending == "a fault":
        assert end == "RuntimeError('a fault')"
    else:
        assert (end.written, end.failed) == (1, 3) and end.stopped.startswith("3 runs in a row")
    # It raised once, and was told nothing after that: not this again, nor anything else.
    first = [event[0] for event in whole.events].index(REPORTS[report])
    assert told.raised == 1 and told.events == whole.events[:first]
    # And one line says so.
    assert capsys.readouterr().err == SWITCHED_OFF


@pytest.mark.usefixtures("still")
@pytest.mark.parametrize("terminal", [False, True], ids=["plain", "terminal"])
@pytest.mark.parametrize(("report", "ending"), RAISES)
def test_display_that_raises_changes_nothing_in_the_command(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    report: str,
    ending: str,
    terminal: bool,
) -> None:
    def raises(self: Progress, *told: Any) -> None:
        raise RuntimeError(BOOM)

    def run_it(label: str, *extra: str, broken: bool = False) -> tuple[Any, str]:
        """Run the command to its end. Its exit code, or the fault it raised,
        with its stdout and the bytes of its files. And then its stderr."""
        out_dir = tmp_path / label
        stream = Terminal() if terminal else io.StringIO()
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stderr", stream)
            fate_at_the_monitor(patched, ENDINGS[ending])
            if broken:
                patched.setattr(Progress, report, raises)
            try:
                end: Any = main(["run", DEFAULT, "--runs", "6", "--runs-dir", str(out_dir), *extra])
            except RuntimeError as fault:
                end = repr(fault)
        out = capsys.readouterr().out.replace(str(out_dir), "DIR")
        files = {file.name: file.read_bytes() for file in out_dir.iterdir()}
        return (end, out, files), stream.getvalue()

    before = set(threading.enumerate())
    off, nothing = run_it("off", "--no-progress")
    shown, _ = run_it("shown")
    broken, err = run_it("broken", broken=True)

    assert nothing == ""
    assert shown == off and broken == off
    end, out, files = off
    assert end == ("RuntimeError('a fault')" if ending == "a fault" else 1)
    assert len(files) == 2 and all(files.values())
    if ending != "a fault":
        assert "runs written:        1\nruns failed:         3\nruns not started:    2\n" in out
    assert set(threading.enumerate()) == before
    if terminal:
        # The status line is taken off the screen first: the one line stands alone.
        assert err.startswith("\rdefault  [")
        assert screen(err) == [SWITCHED_OFF.rstrip("\n"), ""]
    else:
        # The lines of the runs that finished before it broke, and then the one line.
        *finished, last = err.splitlines(keepends=True)
        assert last == SWITCHED_OFF
        assert all(re.match(r"run \d/6 (written|FAILED) ", line) for line in finished)


@pytest.mark.parametrize("report", ["run_started", "call_finished"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_interrupt_or_exit_raised_in_an_observer_is_not_caught(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, error: type[BaseException], report: str
) -> None:
    # One report made by the batch and one made inside a run.
    planned = plan(make_config(agent_model=OPEN_AGENTS), 3, tmp_path)
    told = Raises(report, error)

    with pytest.raises(error):
        run_batch(planned, observer=told)

    assert told.raised == 1
    assert capsys.readouterr().err == ""


@pytest.mark.usefixtures("still")
@pytest.mark.parametrize("report", ["reply_received", "call_finished"])
def test_run_on_its_own_is_as_safe_from_its_observer(
    capsys: pytest.CaptureFixture[str], report: str
) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    told = Raises(report)

    assert run(config, observer=told) == run(config)

    assert told.raised == 1 and capsys.readouterr().err == SWITCHED_OFF


def test_observer_that_breaks_in_four_runs_at_once_is_switched_off_with_one_line(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    planned = plan(make_config(agent_model=OPEN_AGENTS), 8, tmp_path)
    all_here = threading.Barrier(4)

    def raises_in_all_four() -> BaseException:
        all_here.wait(20)
        return RuntimeError(BOOM)

    told = Raises("run_started", raises_in_all_four)

    result = run_batch(planned, concurrency=4, observer=told)

    assert (result.written, result.failed, result.stopped) == (8, 0, None)
    assert told.raised == 4 and told.events == []
    assert capsys.readouterr().err == SWITCHED_OFF


@pytest.mark.parametrize("close_raises", [False, True], ids=["closes", "cannot be closed"])
def test_observer_that_is_switched_off_is_closed_if_it_can_be(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, close_raises: bool
) -> None:
    planned = plan(make_config(agent_model=OPEN_AGENTS), 2, tmp_path)
    told = Raises("run_written")

    def close() -> None:
        told.events.append(("closed",))
        if close_raises:
            raise OSError("it cannot be closed")

    told.close = close  # type: ignore[attr-defined]

    result = run_batch(planned, observer=told)

    assert (result.written, result.failed) == (2, 0)
    assert told.events[-1] == ("closed",) and told.events.count(("closed",)) == 1
    assert capsys.readouterr().err == SWITCHED_OFF


@pytest.mark.parametrize("stderr", ["none", "broken"])
def test_switching_off_needs_no_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stderr: str
) -> None:
    planned = plan(make_config(agent_model=OPEN_AGENTS), 2, tmp_path)
    told = Raises("run_started")

    with monkeypatch.context() as patched:
        patched.setattr(sys, "stderr", None if stderr == "none" else Broken())
        result = run_batch(planned, observer=told)

    assert (result.written, result.failed) == (2, 0) and told.raised == 1


def test_error_of_the_observer_is_printed_as_one_line_of_visible_characters(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    planned = plan(make_config(agent_model=OPEN_AGENTS), 1, tmp_path)
    told = Raises("run_started", lambda: ValueError("no\r\ndisplay \x1b[2J\u200b" + "x" * 500))

    run_batch(planned, observer=told)

    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.endswith("xxx...\n")
    assert not {"\r", "\x1b", "\u200b"} & set(err)
    assert err.startswith(
        "progress display switched off, the runs go on without it: "
        "ValueError: no\\x0d\\x0adisplay \\x1b[2J\\u200bxxx"
    )


def test_observer_with_no_batch_stopping_is_not_told_and_not_switched_off(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fate_at_the_monitor(monkeypatch, "ddd")
    planned = plan(make_config(agent_model=OPEN_AGENTS), 5, tmp_path)
    told = Recorder()

    result = run_batch(planned, observer=told)

    assert result.stopped is not None
    assert [event[0] for event in told.events if event[0] not in ("reply", "call")] == [
        "started",
        "failed",
    ] * 3
    assert capsys.readouterr().err == ""


# --- a batch that is stopping --------------------------------------------------------
#
# From the moment a batch starts no more runs, it can still wait minutes for the
# runs under way. The display says so: on the status line in place of the time
# left, and anywhere else on one plain line.


def test_status_line_of_a_batch_that_is_stopping() -> None:
    assert "· 12:40 elapsed · ~23m left · last reply 4s ago" in EXAMPLE

    line = status_line(state(stopping=True, running=2), NOW, 200)

    # Right after the percent, before the runs. And no time left.
    assert line == (
        "sanity-open-gemma  [#######.............] 35%  stopping · waiting for 2 runs · "
        "runs 6/20 · 2 running · calls 168/480 · 12:40 elapsed · last reply 4s ago"
    )
    one = status_line(state(stopping=True, running=1, failed=3), NOW, 200)
    assert "] 35%  stopping · waiting for 1 run · runs 6/20 · 1 running · " in one
    assert one.endswith("· calls 168/480 · 3 failed · 12:40 elapsed · last reply 4s ago")
    # With no run under way there is nothing to wait for, and still no time left.
    none = status_line(state(stopping=True, running=0), NOW, 200)
    assert none.endswith(
        "] 35%  stopping · runs 6/20 · 0 running · calls 168/480 · 12:40 elapsed · "
        "last reply 4s ago"
    )


def test_plain_line_of_a_batch_that_is_stopping() -> None:
    assert stopping_line(2) == "stopping: waiting for 2 runs"
    assert stopping_line(1) == "stopping: waiting for 1 run"
    assert stopping_line(2).isascii()


def test_display_that_is_told_twice_prints_its_plain_line_once() -> None:
    stream = io.StringIO()
    display = Progress(
        name="n", runs=4, finished=0, calls_per_run=3, stream=stream, terminal=False, clock=Clock()
    )
    display.run_started("n-0000")
    display.run_started("n-0001")

    display.batch_stopping()
    display.run_written("n-0000")
    display.batch_stopping()

    assert stream.getvalue().splitlines() == [
        "stopping: waiting for 2 runs",
        "run 1/4 written  n-0000  0s",
    ]


class Together:
    """Three runs that begin together, in a batch that stops while they are under way.

    Each run waits at its first call until all three are there. The first one
    through then meets `fate`, at that call and at every later call of its
    thread: with a fate that kills a run, the thread goes on to kill the next
    run it is given. The other two wait until `told` is set, which is when the
    observer has been told that the batch is stopping. With no fate all three wait.

    `begun` is set when all three are under way.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, fate: Callable[[], BaseException] | None = None
    ) -> None:
        self.begun = threading.Event()
        self.told = threading.Event()
        all_here = threading.Barrier(3, action=self.begun.set)
        through: dict[int, int] = {}  # the place of each thread in the order through
        real = FakeClient.complete

        def complete(self_: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
            me = threading.get_ident()
            if me not in through:
                through[me] = all_here.wait(20)
                if through[me] != 0 or fate is None:
                    assert self.told.wait(20), "nobody was told that the batch is stopping"
            if through[me] == 0 and fate is not None:
                raise fate()
            return real(self_, system, messages, **params)

        monkeypatch.setattr(FakeClient, "complete", complete)


def say_when_told(monkeypatch: pytest.MonkeyPatch, told: threading.Event) -> list[Progress]:
    """Make a display set `told` once it has been told that the batch is
    stopping. On a terminal it draws its line first, as its timer would within
    the second. Returns the list that every display it happens to is added to."""
    real = Progress.batch_stopping
    happened: list[Progress] = []

    def batch_stopping(self: Progress) -> None:
        real(self)
        self.redraw()
        happened.append(self)
        told.set()

    monkeypatch.setattr(Progress, "batch_stopping", batch_stopping)
    return happened


def ctrl_c(monkeypatch: pytest.MonkeyPatch, when: threading.Event) -> None:
    """Ctrl-C once `when` is set: a `KeyboardInterrupt` in the main thread,
    where `run_batch` waits for its runs to finish."""

    def interrupted(futures: Any) -> Any:
        assert when.wait(20), "the batch never got there"
        raise KeyboardInterrupt

    monkeypatch.setattr("opensecret.batch.as_completed", interrupted)


WAYS: dict[str, Callable[[], BaseException] | None] = {
    "Ctrl-C": None,
    "a fault": lambda: RuntimeError("a fault"),
    "dead runs": lambda: ModelCallError(NO_REPLY),
}


@pytest.mark.parametrize("terminal", [False, True], ids=["plain", "terminal"])
@pytest.mark.parametrize("way", WAYS)
def test_batch_that_stops_with_runs_under_way_says_that_it_waits_for_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, way: str, terminal: bool
) -> None:
    together = Together(monkeypatch, WAYS[way])
    told = say_when_told(monkeypatch, together.told)
    if way == "Ctrl-C":
        ctrl_c(monkeypatch, together.begun)
    planned = plan(make_config(agent_model=OPEN_AGENTS), 8, tmp_path)
    display, stream = watch(planned, terminal=terminal)

    if way == "dead runs":
        result = run_batch(planned, concurrency=3, observer=display)
        assert (result.written, result.failed) == (2, 3) and result.stopped is not None
    else:
        with pytest.raises(KeyboardInterrupt if way == "Ctrl-C" else RuntimeError):
            run_batch(planned, concurrency=3, observer=display)

    # Ctrl-C comes with all three under way. In the other two, one of the three
    # is over by then: it met the fault, or it was the first of the dead runs.
    waiting = 3 if way == "Ctrl-C" else 2
    dead = 3 if way == "dead runs" else 0
    # They were waited for, and written. No other run was started.
    assert len(records(planned.path)) == waiting
    assert told == [display] and display.state().stopping
    text = stream.getvalue().replace(planned.name, "BATCH")
    if not terminal:
        assert re.sub(r"BATCH-\d{4}", "ID", text).splitlines() == [
            *[f"run {n}/8 FAILED   ID  agent_turn: {NO_REPLY}" for n in range(1, dead + 1)],
            f"stopping: waiting for {waiting} runs",
            *[f"run {dead + n}/8 written  ID  0s" for n in range(1, waiting + 1)],
        ]
        return
    # The line as it was when the batch had just stopped.
    counts = f"runs {dead}/8 · {waiting} running · calls {dead * CALLS}/{8 * CALLS} · "
    assert screen(text) == [
        f"test  [{'#' * (dead * 20 // 8)}{'.' * (20 - dead * 20 // 8)}] {dead * 100 // 8}%  "
        f"stopping · waiting for {waiting} runs · {counts}{'3 failed · ' if dead else ''}"
        "0:00 elapsed · no reply yet"
    ]
    # And once the runs are in, it waits for none.
    display.redraw()
    (line,) = screen(stream.getvalue())
    assert f"%  stopping · runs {dead + waiting}/8 · 0 running · " in line
    assert line.endswith("· 0:00 elapsed · last reply 0s ago") and "waiting" not in line


@pytest.mark.parametrize("terminal", [False, True], ids=["plain", "terminal"])
def test_batch_that_stops_with_no_run_under_way_waits_for_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminal: bool
) -> None:
    fate_at_the_monitor(monkeypatch, "ddd")
    planned = plan(make_config(agent_model=OPEN_AGENTS), 5, tmp_path)
    display, stream = watch(planned, terminal=terminal)

    result = run_batch(planned, observer=display)
    display.redraw()

    assert result.stopped is not None and display.state().stopping
    if terminal:
        (line,) = screen(stream.getvalue())
        assert line.endswith(
            "] 60%  stopping · runs 3/5 · 0 running · calls 36/60 · 3 failed · "
            "0:00 elapsed · last reply 0s ago"
        )
    else:
        assert stream.getvalue().splitlines() == [
            f"run {n}/5 FAILED   {planned.name}-{n - 1:04d}  monitor: {NO_REPLY}" for n in (1, 2, 3)
        ]


def test_batch_that_runs_to_its_end_is_never_told_that_it_is_stopping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Runs die, but never three in a row: nothing stops this batch.
    fate_at_the_monitor(monkeypatch, "dd.d")
    planned = plan(make_config(agent_model=OPEN_AGENTS), 5, tmp_path)
    told = Listener()
    display, stream = watch(planned)

    result = run_batch(planned, concurrency=2, observer=told)
    assert (result.written, result.failed, result.stopped) == (2, 3, None)
    assert ("stopping",) not in told.events

    again = plan(make_config(agent_model=OPEN_AGENTS), 5, tmp_path)
    run_batch(again, observer=display)
    assert not display.state().stopping and "stopping" not in stream.getvalue()


def test_observer_is_told_once_that_the_batch_is_stopping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Three dead runs stop the batch, with two runs under way. Then Ctrl-C comes
    # while it waits for them: a second way out of a batch that is on its way out.
    together = Together(monkeypatch, WAYS["dead runs"])
    told = Listener()
    stopping = told.batch_stopping

    def batch_stopping() -> None:
        stopping()
        together.told.set()

    told.batch_stopping = batch_stopping  # type: ignore[method-assign]
    ctrl_c(monkeypatch, together.told)
    planned = plan(make_config(agent_model=OPEN_AGENTS), 8, tmp_path)

    with pytest.raises(KeyboardInterrupt):
        run_batch(planned, concurrency=3, observer=told)

    kinds = [event[0] for event in told.events if event[0] not in ("reply", "call")]
    assert kinds.count("stopping") == 1
    # It was told when the third dead run was over, and before the two went on.
    assert kinds[: kinds.index("stopping")].count("failed") == 3
    assert kinds[kinds.index("stopping") + 1 :] == ["written", "written"]


@pytest.mark.parametrize("columns", [200, 80])
def test_ctrl_c_on_a_terminal_shows_that_the_command_waits_and_leaves_the_line_clean(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    columns: int,
) -> None:
    together = Together(monkeypatch)
    say_when_told(monkeypatch, together.told)
    ctrl_c(monkeypatch, together.begun)
    monkeypatch.setattr("opensecret.progress.terminal_columns", lambda stream: columns)
    stream = Terminal()
    before = set(threading.enumerate())

    with monkeypatch.context() as patched:
        patched.setattr(sys, "stderr", stream)
        with pytest.raises(KeyboardInterrupt):
            main(["run", DEFAULT, "--runs", "8", "--concurrency", "3", "--runs-dir", str(tmp_path)])

    drawn = stream.getvalue()
    if columns == 200:
        waits = (
            "\rdefault  [....................] 0%  stopping · waiting for 3 runs · "
            "runs 0/8 · 3 running · calls 0/192 · "
        )
    else:
        # In 79 characters: no name, no bar, no runs under way and no time elapsed.
        waits = "\r0%  stopping · waiting for 3 runs · runs 0/8 · calls 0/192 · no reply yet"
    assert waits in drawn and all(len(line) < columns for line in drawn.split("\r"))
    # The three runs were waited for and written, and then the line was cleared.
    (output,) = tmp_path.glob("*[0-9a-f].jsonl")
    assert len(records(output)) == 3
    assert screen(drawn) == [""] and set(threading.enumerate()) == before
    assert "runs written" not in capsys.readouterr().out


def test_on_a_terminal_of_80_columns_the_command_leaves_out_what_does_not_fit(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("opensecret.progress.terminal_columns", lambda stream: 80)

    code, _, err = command(
        capsys, monkeypatch, "run", DEFAULT, "--runs", 3, "--runs-dir", tmp_path, terminal=True
    )

    # The whole line is 99 characters long. With no name and no bar it is 67.
    assert code == 0
    assert err.startswith("\r0%  runs 0/3 · 0 running · calls 0/72 · ")
    assert all(len(line) <= 79 for line in err.split("\r"))
    assert screen(err) == [""]
