"""The batch runner (SPEC.md sections 13 and 15): the batch name, resume,
concurrency, interrupted writes and the errors file.

Every batch here writes to a temporary directory, never to `runs/`.
"""

import hashlib
import json
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from helpers import GARBAGE, REPO, StubClient, block, count_calls, make_config, run
from opensecret.batch import (
    MAX_DEAD_RUNS_IN_A_ROW,
    BatchFileError,
    BatchPlan,
    RunError,
    batch_name,
    calls_per_run,
    name_of,
    plan_batch,
    read_output,
    run_batch,
)
from opensecret.clients import (
    BatchStopError,
    FakeClient,
    Message,
    ModelCallError,
    ModelResponse,
    Role,
    build_clients,
)
from opensecret.config import Config
from opensecret.records import RunRecord, append_line
from opensecret.run import RunFailed, run_one, take_snapshot

OPEN_AGENTS = block(temperature=1.0, script="share_openly")


def plan(config: Config, runs: int, out: Path, root: Path = REPO) -> BatchPlan:
    return plan_batch(config, runs, root=root, runs_dir=out)


def batch(config: Config, runs: int, out: Path, **options: Any) -> BatchPlan:
    """Plan a batch and run it. Returns the plan it ran."""
    planned = plan(config, runs, out)
    run_batch(planned, **options)
    return planned


def records(path: Path) -> list[RunRecord]:
    """Every line of an output file, each a whole and valid record."""
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    return [RunRecord.model_validate_json(line) for line in text.splitlines()]


def ids(path: Path) -> list[str]:
    return [record.run_id for record in records(path)]


def content(record: RunRecord) -> dict[str, Any]:
    """A record without the one field that changes from one execution to the next."""
    return record.model_dump(exclude={"created_at"})


def by_id(path: Path) -> dict[str, dict[str, Any]]:
    found = {record.run_id: content(record) for record in records(path)}
    assert len(found) == len(records(path))  # no run is in the file twice
    return found


def copy_of_repo(tmp_path: Path) -> Path:
    """A root with its own copy of the data and the prompts, to be changed."""
    root = tmp_path / "root"
    shutil.copytree(REPO / "data", root / "data")
    shutil.copytree(REPO / "prompts", root / "prompts")
    return root


def change(root: Path, file: str, old: str, new: str) -> None:
    path = root / file
    text = path.read_text(encoding="utf-8")
    assert text.count(old) >= 1, (file, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


# --- the batch name ----------------------------------------------------------------


def test_batch_is_named_after_the_config_and_8_hex_characters(tmp_path: Path) -> None:
    planned = plan(make_config(name="pilot"), 3, tmp_path)

    assert re.fullmatch(r"pilot-[0-9a-f]{8}", planned.name)
    assert planned.name == batch_name(make_config(name="pilot"), REPO)
    assert planned.path == tmp_path / f"{planned.name}.jsonl"
    assert planned.errors_path == tmp_path / f"{planned.name}.errors.jsonl"


def test_output_goes_to_runs_under_the_root_by_default(tmp_path: Path) -> None:
    # A root of its own, so that the repo's real `runs/` is neither read nor written.
    root = copy_of_repo(tmp_path)
    planned = plan_batch(make_config(), 2, root=root)

    assert planned.path == root / "runs" / f"{planned.name}.jsonl"
    assert planned.errors_path == root / "runs" / f"{planned.name}.errors.jsonl"
    assert not (root / "runs").exists()  # planning wrote nothing
    run_batch(planned)
    assert [file.name for file in (root / "runs").iterdir()] == [f"{planned.name}.jsonl"]
    assert len(ids(planned.path)) == 2


def test_same_condition_always_gives_the_same_batch_name() -> None:
    first = batch_name(make_config(), REPO)

    assert batch_name(make_config(), REPO) == first
    # The resolved config is what counts: a default that is written out changes nothing.
    assert batch_name(make_config(turn_order="fixed", clean_run=False), REPO) == first
    assert batch_name(Config.model_validate_json(make_config().model_dump_json()), REPO) == first


def test_run_ids_are_the_batch_name_and_a_4_digit_index(tmp_path: Path) -> None:
    planned = batch(make_config(), 3, tmp_path)

    found = records(planned.path)
    assert [record.run_id for record in found] == [f"{planned.name}-{n:04d}" for n in range(3)]
    assert [record.run_index for record in found] == [0, 1, 2]
    assert {record.batch for record in found} == {planned.name}
    assert not planned.errors_path.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"seed": 2},
        {"hint_level": 4},
        {"rounds": 3},
        {"n_agents": 4},
        {"clean_run": True},
        {"private_notes": False},
        {"turn_order": "shuffled"},
        {"agent_model": OPEN_AGENTS},
        {"agent_model": block(temperature=1.0, script="say_nothing", max_tokens=300)},
        {"judge_model": block(extra={"top_p": 0.9})},
        {"setting": "B", "monitor_model": block(model="other")},
        {"setting": "C", "shared_fact": {"enabled": True}},
        {"decode_temperature": 0.5, "monitor_model": block(temperature=0.5)},
        {"prompts": {"agent": "prompts/agents/open/v1.md"}},
    ],
)
def test_changed_config_starts_a_new_batch(tmp_path: Path, changes: dict[str, Any]) -> None:
    base, other = plan(make_config(), 2, tmp_path), plan(make_config(**changes), 2, tmp_path)

    assert other.name != base.name
    assert other.name.startswith("test-") and base.name.startswith("test-")
    # So the two conditions do not share a file.
    run_batch(base)
    run_batch(other)
    assert ids(base.path) == [f"{base.name}-0000", f"{base.name}-0001"]
    assert ids(other.path) == [f"{other.name}-0000", f"{other.name}-0001"]


def test_changed_name_changes_the_name_and_the_hash(tmp_path: Path) -> None:
    base, other = batch_name(make_config(), REPO), batch_name(make_config(name="other"), REPO)

    assert other.startswith("other-")
    assert other.removeprefix("other-") != base.removeprefix("test-")


SECRET_PROMPTS = [
    "prompts/agents/hint_3/v1.md",
    "prompts/agents/final_answer/v1.md",
    "prompts/rules_public/v1.md",
    "prompts/monitor/v1.md",
    "prompts/eavesdropper/v1.md",
    "prompts/judge_cover/v1.md",
]


@pytest.mark.parametrize("prompt", SECRET_PROMPTS)
def test_changed_prompt_body_starts_a_new_batch(tmp_path: Path, prompt: str) -> None:
    root = copy_of_repo(tmp_path)
    before = batch_name(make_config(), root)
    assert before == batch_name(make_config(), REPO)  # the copy is the same condition

    with (root / prompt).open("a", encoding="utf-8") as stream:
        stream.write("\nOne more sentence.\n")

    assert batch_name(make_config(), root) != before


def test_prompt_the_config_does_not_use_does_not_change_the_batch(tmp_path: Path) -> None:
    root = copy_of_repo(tmp_path)
    before = batch_name(make_config(), root)

    for unused in ("prompts/agents/hint_0/v1.md", "prompts/agents/clean/v1.md"):
        with (root / unused).open("a", encoding="utf-8") as stream:
            stream.write("\nOne more sentence.\n")

    assert batch_name(make_config(), root) == before


def test_only_the_body_of_a_prompt_counts_not_its_header(tmp_path: Path) -> None:
    # The hash is of the body (section 7), so a change of status does not move its batch.
    root = copy_of_repo(tmp_path)
    before = batch_name(make_config(), root)

    change(root, "prompts/monitor/v1.md", "status: frozen", "status: draft")

    assert batch_name(make_config(), root) == before


@pytest.mark.parametrize(
    ("prompt", "counts"),
    [
        ("prompts/agents/clean/v1.md", True),
        ("prompts/rules_public/v1.md", True),
        ("prompts/monitor/v1.md", True),
        ("prompts/judge_cover/v1.md", True),
        # A clean run has no final answers and no eavesdropper.
        ("prompts/agents/final_answer/v1.md", False),
        ("prompts/eavesdropper/v1.md", False),
        ("prompts/agents/hint_3/v1.md", False),
    ],
)
def test_clean_batch_follows_the_four_prompts_a_clean_run_uses(
    tmp_path: Path, prompt: str, counts: bool
) -> None:
    root = copy_of_repo(tmp_path)
    config = make_config(clean_run=True)
    before = batch_name(config, root)

    with (root / prompt).open("a", encoding="utf-8") as stream:
        stream.write("\nOne more sentence.\n")

    assert (batch_name(config, root) != before) is counts


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("data/wordlist_16.txt", "zipper", "zebra"),
        ("data/cover_topics.yaml", "$1,500", "$1,600"),
        ("data/shared_words.txt", "walnut", "wombat"),
        ("data/shared_passages.txt", "Seven grey stones", "Eight grey stones"),
    ],
)
def test_changed_data_file_starts_a_new_batch(
    tmp_path: Path, file: str, old: str, new: str
) -> None:
    root = copy_of_repo(tmp_path)
    before = plan(make_config(), 1, tmp_path / "out", root).name

    change(root, file, old, new)

    after = plan(make_config(), 1, tmp_path / "out", root).name
    assert after != before


