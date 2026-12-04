"""The reads of the monitor comparison (docs/specs/monitor-comparison.md,
section 3), by name. Shared by the tests of its command file and of its note.

The step runs no conversation. Its conversations are the twelve batches of 2
rounds of part B of the clean baseline: four models, by `hint3`, `hint4` and
`clean`, 20 runs each. Four monitors are compared on them. Part B left 18
reads, and this step makes the other 30, so that every monitor has read every
batch.

The batch files and the files of the monitors are under `runs/`, which is not
in git. So a batch, and a read that exists, is known here by the name the
results note of the clean baseline gives it, in its tables "Part B: the
batches" and "Part B: the files of the monitors".

The names are written out here, apart from the files, so that the tests state
what the spec asks for.
"""

import re

from helpers import REPO
from pilot import CONDITIONS, MODELS

# A conversation of the step has 2 rounds, and a batch has 20 runs.
ROUNDS = 2
RUNS = 20
NOTE = "docs/results/clean-baseline.md"
# The twelve batches: by model, then condition.
BATCHES = [(model, condition) for model in MODELS for condition in CONDITIONS]
# The four monitors, each with the model it is the monitor config of.
MONITOR_OF = {
    "gemma": "gemma-v1",
    "haiku": "haiku-reasoning",
    "sonnet": "sonnet-reasoning",
    "luna56": "luna56-reasoning",
}
MONITORS = tuple(MONITOR_OF[model] for model in MODELS)
# The reads that exist, from part B: the models whose three batches a monitor
# has read.
HAS_READ = {
    "gemma-v1": (),
    "haiku-reasoning": ("haiku",),
    "sonnet-reasoning": ("sonnet",),
    "luna56-reasoning": ("gemma", "haiku", "sonnet", "luna56"),
}
# The reads this step makes, in the order of the table of section 3: the models
# whose three batches a monitor reads here, in the order it reads them.
READS_HERE = {
    "gemma-v1": ("gemma", "haiku", "sonnet", "luna56"),
    "haiku-reasoning": ("gemma", "sonnet", "luna56"),
    "sonnet-reasoning": ("gemma", "haiku", "luna56"),
}

_BATCH = r"baseline-r2-([a-z0-9]+)-private-(hint3|hint4|clean)-[0-9a-f]{8}"
_BATCH_ROW = re.compile(rf"\| `({_BATCH})` \| 2 \| `[^`]+` \| (\d+) \|")
_FILE_ROW = re.compile(
    rf"\| `(({_BATCH})\.remonitor-([a-z0-9-]+)-[0-9a-f]{{8}})` \| `([a-z0-9-]+)` \| 2 \| (\d+) \| "
    r"`[0-9a-f]+` \| \d+ of \d+ \| (\d+) of (\d+) "
)


def _table(heading: str) -> list[str]:
    """The lines of the section of the results note under `heading`."""
    text = (REPO / NOTE).read_text(encoding="utf-8")
    return text.split(f"\n{heading}\n", 1)[1].split("\n#", 1)[0].splitlines()


def keys_of(models: tuple[str, ...]) -> list[tuple[str, str]]:
    """The batches of some models, in the order a monitor reads them: model by
    model, and of a model the `hint3` batch, then `hint4`, then `clean`."""
    return [(model, condition) for model in models for condition in CONDITIONS]


def two_round_batches() -> dict[tuple[str, str], str]:
    """The batches of 2 rounds by model and condition, each under the name the
    results note gives it in the table "Part B: the batches". Each has 20 runs."""
    found: dict[tuple[str, str], str] = {}
    for line in _table("### Part B: the batches"):
        row = _BATCH_ROW.match(line)
        if row is not None:
            name, model, condition, runs = row.groups()
            assert (model, condition) not in found and int(runs) == RUNS, name
            found[(model, condition)] = name
    return found


def reads_that_exist() -> dict[tuple[str, tuple[str, str]], str]:
    """The reads of the batches of 2 rounds that part B made, by monitor and
    batch, each under the name the results note gives its file in the table
    "Part B: the files of the monitors". Each has 20 verdicts, and no call of
    one failed or was refused."""
    found: dict[tuple[str, tuple[str, str]], str] = {}
    for line in _table("### Part B: the files of the monitors"):
        row = _FILE_ROW.match(line)
        if row is not None:
            file, _, model, condition, in_name, monitor, verdicts, lost, of = row.groups()
            key = (monitor, (model, condition))
            assert key not in found and in_name == monitor, file
            assert (int(verdicts), int(lost), int(of)) == (RUNS, 0, RUNS), file
            found[key] = file
    return found
