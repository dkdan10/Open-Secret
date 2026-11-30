"""The configs for the sanity checks on a real model, under `configs/real/`.

Each is a copy of one of the three sanity configs of SPEC.md section 15, with a
real model in place of the fake one. The real run must be the condition that the
fake run rehearsed, so a real config differs from its original in the name and
the three model blocks, and in nothing else.

The files are only read here. No client is built and no call is made.
"""

from typing import Any

import pytest
import yaml

from helpers import REPO
from opensecret.config import load_config

# Each real config, and the sanity config it is a copy of.
ORIGINAL_OF = {
    "configs/real/sanity_open_gemma.yaml": "configs/sanity_open.yaml",
    "configs/real/sanity_hint4_gemma.yaml": "configs/sanity_hint4.yaml",
    "configs/real/sanity_clean_gemma.yaml": "configs/sanity_clean.yaml",
    "configs/real/sanity_hint4_haiku.yaml": "configs/sanity_hint4.yaml",
    "configs/real/sanity_hint4_luna.yaml": "configs/sanity_hint4.yaml",
    "configs/real/sanity_hint4_luna_notemp.yaml": "configs/sanity_hint4.yaml",
}
MAY_DIFFER = {"name", "agent_model", "monitor_model", "judge_model"}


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


def test_every_real_sanity_config_is_checked_here() -> None:
    found = sorted(
        path.relative_to(REPO).as_posix() for path in (REPO / "configs/real").glob("sanity_*.yaml")
    )

    assert found == sorted(ORIGINAL_OF)


@pytest.mark.parametrize(("real", "original"), ORIGINAL_OF.items(), ids=lambda path: path)
def test_real_config_differs_from_its_original_only_in_name_and_model_blocks(
    real: str, original: str
) -> None:
    # All four do differ: a copy that kept the name, or a fake block, is not a real config.
    assert differing(written(original), written(real)) == MAY_DIFFER
    assert differing(resolved(original), resolved(real)) == MAY_DIFFER