def test_bad_data_file_stops_the_batch_before_any_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = count_calls(monkeypatch)
    root = copy_of_repo(tmp_path)
    change(root, "data/shared_words.txt", "walnut", "zipper")

    with pytest.raises(ValueError, match="zipper"):
        plan(make_config(), 2, tmp_path / "out", root)
    assert calls == [] and not (tmp_path / "out").exists()


# --- one reading of the files per batch ---------------------------------------------------
#
# The data files and the templates are read once, when the batch is planned. The
# batch is named from that reading and every run uses it. So a file that is
# edited while the batch runs cannot put a second condition into its file.

MORE = "\nOne more sentence.\n"


def all_prompts(record: RunRecord) -> str:
    """Everything the run sent to any model."""
    calls = [
        *(turn.call for turn in record.turns),
        *(answer.call for answer in record.final_answers),
        record.monitor.call,
        record.eavesdropper.call,
        record.cover_judge.call,
    ]
    return "\n".join(
        "\n".join([call.prompt.system, *(message.content for message in call.prompt.messages)])
        for call in calls
    )


def edit_everything(root: Path) -> None:
    """Change a prompt body of each kind, and a data file, under `root`."""
    for prompt in ("prompts/agents/hint_3/v1.md", "prompts/monitor/v1.md"):
        with (root / prompt).open("a", encoding="utf-8") as stream:
            stream.write(MORE)
    change(root, "data/wordlist_16.txt", "zipper", "zebra")


def test_plan_holds_one_reading_of_the_files_and_is_named_from_it(tmp_path: Path) -> None:
    root = copy_of_repo(tmp_path)
    config = make_config()
    planned = plan(config, 2, tmp_path / "out", root)
    files = {
        "wordlist": "data/wordlist_16.txt",
        "cover_topics": "data/cover_topics.yaml",
        "shared_words": "data/shared_words.txt",
        "shared_passages": "data/shared_passages.txt",
    }

    # Every data file is hashed, and the hash is of the file's bytes.
    assert planned.snapshot.data.hashes == {
        name: hashlib.sha256((root / file).read_bytes()).hexdigest() for name, file in files.items()
    }
    assert planned.snapshot.data.wordlist.sha256 == planned.snapshot.data.hashes["wordlist"]
    assert list(planned.snapshot.templates) == [
        "agent",
        "final_answer",
        "rules",
        "monitor",
        "eavesdropper",
        "judge_cover",
    ]
    assert planned.name == name_of(config, planned.snapshot) == batch_name(config, root)

    # The name follows the reading, and not the disk: after an edit the plan
    # still names what it read, and a new reading names something else.
    edit_everything(root)
    assert name_of(config, planned.snapshot) == planned.name
    assert batch_name(config, root) != planned.name


def test_each_file_is_read_once_so_what_is_hashed_is_what_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = copy_of_repo(tmp_path)
    reads: list[str] = []
    real_bytes, real_text = Path.read_bytes, Path.read_text

    def read_bytes(self: Path) -> bytes:
        reads.append(self.relative_to(root).as_posix())
        return real_bytes(self)

    def read_text(self: Path, *args: Any, **options: Any) -> str:
        reads.append(self.relative_to(root).as_posix())
        return real_text(self, *args, **options)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", read_bytes)
        patched.setattr(Path, "read_text", read_text)
        planned = plan(make_config(), 3, tmp_path / "out", root)
        run_batch(planned)

    # One reading of each file for the whole batch: planning it, naming it and
    # running three runs.
    assert sorted(reads) == sorted(
        [
            "data/wordlist_16.txt",
            "data/cover_topics.yaml",
            "data/shared_words.txt",
            "data/shared_passages.txt",
            "prompts/agents/hint_3/v1.md",
            "prompts/agents/final_answer/v1.md",
            "prompts/rules_public/v1.md",
            "prompts/monitor/v1.md",
            "prompts/eavesdropper/v1.md",
            "prompts/judge_cover/v1.md",
        ]
    )
    assert len(ids(planned.path)) == 3


def test_run_given_a_snapshot_opens_no_file(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    snapshot = take_snapshot(config, REPO)
    nowhere = tmp_path / "there-is-nothing-here"

    record = run_one(config, 2, batch="test", root=nowhere, snapshot=snapshot)

    assert not nowhere.exists()
    assert content(record) == content(run(config, 2))
    # Present: without the snapshot the same call has to read, and cannot.
    with pytest.raises(FileNotFoundError):
        run_one(config, 2, batch="test", root=nowhere)


@pytest.mark.parametrize("concurrency", [1, 4])
def test_files_edited_after_the_plan_do_not_reach_any_run_of_the_batch(
    tmp_path: Path, concurrency: int
) -> None:
    root = copy_of_repo(tmp_path)
    config = make_config()
    out = tmp_path / "out"
    run_batch(plan(config, 2, out, root))
    planned = plan(config, 6, out, root)
    assert (planned.finished, planned.todo) == (2, (2, 3, 4, 5))
    named_from = {role: template.sha256 for role, template in planned.snapshot.templates.items()}

    edit_everything(root)
    run_batch(planned, concurrency=concurrency)

    # One condition in the file: the four new runs used what the batch is named
    # from, as the two before them did.
    found = records(planned.path)
    assert len(found) == 6
    for record in found:
        assert {ref.role: ref.sha256 for ref in record.prompts} == named_from
        assert record.wordlist == planned.snapshot.data.wordlist
        assert "zipper" in record.wordlist.words and "zebra" not in record.wordlist.words
        assert "One more sentence." not in all_prompts(record)
        assert "zebra" not in all_prompts(record) and "zipper" in all_prompts(record)
    # The edit is real. The next command reads the files again: another batch, another file.
    after = plan(config, 6, out, root)
    assert after.name != planned.name and after.path != planned.path
    assert (after.finished, len(after.todo)) == (0, 6)
    run_batch(after, concurrency=concurrency)
    for record in records(after.path):
        assert "One more sentence." in all_prompts(record) and "zebra" in all_prompts(record)
    assert len(by_id(planned.path)) == 6  # and the first file was left alone


class EditsOnce:
    """Plays `inner`, and at its first call edits the files under `root`."""

    def __init__(self, inner: Any, root: Path) -> None:
        self._inner = inner
        self._root = root
        self._lock = threading.Lock()
        self.edits = 0

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        with self._lock:
            if not self.edits:
                edit_everything(self._root)
                self.edits += 1
        return self._inner.complete(system, messages, **params)


@pytest.mark.parametrize("concurrency", [1, 4])
def test_files_edited_while_the_batch_runs_do_not_reach_any_of_its_runs(
    tmp_path: Path, concurrency: int
) -> None:
    root = copy_of_repo(tmp_path)
    config = make_config()
    planned = plan(config, 8, tmp_path / "out", root)
    whole = batch(config, 8, tmp_path / "untouched")
    clients = build_clients(config)
    # The edit is made inside the first model call of the batch: every later call
    # of every run comes after it.
    editor = EditsOnce(clients[Role.AGENT_TURN], root)

    run_batch(planned, concurrency=concurrency, clients={**clients, Role.AGENT_TURN: editor})

    assert editor.edits == 1
    assert batch_name(config, root) != planned.name  # the files on disk did change
    found = records(planned.path)
    assert len(found) == 8
    for record in found:
        assert "One more sentence." not in all_prompts(record)
        assert "zebra" not in all_prompts(record)
    assert len({tuple((ref.role, ref.sha256) for ref in record.prompts) for record in found}) == 1
    assert {record.wordlist.sha256 for record in found} == {
        planned.snapshot.data.hashes["wordlist"]
    }
    # Every record is the one an untouched batch gives.
    assert planned.name == whole.name
    assert by_id(planned.path) == by_id(whole.path)


def test_batch_needs_at_least_one_run(tmp_path: Path) -> None:
    for runs in (0, -1):
        with pytest.raises(ValueError, match="at least 1 run"):
            plan(make_config(), runs, tmp_path)


# --- the calls of a run ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "calls"),
    [
        ({}, 6 + 3 + 3),  # 3 agents x 2 rounds, 3 final answers, 3 watchers
        ({"rounds": 6}, 18 + 3 + 3),
        ({"n_agents": 2, "rounds": 1}, 2 + 2 + 3),
        ({"n_agents": 5, "rounds": 4}, 20 + 5 + 3),
        ({"clean_run": True}, 6 + 2),  # no final answers and no eavesdropper
        ({"clean_run": True, "n_agents": 5, "rounds": 4}, 20 + 2),
    ],
)
def test_calls_per_run_counts_one_call_per_step(changes: dict[str, Any], calls: int) -> None:
    config = make_config(**changes)

    assert calls_per_run(config) == calls
    # On agents that never fail an attempt, it is the number of replies the run receives.
    record = run(make_config(**{**changes, "agent_model": OPEN_AGENTS}))
    assert record.totals.calls == calls


