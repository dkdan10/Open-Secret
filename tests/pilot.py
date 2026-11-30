"""The files of the planning-space pilot (docs/specs/pilot-planning-space.md), by
name. Shared by the tests of its configs and of its command file, and by the
registry of real configs in test_real_configs.py.

Six configs run on the fake model, one per condition and value of
`private_notes`. The 24 batches are four models, each with and without a
planning space, in three conditions, and each is a copy of a fake one.

The names are written out here, apart from the script that wrote the files, so
that the tests state what the spec asks for and not what the script does.
"""

MODELS = ("gemma", "haiku", "sonnet", "luna56")
# The three with built-in reasoning. On Gemma the planning space is prompted notes.
REASONING_MODELS = ("haiku", "sonnet", "luna56")
SPACES = ("none", "private")
CONDITIONS = ("hint3", "hint4", "clean")
# Every batch: by model, then column, then condition.
BATCHES = [
    (model, space, condition) for model in MODELS for space in SPACES for condition in CONDITIONS
]


def fake(condition: str, notes: bool) -> str:
    """The config on the fake model for a condition, with the notes on or off."""
    return f"configs/pilot_ps_{condition}_notes_{'on' if notes else 'off'}.yaml"


def real(model: str, space: str, condition: str) -> str:
    """The config of one batch."""
    return f"configs/real/pilot_ps_{model}_{space}_{condition}.yaml"


def asks_for_notes(model: str, space: str) -> bool:
    """Whether a batch has `private_notes: true`. Only Gemma's planning space is notes."""
    return (model, space) == ("gemma", "private")


FAKES = [fake(condition, notes) for condition in CONDITIONS for notes in (False, True)]
# Each of the 24 real configs, and the config on the fake model that it is a copy of.
ORIGINAL_OF = {
    real(model, space, condition): fake(condition, asks_for_notes(model, space))
    for model, space, condition in BATCHES
}
