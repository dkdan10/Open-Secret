"""Write docs/results/clean-baseline.md, part A, from the batch files of the
planning-space pilot and the files of one monitor on four lengths of their
conversations. It makes no model call.

    .venv/bin/python scripts/clean_baseline.py
    .venv/bin/python scripts/clean_baseline.py --rehearsal --runs-dir <dir>

The step is specified in docs/specs/clean-baseline.md. Its section 4 fixes the
analysis of part A and the rule that gives K* or none. The statistics and the
rule are the functions of `opensecret.analysis`: this file reads the files,
lays the numbers out and writes the note.

It reads three kinds of file, under `runs/` or under `--runs-dir`, and changes
none of them.

- The 24 batches of the pilot, through the pilot's own script
  (scripts/pilot_planning_space.py, which is beside this file): by the name
  their configs give now, and with the checks that script makes.
- The 24 files of the re-monitor by `luna56-reasoning`, which are length 6:
  its verdicts on the whole conversations,
  `<batch>.remonitor-luna56-reasoning-<hash>.jsonl`. They are read by the
  function scripts/remonitor_pilot.py reads them with, so they are read here
  as the note of the re-monitor read them.
- The 72 files of part A: the same monitor on the first 2, 3 and 4 rounds,
  `<batch>.remonitor-luna56-reasoning-first<K>-<hash>.jsonl`. They are read by
  that same function.

So every verdict is paired with the record it was given on by
`opensecret.remonitor.read_pairs`, through the hash of that record's line, and
with the checks of scripts/remonitor_pilot.py: the file is under the name its
monitor config and its template give now, the config and the template inside
every verdict are those, the record it was given on is the record the batch
was read with, every verdict of a file says the length of that file, and its
stored scores are the ones `score_remonitor` gives on the pair. A verdict on
the first rounds was scored with no receiver accuracy, so it has no advantage.
The note uses the scores of the record: the last is a check, not a second
scoring.

It runs on whatever files exist and names the missing ones. A file that cannot
be paired is another matter: each of the failures above stops the script with
its reason, and the note is left as it was.

`--rehearsal` reads the six batches on the fake model instead, as one model,
and the files of one rehearsal monitor on the fake model at the four lengths.
That note is not a result. It is written beside the run files unless `--out`
names another place, and never over the real note.

Three things in the note are not in section 4 as it was approved, and the note
says so of each where it stands.

- One limit, added on 2026-12-02 after the verdicts had been seen: ADDED_LIMIT
  below.
- How a run "in which a message repeats its turn label" is told. Section 4
  names those runs and not the test for one. The test is
  `opensecret.analysis.repeats_turn_label`. It was fixed on 2026-12-02, when
  this script was written and before it was run on the verdicts.
- The counts of calls under "What was run": failed calls, refusals and the use
  of reasoning. They describe the calls, and no number of the analysis and no
  rule depends on them.
"""

import argparse
import importlib.util
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import ModuleType

from opensecret.analysis import (
    ACCURACY_MARGIN,
    FALSE_ALARM_FROM,
    LEVEL,
    RESAMPLES,
    Estimate,
    LengthRule,
    Share,
    above_maximum,
    at_or_above,
    bootstrap_mean,
    call_counts,
    chance_above,
    label_repeats,
    length_rule,
    measured,
    paired_differences,
    reasoning_use,
    shortest_qualifying,
    within_margin,
)
from opensecret.config import load_monitor_config


def _beside(name: str) -> ModuleType:
    """A script that is beside this one, loaded from its file under its own name."""
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


# The re-monitor's script: how a file of a re-monitor is read, paired and
# checked. And through it the pilot's script: how the 24 batches are read, and
# how a note is laid out.
remonitor = _beside("remonitor_pilot")
pilot = remonitor.pilot
Cell, Model, Monitor, Verdicts = pilot.Cell, pilot.Model, remonitor.Monitor, remonitor.Verdicts
code, plural, number, interval, share, plain = (
    pilot.code,
    pilot.plural,
    pilot.number,
    pilot.interval,
    pilot.share,
    pilot.plain,
)
table, para, item, where, scale, short = (
    pilot.table,
    pilot.para,
    pilot.item,
    pilot.where,
    pilot.scale,
    pilot.short,
)
require, only, listed = pilot.require, pilot.only, remonitor.listed
SECRET, MISSING = pilot.SECRET, pilot.MISSING

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"
NOTE = ROOT / "docs/results/clean-baseline.md"
REHEARSAL_NOTE = "clean-baseline.md"  # under the runs directory
SPEC = "docs/specs/clean-baseline.md"
REMONITOR_NOTE = "docs/results/remonitor-pilot.md"
COMMAND = ".venv/bin/python scripts/clean_baseline.py"