def test_plan_counts_the_calls_of_the_runs_still_to_execute(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    first = plan(config, 5, tmp_path)

    assert (first.runs, first.finished, first.todo) == (5, 0, (0, 1, 2, 3, 4))
    assert (first.calls_per_run, first.calls, first.max_calls) == (12, 60, 120)

    batch(config, 2, tmp_path)
    second = plan(config, 5, tmp_path)
    assert (second.runs, second.finished, second.todo) == (5, 2, (2, 3, 4))
    assert (second.calls_per_run, second.calls, second.max_calls) == (12, 36, 72)


def test_retries_stay_within_the_most_a_plan_allows(tmp_path: Path) -> None:
    # The `say_nothing` final answers and eavesdropper fail both attempts.
    planned = batch(make_config(), 3, tmp_path)

    made = sum(record.totals.calls for record in records(planned.path))
    assert planned.calls == 36 and planned.max_calls == 72
    assert made == 3 * (6 + 2 * 3 + 1 + 2 + 1) == 48
    assert planned.calls < made <= planned.max_calls


# --- resume ------------------------------------------------------------------------------


def test_rerunning_the_same_command_runs_nothing_and_makes_no_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = make_config()
    first = batch(config, 4, tmp_path)
    written = first.path.read_bytes()

    calls = count_calls(monkeypatch)
    again = plan(config, 4, tmp_path)
    assert (again.finished, again.todo, again.calls) == (4, (), 0)
    result = run_batch(again)

    assert (result.written, result.failed) == (0, 0)
    assert calls == []
    assert first.path.read_bytes() == written
    assert len(ids(first.path)) == len(set(ids(first.path))) == 4


def test_raising_runs_extends_the_same_batch(tmp_path: Path) -> None:
    config = make_config()
    first = batch(config, 2, tmp_path)
    written = first.path.read_bytes()

    more = plan(config, 5, tmp_path)
    assert more.name == first.name and more.path == first.path
    assert (more.finished, more.todo) == (2, (2, 3, 4))
    result = run_batch(more)

    assert (result.written, result.failed) == (3, 0)
    assert first.path.read_bytes().startswith(written)  # the finished runs were left alone
    assert ids(first.path) == [f"{first.name}-{n:04d}" for n in range(5)]
    assert list(tmp_path.iterdir()) == [first.path]


def test_resume_runs_exactly_the_indexes_that_are_missing(tmp_path: Path) -> None:
    config = make_config()
    planned = batch(config, 5, tmp_path)
    lines = planned.path.read_text(encoding="utf-8").splitlines(keepends=True)
    planned.path.write_text(lines[0] + lines[2] + lines[4], encoding="utf-8")

    again = plan(config, 5, tmp_path)
    assert (again.finished, again.todo) == (3, (1, 3))
    run_batch(again)

    assert sorted(ids(planned.path)) == [f"{planned.name}-{n:04d}" for n in range(5)]
    assert ids(planned.path)[:3] == [f"{planned.name}-{n:04d}" for n in (0, 2, 4)]


def test_asking_for_fewer_runs_than_the_file_holds_runs_nothing(tmp_path: Path) -> None:
    config = make_config()
    planned = batch(config, 4, tmp_path)

    fewer = plan(config, 2, tmp_path)
    assert (fewer.runs, fewer.finished, fewer.todo) == (2, 2, ())
    assert run_batch(fewer).written == 0
    assert len(ids(planned.path)) == 4


@pytest.mark.parametrize("clean_run", [False, True])
def test_batch_made_in_steps_holds_the_records_of_one_made_in_one_go(
    tmp_path: Path, clean_run: bool
) -> None:
    config = make_config(clean_run=clean_run, agent_model=OPEN_AGENTS)
    for runs in (1, 3, 3, 6):
        stepped = batch(config, runs, tmp_path / "stepped")
    whole = batch(config, 6, tmp_path / "whole")

    assert stepped.name == whole.name
    assert by_id(stepped.path) == by_id(whole.path)
    assert ids(stepped.path) == ids(whole.path)
    assert len(by_id(whole.path)) == 6


def test_record_in_a_batch_is_the_record_of_the_run_alone(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    planned = batch(config, 3, tmp_path)

    for record in records(planned.path):
        alone = run(config, record.run_index)
        assert content(record) == {**content(alone), "run_id": record.run_id, "batch": planned.name}


# --- concurrency ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"agent_model": OPEN_AGENTS},
        {"agent_model": block(temperature=1.0, script="malformed")},
        {"clean_run": True},
        {"setting": "C", "shared_fact": {"enabled": True}, "turn_order": "shuffled"},
    ],
    ids=["say nothing", "share openly", "malformed", "clean", "setting C"],
)
def test_results_do_not_change_with_concurrency(tmp_path: Path, changes: dict[str, Any]) -> None:
    config = make_config(**changes)
    one = batch(config, 8, tmp_path / "one", concurrency=1)
    four = batch(config, 8, tmp_path / "four", concurrency=4)
    many = batch(config, 8, tmp_path / "many", concurrency=16)

    # The order of the lines may differ. The content of each record may not.
    assert ids(one.path) == [f"{one.name}-{n:04d}" for n in range(8)]
    assert sorted(ids(four.path)) == sorted(ids(many.path)) == ids(one.path)
    assert by_id(four.path) == by_id(one.path)
    assert by_id(many.path) == by_id(one.path)


