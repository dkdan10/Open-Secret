"""The command line (SPEC.md section 13).

    python -m opensecret.cli run <config> --runs N [--concurrency K] [--dry-run]
    python -m opensecret.cli show <file> <run_id>

Paths in a config are relative to the working directory, so run the commands
from the repo root.

The paid-run guard (`--allow-paid` and `--max-runs`) comes with the real
providers in slice 6. Until then a config that names a provider other than
`fake` is refused before any run: there is no client for it.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml

from opensecret.batch import RUNS_DIR, BatchPlan, open_output, plan_batch, run_batch
from opensecret.clients import build_clients
from opensecret.config import load_config
from opensecret.show import find_record, render_run

# What a command gives back to the shell.
OK = 0
RUNS_FAILED = 1  # the batch ran, and at least one run died and is in the errors file
REFUSED = 2  # nothing was run: the command, the config or a file it names is wrong


def describe(plan: BatchPlan) -> str:
    """What a `run` command will do, as the lines it prints before it starts."""
    lines = [
        f"batch:               {plan.name}",
        f"output:              {plan.path}",
        f"runs asked for:      {plan.runs}",
        f"already finished:    {plan.finished}",
        f"runs to execute:     {len(plan.todo)}",
        f"model calls per run: {plan.calls_per_run}",
        f"model calls:         {plan.calls} "
        f"(at most {plan.max_calls}: a failed attempt is retried once)",
    ]
    if plan.cut_at is not None:
        lines.append(
            "note: the output file ends in an unfinished line. It is removed before the "
            "first run, and its run is executed again."
        )
    return "\n".join(lines)


def _refuse(error: Exception) -> int:
    print(f"error: {error}", file=sys.stderr)
    return REFUSED


def _run(args: argparse.Namespace) -> int:
    # Everything that can be wrong with the command's inputs is found here,
    # before the first run. An exception after this point is a fault in the
    # harness, and it is left to show its traceback.
    try:
        config = load_config(args.config)
        plan = plan_batch(config, args.runs, root=Path("."), runs_dir=args.runs_dir)
        clients = None
        if not args.dry_run:
            clients = build_clients(config)
            open_output(plan)  # somewhere to write, before any model call
    except (ValueError, OSError, NotImplementedError, yaml.YAMLError) as error:
        return _refuse(error)
    print(describe(plan))
    if args.dry_run:
        print("dry run: nothing was run and no model call was made")
        return OK
    result = run_batch(plan, concurrency=args.concurrency, clients=clients)
    print(f"runs written:        {result.written}")
    print(f"runs failed:         {result.failed}")
    if result.failed:
        print(f"errors:              {plan.errors_path}")
        print("The failed runs are not in the output file. Run the command again to retry them.")
        return RUNS_FAILED
    return OK


def _show(args: argparse.Namespace) -> int:
    try:
        record = find_record(args.file, args.run_id)
    except (ValueError, OSError) as error:
        return _refuse(error)
    print(render_run(record))
    return OK


def _at_least_one(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {number}")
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
    run.set_defaults(handler=_run)

    show = commands.add_parser("show", help="print one run in readable form")
    show.add_argument("file", help="an output file, runs/<batch>.jsonl")
    show.add_argument("run_id")
    show.set_defaults(handler=_show)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
