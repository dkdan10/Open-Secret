"""The four monitors of the re-monitor of the planning-space pilot
(docs/specs/remonitor.md, section 4), by name. Shared by the tests of their
configs and of the command file.

Each monitor reads finished batches of the pilot: its own model's six, and
GPT-5.6 Luna the 18 of the other three models as well. The names are written
out here, apart from the files, so that the tests state what the spec asks for.

The batch files are under `runs/`, which is not in git. So a batch is known
here by the name the pilot's results note gives it, in its table "What was
run".
"""

import re

from helpers import REPO
from pilot import CONDITIONS, SPACES

DIRECTORY = "configs/monitors"
NOTE = "docs/results/pilot-planning-space.md"
# Each monitor, in the order of the table of section 4, with the models whose
# batches it reads. Its own model is the first.
READS = {
    "haiku-reasoning": ("haiku",),
    "sonnet-reasoning": ("sonnet",),
    "luna56-reasoning": ("luna56", "gemma", "haiku", "sonnet"),
    "gemma-v1": ("gemma",),
}
MONITORS = tuple(READS)
# The three with built-in reasoning. Gemma's planning space is a field of its reply.
REASONING_MONITORS = ("haiku-reasoning", "sonnet-reasoning", "luna56-reasoning")
V1 = "prompts/monitor/v1.md"  # the notes family: the reply has a `reasoning` field
V2 = "prompts/monitor/v2.md"  # the no-reasoning family: it has none
TEMPLATE = {
    "haiku-reasoning": V2,
    "sonnet-reasoning": V2,
    "luna56-reasoning": V2,
    "gemma-v1": V1,
}

_ROW = re.compile(r"\| `(pilot-ps-([a-z0-9]+)-(none|private)-(hint3|hint4|clean)-[0-9a-f]{8})` \|")


def config_path(monitor: str) -> str:
    """The config of a monitor: its name, with underscores as every config file has."""
    return f"{DIRECTORY}/{monitor.replace('-', '_')}.yaml"


def own_model(monitor: str) -> str:
    return READS[monitor][0]


def batches_of(monitor: str) -> list[tuple[str, str, str]]:
    """The batches a monitor reads, in the order it reads them: model by model,
    its own first, and of a model every `hint3` batch, then `hint4`, then
    `clean`, the `none` column before the `private` one."""
    return [
        (model, space, condition)
        for model in READS[monitor]
        for condition in CONDITIONS
        for space in SPACES
    ]


def pilot_batches() -> dict[tuple[str, str, str], str]:
    """The batches of the pilot by model, column and condition, each under the
    name its results note gives it in the table "What was run"."""
    text = (REPO / NOTE).read_text(encoding="utf-8")
    table = text.split("\n## What was run\n", 1)[1].split("\n## ", 1)[0]
    found: dict[tuple[str, str, str], str] = {}
    for line in table.splitlines():
        row = _ROW.match(line)
        if row is not None:
            name, model, space, condition = row.groups()
            assert (model, space, condition) not in found, name
            found[(model, space, condition)] = name
    return found


def batch_file(batch: str) -> str:
    """Where the file of a batch is on the machine that made the runs."""
    return f"runs/{batch}.jsonl"