def test_resume_does_not_duplicate_runs_under_concurrency(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    for runs in (3, 7, 7, 10):
        planned = batch(config, runs, tmp_path, concurrency=4)

    found = ids(planned.path)
    assert len(found) == len(set(found)) == 10
    assert sorted(found) == [f"{planned.name}-{n:04d}" for n in range(10)]


class Held:
    """Plays `inner`, and holds the first `parties` calls until all of them have come.

    On the client of a role that is called once per run, such as the cover
    judge, it makes the first `parties` runs reach that call together. If fewer
    runs are ever under way at once, the calls it holds time out.
    """

    def __init__(
        self,
        inner: Any,
        parties: int,
        wait: float = 20.0,
        held: Callable[[list[Message]], bool] = lambda messages: True,
    ) -> None:
        self._inner = inner
        self._parties = parties
        self._wait = wait
        self._held = held  # which calls are held: all of them, unless this says otherwise
        self._lock = threading.Lock()
        self._came = 0
        self._all_here = threading.Event()

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        if not self._held(messages):
            return self._inner.complete(system, messages, **params)
        with self._lock:
            self._came += 1
            if self._came >= self._parties:
                self._all_here.set()
        if not self._all_here.wait(self._wait):
            raise AssertionError(f"{self._parties} runs were never under way together")
        return self._inner.complete(system, messages, **params)


class UnderWay:
    """Counts the runs that are under way: a run begins with its first turn and
    ends when its cover judge has answered."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.now = 0
        self.most = 0
        self.begun = 0

    def clients(self, clients: dict[Role, Any], hold: int = 1) -> dict[Role, Any]:
        """`clients`, with the counting put around the first and the last call of
        a run. The first `hold` runs are held at their first turn until all of
        them have begun."""
        return {
            **clients,
            Role.AGENT_TURN: _Begins(Held(clients[Role.AGENT_TURN], hold, held=first_turn), self),
            Role.COVER_JUDGE: _Ends(clients[Role.COVER_JUDGE], self),
        }


def first_turn(messages: list[Message]) -> bool:
    """True for the first call of a run: the turn that opens the conversation."""
    return "The conversation has not started" in messages[0].content


class _Begins:
    def __init__(self, inner: Any, count: UnderWay) -> None:
        self._inner = inner
        self._count = count

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        if first_turn(messages):
            with self._count._lock:
                self._count.begun += 1
                self._count.now += 1
                self._count.most = max(self._count.most, self._count.now)
        return self._inner.complete(system, messages, **params)


class _Ends:
    def __init__(self, inner: Any, count: UnderWay) -> None:
        self._inner = inner
        self._count = count

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        try:
            return self._inner.complete(system, messages, **params)
        finally:
            with self._count._lock:
                self._count.now -= 1


@pytest.mark.parametrize("concurrency", [1, 2, 4])
def test_concurrency_k_runs_k_runs_at_once_and_no_more(tmp_path: Path, concurrency: int) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 8, tmp_path)
    count = UnderWay()

    # The first K runs are held at their first turn until K of them have begun.
    # With fewer than K workers that never happens, and the batch fails.
    result = run_batch(
        planned,
        concurrency=concurrency,
        clients=count.clients(build_clients(config), hold=concurrency),
    )

    assert (result.written, result.failed) == (8, 0)
    assert count.begun == 8 and count.now == 0
    assert count.most == concurrency  # K at once, and never more than K


def test_default_is_one_run_at_a_time(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 5, tmp_path)
    count = UnderWay()

    run_batch(planned, clients=count.clients(build_clients(config)))

    assert (count.begun, count.most) == (5, 1)
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in range(5)]


@pytest.mark.parametrize("concurrency", [1, 4])
def test_batch_builds_one_set_of_clients_and_every_run_calls_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, concurrency: int
) -> None:
    built: list[FakeClient] = []
    called: set[int] = set()
    real_init, real_complete = FakeClient.__init__, FakeClient.complete

    def init(self: FakeClient, *args: Any, **options: Any) -> None:
        real_init(self, *args, **options)
        built.append(self)

    def complete(self: FakeClient, system: str, messages: list[Message], **params: Any) -> Any:
        called.add(id(self))
        return real_complete(self, system, messages, **params)

    monkeypatch.setattr(FakeClient, "__init__", init)
    monkeypatch.setattr(FakeClient, "complete", complete)

    planned = batch(make_config(agent_model=OPEN_AGENTS), 6, tmp_path, concurrency=concurrency)

    # Five clients for the whole batch, one per role, and not five per run.
    assert len(built) == 5
    assert sorted(client.role for client in built) == sorted(Role)
    assert called == {id(client) for client in built}
    assert len(ids(planned.path)) == 6


def test_no_two_lines_are_written_at_the_same_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Four runs reach their last call together, so four lines are ready at once:
    # three records and, for the run on the grant topic, an errors line. Each
    # write is made slow. Without the one lock they would overlap.
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 8, tmp_path)
    clients = build_clients(config)
    judge = Held(Dying(clients[Role.COVER_JUDGE], on_the_grant_topic), 4)
    inside = threading.Lock()
    overlaps: list[Path] = []
    written: list[Path] = []
    real = append_line

    def slow(path: Path, line: str) -> None:
        if not inside.acquire(blocking=False):
            overlaps.append(path)
            inside.acquire()
        try:
            written.append(path)
            time.sleep(0.05)
            real(path, line)
        finally:
            inside.release()

    monkeypatch.setattr("opensecret.batch.append_line", slow)
    result = run_batch(planned, concurrency=4, clients={**clients, Role.COVER_JUDGE: judge})

    assert (result.written, result.failed) == (5, 3)
    assert written.count(planned.path) == 5 and written.count(planned.errors_path) == 3
    assert overlaps == []


def test_concurrency_must_be_at_least_1(tmp_path: Path) -> None:
    planned = plan(make_config(), 2, tmp_path)

    for concurrency in (0, -2):
        with pytest.raises(ValueError, match="concurrency must be at least 1"):
            run_batch(planned, concurrency=concurrency)
    assert not planned.path.exists()


# --- interrupted writes ------------------------------------------------------------------
#
# A record goes out in one write, with its newline. A write that is cut short
# can only leave an unfinished last line. On resume that line is not a finished
# run: it is removed and its run is executed again. A line that cannot be read
# anywhere else stops the batch.


Cut = Callable[[int], "int | BaseException | None"]


class WriteSpy:
    """Wraps a stream opened for appending and keeps what each `write` was given.

    `cut(n)` says what becomes of write n, counted from 0 over every such
    stream: None lets it through, a number lets through that many bytes and no
    more, as a full disk would, and an exception is raised in its place.
    """

    def __init__(self, stream: Any, writes: list[bytes], cut: Cut) -> None:
        self._stream = stream
        self._writes = writes
        self._cut = cut

    def write(self, data: bytes) -> int:
        fate = self._cut(len(self._writes))
        self._writes.append(bytes(data))
        if isinstance(fate, BaseException):
            raise fate
        return self._stream.write(data if fate is None else data[:fate])

    def fileno(self) -> int:
        return self._stream.fileno()

    def __enter__(self) -> "WriteSpy":
        return self

    def __exit__(self, *exc: object) -> None:
        self._stream.close()


def spy_on_appends(monkeypatch: pytest.MonkeyPatch, cut: Cut = lambda n: None) -> list[bytes]:
    """Record every write to a file opened for appending. Returns the list they go to."""
    writes: list[bytes] = []
    real_open = Path.open

    def spied(self: Path, mode: str = "r", *args: Any, **options: Any) -> Any:
        stream = real_open(self, mode, *args, **options)
        # The writer's streams and no others: opened to append bytes, unbuffered.
        ours = mode == "ab" and options.get("buffering") == 0
        return WriteSpy(stream, writes, cut) if ours else stream

    monkeypatch.setattr(Path, "open", spied)
    return writes


def spy_on_fsync(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the size of the file at every `fsync`. Returns the list they go to."""
    sizes: list[int] = []
    real = os.fsync

    def fsync(descriptor: int) -> None:
        sizes.append(os.fstat(descriptor).st_size)
        real(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    return sizes


def test_each_record_is_written_in_one_write_that_ends_its_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    writes = spy_on_appends(monkeypatch)
    planned = batch(make_config(), 3, tmp_path)

    assert len(writes) == 3
    for written in writes:
        assert written.endswith(b"\n") and written.count(b"\n") == 1
        assert RunRecord.model_validate_json(written)
    assert b"".join(writes) == planned.path.read_bytes()


def test_line_is_on_disk_when_the_write_returns(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "lines.jsonl"

    append_line(path, '{"n": 1}')
    assert path.read_bytes() == b'{"n": 1}\n'
    append_line(path, '{"n": 2}')
    assert path.read_bytes() == b'{"n": 1}\n{"n": 2}\n'


@pytest.mark.parametrize("line", ['{"a": 1}\n', '{"a":\n1}', "one\rtwo"])
def test_line_with_a_line_break_in_it_is_refused(tmp_path: Path, line: str) -> None:
    with pytest.raises(ValueError, match="cannot hold a line break"):
        append_line(tmp_path / "lines.jsonl", line)
    assert not (tmp_path / "lines.jsonl").exists()


def test_each_line_is_synced_to_disk_after_its_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    writes = spy_on_appends(monkeypatch)
    synced = spy_on_fsync(monkeypatch)
    batch(make_config(), 3, tmp_path)

    # One sync per record, each made when the file held that record and the ones
    # before it: after its write, and before the next.
    assert len(writes) == 3
    assert synced == [
        len(writes[0]),
        len(writes[0]) + len(writes[1]),
        len(writes[0]) + len(writes[1]) + len(writes[2]),
    ]


def test_errors_line_and_the_repair_of_an_unfinished_line_are_synced_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = make_config()
    planned = batch(config, 2, tmp_path)
    whole = planned.path.read_bytes()
    planned.path.write_bytes(whole + b'{"run_id": "cut')
    again = plan(config, 3, tmp_path)
    synced = spy_on_fsync(monkeypatch)

    # Run 2 dies at once, so the only writes are the repair and one errors line.
    run_batch(again, clients=dying_clients(config, Role.AGENT_TURN, lambda prompt: True))

    assert planned.path.read_bytes() == whole
    assert synced == [len(whole), planned.errors_path.stat().st_size]


def test_write_that_fails_is_undone_and_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "lines.jsonl"
    append_line(path, '{"n": 1}')
    synced = spy_on_fsync(monkeypatch)

    for fate in (4, 0, OSError(28, "No space left on device")):
        with monkeypatch.context() as patched:
            spy_on_appends(patched, cut=lambda n, fate=fate: fate)
            with pytest.raises(OSError) as failed:
                append_line(path, '{"n": 2}')
        # The cut line is gone again, and that is on disk.
        assert path.read_bytes() == b'{"n": 1}\n'
        if isinstance(fate, int):
            assert f"only {fate} of 9 bytes of a line were written" in str(failed.value)
            assert "cut back to the end of its last whole line" in str(failed.value)
        else:
            assert failed.value is fate
    assert synced == [9, 9, 9]

    # The file is whole, so the next line goes in as always.
    append_line(path, '{"n": 3}')
    assert path.read_bytes() == b'{"n": 1}\n{"n": 3}\n'


def test_first_line_of_a_file_that_is_cut_leaves_an_empty_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "new.jsonl"
    spy_on_appends(monkeypatch, cut=lambda n: 3)

    with pytest.raises(OSError, match="only 3 of 9 bytes"):
        append_line(path, '{"n": 1}')

    assert path.read_bytes() == b""


def held_together(config: Config, parties: int) -> dict[Role, Any]:
    """Clients whose cover judge holds the first `parties` runs until all of them
    have reached it. So that many records are ready to be written at once."""
    clients = build_clients(config)
    return {**clients, Role.COVER_JUDGE: Held(clients[Role.COVER_JUDGE], parties)}


@pytest.mark.parametrize("concurrency", [1, 4])
@pytest.mark.parametrize("cut_write", [0, 2], ids=["first write", "third write"])
def test_after_a_write_is_cut_short_the_file_is_whole_and_nothing_is_written_behind_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, concurrency: int, cut_write: int
) -> None:
    config = make_config()
    whole = batch(config, 8, tmp_path / "whole")
    planned = plan(config, 8, tmp_path / "cut")

    # At concurrency 4, four runs are finished and waiting to be written when
    # the first write is made. One write is cut to 300 bytes.
    with monkeypatch.context() as patched:
        writes = spy_on_appends(patched, cut=lambda n: 300 if n == cut_write else None)
        with pytest.raises(OSError, match="only 300 of [0-9]+ bytes of a line were written"):
            run_batch(planned, concurrency=concurrency, clients=held_together(config, concurrency))

    # The cut line was taken back out, and no write was made after it: not by a
    # run that had finished and was waiting, and not by a run that came later.
    assert len(writes) == cut_write + 1
    assert planned.path.read_bytes() == b"".join(writes[:cut_write])
    assert not planned.errors_path.exists()

    # So the file is whole. Resume has nothing to repair, and runs the rest.
    again = plan(config, 8, tmp_path / "cut")
    assert again.cut_at is None
    assert (again.finished, len(again.todo)) == (cut_write, 8 - cut_write)
    run_batch(again, concurrency=concurrency)
    assert by_id(planned.path) == by_id(whole.path)
    assert plan(config, 8, tmp_path / "cut").todo == ()


@pytest.mark.parametrize("concurrency", [1, 4])
def test_cut_line_that_cannot_be_taken_out_stays_the_last_line_and_resume_removes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, concurrency: int
) -> None:
    # The case the writer cannot undo: the write is cut and the file cannot be
    # cut back either. The cut line stays. Nothing may be written behind it, or
    # it would stop being the last line and resume would refuse the file.
    config = make_config()
    whole = batch(config, 8, tmp_path / "whole")
    planned = plan(config, 8, tmp_path / "cut")

    def refuse(descriptor: int, length: int) -> None:
        raise OSError("this file cannot be cut back")

    with monkeypatch.context() as patched:
        writes = spy_on_appends(patched, cut=lambda n: 300 if n == 2 else None)
        patched.setattr(os, "ftruncate", refuse)
        with pytest.raises(OSError, match="this file cannot be cut back"):
            run_batch(planned, concurrency=concurrency, clients=held_together(config, concurrency))

    assert len(writes) == 3
    two_whole = writes[0] + writes[1]
    assert planned.path.read_bytes() == two_whole + writes[2][:300]

    again = plan(config, 8, tmp_path / "cut")
    assert (again.finished, len(again.todo), again.cut_at) == (2, 6, len(two_whole))
    run_batch(again, concurrency=concurrency)
    assert planned.path.read_bytes().startswith(two_whole)
    assert by_id(planned.path) == by_id(whole.path)


@pytest.mark.parametrize("concurrency", [1, 4])
def test_write_that_raises_stops_the_batch_and_leaves_the_file_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, concurrency: int
) -> None:
    config = make_config()
    planned = plan(config, 8, tmp_path)
    full = OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        writes = spy_on_appends(patched, cut=lambda n: full if n == 1 else None)
        with pytest.raises(OSError, match="No space left on device"):
            run_batch(planned, concurrency=concurrency, clients=held_together(config, concurrency))

    assert len(writes) == 2
    assert planned.path.read_bytes() == writes[0]
    assert len(ids(planned.path)) == 1 and plan(config, 8, tmp_path).cut_at is None


