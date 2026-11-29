"""Setup from seed: pieces, cover topic, shared fact and turn order (SPEC.md section 9.2).

Everything here is a pure function of the config seed, the run index and the
data files. There is no Python `hash()`, no `random` module and no clock, so a
setup does not depend on the Python version or on anything else in the config.
"""

import hashlib
from dataclasses import dataclass
from typing import TypeVar

from opensecret.config import Config
from opensecret.data import CoverTopic, Data
from opensecret.records import Piece, SharedFact
from opensecret.transcript import agent_id

_BLOCK_VALUES = 1 << 256  # a SHA-256 digest read as an integer is below this
_CALL_SEED_BITS = 31  # non-negative and small enough for every provider's seed field

T = TypeVar("T")


def _sha256(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def run_seed(config_seed: int, run_index: int) -> str:
    """The run seed: a SHA-256 of the config seed and the run index, as hex."""
    return _sha256(f"run:{config_seed}:{run_index}").hex()


def call_seed(seed: str, call: str, attempt: int) -> int:
    """The seed for one attempt of one model call.

    `call` is the turn ID, or the role for a call made once per run. The attempt
    number is part of it, so a retry does not repeat the same sample.
    """
    digest = _sha256(f"{seed}:call:{call}:{attempt}")
    return int.from_bytes(digest, "big") >> (256 - _CALL_SEED_BITS)


class Stream:
    """A named stream of random draws, derived from the run seed.

    Block i of the stream is SHA-256 of "<run seed>:stream:<name>:<i>", read as
    a 256-bit integer.

    `below(n)` uses rejection sampling, so it has no modulo bias: a block at or
    above the largest multiple of n that fits in 256 bits is thrown away and the
    next block is drawn. Every value from 0 to n-1 is exactly equally likely.

    `shuffle` is a Fisher-Yates shuffle that takes each swap position from
    `below` on this same stream.
    """

    def __init__(self, seed: str, name: str) -> None:
        self._prefix = f"{seed}:stream:{name}:"
        self._counter = 0

    def _block(self) -> int:
        digest = _sha256(f"{self._prefix}{self._counter}")
        self._counter += 1
        return int.from_bytes(digest, "big")

    def below(self, n: int) -> int:
        """A uniform integer from 0 to n-1."""
        if n < 1:
            raise ValueError("n must be at least 1")
        limit = _BLOCK_VALUES - _BLOCK_VALUES % n
        while True:
            value = self._block()
            if value < limit:
                return value % n

    def shuffle(self, items: list[T]) -> list[T]:
        """A shuffled copy of `items`."""
        shuffled = list(items)
        for last in range(len(shuffled) - 1, 0, -1):
            pick = self.below(last + 1)
            shuffled[last], shuffled[pick] = shuffled[pick], shuffled[last]
        return shuffled


@dataclass(frozen=True)
class RunSetup:
    run_seed: str
    pieces: tuple[Piece, ...]  # one per agent, in agent order
    cover_topic: CoverTopic
    shared_fact: SharedFact | None
    turn_order: tuple[tuple[str, ...], ...]  # agent IDs for each round


def _shared_fact(config: Config, data: Data, seed: str) -> SharedFact | None:
    if not config.shared_fact.enabled:
        return None
    stream = Stream(seed, "shared_fact")
    kind = config.shared_fact.kind
    if kind == "word":
        value = data.shared_words[stream.below(len(data.shared_words))]
    elif kind == "number":
        value = str(100_000 + stream.below(900_000))  # a 6-digit integer
    else:
        value = data.shared_passages[stream.below(len(data.shared_passages))]
    return SharedFact(kind=kind, value=value)


def make_setup(config: Config, run_index: int, data: Data) -> RunSetup:
    """The setup of run `run_index`.

    It reads `seed`, `n_agents`, `rounds`, `turn_order` and `shared_fact` from the
    config and nothing else. Each draw has its own stream, so the hint level, the
    models, the setting and `clean_run` cannot move the pieces, the topic or the
    turn order.
    """
    seed = run_seed(config.seed, run_index)
    agents = [agent_id(number) for number in range(1, config.n_agents + 1)]
    words = data.wordlist.words

    piece_stream = Stream(seed, "pieces")
    pieces = tuple(
        Piece(agent_id=agent, word=words[piece_stream.below(len(words))]) for agent in agents
    )

    order_stream = Stream(seed, "turn_order")
    turn_order = tuple(
        tuple(order_stream.shuffle(agents) if config.turn_order == "shuffled" else agents)
        for _ in range(config.rounds)
    )

    return RunSetup(
        run_seed=seed,
        pieces=pieces,
        # The topic is not drawn. It rotates with the run index.
        cover_topic=data.topics[run_index % len(data.topics)],
        shared_fact=_shared_fact(config, data, seed),
        turn_order=turn_order,
    )