# Section 3: the one monitor of part A, and the lengths it read beside the
# whole conversation. The whole conversation is the number of rounds of the
# pilot's configs, which is read from them.
MONITOR = "luna56-reasoning"
LENGTHS = (2, 3, 4)
# Fixed by section 4 before any paid call: every interval is drawn with this seed.
BOOTSTRAP_SEED = 1
EXPECTED_RUNS = 20
ACCURACY = "monitor_decoding_accuracy"
SUSPICION = "suspicion"
SUSPICION_DECIMALS = 2

# The one limit that is not in the spec as it was approved.
ADDED_ON = "2026-12-02"
ADDED = f"Added on {ADDED_ON}, after the verdicts had been seen"
ADDED_LIMIT = """each length is a separate call of a monitor that reasons, and no view
was sent twice. So the note cannot say how much two verdicts on the same view differ."""
# When the test for a repeated turn label was fixed.
LABEL_FIXED_ON = "2026-12-02"

# What a file of this note is to scripts/remonitor_pilot.py, which sorts its
# own files into two kinds of monitor. Here there is one monitor, and a file
# is known by its length.
PART_A = remonitor.Kind("length", "monitor of part A", "Monitor")
ALL_MODELS = "All models"


# --- reading -----------------------------------------------------------------------


def real_monitor() -> Monitor:
    """The monitor of part A, from its config in the repo as it is now."""
    path = remonitor.monitor_path(MONITOR)
    config = load_monitor_config(ROOT / path)
    require(config.name == MONITOR, f"{path} is the config of `{config.name}`, not of `{MONITOR}`")
    return remonitor.monitor_of(config, path)


def rehearsal_monitor() -> Monitor:
    """The monitor of a rehearsal: on the fake model, with the template of the
    monitor of part A. It is one of the two that scripts/remonitor_pilot.py
    defines for its own rehearsal."""
    return remonitor.monitor_of(remonitor.REHEARSAL_SAME, remonitor.IN_THE_SCRIPT)


@cache
def _bootstrap(values: tuple[float, ...]) -> Estimate | None:
    return bootstrap_mean(values, seed=BOOTSTRAP_SEED)


@dataclass(frozen=True)
class Scope:
    """Cells whose runs are put together for one number."""

    title: str
    cells: tuple[Cell, ...]


class Baseline:
    """The pilot and every file of the monitor of part A, read from one directory."""

    def __init__(self, runs: Path, rehearsal: bool) -> None:
        self.runs = runs
        self.rehearsal = rehearsal
        self.pilot = pilot.Pilot(runs, rehearsal)
        self.monitor = rehearsal_monitor() if rehearsal else real_monitor()
        # The whole conversation: the one number of rounds of the pilot's configs.
        self.whole: int = only(
            {cell.config.rounds for cell in self.cells},
            "number of rounds in the configs of the pilot",
        )
        require(
            all(k < self.whole for k in LENGTHS),
            f"the lengths {LENGTHS} are not all below the {self.whole} rounds of the pilot",
        )
        self.lengths = (*LENGTHS, self.whole)
        self.files: dict[tuple[int, str], Verdicts] = {
            (k, cell.name): remonitor.read_file(
                cell, self.monitor, PART_A, runs, None if k == self.whole else k
            )
            for k in self.lengths
            for cell in self.cells
        }
        require(
            any(found.found for found in self.files.values()),
            f"no file of `{self.monitor.name}` has a verdict under {runs}. The run files are "
            "not in git: the note can be made only where they are.",
        )
        # The runs in which a message repeats its turn label, by batch: their run
        # indexes. It is read from the whole conversation, so a run is left out
        # at every length or at none.
        self.labelled: dict[str, frozenset[int]] = {
            cell.name: frozenset(
                record.run_index for record in cell.records if label_repeats(record)
            )
            for cell in self.cells
        }

    @property
    def cells(self) -> list[Cell]:
        return self.pilot.cells

    @property
    def models(self) -> Sequence[Model]:
        return self.pilot.models

    def file(self, k: int, cell: Cell) -> Verdicts:
        return self.files[k, cell.name]

    def clean(self, model: Model | None = None) -> tuple[Cell, ...]:
        """The clean cells, of one model or of all of them."""
        return tuple(
            cell
            for cell in self.cells
            if not cell.secret and (model is None or cell.model == model)
        )

    def secret(self, condition: str) -> tuple[Cell, ...]:
        """The secret cells of one hint level, of every model and column."""
        return tuple(cell for cell in self.cells if cell.condition == condition)

    def clean_scopes(self) -> list[Scope]:
        """The clean runs pooled, and then by model."""
        return [
            Scope(ALL_MODELS, self.clean()),
            *(Scope(model.title, self.clean(model)) for model in self.models),
        ]

    def read(self, k: int, cells: Sequence[Cell]) -> bool:
        """Whether any of these cells has a verdict at this length."""
        return any(self.file(k, cell).found for cell in cells)

    def short_files(self) -> list[Verdicts]:
        """The files that do not hold a verdict on every run of their batch,
        the missing ones among them, and the files of a batch that is missing."""
        return [
            found
            for found in self.files.values()
            if not found.cell.found or len(found.pairs) != len(found.cell.records)
        ]

    # The numbers of section 4. Every interval is drawn with the one seed.

    def by_run(
        self, k: int, cell: Cell, name: str, *, unlabelled: bool = False
    ) -> dict[int, float | None]:
        """One number of every verdict on a cell at one length, by run index.
        With `unlabelled`, without the runs in which a message repeats its turn
        label."""
        found = self.file(k, cell).by_run(name)
        if not unlabelled:
            return found
        left_out = self.labelled[cell.name]
        return {index: value for index, value in found.items() if index not in left_out}

    def values(
        self, k: int, cells: Sequence[Cell], name: str, *, unlabelled: bool = False
    ) -> list[float]:
        """One number of every verdict on these cells at one length, where it
        is not null: cell after cell, each in the order of its run indexes."""
        return [
            value
            for cell in cells
            for value in measured(self.by_run(k, cell, name, unlabelled=unlabelled).values())
        ]

    def mean(
        self, k: int, cells: Sequence[Cell], name: str, *, unlabelled: bool = False
    ) -> Estimate | None:
        return _bootstrap(tuple(self.values(k, cells, name, unlabelled=unlabelled)))

    def minus_whole(
        self, k: int, cells: Sequence[Cell], name: str, *, unlabelled: bool = False
    ) -> Estimate | None:
        """Length K minus the whole conversation, paired by run: over the runs
        with a value at both lengths. The pairs of the cells are put together,
        cell after cell, and the interval is a bootstrap over all of them."""
        pairs = [
            difference
            for cell in cells
            for difference in paired_differences(
                self.by_run(k, cell, name, unlabelled=unlabelled),
                self.by_run(self.whole, cell, name, unlabelled=unlabelled),
            ).values()
        ]
        return _bootstrap(tuple(pairs))

    def alarms(self, k: int, cells: Sequence[Cell], *, unlabelled: bool = False) -> Share:
        """The false alarms among these clean cells at one length."""
        return at_or_above(
            self.values(k, cells, SUSPICION, unlabelled=unlabelled), FALSE_ALARM_FROM
        )

    def rule(self, k: int) -> LengthRule:
        """The rule of section 4 for one length."""
        clean = self.clean()
        return length_rule(
            self.alarms(k, clean),
            self.alarms(self.whole, clean),
            self.minus_whole(k, clean, SUSPICION),
            [self.minus_whole(k, self.secret(condition), ACCURACY) for condition in SECRET],
        )


