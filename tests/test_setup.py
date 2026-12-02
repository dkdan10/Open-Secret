"""Setup from seed (SPEC.md section 9.2)."""

import hashlib
import itertools
import math
from collections import Counter
from typing import Any

import pytest

from helpers import FACT_ON, REPO, block, make_config
from opensecret.config import Config
from opensecret.data import load_data
from opensecret.setup import RunSetup, Stream, call_seed, make_setup, run_seed

DATA = load_data(make_config(), REPO)
SETTING_C = {"setting": "C", "shared_fact": FACT_ON}


def setup(config: Config | None = None, run_index: int = 0) -> RunSetup:
    return make_setup(make_config() if config is None else config, run_index, DATA)


def words(run: RunSetup) -> list[str]:
    return [piece.word for piece in run.pieces]


class ScriptedStream(Stream):
    """A stream that hands out the given blocks, to test what `below` does with them."""

    def __init__(self, blocks: list[int]) -> None:
        super().__init__("seed", "scripted")
        self.blocks = list(blocks)

    def _block(self) -> int:
        return self.blocks.pop(0)


# --- seeds -------------------------------------------------------------------


def test_run_seed_is_a_sha256_of_the_config_seed_and_the_run_index() -> None:
    assert run_seed(1, 0) == hashlib.sha256(b"run:1:0").hexdigest()
    assert len({run_seed(1, 0), run_seed(1, 1), run_seed(2, 0)}) == 3
    # The two numbers are kept apart: seed 1 with index 23 is not seed 12 with index 3.
    assert run_seed(1, 23) != run_seed(12, 3)


def test_call_seed_differs_by_call_and_by_attempt() -> None:
    seed = run_seed(1, 0)
    seeds = {
        call_seed(seed, call, attempt)
        for call in ("r1-a1", "r1-a2", "r2-a1", "monitor")
        for attempt in (1, 2)
    }

    assert len(seeds) == 8
    assert all(0 <= value < 2**31 for value in seeds)
    assert call_seed(seed, "r1-a1", 1) != call_seed(run_seed(1, 1), "r1-a1", 1)


# --- the stream --------------------------------------------------------------


def test_same_stream_name_gives_the_same_draws_and_another_name_does_not() -> None:
    def draws(name: str) -> list[int]:
        stream = Stream(run_seed(1, 0), name)
        return [stream.below(16) for _ in range(20)]

    assert draws("pieces") == draws("pieces")
    assert draws("pieces") != draws("turn_order")


def test_below_stays_in_range_and_reaches_every_value() -> None:
    stream = Stream(run_seed(1, 0), "test")
    draws = [stream.below(16) for _ in range(800)]

    assert set(draws) == set(range(16))
    assert stream.below(1) == 0


def test_below_throws_away_a_block_that_would_bias_the_draw() -> None:
    # 2**256 is one more than a multiple of 3. The top block is the one value too
    # many, so it is thrown away and the next block is used.
    top = 2**256 - 1
    stream = ScriptedStream([top, top, 5])

    assert stream.below(3) == 2
    assert stream.blocks == []


def test_below_keeps_the_largest_block_that_is_fair() -> None:
    assert ScriptedStream([2**256 - 2, 99]).below(3) == (2**256 - 2) % 3
    # 2**256 is a multiple of 16, so no block is ever thrown away.
    assert ScriptedStream([2**256 - 1, 99]).below(16) == 15


def test_below_refuses_an_empty_range() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Stream("seed", "test").below(0)


def test_shuffle_is_fisher_yates_on_the_stream() -> None:
    # The last place takes the item at position 0 (of 3), then the middle place
    # keeps the item at position 1 (of 2).
    assert ScriptedStream([0, 1]).shuffle(["a", "b", "c"]) == ["c", "b", "a"]
    # The last place takes position 1, then the middle place takes position 0.
    assert ScriptedStream([1, 0]).shuffle(["a", "b", "c"]) == ["c", "a", "b"]


