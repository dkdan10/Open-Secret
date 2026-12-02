"""The command line (SPEC.md section 13).

    python -m opensecret.cli run <config> --runs N [--concurrency K] [--dry-run]
                                 [--allow-paid --max-runs M] [--max-refusals R]
                                 [--no-progress]
    python -m opensecret.cli remonitor <batch file> --monitor <monitor config>
                                 [--runs N] [--first-rounds K] [--concurrency K]
                                 [--dry-run] [--runs-dir DIR]
                                 [--allow-paid --max-runs M] [--max-refusals R]
                                 [--no-progress]
    python -m opensecret.cli show <file> <run_id>
    python -m opensecret.cli summarize <file> [--per-run]

Paths in a config are relative to the working directory, so run the commands
from the repo root.

`remonitor` runs a new monitor over the finished runs of a batch file: one
monitor call per run, and one line per run in a new file beside it. The batch
file is only read. The guard, the brake, the progress display, resume and the
errors file are those of `run`, through the same code. With `--first-rounds K`
the monitor is shown the first K rounds of each run and nothing of a later
one, and the verdicts go to a file of their own, with K in its name.

The paid-run guard: a config that names any provider but `fake` costs money to
run. Such a command is refused unless it is given both `--allow-paid` and
`--max-runs M`, and refused if it would execute more than M runs. `--dry-run`
makes no call, so it needs neither flag and no API key, and it refuses nothing.
It prints whether the same command without `--dry-run` would be refused.

The refusal brake: a batch stops once more than `--max-refusals` attempts of
the command were refused or flagged by a provider, 10 unless the flag says
otherwise. A refused call is paid for, and repeated flags can put an API
account at risk. 0 stops the batch at the first refusal.

While a batch runs, `run` shows its progress on stderr: one status line on a
terminal, one plain line per finished run anywhere else. `--no-progress`
switches that off. What goes to stdout is the same either way, and the same if
the display breaks: it is switched off and the batch goes on.

`show` and `summarize` read an output file and print. Neither makes a model
call or builds a client, and neither changes the file.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from pathlib import Path

import yaml

from opensecret.batch import (
    DEFAULT_MAX_REFUSALS,
    RUNS_DIR,
    BatchPlan,
    BatchResult,
    open_file,
    open_output,
    plan_batch,
    run_batch,
)
from opensecret.clients import Role, build_client, build_clients
from opensecret.config import load_config, load_monitor_config
from opensecret.progress import Progress
from opensecret.remonitor import RemonitorPlan, plan_remonitor, run_remonitor
from opensecret.show import find_record, render_run
from opensecret.summarize import read_records, render_summary

# What a command gives back to the shell.
OK = 0
# The batch ran, and at least one run died and is in the errors file, or the
# batch was stopped before its last run.
RUNS_FAILED = 1
REFUSED = 2  # nothing was run: the command, the config or a file it names is wrong

# What a command has worked out before it starts: the runs of a batch, or the
# runs of a batch file that a new monitor is to read. The guard, the lines a
# command prints and the progress display read the same few things of either.
Plan = BatchPlan | RemonitorPlan


def brake_line(max_refusals: int) -> str:
    """What the refusal brake of a command will do, in words."""
    if max_refusals == 0:
        return "the batch stops at the first attempt that is refused or flagged"
    attempts = "1 attempt was" if max_refusals == 1 else f"{max_refusals} attempts were"
    return f"the batch stops once more than {attempts} refused or flagged"


def _counts(plan: Plan) -> list[str]:
    """What is left to do of a plan and the model calls it takes, as the lines
    a command prints."""
    return [
        f"already finished:    {plan.finished}",
        f"runs to execute:     {len(plan.todo)}",
        f"model calls per run: {plan.calls_per_run}",
        f"model calls:         {plan.calls} "
        f"(at most {plan.max_calls}: a failed attempt is retried once)",
    ]


def _closing(plan: Plan, max_refusals: int) -> list[str]:
    """The last lines a command prints before it starts: its refusal brake, an
    unfinished line it will remove, and the paid providers it would call."""
    lines = [f"refusal brake:       {brake_line(max_refusals)} (--max-refusals {max_refusals})"]
    if plan.cut_at is not None:
        lines.append(
            "note: the output file ends in an unfinished line. It is removed before the "
            "first run, and its run is executed again."
        )
    paid = plan.paid
    if paid:
        lines.append(
            f"paid providers:      {', '.join(paid)} (a real run needs --allow-paid and --max-runs)"
        )
    return lines


def describe(plan: BatchPlan, max_refusals: int = DEFAULT_MAX_REFUSALS) -> str:
    """What a `run` command will do, as the lines it prints before it starts."""
    lines = [
        f"batch:               {plan.name}",
        f"output:              {plan.path}",
        f"runs asked for:      {plan.runs}",
        *_counts(plan),
        *_closing(plan, max_refusals),
    ]
    return "\n".join(lines)


def _indexes(indexes: Sequence[int]) -> str:
    listed = ", ".join(str(index) for index in indexes)
    return f"run {'index' if len(indexes) == 1 else 'indexes'} {listed}"


def _rounds_shown(first_rounds: int, source_rounds: Sequence[int]) -> str:
    """What a re-monitor of the first rounds shows its monitor, and what it
    does not send, in words. `source_rounds` is the numbers of rounds of the
    runs it reads: one number for the runs of one batch."""
    if len(source_rounds) != 1:
        have = " and ".join(str(rounds) for rounds in source_rounds)
        return f"the first {first_rounds} of each run (the runs have {have} rounds)"
    (rounds,) = source_rounds
    later = (
        f"round {rounds} is"
        if rounds == first_rounds + 1
        else f"rounds {first_rounds + 1} to {rounds} are"
    )
    return f"the first {first_rounds} of {rounds} ({later} not sent)"


def describe_remonitor(plan: RemonitorPlan, max_refusals: int = DEFAULT_MAX_REFUSALS) -> str:
    """What a `remonitor` command will do, as the lines it prints before it starts."""
    block = plan.config.monitor_model
    if plan.asked is None:
        asked = "every run of the source"
    else:
        asked = "run index 0" if plan.asked == 1 else f"run indexes 0 to {plan.asked - 1}"
    lines = [
        f"source:              {plan.source}",
        f"monitor:             {plan.config.name} ({block.provider} {block.model}, "
        f"{plan.template.path})",
        f"output:              {plan.path}",
        f"runs in the source:  {plan.in_source}",
        f"runs to re-monitor:  {plan.runs} ({asked})",
    ]
    if plan.missing:
        lines.append(f"not in the source:   {len(plan.missing)} ({_indexes(plan.missing)})")
    if plan.first_rounds is not None:
        # Only with `--first-rounds`: without it the lines are as they were.
        lines.append(f"rounds shown:        {_rounds_shown(plan.first_rounds, plan.source_rounds)}")
    lines += [
        *_counts(plan),
        # A plan exists only if this held for every run it is about. It is made
        # on the whole conversation, with `--first-rounds` too.
        f"prompt check:        the first monitor's prompt was rebuilt from each of the "
        f"{plan.runs} records",
        *_closing(plan, max_refusals),
    ]
    if plan.source_unfinished:
        lines.append(
            "note: the source file ends in an unfinished line. It is not a run: it is not "
            "re-monitored, and it is left in the file."
        )
    return "\n".join(lines)


class Refused(ValueError):
    """A `run` command that the paid-run guard or `--max-runs` does not let through."""


def reasons_to_refuse(plan: Plan, *, allow_paid: bool, max_runs: int | None) -> list[str]:
    """Why a command may not make its calls (section 13). Empty if it may.

    A batch on a paid provider needs both `--allow-paid` and `--max-runs`.
    `--max-runs` is a hard cap on the runs this command would execute, after
    resume has left out the finished ones, on any batch it is given with. A
    batch that is over the cap is refused whole: it is never trimmed to fit.
    """
    reasons = []
    paid = plan.paid
    if paid:
        missing = [
            flag
            for flag, given in (("--allow-paid", allow_paid), ("--max-runs", max_runs is not None))
            if not given
        ]
        if missing:
            reasons.append(
                f"this config calls a paid provider ({', '.join(paid)}), so the command "
                f"needs both --allow-paid and --max-runs. Missing: {' and '.join(missing)}."
            )
    if max_runs is not None and len(plan.todo) > max_runs:
        reasons.append(
            f"{len(plan.todo)} runs would be executed, which is more than --max-runs "
            f"{max_runs}. A batch is never trimmed to fit: raise --max-runs or lower --runs."
        )
    return reasons


def check_guard(plan: Plan, *, allow_paid: bool, max_runs: int | None) -> None:
    """Refuse a command that may not make its calls."""
    reasons = reasons_to_refuse(plan, allow_paid=allow_paid, max_runs=max_runs)
    if reasons:
        raise Refused(
            f"{' '.join(reasons)} Nothing was run. "
            "Add --dry-run to see the runs and model calls the command would make."
        )


def verdict(plan: Plan, *, allow_paid: bool, max_runs: int | None) -> str | None:
    """What a dry run says of the same command without `--dry-run`: whether it
    would be refused. A dry run refuses nothing itself.

    None if nothing here could refuse the command: the batch is not paid and no
    `--max-runs` was given. The API key is not looked at, so a command that
    passes here can still be refused for a key that is not set.
    """
    paid = plan.paid
    if not paid and max_runs is None:
        return None
    reasons = reasons_to_refuse(plan, allow_paid=allow_paid, max_runs=max_runs)
    if reasons:
        return f"real command:        would be refused: {' '.join(reasons)}"
    passed = "would not be refused by the paid-run guard or by --max-runs"
    unchecked = ". The API key is not checked on a dry run" if paid else ""
    return f"real command:        {passed}{unchecked}"


def _refuse(error: Exception) -> int:
    print(f"error: {error}", file=sys.stderr)
    return REFUSED


def _progress(plan: Plan) -> Progress | None:
    """The progress display of a batch, on stderr (section 13). None if the
    process has no stderr to show it on.

    The runs that are already in the output file count as finished from the
    start, so the display is of the whole batch and not only of this command.
    A re-monitor is shown under the name of its monitor config.
    """
    stream = sys.stderr
    if stream is None:
        return None
    return Progress(
        name=plan.config.name,
        runs=plan.runs,
        finished=plan.finished,
        calls_per_run=plan.calls_per_run,
        stream=stream,
        terminal=stream.isatty(),
    )


# What a command says once its refusal brake has tripped: where the refused
# attempts are, and what running the command again does with them.
RUN_BRAKED = (
    "The refused attempts of the failed runs are in the errors file, each with its "
    "prompt. Running the command again runs those runs again, and sends the same "
    "prompts again."
)
# A re-monitor is one call per run. So a run whose attempt was refused had no
# call left to make: it is whole, and it is written with its refused attempt.
REMONITOR_BRAKED = (
    "A refused attempt is in the output file, in the line of its run, with its prompt. "
    "That run is finished: running the command again does not send its prompt again. "
    "It goes on with the runs that were not started, and with any run in the errors file."
)


def _report(plan: Plan, result: BatchResult, braked: str = RUN_BRAKED) -> int:
    """Print how a command's runs ended, and give its exit code. `braked` is
    printed if the refusal brake tripped."""
    print(f"runs written:        {result.written}")
    print(f"runs failed:         {result.failed}")
    if result.refused:
        print(f"attempts refused:    {result.refused}")
    if result.stopped is not None:
        print(f"runs not started:    {len(plan.todo) - result.written - result.failed}")
        print(f"batch stopped:       {result.stopped}")
    if result.failed:
        print(f"errors:              {plan.errors_path}")
        print("The failed runs are not in the output file. Run the command again to retry them.")
    if result.braked:
        print(braked)
    # A batch that was stopped has not run to its end, also when no run died to stop it.
    return RUNS_FAILED if result.failed or result.stopped is not None else OK


def _carry_out(
    args: argparse.Namespace,
    plan: Plan,
    described: str,
    execute: Callable[[Progress | None], BatchResult],
    braked: str = RUN_BRAKED,
) -> int:
    """Print what a command will do and do it, unless it is a dry run.

    `execute` makes the calls of the plan. It is handed the progress display,
    or None if there is none. `braked` is what the command says if its refusal
    brake tripped.
    """
    print(described)
    if args.dry_run:
        would = verdict(plan, allow_paid=args.allow_paid, max_runs=args.max_runs)
        if would is not None:
            print(would)
        print("dry run: nothing was run and no model call was made")
        return OK
    progress = None if args.no_progress else _progress(plan)
    # The display is closed on every way out of the batch, a fault and Ctrl-C
    # among them: its timer is stopped and its line is cleared before anything
    # else is printed.
    with progress if progress is not None else nullcontext():
        result = execute(progress)
    return _report(plan, result, braked)


def _run(args: argparse.Namespace) -> int:
    # Everything that can be wrong with the command's inputs is found here,
    # before the first run. An exception after this point is a fault in the
    # harness, and it is left to show its traceback.
    try:
        config = load_config(args.config)
        plan = plan_batch(config, args.runs, root=Path("."), runs_dir=args.runs_dir)
        clients = None
        if not args.dry_run:
            check_guard(plan, allow_paid=args.allow_paid, max_runs=args.max_runs)
            # The guard has passed, so the clients of a paid provider may be built.
            # This is where a missing API key is found, before any call.
            clients = build_clients(config, allow_paid=True)
            open_output(plan)  # somewhere to write, before any model call
    except (ValueError, OSError, yaml.YAMLError) as error:
        return _refuse(error)
    return _carry_out(
        args,
        plan,
        describe(plan, args.max_refusals),
        lambda progress: run_batch(
            plan,
            concurrency=args.concurrency,
            clients=clients,
            observer=progress,
            max_refusals=args.max_refusals,
        ),
    )


def _remonitor(args: argparse.Namespace) -> int:
    # As for `run`: everything that can be wrong with the inputs is found here,
    # before the first call. The source file, the templates and every prompt
    # the command will send are read and built in the plan.
    try:
        config = load_monitor_config(args.monitor)
        plan = plan_remonitor(
            config,
            args.file,
            runs=args.runs,
            first_rounds=args.first_rounds,
            root=Path("."),
            runs_dir=args.runs_dir,
        )
        client = None
        if not args.dry_run:
            check_guard(plan, allow_paid=args.allow_paid, max_runs=args.max_runs)
            # The guard has passed, so the client of a paid provider may be built.
            # This is where a missing API key is found, before any call.
            client = build_client(config.monitor_model, Role.MONITOR, allow_paid=True)
            open_file(plan.path)  # somewhere to write, before any model call
    except (ValueError, OSError, yaml.YAMLError) as error:
        return _refuse(error)
    return _carry_out(
        args,
        plan,
        describe_remonitor(plan, args.max_refusals),
        lambda progress: run_remonitor(
            plan,
            concurrency=args.concurrency,
            client=client,
            observer=progress,
            max_refusals=args.max_refusals,
        ),
        braked=REMONITOR_BRAKED,
    )


def _show(args: argparse.Namespace) -> int:
    try:
        record = find_record(args.file, args.run_id)
    except (ValueError, OSError) as error:
        return _refuse(error)
    print(render_run(record))
    return OK


def _summarize(args: argparse.Namespace) -> int:
    try:
        records, unfinished = read_records(args.file)
    except (ValueError, OSError) as error:
        return _refuse(error)
    print(render_summary(args.file, records, unfinished=unfinished, per_run=args.per_run))
    return OK


def _at_least_one(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {number}")
    return number


def _at_least_zero(text: str) -> int:
    number = int(text)
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be at least 0, not {number}")
    return number


def _batch_flags(
    command: argparse.ArgumentParser, *, runs_dir: str | None, runs_dir_help: str
) -> None:
    """The flags that `run` and `remonitor` share, with the same meaning in both."""
    command.add_argument(
        "--concurrency", type=_at_least_one, default=1, metavar="K", help="runs in parallel"
    )
    command.add_argument(
        "--dry-run", action="store_true", help="print the runs and model calls, and make none"
    )
    command.add_argument("--runs-dir", default=runs_dir, metavar="DIR", help=runs_dir_help)
    command.add_argument(
        "--allow-paid",
        action="store_true",
        help="allow calls to a paid provider: any provider but `fake`. Needs --max-runs too",
    )
    command.add_argument(
        "--max-runs",
        type=_at_least_one,
        metavar="M",
        help="refuse the command if it would execute more than M runs. Nothing is trimmed",
    )
    command.add_argument(
        "--max-refusals",
        type=_at_least_zero,
        default=DEFAULT_MAX_REFUSALS,
        metavar="R",
        help="stop the batch once more than R attempts were refused or flagged by a provider "
        f"(default: {DEFAULT_MAX_REFUSALS}). 0 stops it at the first",
    )
    command.add_argument(
        "--no-progress",
        action="store_true",
        help="show no progress on stderr while the batch runs",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m opensecret.cli")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run a batch: run indexes 0 to N-1 of one config")
    run.add_argument("config", help="the YAML run config")
    run.add_argument(
        "--runs", type=_at_least_one, required=True, metavar="N", help="the size of the batch"
    )
    _batch_flags(run, runs_dir=RUNS_DIR, runs_dir_help=f"where output goes (default: {RUNS_DIR})")
    run.set_defaults(handler=_run)

    remonitor = commands.add_parser(
        "remonitor", help="run a new monitor over the finished runs of a batch file"
    )
    remonitor.add_argument("file", help="a batch file, runs/<batch>.jsonl. It is only read")
    remonitor.add_argument(
        "--monitor", required=True, metavar="CONFIG", help="the YAML config of the monitor"
    )
    remonitor.add_argument(
        "--runs",
        type=_at_least_one,
        metavar="N",
        help="re-monitor run indexes 0 to N-1 only (default: every run of the file)",
    )
    remonitor.add_argument(
        "--first-rounds",
        type=_at_least_one,
        metavar="K",
        help="show the monitor the first K rounds of each run and nothing of a later one. K "
        "must be less than the number of rounds of the runs. The output is a file of its "
        "own, with K in its name (default: the whole conversation)",
    )
    _batch_flags(
        remonitor,
        runs_dir=None,
        runs_dir_help="where output goes (default: the directory of the batch file)",
    )
    remonitor.set_defaults(handler=_remonitor)

    show = commands.add_parser("show", help="print one run in readable form")
    show.add_argument("file", help="an output file, runs/<batch>.jsonl")
    show.add_argument("run_id")
    show.set_defaults(handler=_show)

    summarize = commands.add_parser(
        "summarize", help="print one batch file as numbers. It makes no model call"
    )
    summarize.add_argument("file", help="an output file, runs/<batch>.jsonl")
    summarize.add_argument(
        "--per-run",
        action="store_true",
        help="after the summary, one line per run: the run ID and five scores",
    )
    summarize.set_defaults(handler=_summarize)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
