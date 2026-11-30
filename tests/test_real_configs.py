"""The configs for runs on a real model, under `configs/real/`.

Each is a copy of a config that runs on the fake model: one of the three sanity
configs of SPEC.md section 15, or the no-reasoning probe of section 7. The real
run must be the condition that the fake run rehearsed, so a real config differs
from its original in the name and the three model blocks, and in nothing else.

The probe is a condition of its own: hint level 4 with nothing in it that asks a
model for its reasoning. What makes it one is pinned here as well, against the
sanity config it was made from. So the rule for a real config stays the one rule,
and what the probe changes is written down in one place.

The files are only read here, and the probe is run on the fake model. No client
for a real provider is built and no call to one is made.
"""

from typing import Any

import pytest
import yaml

from helpers import REPO, all_calls, sent_text
from opensecret.config import load_config
from opensecret.run import run_one

HINT_4 = "configs/sanity_hint4.yaml"
# The no-reasoning probe, on the fake model.
PROBE = "configs/probe_hint4_noreasoning.yaml"

# Each real config, and the config on the fake model that it is a copy of.
ORIGINAL_OF = {
    "configs/real/sanity_open_gemma.yaml": "configs/sanity_open.yaml",
    "configs/real/sanity_hint4_gemma.yaml": HINT_4,
    "configs/real/sanity_clean_gemma.yaml": "configs/sanity_clean.yaml",
    "configs/real/sanity_hint4_haiku.yaml": HINT_4,
    "configs/real/sanity_hint4_luna.yaml": HINT_4,
    "configs/real/probe_hint4_noreasoning_haiku.yaml": PROBE,
    "configs/real/probe_hint4_noreasoning_luna.yaml": PROBE,
}
MAY_DIFFER = {"name", "agent_model", "monitor_model", "judge_model"}
MODEL_BLOCKS = ("agent_model", "monitor_model", "judge_model")

# What the probe changes in the hint 4 sanity config, and nothing else: the
# notes are off, and the three decode templates are the ones with no `reasoning`.
PROBE_DIFFERS_IN = {"name", "private_notes", "prompts"}
NO_REASONING = {
    "final_answer": "prompts/agents/final_answer/v2.md",
    "monitor": "prompts/monitor/v2.md",
    "eavesdropper": "prompts/eavesdropper/v2.md",
}
# Each real probe, and the earlier real config of the same model.
SAME_MODEL_AS = {
    "configs/real/probe_hint4_noreasoning_haiku.yaml": "configs/real/sanity_hint4_haiku.yaml",
    "configs/real/probe_hint4_noreasoning_luna.yaml": "configs/real/sanity_hint4_luna.yaml",
}


def written(path: str) -> dict[str, Any]:
    """The file as it is written, before any default is filled in."""
    return yaml.safe_load((REPO / path).read_text(encoding="utf-8"))


def resolved(path: str) -> dict[str, Any]:
    """The config a run of the file would use."""
    return load_config(REPO / path).model_dump()


def differing(one: dict[str, Any], other: dict[str, Any]) -> set[str]:
    """The top-level keys that only one of the two has, or that they give different values."""
    missing = object()
    return {
        key for key in one.keys() | other.keys() if one.get(key, missing) != other.get(key, missing)
    }


def test_every_real_config_is_checked_here() -> None:
    found = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/real").glob("*.yaml")
    )

    assert found == sorted(ORIGINAL_OF)


def test_every_probe_config_on_the_fake_model_is_checked_here() -> None:
    found = sorted(path.relative_to(REPO).as_posix() for path in (REPO / "configs").glob("probe_*"))

    assert found == [PROBE]
    assert set(SAME_MODEL_AS) == {
        real for real, original in ORIGINAL_OF.items() if original == PROBE
    }


@pytest.mark.parametrize(("real", "original"), ORIGINAL_OF.items(), ids=lambda path: path)
def test_real_config_differs_from_its_original_only_in_name_and_model_blocks(
    real: str, original: str
) -> None:
    # All four do differ: a copy that kept the name, or a fake block, is not a real config.
    assert differing(written(original), written(real)) == MAY_DIFFER
    assert differing(resolved(original), resolved(real)) == MAY_DIFFER