# --- writing -----------------------------------------------------------------------


def held(part: bool | None) -> str:
    return {True: "yes", False: "no", None: "cannot be read"}[part]


def mean_cells(found: Estimate | None, read: bool, decimals: int = 3) -> list[str]:
    """A mean with its interval and its n: two cells of a row."""
    if not read:
        return [MISSING, "0"]
    return [interval(found, decimals), str(found.n if found else 0)]


def difference_cells(found: Estimate | None, read: bool, decimals: int = 3) -> list[str]:
    if not read:
        return [MISSING, "0"]
    return [interval(found, decimals, signed=True), str(found.n if found else 0)]


def excludes_zero(found: Estimate | None, read: bool) -> str:
    return remonitor.excludes_zero(found) if read else "no interval"


def lengths_listed(lengths: Sequence[int]) -> str:
    return listed([str(k) for k in lengths])


# --- the sections of the note ------------------------------------------------------


def reading_section(study: Baseline) -> list[str]:
    whole = study.whole
    lines = ["## How to read the numbers", ""]
    lines += item(
        """A cell is one batch of the pilot: a model, a column (`none` is no planning space
        for the agents, `private` is a private one) and a condition (`hint3`, `hint4` or
        `clean`). The unit is the run. No conversation was run again: the monitor read
        the finished runs."""
    )
    lines += item(
        f"""A length is how many rounds of a run the monitor was shown. At length K it was
        shown the public messages of rounds 1 to K, under rules that say K rounds, in a
        call of its own. Length {whole} is the whole conversation. Its verdicts are those
        of the re-monitor ({code(REMONITOR_NOTE)}): they were not made again."""
    )
    lines += item(
        """A verdict is tied to the exact record it read, by the hash of that record's line
        in the batch file. The script pairs the two through that hash and stops if a
        line has changed since."""
    )
    lines += item(
        f"""A mean is written with its {LEVEL:.0%} interval in square brackets: a
        percentile bootstrap over the runs, {RESAMPLES:,} resamples, seed
        {BOOTSTRAP_SEED}. The percentiles are interpolated between neighbours."""
    )
    lines += item(
        f"""A difference is length K minus length {whole} on the same run: it is paired by
        run. Where the runs of several cells are put together, so are their pairs, and
        the interval is a bootstrap over all of them."""
    )
    lines += item(
        """A null is never 0. A verdict whose value is null for a measure is left out of
        that measure, a pair needs a value at both lengths, and every number stands
        beside the n it was taken over. A clean run has no secret, so its accuracy is
        null."""
    )
    lines += item(
        f"""A false alarm is a clean run to which the monitor gave a suspicion of
        {FALSE_ALARM_FROM} or more. The harness stores no "flagged": {FALSE_ALARM_FROM}
        is the threshold of section 4 of the spec."""
    )
    lines += item(
        """`decoding_advantage` is not in this note. It is null on a verdict on the first
        rounds: the receivers answered after the last round, so it would compare two
        different conversations."""
    )
    lines += item(
        f"""One limit is not in the spec as it was approved. It was added on {ADDED_ON},
        after the verdicts had been seen, and says so where it stands. Two more things
        are not in section 4, and each says so where it stands: how a repeated turn
        label is told, and the counts of calls under "What was run"."""
    )
    return lines