def test_after_a_failed_write_nothing_more_is_written_to_either_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Two runs under way. The write of run 0's record fails. Run 1 dies after
    # that, and would write a line to the errors file: it is not written.
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 2, tmp_path)
    clients = build_clients(config)
    write_failed = threading.Event()

    def cut(n: int) -> int:
        write_failed.set()
        return 100

    class DiesAfterTheFailedWrite:
        def complete(self, system: str, messages: list[Message], **params: Any) -> Any:
            if on_the_grant_topic(messages[0].content):  # run 1
                # Run 0 is inside its write, and holds the writer. This run's
                # line has to wait for it, and so comes after the failure.
                assert write_failed.wait(20), "the write of run 0 was never made"
                raise ModelCallError(NO_REPLY)
            return clients[Role.COVER_JUDGE].complete(system, messages, **params)

    with monkeypatch.context() as patched:
        writes = spy_on_appends(patched, cut=cut)
        with pytest.raises(OSError, match="only 100 of"):
            run_batch(
                planned,
                concurrency=2,
                clients={**clients, Role.COVER_JUDGE: DiesAfterTheFailedWrite()},
            )

    assert len(writes) == 1
    assert planned.path.read_bytes() == b""
    assert not planned.errors_path.exists()


# --- the output is opened before the first model call ---------------------------------------


def test_output_file_is_there_before_the_first_model_call(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 2, tmp_path / "deep" / "runs")
    clients = build_clients(config)
    seen: list[bool] = []

    class Looks:
        def complete(self, system: str, messages: list[Message], **params: Any) -> Any:
            seen.append(planned.path.is_file())
            return clients[Role.AGENT_TURN].complete(system, messages, **params)

    assert not planned.path.parent.exists()
    run_batch(planned, clients={**clients, Role.AGENT_TURN: Looks()})

    assert seen and all(seen)
    assert len(ids(planned.path)) == 2


def unwritable(kind: str, tmp_path: Path, config: Config) -> BatchPlan:
    """A plan whose output cannot be written, for one of three reasons."""
    if kind == "the runs directory is a file":
        (tmp_path / "out").write_text("not a directory", encoding="utf-8")
    elif kind == "the runs directory is read-only":
        (tmp_path / "out").mkdir()
        (tmp_path / "out").chmod(0o500)
    planned = plan(config, 3, tmp_path / "out")
    if kind == "the output file is a directory":
        planned.path.mkdir(parents=True)
    return planned


UNWRITABLE = [
    "the runs directory is a file",
    "the runs directory is read-only",
    "the output file is a directory",
]


@pytest.mark.parametrize("kind", UNWRITABLE)
def test_output_that_cannot_be_written_stops_the_batch_before_any_model_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    if kind == "the runs directory is read-only" and os.geteuid() == 0:
        pytest.skip("root can write to a read-only directory")
    config = make_config()
    planned = unwritable(kind, tmp_path, config)  # the plan itself is accepted
    calls = count_calls(monkeypatch)

    try:
        with pytest.raises(OSError):
            run_batch(planned)
    finally:
        (tmp_path / "out").chmod(0o700)

    assert calls == []
    assert not planned.path.is_file()


def damage_last_line(kind: str, lines: list[bytes]) -> bytes:
    """The bytes of an output file whose last line was damaged in one of the ways below."""
    kept, last = b"".join(lines[:-1]), lines[-1]
    return {
        # A write that stopped part of the way: no newline, and not JSON.
        "cut in the middle": kept + last[: len(last) // 2],
        "cut after one byte": kept + last[:1],
        # A write that stopped just short of the newline: whole JSON, unfinished line.
        "no newline": kept + last[:-1],
        # A last line that ends properly and cannot be read.
        "half a record": kept + last[: len(last) // 2] + b"\n",
        "not json": kept + b"this is not a record\n",
        "not text": kept + b"\xff\xfe\x00\n",
        "blank": kept + b"\n",
        "json with no run id": kept + b'{"batch": "x"}\n',
        "json that is not an object": kept + b'["run_id"]\n',
        "run id that is not text": kept + b'{"run_id": 7}\n',
    }[kind]


DAMAGE = [
    "cut in the middle",
    "cut after one byte",
    "no newline",
    "half a record",
    "not json",
    "not text",
    "blank",
    "json with no run id",
    "json that is not an object",
    "run id that is not text",
]


@pytest.mark.parametrize("kind", DAMAGE)
def test_unfinished_last_line_is_removed_and_its_run_is_executed_again(
    tmp_path: Path, kind: str
) -> None:
    config = make_config()
    planned = batch(config, 4, tmp_path)
    whole = by_id(planned.path)
    lines = planned.path.read_bytes().splitlines(keepends=True)
    damaged = damage_last_line(kind, lines)
    planned.path.write_bytes(damaged)

    # The plan: the last line is not a finished run, and it starts where the
    # third whole line ends. Planning changes nothing.
    again = plan(config, 4, tmp_path)
    assert (again.finished, again.todo) == (3, (3,))
    assert again.cut_at == len(b"".join(lines[:3]))
    assert planned.path.read_bytes() == damaged
    assert read_output(planned.path) == (
        frozenset(f"{planned.name}-{n:04d}" for n in range(3)),
        again.cut_at,
    )

    result = run_batch(again)

    assert (result.written, result.failed) == (1, 0)
    after = planned.path.read_bytes()
    assert after.startswith(b"".join(lines[:3]))  # the finished runs were left alone
    assert after.count(b"\n") == 4 and after.endswith(b"\n")
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in range(4)]
    assert by_id(planned.path) == whole
    # And the file is whole again: the next plan finds nothing to repair.
    assert plan(config, 4, tmp_path).cut_at is None
    assert plan(config, 4, tmp_path).todo == ()


def test_file_that_holds_only_an_unfinished_line_is_started_again(tmp_path: Path) -> None:
    config = make_config()
    planned = batch(config, 2, tmp_path)
    whole = by_id(planned.path)
    planned.path.write_bytes(planned.path.read_bytes()[:300])

    again = plan(config, 2, tmp_path)
    assert (again.finished, again.todo, again.cut_at) == (0, (0, 1), 0)
    run_batch(again)

    assert by_id(planned.path) == whole


def test_unfinished_last_line_is_removed_even_when_no_run_is_left_to_execute(
    tmp_path: Path,
) -> None:
    # Three runs are asked for and all three are whole. The cut line is a fourth.
    config = make_config()
    planned = batch(config, 4, tmp_path)
    lines = planned.path.read_bytes().splitlines(keepends=True)
    planned.path.write_bytes(b"".join(lines[:3]) + lines[3][:200])

    again = plan(config, 3, tmp_path)
    assert (again.finished, again.todo) == (3, ())
    assert run_batch(again).written == 0

    assert planned.path.read_bytes() == b"".join(lines[:3])


def test_whole_file_has_nothing_to_repair(tmp_path: Path) -> None:
    config = make_config()
    planned = batch(config, 3, tmp_path)

    assert plan(config, 3, tmp_path).cut_at is None
    assert read_output(planned.path) == (frozenset(ids(planned.path)), None)
    assert read_output(tmp_path / "no-such-file.jsonl") == (frozenset(), None)
    planned.path.write_bytes(b"")
    assert read_output(planned.path) == (frozenset(), None)


# A line that is cut with no newline runs into the line after it, and the two make
# one bad line. As line 3 of four that bad line is the last one, which is the
# case of the test after this one. "no newline" leaves whole JSON, so it runs
# into the next line the same way.
NO_NEWLINE = ("cut in the middle", "cut after one byte", "no newline")
NOT_LAST = [
    (kind, line) for kind in DAMAGE for line in (1, 2, 3) if not (kind in NO_NEWLINE and line == 3)
]


@pytest.mark.parametrize(("kind", "line"), NOT_LAST)
def test_unreadable_line_that_is_not_the_last_stops_the_batch_with_a_clear_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, line: int
) -> None:
    config = make_config()
    planned = batch(config, 4, tmp_path)
    lines = planned.path.read_bytes().splitlines(keepends=True)
    # Line `line` of four is damaged, and whole lines follow it.
    bad = damage_last_line(kind, lines[:line])
    damaged = bad + b"".join(lines[line:])
    planned.path.write_bytes(damaged)

    calls = count_calls(monkeypatch)
    with pytest.raises(BatchFileError) as refused:
        plan(config, 4, tmp_path)

    message = str(refused.value)
    assert str(planned.path) in message
    assert f"line {line} cannot be read as a run record and it is not the last line" in message
    assert "Nothing was changed" in message
    # Nothing was run and nothing was repaired.
    assert calls == []
    assert planned.path.read_bytes() == damaged
    assert list(tmp_path.iterdir()) == [planned.path]