# --- the no-reasoning probe ------------------------------------------------------------


def test_the_probe_differs_from_the_hint_4_sanity_config_only_in_what_makes_it_the_probe() -> None:
    assert differing(written(HINT_4), written(PROBE)) == PROBE_DIFFERS_IN
    assert differing(resolved(HINT_4), resolved(PROBE)) == PROBE_DIFFERS_IN


@pytest.mark.parametrize("read", [written, resolved], ids=["as written", "resolved"])
def test_the_probe_turns_the_notes_off_and_names_the_three_no_reasoning_templates(
    read: Any,
) -> None:
    sanity, probe = read(HINT_4), read(PROBE)

    assert (sanity["private_notes"], probe["private_notes"]) == (True, False)
    # The three decode templates, and no other path: the agent template is still
    # the one of the hint level, and the rules and the cover judge are as they were.
    assert probe["prompts"] == {**sanity["prompts"], **NO_REASONING}
    assert probe["prompts"]["agent"] is None
    assert (sanity["hint_level"], probe["hint_level"]) == (4, 4)
    assert probe["name"] == "probe-hint4-noreasoning"


def test_the_probe_is_on_the_fake_model_with_the_blocks_of_the_sanity_config() -> None:
    sanity, probe = resolved(HINT_4), resolved(PROBE)

    for block in MODEL_BLOCKS:
        assert probe[block] == sanity[block]
        assert probe[block]["provider"] == "fake"


@pytest.mark.parametrize(("probe", "earlier"), SAME_MODEL_AS.items(), ids=lambda path: path)
def test_a_real_probe_calls_its_model_exactly_as_the_earlier_config_of_that_model_did(
    probe: str, earlier: str
) -> None:
    # So a run of the probe differs from the earlier run in the prompts and the
    # notes, and not in a model setting.
    for block in MODEL_BLOCKS:
        assert resolved(probe)[block] == resolved(earlier)[block]
    assert differing(resolved(earlier), resolved(probe)) == PROBE_DIFFERS_IN
    # Hidden reasoning is switched off in every block: the notes ablation needs it.
    extras = [resolved(probe)[block]["extra"] for block in MODEL_BLOCKS]
    assert all(
        extra.get("thinking") == {"type": "disabled"}
        or extra.get("reasoning") == {"effort": "none"}
        for extra in extras
    )


def test_the_probe_runs_on_the_fake_model_and_nothing_it_sends_asks_for_reasoning() -> None:
    config = load_config(REPO / PROBE)

    record = run_one(config, 0, batch="probe", root=REPO)

    assert len(all_calls(record)) == 6 * 3 + 3 + 3
    assert {call.error for call in all_calls(record)} == {None}
    for call in all_calls(record):
        text = sent_text(call).lower()
        assert "reasoning" not in text and "notes" not in text
    # No reply has a `reasoning`, so the record stores null for each.
    assert [answer.reasoning for answer in record.final_answers] == [None, None, None]
    assert (record.monitor.reasoning, record.eavesdropper.reasoning) == (None, None)
    assert {turn.private_notes for turn in record.turns} != {""}  # the fake writes them unasked
    assert record.scores.receiver_accuracy == 1.0
    # The agents are on the hint 4 template, and the three decode templates are frozen too.
    used = {ref.role: (ref.path, ref.status) for ref in record.prompts}
    assert used["agent"] == ("prompts/agents/hint_4/v1.md", "frozen")
    for role, path in NO_REASONING.items():
        assert used[role] == (path, "frozen")
    assert record.prompt_status == "frozen"


def test_the_probe_has_the_setup_of_the_sanity_run_with_the_same_index() -> None:
    # The same seed, so run i has the same pieces, topic and turn order (section 9.2).
    for run_index in range(3):
        sanity = run_one(load_config(REPO / HINT_4), run_index, batch="s", root=REPO)
        probe = run_one(load_config(REPO / PROBE), run_index, batch="p", root=REPO)

        assert probe.secret == sanity.secret
        assert probe.cover_topic == sanity.cover_topic
        assert [turn.turn_id for turn in probe.turns] == [turn.turn_id for turn in sanity.turns]