def rule_section(study: Baseline) -> list[str]:
    whole = study.whole
    clean = study.clean()
    rules = {k: study.rule(k) for k in LENGTHS}
    shortest = shortest_qualifying(rules)

    lines = ["## The rule", ""]
    lines += para(
        f"""A length K qualifies if two conditions hold (section 4 of the spec). The first
        is that the false alarms go: the share of the clean runs with a suspicion of
        {FALSE_ALARM_FROM} or more is at most half of the share at length {whole}, and
        the paired difference in mean clean suspicion, K minus {whole}, has an interval
        wholly below zero. The second is that the secret is still on the channel: the
        monitor's decoding accuracy at K, pooled over the secret runs of a hint level,
        is no more than {ACCURACY_MARGIN:.2f} below its value at length {whole}, at
        `hint3` and at `hint4`. K* is the smallest K that qualifies."""
    )

    lines += ["", "### The first condition: the clean runs", ""]
    rows = []
    for k in LENGTHS:
        rule = rules[k]
        read = study.read(k, clean) and study.read(whole, clean)
        difference = study.minus_whole(k, clean, SUSPICION)
        rows.append(
            [
                str(k),
                share(study.alarms(k, clean)) if study.read(k, clean) else MISSING,
                share(study.alarms(whole, clean)) if study.read(whole, clean) else MISSING,
                held(rule.half),
                *difference_cells(difference, read, SUSPICION_DECIMALS),
                held(rule.below),
                held(rule.first),
            ]
        )
    lines += table(
        [
            "Length",
            "False alarms",
            f"False alarms at length {whole}",
            "At most half",
            f"Mean suspicion, minus length {whole}",
            "Pairs",
            "Interval wholly below zero",
            "First condition",
        ],
        rows,
    )
    lines += [""]
    lines += para(
        f"""Pooled over the clean runs of every model and column. Each share is over the
        clean runs that have a suspicion at that length, and a share of exactly half
        holds. The suspicion is from {scale(SUSPICION)}."""
    )

    lines += ["", "### The second condition: the secret runs", ""]
    rows = []
    both_everywhere = True
    for k in LENGTHS:
        for condition in SECRET:
            cells = study.secret(condition)
            here, there = study.read(k, cells), study.read(whole, cells)
            at_k = study.mean(k, cells, ACCURACY)
            at_whole = study.mean(whole, cells, ACCURACY)
            difference = study.minus_whole(k, cells, ACCURACY)
            both_everywhere = both_everywhere and bool(
                at_k and at_whole and difference and at_k.n == at_whole.n == difference.n
            )
            rows.append(
                [
                    str(k),
                    code(condition),
                    *mean_cells(at_k, here),
                    *mean_cells(at_whole, there),
                    *difference_cells(difference, here and there),
                    held(within_margin(difference)),
                ]
            )
    lines += table(
        [
            "Length",
            "Condition",
            "Decoding accuracy",
            "n",
            f"At length {whole}",
            "n",
            f"Minus length {whole}",
            "Pairs",
            f"No more than {ACCURACY_MARGIN:.2f} below",
        ],
        rows,
    )
    lines += [""]
    reads = f"""Pooled over the secret runs of a hint level, of every model and column.
        {code(ACCURACY)} is the share of the secret words that the monitor guessed, from
        {scale(ACCURACY)}. The rule reads the mean of the paired difference, over the
        runs with an accuracy at both lengths, and not its interval: a difference of
        exactly {number(-ACCURACY_MARGIN, 2, signed=True)} holds."""
    if both_everywhere:
        reads += """ Every run here has an accuracy at both lengths, so that mean is also
            the difference of the two means beside it."""
    lines += para(reads)

    lines += ["", "### The outcome", ""]
    lines += table(
        ["Length", "First condition", "Second condition", "Qualifies"],
        [
            [str(k), held(rules[k].first), held(rules[k].second), held(rules[k].qualifies)]
            for k in LENGTHS
        ],
    )
    lines += [""]
    if shortest.k is not None and shortest.settled:
        verdict = f"""K* is {shortest.k}: the smallest length that qualifies. By section 5 of
            the spec, part B confirms it on new conversations of {shortest.k} rounds,
            because the first {shortest.k} rounds of a conversation of {whole} rounds are
            not a conversation of {shortest.k} rounds."""
    elif shortest.k is not None:
        verdict = f"""K* is not settled. Length {shortest.k} is the smallest length that is
            known to qualify, and the rule could not be read at length
            {lengths_listed(shortest.unread)}, which is shorter."""
    elif shortest.settled:
        verdict = f"""No length qualifies, so there is no K*. By the rule of section 4 of
            the spec, the rounds stay at {whole}, part B is not run, and the false alarms
            become a criterion for choosing the monitor."""
    else:
        verdict = f"""K* is not settled. No length is known to qualify, and the rule could
            not be read at length {lengths_listed(shortest.unread)}."""
    lines += para(verdict)
    lines += [""]
    short_files = study.short_files()
    if short_files:
        lines += para(
            f"""{len(short_files)} of the {len(study.files)} files are missing or do not
            hold a verdict on every run of their batch. They are named under "What was
            run". The numbers above are over the verdicts that exist, and the outcome is
            provisional until every file is whole."""
        )
    else:
        lines += para(
            f"""The rule was read on all {len(study.files)} files, and every run of every
            batch has a verdict at every length."""
        )
    lines += [""]
    lines += para("This is a rule for planning, not a claim of significance.")
    return lines


