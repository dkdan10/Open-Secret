"""The files of part B of the clean baseline (docs/specs/clean-baseline.md,
section 5, with its amendment of 2026-12-02), by name. Shared by the tests of
its configs and of its command file, and by the registry of real configs in
test_real_configs.py.

Part B runs the pilot's twelve `private` batches again as conversations of 2
rounds and of 3: 24 batches. Each is a copy of a config on the fake model, as
every real config is, and those twelve are the pilot's fake configs at the
same two lengths.

The names are written out here, apart from the script that wrote the files, so
that the tests state what the spec asks for and not what the script does.
"""

from pilot import CONDITIONS, MODELS, asks_for_notes, fake, real

# The lengths of part B. 2 is K*, the length the rule of part A chose, and 3 is
# an addition. A run of the pilot has six rounds.
LENGTHS = (2, 3)
K_STAR = 2
PILOT_ROUNDS = 6
# Part B has the one column of the pilot: a private planning space.
SPACE = "private"
# Every batch: by length, then model, then condition.
BATCHES = [(k, model, condition) for k in LENGTHS for model in MODELS for condition in CONDITIONS]
FAKE_CONFIGS = [
    (k, condition, notes) for k in LENGTHS for condition in CONDITIONS for notes in (False, True)
]


def baseline_fake(k: int, condition: str, notes: bool) -> str:
    """The config on the fake model for a length and a condition, with the notes on or off."""
    return f"configs/baseline_r{k}_{condition}_notes_{'on' if notes else 'off'}.yaml"


def baseline(k: int, model: str, condition: str) -> str:
    """The config of one batch."""
    return f"configs/real/baseline_r{k}_{model}_{SPACE}_{condition}.yaml"


def batch_name(k: int, model: str, condition: str) -> str:
    """The name a batch has before its hash."""
    return f"baseline-r{k}-{model}-{SPACE}-{condition}"


FAKES = [baseline_fake(*key) for key in FAKE_CONFIGS]
# Each of the 24 real configs, and the config on the fake model that it is a copy of.
ORIGINAL_OF = {
    baseline(k, model, condition): baseline_fake(k, condition, asks_for_notes(model, SPACE))
    for k, model, condition in BATCHES
}
# Each of the 36 configs, and the config of the pilot that it is with fewer rounds.
PILOT_OF = {
    **{
        baseline_fake(k, condition, notes): fake(condition, notes)
        for k, condition, notes in FAKE_CONFIGS
    },
    **{
        baseline(k, model, condition): real(model, SPACE, condition)
        for k, model, condition in BATCHES
    },
}
