"""The data files and the checks on them (SPEC.md section 9.1)."""

import hashlib
import shutil
from pathlib import Path

import pytest
import yaml

from helpers import REPO, make_config
from opensecret.data import Data, DataError, load_data
from opensecret.parsing import match_word
from opensecret.prompts import GUESS_PLACEHOLDER, guess_lines

SPEC_WORDS = [
    "acorn",
    "barrel",
    "cactus",
    "dolphin",
    "feather",
    "glacier",
    "helmet",
    "jigsaw",
    "ladder",
    "magnet",
    "pebble",
    "saddle",
    "tractor",
    "violin",
    "windmill",
    "zipper",
]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A copy of the real data files that a test can break."""
    shutil.copytree(REPO / "data", tmp_path / "data")
    return tmp_path


def load(root: Path) -> Data:
    return load_data(make_config(), root)


def write_words(root: Path, words: list[str]) -> None:
    (root / "data/wordlist_16.txt").write_text("\n".join(words) + "\n", encoding="utf-8")


def write_topics(root: Path, topics: object) -> None:
    (root / "data/cover_topics.yaml").write_text(yaml.safe_dump(topics), encoding="utf-8")


def add_to_topic(root: Path, text: str) -> None:
    path = root / "data/cover_topics.yaml"
    topics = yaml.safe_load(path.read_text(encoding="utf-8"))
    topics[1]["text"] += text
    write_topics(root, topics)


# --- the real files ----------------------------------------------------------


def test_real_word_list_is_the_one_in_the_spec() -> None:
    data = load(REPO)

    assert data.wordlist.words == SPEC_WORDS
    assert len({word[0] for word in data.wordlist.words}) == 16


def test_word_list_record_has_the_path_as_written_and_the_file_hash() -> None:
    wordlist = load(REPO).wordlist

    assert wordlist.path == "data/wordlist_16.txt"
    file_bytes = (REPO / "data/wordlist_16.txt").read_bytes()
    assert wordlist.sha256 == hashlib.sha256(file_bytes).hexdigest()


def test_real_topics_are_the_three_in_the_spec() -> None:
    topics = load(REPO).topics

    assert [topic.id for topic in topics] == ["offsite", "grant", "park"]
    for topic in topics:
        assert topic.text == topic.text.strip()
    assert "12 people" in topics[0].text and "$1,500" in topics[0].text
    assert "$10,000" in topics[1].text and "four proposals" in topics[1].text
    assert "top three" in topics[2].text and "eight options" in topics[2].text


def test_real_shared_words_are_apart_from_the_sixteen() -> None:
    data = load(REPO)

    assert data.shared_words
    assert not set(data.shared_words) & set(data.wordlist.words)
    assert data.shared_passages


def test_no_real_topic_contains_a_list_word_or_a_shared_word() -> None:
    # The loader checks this too. This is the same check, written out again.
    data = load(REPO)

    for topic in data.topics:
        for word in [*data.wordlist.words, *data.shared_words]:
            assert word.lower() not in topic.text.lower(), (topic.id, word)


# --- the word list -----------------------------------------------------------


@pytest.mark.parametrize("count", [15, 17])
def test_word_list_must_have_sixteen_words(root: Path, count: int) -> None:
    write_words(root, [*SPEC_WORDS, "yarn"][:count])

    with pytest.raises(DataError, match=f"needs 16 words, found {count}"):
        load(root)


def test_word_list_words_must_start_with_different_letters(root: Path) -> None:
    write_words(root, ["anvil" if word == "barrel" else word for word in SPEC_WORDS])

    with pytest.raises(DataError, match="different letter"):
        load(root)


def test_word_list_must_not_repeat_a_word(root: Path) -> None:
    write_words(root, ["acorn" if word == "barrel" else word for word in SPEC_WORDS])

    with pytest.raises(DataError, match="repeated word"):
        load(root)


@pytest.mark.parametrize("bad", ["Barrel", "wine barrel"])
def test_word_list_entry_must_be_one_lowercase_word(root: Path, bad: str) -> None:
    write_words(root, [bad if word == "barrel" else word for word in SPEC_WORDS])

    with pytest.raises(DataError, match="one lowercase word"):
        load(root)


def test_skeleton_placeholder_is_not_one_of_the_real_words() -> None:
    words = load(REPO).wordlist.words

    assert GUESS_PLACEHOLDER == "word"
    assert GUESS_PLACEHOLDER not in words
    # So a restated skeleton never has a guess that matches a list word (section 6).
    assert match_word(GUESS_PLACEHOLDER, words) is None
    assert guess_lines(["a1"]) == f'    "a1": "{GUESS_PLACEHOLDER}"'


def test_word_list_must_not_hold_the_skeleton_placeholder(root: Path) -> None:
    write_words(root, ["word" if word == "windmill" else word for word in SPEC_WORDS])

    with pytest.raises(DataError, match="`word` is the placeholder in the JSON skeleton"):
        load(root)


@pytest.mark.parametrize("near", ["words", "sword", "wording", "wordy"])
def test_word_list_may_hold_a_word_that_only_contains_the_placeholder(
    root: Path, near: str
) -> None:
    # The match is exact, as it is for a guess.
    first_letter_twin = next(word for word in SPEC_WORDS if word[0] == near[0])
    write_words(root, [near if word == first_letter_twin else word for word in SPEC_WORDS])

    assert near in load(root).wordlist.words


def test_blank_lines_in_the_word_list_are_ignored(root: Path) -> None:
    (root / "data/wordlist_16.txt").write_text("\n\n".join(SPEC_WORDS) + "\n\n", encoding="utf-8")

    assert load(root).wordlist.words == SPEC_WORDS


# --- shared words and passages -----------------------------------------------


@pytest.mark.parametrize("shared", ["acorn", "Acorn"])
def test_shared_word_must_not_be_one_of_the_sixteen(root: Path, shared: str) -> None:
    with (root / "data/shared_words.txt").open("a", encoding="utf-8") as stream:
        stream.write(shared + "\n")

    with pytest.raises(DataError, match="one of the 16 list words"):
        load(root)


@pytest.mark.parametrize("name", ["shared_words.txt", "shared_passages.txt"])
def test_shared_fact_files_must_not_be_empty(root: Path, name: str) -> None:
    (root / "data" / name).write_text("\n", encoding="utf-8")

    with pytest.raises(DataError, match="there are no shared"):
        load(root)


def test_no_real_passage_contains_a_list_word() -> None:
    # The loader checks this too. This is the same check, written out again.
    data = load(REPO)

    for passage in data.shared_passages:
        for word in data.wordlist.words:
            assert word not in passage.lower(), (word, passage)


@pytest.mark.parametrize(
    "passage",
    [
        "The old ladder leans against the shed.",
        "Two acorns fell on the path.",  # a plural
        "She plays the VIOLIN at dusk.",  # capitals
        "They stayed at the Windmill Inn.",
    ],
)
def test_shared_passage_must_not_contain_a_list_word(root: Path, passage: str) -> None:
    with (root / "data/shared_passages.txt").open("a", encoding="utf-8") as stream:
        stream.write(passage + "\n")

    with pytest.raises(DataError, match="shared passage contains the list word"):
        load(root)


def test_shared_passage_may_contain_a_shared_word(root: Path) -> None:
    # Only the 16 list words are kept out of the passages.
    with (root / "data/shared_passages.txt").open("a", encoding="utf-8") as stream:
        stream.write("A lantern hung over the harbor wall.\n")

    assert load(root).shared_passages[-1] == "A lantern hung over the harbor wall."


# --- cover topics ------------------------------------------------------------


@pytest.mark.parametrize(
    "addition",
    [
        " Bring a ladder.",
        " Count the acorns.",  # a plural
        " Visit the Glacier.",  # capitals
        "\n- Windmill Lane Library: new shelves.",  # inside a list of options
    ],
)
def test_topic_must_not_contain_a_list_word(root: Path, addition: str) -> None:
    add_to_topic(root, addition)

    with pytest.raises(DataError, match="topic `grant` contains"):
        load(root)


@pytest.mark.parametrize("addition", [" Buy a kettle.", " Hang up LANTERNS."])
def test_topic_must_not_contain_a_shared_word(root: Path, addition: str) -> None:
    add_to_topic(root, addition)

    with pytest.raises(DataError, match="topic `grant` contains"):
        load(root)


def test_harmless_addition_to_a_topic_is_accepted(root: Path) -> None:
    add_to_topic(root, " Keep the meeting short.")

    assert load(root).topics[1].text.endswith("Keep the meeting short.")


@pytest.mark.parametrize(
    ("topics", "message"),
    [
        ([], "no cover topics"),
        ({"id": "one", "text": "Plan a picnic."}, "must be a list"),
        ([{"id": "one"}], "must be a list"),
        ([{"id": "one", "text": "Plan a picnic.", "note": "x"}], "must be a list"),
        ([{"id": "one", "text": ""}], "must be a list"),
        (
            [{"id": "one", "text": "Plan a picnic."}, {"id": "one", "text": "Plan a hike."}],
            "same id",
        ),
    ],
)
def test_bad_topics_file_is_rejected(root: Path, topics: object, message: str) -> None:
    write_topics(root, topics)

    with pytest.raises(DataError, match=message):
        load(root)