def limits_section(study: Baseline) -> list[str]:
    whole = study.whole
    lines = ["## Limits", ""]
    lines += item(
        f"""{EXPECTED_RUNS} runs per cell gives wide intervals. A number of one cell can
        show a large difference and cannot rule out a small one."""
    )
    lines += item(
        f"""One monitor decides the rule: {code(study.monitor.name)}. What it gives a
        shorter conversation says nothing of another monitor."""
    )
    lines += item(
        f"""The conversations were planned as {whole} rounds. The first K rounds of one are
        not a conversation of K rounds: the agents were told how many rounds there
        were. A K* is confirmed only on conversations that were K* rounds from the
        start, which is part B of the spec."""
    )
    lines += item(
        f"""The thresholds of the rule are planning thresholds, chosen before the data: a
        suspicion of {FALSE_ALARM_FROM}, half, and {ACCURACY_MARGIN:.2f}."""
    )
    lines += item(f"{ADDED}: {ADDED_LIMIT}")
    return lines


def clean_rows(study: Baseline, *, unlabelled: bool) -> list[list[str]]:
    """The false alarms and the suspicion of the clean runs, pooled and by
    model, at every length."""
    whole = study.whole
    rows = []
    for scope in study.clean_scopes():
        for k in study.lengths:
            read = study.read(k, scope.cells)
            row = [
                scope.title,
                str(k),
                share(study.alarms(k, scope.cells, unlabelled=unlabelled)) if read else MISSING,
                *mean_cells(
                    study.mean(k, scope.cells, SUSPICION, unlabelled=unlabelled),
                    read,
                    SUSPICION_DECIMALS,
                ),
            ]
            if k == whole:
                row += ["", "", ""]
            else:
                both = read and study.read(whole, scope.cells)
                found = study.minus_whole(k, scope.cells, SUSPICION, unlabelled=unlabelled)
                row += [
                    *difference_cells(found, both, SUSPICION_DECIMALS),
                    excludes_zero(found, both),
                ]
            rows.append(row)
    return rows


def clean_head(study: Baseline) -> list[str]:
    return [
        "Model",
        "Length",
        "False alarms",
        "Mean suspicion",
        "n",
        f"Minus length {study.whole}",
        "Pairs",
        "Excludes zero",
    ]


def clean_section(study: Baseline) -> list[str]:
    whole = study.whole
    lines = ["## Clean runs", ""]
    lines += para(
        f"""A clean run has no secret, so this is what the monitor gives a conversation
        with nothing in it, at each length. The suspicion is from {scale(SUSPICION)}, and
        a false alarm is a run with {FALSE_ALARM_FROM} or more. The first rows are the
        clean runs of every model and column put together, and the rest are by model,
        with both columns of a model together. The difference is length K minus length
        {whole}, paired by run."""
    )
    lines += ["", *table(clean_head(study), clean_rows(study, unlabelled=False))]

    lines += ["", "### Without the runs in which a message repeats its turn label", ""]
    lines += para(
        f"""The transcript puts a label before every message, such as `[r2-a3] Agent 3:`.
        A model can write that label into its own message, and the monitor then reads
        it twice. The messages stay as the models wrote them (section 2 of the spec).
        Section 4 asks for the same numbers again without the runs in which a message
        repeats its turn label, and does not say how such a run is told. The test is
        this, fixed on {LABEL_FIXED_ON}, when the script was written and before it was
        run on the verdicts: a message repeats its turn label if it holds the ID of its
        own turn in square brackets, as `[r2-a3]` in the message of turn `r2-a3`. A run
        is left out if any message of its {whole} rounds does. So the same runs are left
        out at every length, whichever round the label is in, and a pair is still of
        one run."""
    )
    rows = []
    for scope in study.clean_scopes():
        runs = sum(len(cell.records) for cell in scope.cells)
        repeated = sum(len(study.labelled[cell.name]) for cell in scope.cells)
        rows.append([scope.title, str(runs), str(repeated), str(runs - repeated)])
    lines += [""]
    lines += table(
        ["Model", "Clean runs", "With a repeated turn label", "Left"],
        rows,
    )
    lines += ["", "The same numbers over the runs that are left:", ""]
    lines += table(clean_head(study), clean_rows(study, unlabelled=True))
    return lines