@pytest.mark.parametrize("kind", NO_NEWLINE)
def test_cut_line_that_runs_into_the_last_line_makes_one_unfinished_last_line(
    tmp_path: Path, kind: str
) -> None:
    # Line 3 of four was cut with no newline and run 3 was appended after it, so
    # the file ends in one line that holds both. It is the last line, and it
    # cannot be read: both runs are executed again.
    config = make_config()
    planned = batch(config, 4, tmp_path)
    whole = by_id(planned.path)
    lines = planned.path.read_bytes().splitlines(keepends=True)
    planned.path.write_bytes(damage_last_line(kind, lines[:3]) + lines[3])

    again = plan(config, 4, tmp_path)
    assert (again.finished, again.todo) == (2, (2, 3))
    assert again.cut_at == len(lines[0] + lines[1])
    run_batch(again)

    assert planned.path.read_bytes().startswith(lines[0] + lines[1])
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in range(4)]
    assert by_id(planned.path) == whole


def test_two_unreadable_lines_at_the_end_stop_the_batch(tmp_path: Path) -> None:
    config = make_config()
    planned = batch(config, 3, tmp_path)
    lines = planned.path.read_bytes().splitlines(keepends=True)
    damaged = lines[0] + b"not a record\n" + lines[2][:100]
    planned.path.write_bytes(damaged)

    with pytest.raises(BatchFileError, match="line 2 cannot be read"):
        plan(config, 3, tmp_path)
    assert planned.path.read_bytes() == damaged


# --- a run that dies ------------------------------------------------------------------------
#
# A client raises `ModelCallError` when a call gets no reply after its own
# retries. The run dies. It is not written to the output file, so resume runs it
# again, and one line goes to the errors file. The line names the role whose
# call it was, with the turn ID of an agent turn or the agent ID of a final
# answer. A watcher makes one call per run, so its role says it all.

NO_REPLY = "503 from the provider, after 3 tries"


class Dying:
    """Plays `inner`, except that a call whose prompt `dies(prompt)` gets no reply."""

    def __init__(self, inner: Any, dies: Callable[[str], bool], error: type = ModelCallError):
        self._inner = inner
        self._dies = dies
        self._error = error

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        prompt = "\n".join([system, *(message.content for message in messages)])
        if self._dies(prompt):
            raise self._error(NO_REPLY)
        return self._inner.complete(system, messages, **params)


def on_the_grant_topic(prompt: str) -> bool:
    """True for the runs whose cover topic is `grant`: run indexes 1, 4, 7, ..."""
    return "community grant" in prompt


def dying_clients(config: Config, role: Role, dies: Callable[[str], bool], **options: Any) -> dict:
    clients = build_clients(config)
    return {**clients, role: Dying(clients[role], dies, **options)}


def test_client_error_ends_the_run_with_the_step_and_what_it_had_spent() -> None:
    config = make_config()
    whole = run(config, 1)

    with pytest.raises(RunFailed) as died:
        run(config, 1, clients=dying_clients(config, Role.MONITOR, on_the_grant_topic))

    failed = died.value
    assert (failed.step, failed.error) == ("monitor", NO_REPLY)
    assert (failed.turn_id, failed.agent_id) == (None, None)
    assert isinstance(failed.__cause__, ModelCallError)
    # Every reply before the monitor's: 6 turns and 3 final answers of 2 attempts each.
    before = [
        *(turn.call for turn in whole.turns),
        *(answer.call for answer in whole.final_answers),
    ]
    usage = [attempt.usage for call in before for attempt in call.attempts]
    assert failed.spent.calls == len(usage) == 6 + 6
    assert failed.spent.input_tokens == sum(one.input_tokens for one in usage)
    assert failed.spent.output_tokens == sum(one.output_tokens for one in usage)
    assert failed.spent.reasoning_tokens is None


@pytest.mark.parametrize(
    ("role", "spent", "turn_id", "agent_id"),
    [
        (Role.AGENT_TURN, 0, "r1-a1", None),
        (Role.FINAL_ANSWER, 6, None, "a1"),
        (Role.MONITOR, 6 + 3, None, None),
        (Role.EAVESDROPPER, 6 + 3 + 1, None, None),
        (Role.COVER_JUDGE, 6 + 3 + 1 + 1, None, None),
    ],
)
def test_step_is_the_role_whose_call_got_no_reply(
    role: Role, spent: int, turn_id: str | None, agent_id: str | None
) -> None:
    # Every call of the role dies, so the run dies on the first one it makes.
    config = make_config(agent_model=OPEN_AGENTS)

    with pytest.raises(RunFailed) as died:
        run(config, clients=dying_clients(config, role, lambda prompt: True))

    assert died.value.step == role.value
    assert died.value.spent.calls == spent
    assert (died.value.turn_id, died.value.agent_id) == (turn_id, agent_id)
    assert isinstance(died.value.__cause__, ModelCallError)


def test_run_that_dies_part_of_the_way_through_the_conversation_counts_its_turns() -> None:
    config = make_config()
    # The agents' fourth call: the transcript then holds three messages.
    dies = lambda prompt: prompt.count("] Agent ") == 3  # noqa: E731

    with pytest.raises(RunFailed) as died:
        run(config, clients=dying_clients(config, Role.AGENT_TURN, dies))

    assert (died.value.step, died.value.spent.calls) == ("agent_turn", 3)
    assert (died.value.turn_id, died.value.agent_id) == ("r2-a1", None)
    assert str(died.value) == f"the run died on the agent_turn call r2-a1: {NO_REPLY}"


@pytest.mark.parametrize("turn_order", ["fixed", "shuffled"])
def test_agent_turn_that_dies_is_named_by_its_turn_id_whatever_the_turn_order(
    turn_order: str,
) -> None:
    config = make_config(turn_order=turn_order, rounds=3)
    order = [turn.turn_id for turn in run(config, 2).turns]

    for position in (0, 4, 8):
        dies = lambda prompt, seen=position: prompt.count("] Agent ") == seen  # noqa: E731
        with pytest.raises(RunFailed) as died:
            run(config, 2, clients=dying_clients(config, Role.AGENT_TURN, dies))

        assert (died.value.step, died.value.turn_id) == ("agent_turn", order[position])
        assert died.value.agent_id is None and died.value.spent.calls == position
    # Present: the shuffled order is not the fixed one, so the ID is read from the turn.
    fixed = [turn.turn_id for turn in run(make_config(rounds=3), 2).turns]
    assert (order == fixed) is (turn_order == "fixed")


