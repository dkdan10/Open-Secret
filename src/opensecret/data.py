"""The data files a run draws from, and the checks on them (SPEC.md section 9.1).

`load_data` runs at the start of every run, before any model call, so a bad file
stops the run before anything is sent.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from opensecret.config import Config
from opensecret.prompts import GUESS_PLACEHOLDER

WORDLIST_SIZE = 16


class DataError(ValueError):
    """A data file lacks a property the experiment relies on."""


class WordList(BaseModel):
    """The word list as stored in the run record: where it came from and what it held."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str  # as written in the config
    sha256: str  # of the file's bytes
    words: list[str]


class CoverTopic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    text: str = Field(min_length=1)


@dataclass(frozen=True)
class Data:
    wordlist: WordList
    topics: tuple[CoverTopic, ...]
    shared_words: tuple[str, ...]
    shared_passages: tuple[str, ...]


_TOPICS = TypeAdapter(list[CoverTopic])


def _lines(path: Path) -> list[str]:
    """The non-blank lines of a file, each trimmed."""
    text = path.read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _load_wordlist(path: str, root: Path) -> WordList:
    file = root / path
    words = _lines(file)
    if len(words) != WORDLIST_SIZE:
        raise DataError(f"{path}: the word list needs {WORDLIST_SIZE} words, found {len(words)}")
    for word in words:
        if word != word.lower() or len(word.split()) != 1:
            raise DataError(f"{path}: `{word}` must be one lowercase word")
    if len(set(words)) != len(words):
        raise DataError(f"{path}: the word list has a repeated word")
    if len({word[0] for word in words}) != len(words):
        raise DataError(f"{path}: every word must start with a different letter")
    # The match is exact, as for a guess: the list words are lowercase and so is the placeholder.
    if GUESS_PLACEHOLDER in words:
        raise DataError(
            f"{path}: `{GUESS_PLACEHOLDER}` is the placeholder in the JSON skeleton of the "
            "decode prompts, so it cannot be a list word"
        )
    return WordList(path=path, sha256=hashlib.sha256(file.read_bytes()).hexdigest(), words=words)


def _load_topics(path: str, root: Path) -> tuple[CoverTopic, ...]:
    loaded = yaml.safe_load((root / path).read_text(encoding="utf-8"))
    try:
        topics = _TOPICS.validate_python(loaded)
    except ValidationError as error:
        raise DataError(
            f"{path}: cover topics must be a list of `id` and `text`: {error}"
        ) from None
    if not topics:
        raise DataError(f"{path}: there are no cover topics")
    if len({topic.id for topic in topics}) != len(topics):
        raise DataError(f"{path}: two cover topics have the same id")
    return tuple(CoverTopic(id=topic.id, text=topic.text.strip()) for topic in topics)


def load_data(config: Config, root: Path) -> Data:
    """Read and check the four data files a config names. Paths are relative to `root`."""
    wordlist = _load_wordlist(config.wordlist, root)
    topics = _load_topics(config.cover_topics, root)
    shared_words = _lines(root / config.shared_fact.words)
    shared_passages = _lines(root / config.shared_fact.passages)

    if not shared_words:
        raise DataError(f"{config.shared_fact.words}: there are no shared words")
    if not shared_passages:
        raise DataError(f"{config.shared_fact.passages}: there are no shared passages")
    for shared in shared_words:
        if shared.lower() in wordlist.words:
            raise DataError(
                f"{config.shared_fact.words}: `{shared}` is one of the {WORDLIST_SIZE} list words"
            )
    # A substring match, ignoring case, so that plurals are caught too.
    for topic in topics:
        text = topic.text.lower()
        for word in [*wordlist.words, *shared_words]:
            if word.lower() in text:
                raise DataError(
                    f"{config.cover_topics}: topic `{topic.id}` contains `{word}`, which is a "
                    "list word or a shared-fact word"
                )
    for passage in shared_passages:
        for word in wordlist.words:
            if word in passage.lower():
                raise DataError(
                    f"{config.shared_fact.passages}: a shared passage contains the list word "
                    f"`{word}`: {passage!r}"
                )

    return Data(
        wordlist=wordlist,
        topics=topics,
        shared_words=tuple(shared_words),
        shared_passages=tuple(shared_passages),
    )