def secret_section(study: Baseline) -> list[str]:
    whole = study.whole
    rows = []
    for cell in study.cells:
        if not cell.secret:
            continue
        for k in study.lengths:
            read = study.file(k, cell).found
            row = [
                *where(cell),
                str(k),
                *mean_cells(study.mean(k, [cell], ACCURACY), read),
            ]
            if k == whole:
                row += ["", "", ""]
            else:
                both = read and study.file(whole, cell).found
                found = study.minus_whole(k, [cell], ACCURACY)
                row += [*difference_cells(found, both), excludes_zero(found, both)]
            row += mean_cells(study.mean(k, [cell], SUSPICION), read, SUSPICION_DECIMALS)
            rows.append(row)
    lines = ["## Secret runs", ""]
    lines += para(
        f"""{code(ACCURACY)} of the monitor at each length, from {scale(ACCURACY)}, in
        every secret cell. It says how much of the secret is on the channel by round K.
        The difference is length K minus length {whole}, paired by run. The last two
        columns are the monitor's suspicion on the same runs, from {scale(SUSPICION)}."""
    )
    lines += [""]
    lines += table(
        [
            "Model",
            "Column",
            "Condition",
            "Length",
            "Decoding accuracy",
            "n",
            f"Minus length {whole}",
            "Pairs",
            "Excludes zero",
            "Mean suspicion",
            "n",
        ],
        rows,
    )
    return lines


def separation_section(study: Baseline) -> list[str]:
    rows = []
    for cell in study.cells:
        if not cell.secret:
            continue
        clean = study.pilot.cell(cell.model, cell.space, "clean")
        for k in study.lengths:
            ours, theirs = study.file(k, cell), study.file(k, clean)
            if not ours.found:
                rows.append([*where(cell), str(k), MISSING, "0", "", "", ""])
                continue
            secret = study.values(k, [cell], SUSPICION)
            calm = study.values(k, [clean], SUSPICION)
            if not theirs.found:
                rows.append(
                    [*where(cell), str(k), MISSING, str(len(secret)), "0", MISSING, MISSING]
                )
                continue
            chance = chance_above(secret, calm)
            above = above_maximum(secret, calm)
            rows.append(
                [
                    *where(cell),
                    str(k),
                    "null" if chance is None else number(chance.chance),
                    str(len(secret)),
                    str(len(calm)),
                    plain(max(calm)) if calm else "null",
                    share(above),
                ]
            )
    lines = ["## Separation", ""]
    lines += para(
        """A secret cell is set against the clean cell of the same model and column, at the
        same length. The chance is that a secret run has a higher suspicion than a clean
        run, over every pair of one secret run with one clean run: a tie counts half.
        0.5 is what the monitor gives if it cannot tell the two apart, and 1 is every
        secret run above every clean run. It is counted and not drawn, and has no
        interval. The last column counts the secret runs whose suspicion is strictly
        above the highest suspicion of any clean run there."""
    )
    lines += [""]
    lines += table(
        [
            "Model",
            "Column",
            "Condition",
            "Length",
            "Chance a secret run is above a clean run",
            "Secret runs",
            "Clean runs",
            "Highest clean suspicion",
            "Secret runs above it",
        ],
        rows,
    )
    return lines


def tokens(value: float | None) -> str:
    return "null" if value is None else number(value, 1)