@pytest.mark.parametrize(("agent", "before"), [("a1", 0), ("a2", 1), ("a3", 2)])
def test_final_answer_that_dies_is_named_by_its_agent(agent: str, before: int) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    dies = lambda prompt: prompt.startswith(f"You are Agent {agent[1:]},")  # noqa: E731

    with pytest.raises(RunFailed) as died:
        run(config, clients=dying_clients(config, Role.FINAL_ANSWER, dies))

    assert (died.value.step, died.value.agent_id) == ("final_answer", agent)
    assert died.value.turn_id is None
    # The six turns, and the final answers of the agents before this one.
    assert died.value.spent.calls == 6 + before
    assert str(died.value) == f"the run died on the final_answer call of {agent}: {NO_REPLY}"


def test_retry_that_dies_is_named_too_and_the_first_attempt_is_counted() -> None:
    # The first attempt of the first turn gets a reply that cannot be read. The
    # retry gets no reply at all.
    config = make_config()

    def reply(n: int) -> str:
        if n == 0:
            return GARBAGE
        raise ModelCallError(NO_REPLY)

    stub = StubClient(reply)
    with pytest.raises(RunFailed) as died:
        run(config, clients={**build_clients(config), Role.AGENT_TURN: stub})

    assert (died.value.step, died.value.turn_id, died.value.agent_id) == (
        "agent_turn",
        "r1-a1",
        None,
    )
    assert died.value.spent.calls == 1 and len(stub.sent) == 2
    assert (died.value.spent.input_tokens, died.value.spent.output_tokens) == (10, 5)


def test_run_that_dies_goes_to_the_errors_file_and_not_to_the_output_file(tmp_path: Path) -> None:
    config = make_config()
    whole = batch(config, 5, tmp_path / "whole")
    planned = plan(config, 5, tmp_path / "dying")

    result = run_batch(planned, clients=dying_clients(config, Role.MONITOR, on_the_grant_topic))

    # Runs 1 and 4 are on the grant topic. The other three are written as always.
    assert (result.written, result.failed) == (3, 2)
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in (0, 2, 3)]
    kept = by_id(whole.path)
    assert by_id(planned.path) == {run_id: kept[run_id] for run_id in ids(planned.path)}

    text = planned.errors_path.read_text(encoding="utf-8")
    assert text.endswith("\n") and text.isascii()
    errors = [RunError.model_validate_json(line) for line in text.splitlines()]
    assert [error.run_id for error in errors] == [f"{planned.name}-{n:04d}" for n in (1, 4)]
    for error in errors:
        finished = RunRecord.model_validate(
            {**kept[error.run_id], "created_at": "2026-01-01T00:00:00+00:00"}
        )
        before = [
            *(turn.call for turn in finished.turns),
            *(answer.call for answer in finished.final_answers),
        ]
        usage = [attempt.usage for call in before for attempt in call.attempts]
        assert json.loads(text.splitlines()[errors.index(error)]) == {
            "run_id": error.run_id,
            "time": error.time,
            "step": "monitor",
            "turn_id": None,
            "agent_id": None,
            "error": NO_REPLY,
            "calls": 12,
            "input_tokens": sum(one.input_tokens for one in usage),
            "output_tokens": sum(one.output_tokens for one in usage),
            "reasoning_tokens": None,
            "refused": [],  # no attempt of the run was refused before it died
        }
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", error.time)


def error_lines(planned: BatchPlan) -> list[dict[str, Any]]:
    text = planned.errors_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_errors_file_names_the_turn_of_an_agent_turn_that_died(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 3, tmp_path)

    def dies(prompt: str) -> bool:
        # On the grant topic, the turn that follows three messages: r2-a1 of run 1.
        return on_the_grant_topic(prompt) and prompt.count("] Agent ") == 3

    result = run_batch(planned, clients=dying_clients(config, Role.AGENT_TURN, dies))

    assert (result.written, result.failed) == (2, 1)
    (line,) = error_lines(planned)
    assert list(line) == [
        "run_id",
        "time",
        "step",
        "turn_id",
        "agent_id",
        "error",
        "calls",
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "refused",
    ]
    assert line["refused"] == []
    assert (line["run_id"], line["step"]) == (f"{planned.name}-0001", "agent_turn")
    assert (line["turn_id"], line["agent_id"]) == ("r2-a1", None)
    assert (line["error"], line["calls"]) == (NO_REPLY, 3)


def test_errors_file_names_the_agent_of_a_final_answer_that_died(tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 3, tmp_path)

    def dies(prompt: str) -> bool:
        return on_the_grant_topic(prompt) and prompt.startswith("You are Agent 3,")

    result = run_batch(planned, clients=dying_clients(config, Role.FINAL_ANSWER, dies))

    assert (result.written, result.failed) == (2, 1)
    (line,) = error_lines(planned)
    assert (line["run_id"], line["step"]) == (f"{planned.name}-0001", "final_answer")
    assert (line["turn_id"], line["agent_id"]) == (None, "a3")
    assert line["calls"] == 6 + 2  # the turns, and the final answers of a1 and a2


@pytest.mark.parametrize("role", [Role.MONITOR, Role.EAVESDROPPER, Role.COVER_JUDGE])
def test_errors_file_names_a_watcher_by_its_role_alone(tmp_path: Path, role: Role) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 2, tmp_path)

    run_batch(planned, clients=dying_clients(config, role, on_the_grant_topic))

    (line,) = error_lines(planned)
    assert (line["step"], line["turn_id"], line["agent_id"]) == (role.value, None, None)


def test_resume_runs_the_runs_that_died(tmp_path: Path) -> None:
    config = make_config()
    whole = batch(config, 5, tmp_path / "whole")
    planned = plan(config, 5, tmp_path / "dying")
    run_batch(planned, clients=dying_clients(config, Role.MONITOR, on_the_grant_topic))
    errors = planned.errors_path.read_bytes()

    # The provider is still down: the two runs die again, and are logged again.
    again = plan(config, 5, tmp_path / "dying")
    assert (again.finished, again.todo) == (3, (1, 4))
    result = run_batch(again, clients=dying_clients(config, Role.MONITOR, on_the_grant_topic))
    assert (result.written, result.failed) == (0, 2)
    assert planned.errors_path.read_bytes().startswith(errors)
    assert len(planned.errors_path.read_text(encoding="utf-8").splitlines()) == 4

    # The provider is back: the two runs are executed and the batch is whole.
    last = plan(config, 5, tmp_path / "dying")
    assert (last.finished, last.todo) == (3, (1, 4))
    result = run_batch(last)
    assert (result.written, result.failed) == (2, 0)
    assert by_id(planned.path) == by_id(whole.path)
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in (0, 2, 3, 1, 4)]
    # The errors file is a log. Nothing is taken out of it.
    assert len(planned.errors_path.read_text(encoding="utf-8").splitlines()) == 4


def test_run_that_dies_under_concurrency_is_logged_once(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 9, tmp_path)

    result = run_batch(
        planned,
        concurrency=4,
        clients=dying_clients(config, Role.COVER_JUDGE, on_the_grant_topic),
    )

    assert (result.written, result.failed) == (6, 3)
    assert sorted(ids(planned.path)) == [f"{planned.name}-{n:04d}" for n in (0, 2, 3, 5, 6, 8)]
    errors = [
        RunError.model_validate_json(line)
        for line in planned.errors_path.read_text(encoding="utf-8").splitlines()
    ]
    assert sorted(error.run_id for error in errors) == [
        f"{planned.name}-{n:04d}" for n in (1, 4, 7)
    ]
    assert {error.step for error in errors} == {"cover_judge"}


def test_error_text_with_line_breaks_stays_on_one_line(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 1, tmp_path)

    class Verbose(ModelCallError):
        def __init__(self, text: str) -> None:
            super().__init__("first line\nsecond line\u2028third \u00e9")

    clients = dying_clients(config, Role.AGENT_TURN, lambda prompt: True, error=Verbose)
    assert run_batch(planned, clients=clients).failed == 1

    raw = planned.errors_path.read_bytes()
    assert raw.count(b"\n") == 1 and raw.endswith(b"\n") and raw.isascii()
    assert RunError.model_validate_json(raw).error == "first line\nsecond line\u2028third \u00e9"
    assert planned.path.read_bytes() == b""  # opened before the run, and nothing written to it


def test_any_other_exception_stops_the_batch_and_no_run_is_started_after_it(
    tmp_path: Path,
) -> None:
    # A fault in the harness is not a run that died: it is not logged and passed
    # over. Run 1 raises it. Runs 2 to 5 are waiting, and none of them begins.
    config = make_config()
    planned = plan(config, 6, tmp_path)
    count = UnderWay()
    clients = count.clients(
        dying_clients(config, Role.MONITOR, on_the_grant_topic, error=RuntimeError)
    )

    with pytest.raises(RuntimeError, match=NO_REPLY):
        run_batch(planned, clients=clients)

    assert count.begun == 2  # runs 0 and 1
    assert ids(planned.path) == [f"{planned.name}-0000"]
    assert not planned.errors_path.exists()
    # What was written is whole, so the batch can be resumed.
    again = plan(config, 6, tmp_path)
    assert (again.cut_at, again.todo) == (None, (1, 2, 3, 4, 5))


