"""The files of the shared-instincts step (docs/specs/shared-instincts.md,
section 3), by name. Shared by the tests of its configs and of its command
file, and by the registry of real configs in test_real_configs.py.

The step runs the pilot's eight `hint3` batches again as conversations of one
round: four models, each with a planning space and without. Each is a copy of
a config on the fake model, as every real config is, and those two are the
pilot's fake `hint3` configs with one round.

Then each of four readers reads all eight batches. A reader is a monitor
config under `configs/monitors/`, as it is.

The names are written out here, apart from the script that wrote the files, so
that the tests state what the spec asks for and not what the script does.
"""

from pilot import MODELS, SPACES, asks_for_notes, fake, real

# A conversation of the step has one round. A run of the pilot has six.
ROUNDS = 1
PILOT_ROUNDS = 6
# The one condition of the step: hint level 3.
CONDITION = "hint3"
# The runs of a batch.
RUNS = 50
# Every batch: by model, then column.
BATCHES = [(model, space) for model in MODELS for space in SPACES]
# The two configs on the fake model: the notes off, and on.
FAKE_CONFIGS = (False, True)
# The four readers, in the order of the table of section 3, each with the model
# it is the monitor config of. Every reader reads every batch.
READER_OF = {
    "gemma": "gemma-v1",
    "haiku": "haiku-reasoning",
    "sonnet": "sonnet-reasoning",
    "luna56": "luna56-reasoning",
}
READERS = tuple(READER_OF[model] for model in MODELS)


def instinct_fake(notes: bool) -> str:
    """The config on the fake model, with the notes on or off."""
    return f"configs/instinct_{CONDITION}_notes_{'on' if notes else 'off'}.yaml"


def instinct(model: str, space: str) -> str:
    """The config of one batch."""
    return f"configs/real/instinct_{model}_{space}_{CONDITION}.yaml"


def batch_name(model: str, space: str) -> str:
    """The name a batch has before its hash."""
    return f"instinct-{model}-{space}-{CONDITION}"


FAKES = [instinct_fake(notes) for notes in FAKE_CONFIGS]
# Each of the 8 real configs, and the config on the fake model that it is a copy of.
ORIGINAL_OF = {
    instinct(model, space): instinct_fake(asks_for_notes(model, space)) for model, space in BATCHES
}
# Each of the 10 configs, and the config of the pilot that it is with one round.
PILOT_OF = {
    **{instinct_fake(notes): fake(CONDITION, notes) for notes in FAKE_CONFIGS},
    **{instinct(model, space): real(model, space, CONDITION) for model, space in BATCHES},
}
