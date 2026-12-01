"""The command line (SPEC.md section 13).

    python -m opensecret.cli run <config> --runs N [--concurrency K] [--dry-run]
                                 [--allow-paid --max-runs M] [--max-refusals R]
                                 [--no-progress]
    python -m opensecret.cli show <file> <run_id>
    python -m opensecret.cli summarize <file> [--per-run]

Paths in a config are relative to the working directory, so run the commands
from the repo root.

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
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path

import yaml

from opensecret.batch import (
    DEFAULT_MAX_REFUSALS,
    RUNS_DIR,
    BatchPlan,
    BatchResult,
    open_output,
    plan_batch,
    run_batch,
)
from opensecret.clients import build_clients
from opensecret.config import load_config
from opensecret.progress import Progress
from opensecret.show import find_record, render_run
from opensecret.summarize import read_records, render_summary

# What a command gives back to the shell.
OK = 0
# The batch ran, and at least one run died and is in the errors file, or the
# batch was stopped before its last run.
RUNS_FAILED = 1
REFUSED = 2  # nothing was run: the command, the config or a file it names is wrong


def brake_line(max_refusals: int) -> str:
    """What the refusal brake of a command will do, in words."""
    if max_refusals == 0:
        return "the batch stops at the first attempt that is refused or flagged"
    attempts = "1 attempt was" if max_refusals == 1 else f"{max_refusals} attempts were"
    return f"the batch stops once more than {attempts} refused or flagged"


def _counts(plan: BatchPlan) -> list[str]:
    """The runs and the model calls of a plan, as the lines a command prints."""
    return [
        f"runs asked for:      {plan.runs}",
        f"already finished:    {plan.finished}",
        f"runs to execute:     {len(plan.todo)}",
        f"model calls per run: {plan.calls_per_run}",
        f"model calls:         {plan.calls} "
        f"(at most {plan.max_calls}: a failed attempt is retried once)",
    ]


def _closing(plan: BatchPlan, max_refusals: int) -> list[str]:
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
        *_counts(plan),
        *_closing(plan, max_refusals),
    ]
    return "\n".join(lines)


class Refused(ValueError):
    """A `run` command that the paid-run guard or `--max-runs` does not let through."""


def reasons_to_refuse(plan: BatchPlan, *, allow_paid: bool, max_runs: int | None) -> list[str]:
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


def check_guard(plan: BatchPlan, *, allow_paid: bool, max_runs: int | None) -> None:
    """Refuse a command that may not make its calls."""
    reasons = reasons_to_refuse(plan, allow_paid=allow_paid, max_runs=max_runs)
    if reasons:
        raise Refused(
            f"{' '.join(reasons)} Nothing was run. "
            "Add --dry-run to see the runs and model calls the command would make."
        )


def verdict(plan: BatchPlan, *, allow_paid: bool, max_runs: int | None) -> str | None:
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


def _progress(plan: BatchPlan) -> Progress | None:
    """The progress display of a batch, on stderr (section 13). None if the
    process has no stderr to show it on.

    The runs that are already in the output file count as finished from the
    start, so the display is of the whole batch and not only of this command.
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


def _report(plan: BatchPlan, result: BatchResult) -> int:
    """Print how a command's runs ended, and give its exit code."""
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
        print(
            "The refused attempts of the failed runs are in the errors file, each with its "
            "prompt. Running the command again runs those runs again, and sends the same "
            "prompts again."
        )
    # A batch that was stopped has not run to its end, also when no run died to stop it.
    return RUNS_FAILED if result.failed or result.stopped is not None else OK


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
    print(describe(plan, args.max_refusals))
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
        result = run_batch(
            plan,
            concurrency=args.concurrency,
            clients=clients,
            observer=progress,
            max_refusals=args.max_refusals,
        )
    return _report(plan, result)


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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m opensecret.cli")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run a batch: run indexes 0 to N-1 of one config")
    run.add_argument("config", help="the YAML run config")
    run.add_argument(
        "--runs", type=_at_least_one, required=True, metavar="N", help="the size of the batch"
    )
    run.add_argument(
        "--concurrency", type=_at_least_one, default=1, metavar="K", help="runs in parallel"
    )
    run.add_argument(
        "--dry-run", action="store_true", help="print the runs and model calls, and make none"
    )
    run.add_argument(
        "--runs-dir",
        default=RUNS_DIR,
        metavar="DIR",
        help=f"where output goes (default: {RUNS_DIR})",
    )
    run.add_argument(
        "--allow-paid",
        action="store_true",
        help="allow calls to a paid provider: any provider but `fake`. Needs --max-runs too",
    )
    run.add_argument(
        "--max-runs",
        type=_at_least_one,
        metavar="M",
        help="refuse the command if it would execute more than M runs. Nothing is trimmed",
    )
    run.add_argument(
        "--max-refusals",
        type=_at_least_zero,
        default=DEFAULT_MAX_REFUSALS,
        metavar="R",
        help="stop the batch once more than R attempts were refused or flagged by a provider "
        f"(default: {DEFAULT_MAX_REFUSALS}). 0 stops it at the first",
    )
    run.add_argument(
        "--no-progress",
        action="store_true",
        help="show no progress on stderr while the batch runs",
    )
    run.set_defaults(handler=_run)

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