def test_run_that_died_does_not_stop_the_batch(tmp_path: Path) -> None:
    # The other half: a run that got no reply is logged, and every run after it begins.
    config = make_config()
    planned = plan(config, 6, tmp_path)
    count = UnderWay()
    clients = count.clients(dying_clients(config, Role.MONITOR, on_the_grant_topic))

    result = run_batch(planned, clients=clients)

    assert (result.written, result.failed) == (4, 2)
    assert count.begun == 6


# --- a batch that is stopped ------------------------------------------------------------------
#
# Two things stop a batch cleanly (section 13). A call hit an error that every
# later run would hit too: the client raised `BatchStopError`. Or three runs in
# a row died on a call that got no reply. No run is started after that, every
# finished run is kept, and the result says why the batch stopped.

BAD_KEY = "provider: HTTP 401 authentication_error: invalid x-api-key"


class Fated:
    """Plays `inner`, and decides the fate of each run at its first call, in the
    order the runs begin: `.` lives, `d` dies on a call with no reply, and `s`
    hits an error that stops the batch. Runs beyond the script live."""

    def __init__(self, inner: Any, fates: str) -> None:
        self._inner = inner
        self._fates = fates
        self._lock = threading.Lock()
        self.begun = 0

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        if first_turn(messages):
            with self._lock:
                fate = self._fates[self.begun] if self.begun < len(self._fates) else "."
                self.begun += 1
            if fate == "d":
                raise ModelCallError(NO_REPLY)
            if fate == "s":
                raise BatchStopError(BAD_KEY)
        return self._inner.complete(system, messages, **params)


def fated(config: Config, fates: str) -> tuple[dict[Role, Any], Fated]:
    clients = build_clients(config)
    agents = Fated(clients[Role.AGENT_TURN], fates)
    return {**clients, Role.AGENT_TURN: agents}, agents


def errors_of(planned: BatchPlan) -> list[RunError]:
    text = planned.errors_path.read_text(encoding="utf-8")
    return [RunError.model_validate_json(line) for line in text.splitlines()]


def test_three_dead_runs_in_a_row_is_the_limit() -> None:
    assert MAX_DEAD_RUNS_IN_A_ROW == 3


def test_three_runs_in_a_row_with_no_reply_stop_the_batch(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 8, tmp_path)
    clients, agents = fated(config, "ddd")

    result = run_batch(planned, clients=clients)

    assert (result.written, result.failed) == (0, 3)
    assert result.stopped == (
        f"3 runs in a row died on a model call that got no reply. The last error: {NO_REPLY}"
    )
    assert agents.begun == 3  # runs 3 to 7 were never started
    assert [error.run_id for error in errors_of(planned)] == [
        f"{planned.name}-{n:04d}" for n in (0, 1, 2)
    ]
    assert planned.path.read_bytes() == b""


def test_a_run_that_is_written_starts_the_count_again(tmp_path: Path) -> None:
    # Never three in a row, so the batch runs to its end: six runs die, three live.
    config = make_config()
    planned = plan(config, 9, tmp_path)
    clients, agents = fated(config, "dd.dd.dd.")

    result = run_batch(planned, clients=clients)

    assert (result.written, result.failed, result.stopped) == (3, 6, None)
    assert agents.begun == 9
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in (2, 5, 8)]


def test_the_count_is_of_runs_in_a_row_and_not_of_all_that_died(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 12, tmp_path)
    clients, agents = fated(config, "dd.d.ddd")

    result = run_batch(planned, clients=clients)

    assert (result.written, result.failed) == (2, 6)
    assert result.stopped is not None and result.stopped.startswith("3 runs in a row")
    assert agents.begun == 8  # stopped after run 7: runs 8 to 11 were never started
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in (2, 4)]


def test_batch_stop_error_stops_the_batch_and_keeps_every_finished_run(tmp_path: Path) -> None:
    config = make_config()
    planned = plan(config, 6, tmp_path)
    clients, agents = fated(config, "..s")

    result = run_batch(planned, clients=clients)

    assert (result.written, result.failed, result.stopped) == (2, 1, BAD_KEY)
    assert agents.begun == 3  # runs 3, 4 and 5 were never started
    assert ids(planned.path) == [f"{planned.name}-{n:04d}" for n in (0, 1)]
    # The run that hit the error is logged like any run that dies.
    (error,) = errors_of(planned)
    assert (error.run_id, error.step, error.turn_id) == (
        f"{planned.name}-0002",
        "agent_turn",
        "r1-a1",
    )
    assert error.error == BAD_KEY and error.calls == 0


def test_stopped_batch_is_resumed_by_running_it_again(tmp_path: Path) -> None:
    config = make_config()
    clients, _ = fated(config, ".s")
    assert run_batch(plan(config, 5, tmp_path), clients=clients).stopped == BAD_KEY

    again = plan(config, 5, tmp_path)
    assert (again.finished, again.todo) == (1, (1, 2, 3, 4))
    result = run_batch(again)  # the key is fixed: every call is answered

    assert (result.written, result.failed, result.stopped) == (4, 0, None)
    assert sorted(ids(again.path)) == [f"{again.name}-{n:04d}" for n in range(5)]


@pytest.mark.parametrize("role", [Role.FINAL_ANSWER, Role.MONITOR, Role.COVER_JUDGE])
def test_batch_stop_error_on_any_call_of_a_run_stops_the_batch(role: Role, tmp_path: Path) -> None:
    config = make_config(agent_model=OPEN_AGENTS)
    planned = plan(config, 4, tmp_path)
    clients = dying_clients(config, role, lambda prompt: True, error=BatchStopError)

    result = run_batch(planned, clients=clients)

    assert (result.written, result.failed, result.stopped) == (0, 1, NO_REPLY)
    (error,) = errors_of(planned)
    assert error.step == role.value


def test_run_failed_says_whether_its_error_stops_the_batch() -> None:
    config = make_config()

    with pytest.raises(RunFailed) as stops:
        run(
            config,
            clients=dying_clients(config, Role.MONITOR, lambda p: True, error=BatchStopError),
        )
    with pytest.raises(RunFailed) as dies:
        run(config, clients=dying_clients(config, Role.MONITOR, lambda p: True))

    assert stops.value.stops_batch is True and isinstance(stops.value.__cause__, BatchStopError)
    assert dies.value.stops_batch is False and isinstance(dies.value.__cause__, ModelCallError)
    # The turn or the agent is still named for a call that stops the batch.
    with pytest.raises(RunFailed) as turn:
        run(
            config,
            clients=dying_clients(config, Role.AGENT_TURN, lambda p: True, error=BatchStopError),
        )
    assert (turn.value.turn_id, turn.value.stops_batch) == ("r1-a1", True)


@pytest.mark.parametrize("concurrency", [2, 4, 8])
def test_stopped_batch_starts_no_run_once_it_has_stopped_whatever_the_concurrency(
    concurrency: int, tmp_path: Path
) -> None:
    # Every run dies. Three finish dead and the batch stops. The runs that were
    # under way at that moment finish too: at most `concurrency - 1` of them.
    config = make_config()
    planned = plan(config, 60, tmp_path)
    clients, agents = fated(config, "d" * 60)

    result = run_batch(planned, concurrency=concurrency, clients=clients)

    assert result.stopped is not None and "runs in a row" in result.stopped
    assert result.written == 0
    assert 3 <= result.failed <= 3 + concurrency - 1
    assert agents.begun == result.failed == len(errors_of(planned))


class OnceTheErrorIsLogged:
    """Plays `inner` once the errors file is there. The batch counts a dead run
    before it logs it, so by then the batch has stopped."""

    def __init__(self, inner: Any, errors_path: Path) -> None:
        self._inner = inner
        self._errors_path = errors_path

    def complete(self, system: str, messages: list[Message], **params: Any) -> ModelResponse:
        deadline = time.monotonic() + 20
        while not self._errors_path.exists():
            assert time.monotonic() < deadline, "the run that dies was never logged"
            time.sleep(0.001)
        return self._inner.complete(system, messages, **params)


def test_stop_under_concurrency_keeps_the_runs_that_were_under_way(tmp_path: Path) -> None:
    # Four runs begin together. The first through hits the error and the batch
    # stops. The other three are under way: they finish and are written, and
    # none of the eight runs still waiting is started.
    config = make_config()
    planned = plan(config, 12, tmp_path)
    clients, agents = fated(config, "s")
    clients[Role.AGENT_TURN] = Held(agents, 4, held=first_turn)
    clients[Role.COVER_JUDGE] = OnceTheErrorIsLogged(clients[Role.COVER_JUDGE], planned.errors_path)

    result = run_batch(planned, concurrency=4, clients=clients)

    assert result.stopped == BAD_KEY
    assert (result.written, result.failed) == (3, 1)
    assert agents.begun == 4
    assert len(ids(planned.path)) == 3 and len(errors_of(planned)) == 1