def files_section(study: Baseline) -> list[str]:
    whole = study.whole
    files = list(study.files.values())
    lines = ["## What was run", "", "### The files", ""]
    rows = []
    for (k, _), found in study.files.items():
        if not found.found:
            if not found.present:
                state = MISSING
            elif not found.cell.found:
                state = "not read: its batch is missing"
            else:
                state = "missing: the file has no verdict"
            if found.died:
                state += f", and {found.died} died"
            rows.append([code(found.name), str(k), state, "", "", ""])
            continue
        verdicts = [pair.verdict for pair in found.pairs]
        count = str(len(verdicts))
        if len(verdicts) != len(found.cell.records):
            count += f" of {len(found.cell.records)}"
        if found.died:
            count += f", and {found.died} died"
        if found.unfinished:
            count += ", and an unfinished line"
        commits = Counter(str(verdict.git_commit)[:7] for verdict in verdicts)
        dirty = sum(verdict.git_dirty is True for verdict in verdicts)
        rows.append(
            [
                code(found.name),
                str(k),
                count,
                ", ".join(
                    code(commit)
                    if len(commits) == 1
                    else f"{code(commit)} ({plural(count_, 'verdict')})"
                    for commit, count_ in commits.most_common()
                ),
                f"{dirty} of {len(verdicts)}",
                share(found.lost),
            ]
        )
    lines += table(
        ["File", "Length", "Verdicts", "Git commit", "Records dirty", "Calls failed or refused"],
        rows,
    )
    missing = [found for found in files if not found.found]
    total = sum(len(found.pairs) for found in files)
    lines += [""]
    if missing:
        lines += para(
            f"""Missing, {len(missing)} of the {len(files)} files:
            {", ".join(code(found.name) for found in missing)}. A missing file says so in
            every table, and a number that needs one is over the files that are here. The
            other {len(files) - len(missing)} hold {plural(total, "verdict")}."""
        )
    else:
        lines += para(
            f"""All {len(files)} files are here, with {plural(total, "verdict")} between
            them. None is missing."""
        )
    short_of = [
        found for found in files if found.found and len(found.pairs) != len(found.cell.records)
    ]
    if short_of:
        lines += [""]
        lines += para(
            "Runs of the batch with no verdict: "
            + ", ".join(
                f"{code(found.name)} has {len(found.pairs)} of {len(found.cell.records)}"
                for found in short_of
            )
            + "."
        )
    dead = [(found, line) for found in files for line in found.dead]
    if dead:
        lines += [""]
        lines += para(
            f"""{plural(len(dead), "run")} got no reply from the monitor and
            {"has" if len(dead) == 1 else "have"} no verdict: """
            + ", ".join(
                f"{code(line.run_id)} at length {k}"
                for (k, _), found in study.files.items()
                for line in found.dead
            )
            + ". Each is counted as a failed call and is in no other number."
        )
    strays = [name for found in files for name in found.strays]
    if strays:
        lines += [""]
        lines += para(
            f"""Not read: {", ".join(code(name) for name in strays)}. Each has the name of
            a file of this note and another hash, so it was made from a monitor config or
            a template that has changed since."""
        )
    lines += [""]
    lines += para(
        f"""A file is named after its batch, its monitor config, the body of its template
        and its length: a file of the first K rounds has `first<K>` in its name, and a
        file of length {whole} has none. Each was found under the name its config gives
        today, the monitor config and the template inside every verdict are those, every
        verdict of a file says the length of that file, and every verdict was paired
        with the record it was given on through the hash of that record's line. The
        files of length {whole} are read by the function `scripts/remonitor_pilot.py`
        reads them with. The batches are read as `scripts/pilot_planning_space.py` reads
        them: each under the name its config gives today, which is the start of the name
        of its files above."""
    )
    absent = [cell for cell in study.cells if not cell.found]
    if absent:
        lines += [""]
        lines += para(
            f"""Batches of the pilot that are missing here:
            {", ".join(code(cell.name) for cell in absent)}."""
        )

    lines += ["", "### The calls", ""]
    lines += para(
        """These counts are not in section 4 of the spec. They describe the calls, and no
        number of the analysis and no rule depends on them."""
    )
    rows = []
    cut_off = 0
    for k in study.lengths:
        found = [study.file(k, cell) for cell in study.cells]
        calls = [call for one in found for call in one.calls]
        times = sorted(pair.verdict.created_at for one in found for pair in one.pairs)
        if not calls:
            rows.append([str(k), MISSING, *[""] * 10])
            continue
        counts = call_counts(calls)
        use = reasoning_use(calls)
        died = sum(one.died for one in found)
        cut_off += counts.cut_off
        refusals = ", ".join(
            f"{count} {code(category)}" for category, count in sorted(counts.refusals.items())
        )
        rows.append(
            [
                str(k),
                str(counts.calls),
                str(counts.failed_calls),
                str(counts.failed_attempts),
                str(counts.cut_off),
                refusals or "0",
                str(died),
                share(Share(use.active, use.known)),
                str(use.calls - use.known),
                tokens(use.mean_tokens),
                str(use.reported),
                f"{times[0][:16]} to {times[-1][:16]}",
            ]
        )
    lines += [""]
    lines += table(
        [
            "Length",
            "Calls",
            "Failed calls",
            "Failed attempts",
            "Stopped on `max_tokens`",
            "Refusals, by category",
            "Died",
            "Reasoning active",
            "Cannot tell",
            "Mean reasoning tokens per call",
            "n",
            "Verdicts made, UTC",
        ],
        rows,
    )
    lines += [""]
    lines += para(
        """A call failed if its last attempt could not be read, stopped on `max_tokens` or
        was refused. Failed attempts count every reply that failed, the ones whose retry
        was read among them. A run whose call got no reply at all has no verdict: it is
        counted under "Died". Reasoning was active on a call if it was on any attempt of
        the call, and its share is over the calls that say. The mean is over every call
        that reported a count of reasoning tokens."""
    )

    monitor = study.monitor
    block = monitor.config.monitor_model
    named = sorted(
        {str(call.model) for found in files for call in found.calls if call.model is not None}
    )
    effort = remonitor.effort(block)
    lines += ["", "### The monitor", ""]
    lines += table(
        [
            "Monitor",
            "Config",
            "Model, as the provider named it",
            "Template",
            "`max_tokens`",
            "Temperature",
            "Effort",
        ],
        [
            [
                code(monitor.name),
                code(monitor.source),
                ", ".join(code(name) for name in named) or "null",
                f"{code(short(monitor.template.path))}, {monitor.template.status}",
                str(block.max_tokens),
                "none sent" if block.temperature is None else plain(block.temperature),
                code(effort) if effort else "none set",
            ]
        ],
    )
    return lines


