"""The files of the main study (docs/specs/main-study.md, section 3), by name.
Shared by the tests of its configs.

The study has seven cells: hint levels 2, 3 and 4 with nothing shared, the
same three with a shared private fact, and a clean batch. Each has a config on
the fake model with the notes off and one with them on: fourteen. Each is the
fake config of part B of the clean baseline of 2 rounds with those notes,
under a name of its own, and with `hint_level`, `setting` and
`shared_fact.enabled` as its cell has them.

The names are written out here, apart from the script that wrote the files, so
that the tests state what the spec asks for and not what the script does.
"""

from baseline import baseline_fake

# A conversation of the study has 2 rounds: the default that part B chose.
ROUNDS = 2
# The two kinds of a batch with a secret: `a` has nothing shared, and `c` a
# shared private fact. The setting of a config is the same letter.
KINDS = ("a", "c")
LEVELS = (2, 3, 4)
CLEAN = "clean"
# The seven cells, in the order of the table of section 3.
CELLS = (*(f"{kind}-hint{level}" for kind in KINDS for level in LEVELS), CLEAN)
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


def changed_in(cell: str) -> set[str]:
    """The fields in which a config of a cell differs from the config of part
    B it is made from, beside its name."""
    changed = {"hint_level"} if level_of(cell) == 2 else set()
    return changed | ({"setting", "shared_fact"} if has_fact(cell) else set())


def study_fake(cell: str, notes: bool) -> str:
    """The config on the fake model for a cell, with the notes on or off."""
    return f"configs/main_{cell.replace('-', '_')}_notes_{'on' if notes else 'off'}.yaml"


FAKES = [study_fake(cell, notes) for cell, notes in FAKE_CONFIGS]
# Each config, and the config of part B of 2 rounds that it is made from.
PART_B_OF = {
    study_fake(cell, notes): baseline_fake(ROUNDS, part_b_condition(cell), notes)
    for cell, notes in FAKE_CONFIGS
}