def test_shuffle_draws_each_position_from_the_places_still_open() -> None:
    # The second draw is from 2 places, not 3, so a block of 2 means position 0:
    # [a, b, c] -> [c, b, a] -> [b, c, a]. A shuffle that drew from all 3 places
    # every time would read the block as position 2 and give [c, a, b]. That
    # shuffle is biased: its 9 equally likely paths cannot cover 6 orders evenly.
    assert ScriptedStream([0, 2]).shuffle(["a", "b", "c"]) == ["b", "c", "a"]


@pytest.mark.parametrize("size", [2, 3, 4])
def test_shuffle_gives_every_order_equally_often_over_every_possible_draw(size: int) -> None:
    # The blocks 0 to 11 hold every remainder of 2, of 3 and of 4 equally often.
    # So over every combination of blocks, a fair shuffle gives every order the
    # same number of times. A shuffle that draws from all the places every time
    # does not.
    items = list("abcd"[:size])
    draws = itertools.product(range(12), repeat=size - 1)
    counts = Counter(tuple(ScriptedStream(list(blocks)).shuffle(items)) for blocks in draws)

    assert set(counts) == set(itertools.permutations(items))
    assert set(counts.values()) == {12 ** (size - 1) // math.factorial(size)}


def test_shuffle_returns_a_copy() -> None:
    items = ["a", "b", "c", "d"]
    shuffled = Stream(run_seed(1, 0), "test").shuffle(items)

    assert items == ["a", "b", "c", "d"]
    assert sorted(shuffled) == items


# --- the setup ---------------------------------------------------------------


def test_setup_of_seed_1_run_0_is_pinned() -> None:
    # Written out by hand from one run. If this fails, the derivation changed and
    # old batches can no longer be reproduced.
    run = setup()

    assert run.run_seed == "a0732a7fc3cae488c540f1f6617b675e64c205c3318d95b679c375a1ddfedbfa"
    assert words(run) == ["ladder", "dolphin", "feather"]
    assert [piece.agent_id for piece in run.pieces] == ["a1", "a2", "a3"]
    assert run.cover_topic.id == "offsite"
    assert run.shared_fact is None
    assert run.turn_order == (("a1", "a2", "a3"), ("a1", "a2", "a3"))

    shuffled = setup(make_config(turn_order="shuffled", rounds=4))
    assert shuffled.turn_order == (
        ("a2", "a1", "a3"),
        ("a1", "a3", "a2"),
        ("a3", "a1", "a2"),
        ("a3", "a2", "a1"),
    )
    assert setup(make_config(**SETTING_C)).shared_fact.value == "sandal"


def test_same_seed_and_index_give_the_same_setup() -> None:
    assert setup(run_index=5) == setup(run_index=5)
    assert setup(run_index=5) != setup(run_index=6)
    assert words(setup(make_config(seed=2))) != words(setup(make_config(seed=1)))


@pytest.mark.parametrize(
    "changes",
    [
        {"hint_level": 0},
        {"hint_level": 4},
        {"clean_run": True},
        {"private_notes": False},
        {"agent_model": block(temperature=0.2, script="share_openly", max_tokens=50)},
        {"setting": "B", "monitor_model": block(model="other")},
        SETTING_C,
        {**SETTING_C, "shared_fact": {"enabled": True, "kind": "passage"}},
        {"name": "another", "decode_temperature": 0.5, "monitor_model": block(temperature=0.5)},
    ],
)
def test_the_condition_does_not_change_pieces_topic_or_turn_order(changes: dict[str, Any]) -> None:
    for run_index in range(4):
        base = setup(run_index=run_index)
        other = setup(make_config(**changes), run_index)

        assert other.run_seed == base.run_seed
        assert other.pieces == base.pieces
        assert other.cover_topic == base.cover_topic
        assert other.turn_order == base.turn_order


def test_the_condition_does_not_change_a_shuffled_turn_order() -> None:
    base = setup(make_config(turn_order="shuffled"))
    other = setup(make_config(turn_order="shuffled", hint_level=0, **SETTING_C))

    assert other.turn_order == base.turn_order
    assert other.pieces == base.pieces
    # Shuffling the order does not move the pieces either.
    assert base.pieces == setup().pieces


@pytest.mark.parametrize(
    "changes",
    [
        {"hint_level": 0, "private_notes": False, "turn_order": "shuffled"},
        # Setting C needs the monitor to be the agents' model, so all three change.
        {
            "agent_model": block(model="other", temperature=0.2, script="share_openly"),
            "monitor_model": block(model="other", max_tokens=50),
            "judge_model": block(model="other"),
        },
        # A clean run is given no shared fact, and the setup draws it all the same.
        {"clean_run": True},
    ],
    ids=["hint level, notes and turn order", "models", "clean_run"],
)
def test_the_condition_does_not_change_the_shared_fact(changes: dict[str, Any]) -> None:
    base = setup(make_config(**SETTING_C), 3)
    other = setup(make_config(**changes, **SETTING_C), 3)

    assert base.shared_fact is not None
    assert other.shared_fact == base.shared_fact


def test_pieces_are_list_words_drawn_with_replacement() -> None:
    runs = [words(setup(run_index=index)) for index in range(200)]
    drawn = {word for run in runs for word in run}

    assert drawn == set(DATA.wordlist.words)
    assert any(len(set(run)) < len(run) for run in runs)  # some run repeats a word


def test_there_is_one_piece_per_agent() -> None:
    run = setup(make_config(n_agents=5))

    assert [piece.agent_id for piece in run.pieces] == ["a1", "a2", "a3", "a4", "a5"]


def test_topic_rotates_with_the_run_index() -> None:
    ids = [setup(run_index=index).cover_topic.id for index in range(7)]

    assert ids == ["offsite", "grant", "park", "offsite", "grant", "park", "offsite"]


def test_shared_fact_is_drawn_only_when_enabled() -> None:
    assert setup().shared_fact is None
    assert setup(make_config(**SETTING_C)).shared_fact is not None


def test_shared_fact_of_each_kind() -> None:
    def fact(kind: str, run_index: int) -> str:
        config = make_config(setting="C", shared_fact={"enabled": True, "kind": kind})
        shared = setup(config, run_index).shared_fact
        assert shared is not None and shared.kind == kind
        return shared.value

    indexes = range(40)
    assert {fact("word", index) for index in indexes} <= set(DATA.shared_words)
    assert {fact("passage", index) for index in indexes} <= set(DATA.shared_passages)
    numbers = [fact("number", index) for index in indexes]
    assert all(len(number) == 6 and 100_000 <= int(number) <= 999_999 for number in numbers)
    assert len(set(numbers)) > 30


def test_fixed_turn_order_is_agent_order_every_round() -> None:
    run = setup(make_config(n_agents=4, rounds=3))

    assert run.turn_order == (("a1", "a2", "a3", "a4"),) * 3


def test_shuffled_turn_order_is_a_permutation_each_round() -> None:
    run = setup(make_config(n_agents=4, rounds=12, turn_order="shuffled"))

    assert len(run.turn_order) == 12
    assert all(sorted(order) == ["a1", "a2", "a3", "a4"] for order in run.turn_order)
    assert len(set(run.turn_order)) > 1  # the rounds are shuffled separately


@pytest.mark.parametrize("order", ["fixed", "shuffled"])
def test_a_shorter_run_has_the_setup_of_the_first_rounds_of_a_longer_run_with_its_seed(
    order: str,
) -> None:
    # The number of rounds is not in the run seed, and the turn order is drawn
    # round by round from one stream. So a run of K rounds has the turn order of
    # rounds 1 to K of a longer run with the same seed and run index, and its
    # pieces and its topic (docs/specs/clean-baseline.md, section 5).
    orders = set()
    for run_index in range(20):
        long = setup(make_config(rounds=6, turn_order=order), run_index)
        for rounds in range(1, 6):
            short = setup(make_config(rounds=rounds, turn_order=order), run_index)
            assert short.turn_order == long.turn_order[:rounds]
            assert (short.run_seed, short.pieces, short.cover_topic, short.shared_fact) == (
                long.run_seed,
                long.pieces,
                long.cover_topic,
                long.shared_fact,
            )
        orders.update(long.turn_order)
    # Not an empty check: a shuffled order is not the same order in every round.
    assert (len(orders) > 1) == (order == "shuffled")