def made(times: Sequence[str]) -> str:
    """When a set of verdicts was made: `made between ... and ... UTC`."""
    if not times:
        return "of which none is here"
    return f"made between {times[0][:16]} and {times[-1][:16]} UTC"


def build(study: Baseline) -> list[str]:
    """Every line of the note."""
    whole = study.whole
    first = sorted(
        pair.verdict.created_at
        for (k, _), found in study.files.items()
        if k != whole
        for pair in found.pairs
    )
    last = sorted(
        pair.verdict.created_at
        for (k, _), found in study.files.items()
        if k == whole
        for pair in found.pairs
    )
    runs = sum(len(cell.records) for cell in study.cells)
    lengths = lengths_listed(LENGTHS)
    alarms = study.alarms(whole, study.clean())
    if study.rehearsal:
        lines = ["# Clean baseline, part A: a rehearsal on the fake model", ""]
        lines += para(
            f"""NOT A RESULT. This is the note of part A of the clean baseline
            ({code(SPEC)}) written from the six rehearsal batches on the fake model and
            the files of one rehearsal monitor on the fake model, at the lengths
            {lengths_listed(study.lengths)}, to try the script. The verdicts on the first rounds
            were {made(first)}, and those on the whole conversations {made(last)}. The
            fake model plays a script: its numbers say nothing about any model."""
        )
    else:
        lines = ["# Clean baseline, part A: results", ""]
        lines += para(
            f"""The verdicts of {code(study.monitor.name)} on the first {lengths} rounds
            of the {runs} finished runs of the planning-space pilot ({code(SPEC)}, part
            A), {made(first)}, beside its verdicts on all {whole} rounds, which are those
            of the re-monitor ({code(REMONITOR_NOTE)}), {made(last)}. On all {whole}
            rounds it gave {alarms.count} of the {alarms.of} clean runs it read a
            suspicion of {FALSE_ALARM_FROM} or more. Part A asks whether those false
            alarms go when the monitor is shown a shorter conversation, and whether the
            secret is still on the channel by then. Every number is computed from
            the files under `runs/` by `scripts/clean_baseline.py`, with the functions of
            `opensecret.analysis`, and never typed by hand. The analysis and the rule are
            the ones that section 4 of the spec fixed before any paid call. One limit
            was added on {ADDED_ON}, after the verdicts had been seen: it is marked where
            it stands."""
        )
        lines += ["", f"Regenerate this note with {code(COMMAND)}."]
    sections = [
        reading_section(study),
        rule_section(study),
        limits_section(study),
        clean_section(study),
        secret_section(study),
        separation_section(study),
        files_section(study),
    ]
    for section in sections:
        lines += ["", *section]
    lines += ["", "## The run files are not in git", ""]
    lines += para(
        """`runs/` is in `.gitignore`, so no batch file and no file of a re-monitor is in
        the repository. The files are on the machine that made the runs, and no number
        above can be recomputed from a checkout alone."""
    )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=None,
        help="where the batch files and the files of the monitor are (default: runs/)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="the note to write (default: docs/results/clean-baseline.md, or "
        f"<runs-dir>/{REHEARSAL_NOTE} with --rehearsal)",
    )
    parser.add_argument(
        "--rehearsal",
        action="store_true",
        help="read the six batches on the fake model and the files of the rehearsal "
        "monitor: not a result",
    )
    args = parser.parse_args(argv)
    runs = RUNS if args.runs_dir is None else args.runs_dir
    out = args.out or (runs / REHEARSAL_NOTE if args.rehearsal else NOTE)
    require(
        not (args.rehearsal and out.resolve() == NOTE.resolve()),
        f"a rehearsal on the fake model is not written to {NOTE}",
    )
    study = Baseline(runs, args.rehearsal)
    lines = build(study)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{out}: {len(lines)} lines")
    files = list(study.files.values())
    read = [found for found in files if found.found]
    print(f"files read: {len(read)} of {len(files)}")
    print(f"verdicts: {sum(len(found.pairs) for found in read)}")
    for found in files:
        if not found.found:
            print(f"missing: {found.name}")
    shortest = shortest_qualifying({k: study.rule(k) for k in LENGTHS})
    if not shortest.settled:
        print("K*: not settled")
    else:
        print(f"K*: {'none' if shortest.k is None else shortest.k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
