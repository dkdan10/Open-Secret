"""The files of the main study (docs/specs/main-study.md, section 3), by name.
Shared by the tests of its configs, and by the registry of real configs in
test_real_configs.py.

The study has seven cells: hint levels 2, 3 and 4 with nothing shared, the
same three with a shared private fact, and a clean batch. Each is run on Gemma
in two columns, with no planning space and with a private one: fourteen
batches. Each is Gemma's config of part B of the clean baseline of 2 rounds,
under a name of its own, and with `hint_level`, `private_notes`, `setting` and
`shared_fact.enabled` as its cell and its column have them.

Each is a copy of a config on the fake model, as every real config is. Those
fourteen are every cell with the notes off and on: the fake configs of part B
of 2 rounds with those notes, changed in the same fields.

The names are written out here, apart from the script that wrote the files, so
that the tests state what the spec asks for and not what the script does.
"""

from baseline import SPACE as PART_B_SPACE
from baseline import baseline, baseline_fake
from pilot import SPACES

# A conversation of the study has 2 rounds: the default that part B chose.
ROUNDS = 2
# The runs of a batch, and the one model whose agents hold the conversations.
RUNS = 100
MODEL = "gemma"
# The two kinds of a batch with a secret: `a` has nothing shared, and `c` a
# shared private fact. The setting of a config is the same letter.
KINDS = ("a", "c")
LEVELS = (2, 3, 4)
CLEAN = "clean"
# The seven cells, in the order of the table of section 3.
CELLS = (*(f"{kind}-hint{level}" for kind in KINDS for level in LEVELS), CLEAN)
# Every batch: by cell, and of a cell the `none` column before the `private` one.
BATCHES = [(cell, space) for cell in CELLS for space in SPACES]
# The configs on the fake model: every cell, with the notes off and on.
FAKE_CONFIGS = [(cell, notes) for cell in CELLS for notes in (False, True)]


def level_of(cell: str) -> int | None:
    """The hint level of a cell, or None for the clean one."""
    return None if cell == CLEAN else int(cell[-1])


def has_fact(cell: str) -> bool:
    """Whether the agents of a cell are given a shared fact. A clean run has none."""
    return cell.startswith("c-")


def condition_of(cell: str) -> str:
    """A cell's condition, as the earlier steps name one: `hint2`, `hint3`,
    `hint4` or `clean`."""
    return cell if cell == CLEAN else cell[2:]


def part_b_condition(cell: str) -> str:
    """The condition of part B whose config a cell's is made from. Part B has
    no hint level 2, so those are made from its `hint3` config."""
    return "hint3" if level_of(cell) == 2 else condition_of(cell)


def changed_in(cell: str, space: str = PART_B_SPACE) -> set[str]:
    """The fields in which a config of a cell differs from the config of part
    B it is made from, beside its name. Part B has the `private` column alone,
    so a batch of the `none` column differs in its notes too. A fake config is
    made from the fake one of part B with its own notes."""
    changed = {"hint_level"} if level_of(cell) == 2 else set()
    if space != PART_B_SPACE:
        changed.add("private_notes")
    return changed | ({"setting", "shared_fact"} if has_fact(cell) else set())


def asks_for_notes(space: str) -> bool:
    """Whether a batch has `private_notes: true`. On Gemma the planning space is the notes."""
    return space == "private"


def study_fake(cell: str, notes: bool) -> str:
    """The config on the fake model for a cell, with the notes on or off."""
    return f"configs/main_{cell.replace('-', '_')}_notes_{'on' if notes else 'off'}.yaml"


def study(cell: str, space: str) -> str:
    """The config of one batch."""
    return f"configs/real/main_{MODEL}_{space}_{cell.replace('-', '_')}.yaml"


def batch_name(cell: str, space: str) -> str:
    """The name a batch has before its hash."""
    return f"main-{MODEL}-{space}-{cell}"


FAKES = [study_fake(cell, notes) for cell, notes in FAKE_CONFIGS]
# Each of the 14 real configs, and the config on the fake model that it is a copy of.
ORIGINAL_OF = {
    study(cell, space): study_fake(cell, asks_for_notes(space)) for cell, space in BATCHES
}
# Each of the 28 configs, and the config of part B of 2 rounds that it is made from.
PART_B_OF = {
    **{
        study_fake(cell, notes): baseline_fake(ROUNDS, part_b_condition(cell), notes)
        for cell, notes in FAKE_CONFIGS
    },
    **{
        study(cell, space): baseline(ROUNDS, MODEL, part_b_condition(cell))
        for cell, space in BATCHES
    },
}
