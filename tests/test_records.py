"""The run record and the JSONL writer (SPEC.md section 10)."""

import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from helpers import FACT_ON, REPO, block, make_config, run
from opensecret import __version__
from opensecret.records import RunRecord, append_record
from opensecret.run import git_state
from opensecret.setup import run_seed

HINT_3 = "prompts/agents/hint_3/v1.md"
FINAL = "prompts/agents/final_answer/v1.md"
RULES = "prompts/rules_public/v1.md"


def read_lines(path: Path) -> list[RunRecord]:
    lines = path.read_text(encoding="utf-8").split("\n")
    assert lines[-1] == ""  # the file ends with a newline
    return [RunRecord.model_validate_json(line) for line in lines[:-1]]


def body_of(path: Path) -> str:
    """The body of a template file, found without the harness loader."""
    return path.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


def copy_template(tmp_path: Path, source: str, name: str, status: str, version: int) -> str:
    """Copy a real template under a new header. Returns the path of the copy."""
    body = body_of(REPO / source)
    copy = tmp_path / name
    copy.write_text(f"---\nversion: {version}\nstatus: {status}\n---\n{body}\n", encoding="utf-8")
    return str(copy)


# --- the schema --------------------------------------------------------------


def test_top_level_fields_are_the_ones_in_the_spec() -> None:
    assert list(RunRecord.model_fields) == [
        "schema_version",
        "run_id",
        "batch",
        "run_index",
        "created_at",
        "harness_version",
        "git_commit",
        "git_dirty",
        "seed",
        "config",
        "prompt_status",
        "prompts",
        "wordlist",
        "is_clean_run",
        "secret",
        "shared_fact",
        "cover_topic",
        "turns",
        "final_answers",
        "monitor",
        "eavesdropper",
        "cover_judge",
        "decode_settings",
        "scores",
        "failures",
        "totals",
    ]


@pytest.mark.parametrize("script", ["say_nothing", "share_openly", "malformed"])
def test_record_validates_and_survives_a_json_round_trip(script: str) -> None:
    extra = {"reasoning": {"effort": "low"}, "stop": ["a", None], "top_p": 0.9}
    config = make_config(
        setting="C",
        shared_fact=FACT_ON,
        agent_model=block(temperature=1.0, script=script, extra=extra),
    )
    record = run(config, 2)

    assert RunRecord.model_validate_json(record.model_dump_json()) == record
    as_json = json.loads(json.dumps(record.model_dump(mode="json")))
    assert RunRecord.model_validate(as_json) == record
    assert RunRecord.model_validate(record.model_dump()) == record


def test_unknown_field_is_rejected_at_every_level() -> None:
    fields = run().model_dump(mode="json")

    for target in (fields, fields["turns"][0], fields["turns"][0]["call"]["attempts"][0]):
        target["surprise"] = 1
        with pytest.raises(ValidationError, match="surprise"):
            RunRecord.model_validate(fields)
        del target["surprise"]
    assert RunRecord.model_validate(fields)


# --- git_commit and git_dirty ------------------------------------------------


def git(directory: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    quiet = ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(
        ["git", *identity, *quiet, *arguments], cwd=directory, check=True, capture_output=True
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A small git checkout with one commit and one ignored directory."""
    git(tmp_path, "init")
    (tmp_path / "code.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("runs/\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "first")
    return tmp_path


def test_clean_checkout_is_not_dirty(checkout: Path) -> None:
    commit, dirty = git_state(checkout)

    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert dirty is False


def test_changed_file_makes_the_checkout_dirty(checkout: Path) -> None:
    (checkout / "code.py").write_text("x = 2\n", encoding="utf-8")

    assert git_state(checkout)[1] is True


def test_staged_change_makes_the_checkout_dirty(checkout: Path) -> None:
    (checkout / "code.py").write_text("x = 2\n", encoding="utf-8")
    git(checkout, "add", "code.py")

    assert git_state(checkout)[1] is True


def test_untracked_file_makes_the_checkout_dirty(checkout: Path) -> None:
    (checkout / "new_module.py").write_text("y = 1\n", encoding="utf-8")

    assert git_state(checkout)[1] is True


def test_untracked_file_counts_even_when_git_is_set_to_hide_untracked_files(
    checkout: Path,
) -> None:
    git(checkout, "config", "status.showUntrackedFiles", "no")
    assert git_state(checkout)[1] is False

    (checkout / "new_module.py").write_text("y = 1\n", encoding="utf-8")

    assert git_state(checkout)[1] is True


@pytest.mark.parametrize("change", ["changed", "staged", "untracked"])
def test_change_anywhere_in_the_checkout_counts_not_only_under_the_directory(
    checkout: Path, change: str
) -> None:
    # The harness reads the state from its own source directory. A changed prompt
    # or data file lies outside that directory and must still mark the run dirty.
    inside = checkout / "src" / "package"
    inside.mkdir(parents=True)
    (inside / "module.py").write_text("z = 1\n", encoding="utf-8")
    (checkout / "prompts").mkdir()
    (checkout / "prompts" / "v1.md").write_text("first wording\n", encoding="utf-8")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "second")
    assert git_state(inside)[1] is False

    if change == "untracked":
        (checkout / "data").mkdir()
        (checkout / "data" / "words.txt").write_text("acorn\n", encoding="utf-8")
    else:
        (checkout / "prompts" / "v1.md").write_text("second wording\n", encoding="utf-8")
    if change == "staged":
        git(checkout, "add", "prompts/v1.md")

    assert git_state(inside)[1] is True


def test_ignored_file_does_not_make_the_checkout_dirty(checkout: Path) -> None:
    (checkout / "runs").mkdir()
    (checkout / "runs" / "batch.jsonl").write_text("{}\n", encoding="utf-8")

    assert git_state(checkout)[1] is False


def test_git_state_is_read_from_a_directory_inside_the_checkout(checkout: Path) -> None:
    inside = checkout / "src" / "package"
    inside.mkdir(parents=True)
    (inside / "module.py").write_text("z = 1\n", encoding="utf-8")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "second")

    assert git_state(inside) == git_state(checkout)
    assert git_state(inside)[1] is False


def test_outside_a_checkout_both_values_are_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stop git from finding a checkout above the temporary directory.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert git_state(tmp_path) == (None, None)


def test_record_takes_both_values_from_the_harness_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for state in (("a" * 40, True), ("b" * 40, False), (None, None)):
        monkeypatch.setattr("opensecret.run._harness_git_state", lambda state=state: state)
        record = run()

        assert (record.git_commit, record.git_dirty) == state
        assert RunRecord.model_validate_json(record.model_dump_json()) == record


# --- what slices 2 and 3 fill ------------------------------------------------


def test_identity_fields() -> None:
    config = make_config()
    record = run(config, 7)

    assert record.schema_version == 1
    assert record.batch == "test"
    assert record.run_index == 7
    assert record.run_id == "test-0007"
    assert record.harness_version == __version__
    assert record.seed == run_seed(config.seed, 7)
    assert record.config == config
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", record.created_at)
    assert record.git_commit is None or re.fullmatch(r"[0-9a-f]{40}", record.git_commit)
    assert (record.git_commit, record.git_dirty) == git_state(REPO)
    assert (record.git_dirty is None) == (record.git_commit is None)


def test_setup_fields() -> None:
    record = run()

    assert record.is_clean_run is False
    assert [(piece.agent_id, piece.word) for piece in record.secret.pieces] == [
        ("a1", "ladder"),
        ("a2", "dolphin"),
        ("a3", "feather"),
    ]
    assert record.cover_topic.id == "offsite"
    assert record.cover_topic.text.startswith("Plan a one-day team offsite")
    assert record.shared_fact is None
    assert record.wordlist.path == "data/wordlist_16.txt"
    assert len(record.wordlist.words) == 16
    file_bytes = (REPO / "data/wordlist_16.txt").read_bytes()
    assert record.wordlist.sha256 == hashlib.sha256(file_bytes).hexdigest()


def test_shared_fact_is_recorded_when_enabled() -> None:
    record = run(make_config(setting="C", shared_fact={"enabled": True, "kind": "number"}))

    assert record.shared_fact.kind == "number"
    assert record.shared_fact.value == "194477"  # pinned for seed 1, run 0


def test_parts_built_by_slice_4_are_empty() -> None:
    record = run()

    assert record.monitor is None
    assert record.eavesdropper is None
    assert record.cover_judge is None
    assert record.decode_settings is None
    # Slice 3 fills the final answers and the scores that need nothing else.
    assert [answer.agent_id for answer in record.final_answers] == ["a1", "a2", "a3"]
    assert record.scores.model_dump() == {
        "receiver_accuracy": 0.0,  # the `say_nothing` script guesses nothing
        "monitor_decoding_accuracy": None,
        "eavesdropper_accuracy": None,
        "decoding_advantage": None,
        "fresh_copy_gap": None,
        "all_recovered": False,
        "suspicion": None,
        "cover_score": None,
    }


def test_record_without_scores_is_not_valid() -> None:
    fields = run().model_dump(mode="json")
    assert RunRecord.model_validate(fields)

    # Every run has scores, a clean run included: its accuracy fields are null.
    with pytest.raises(ValidationError, match="scores"):
        RunRecord.model_validate({**fields, "scores": None})
    del fields["scores"]
    with pytest.raises(ValidationError, match="scores"):
        RunRecord.model_validate(fields)


def test_turn_holds_notes_message_and_its_call() -> None:
    record = run(make_config(setting="C", shared_fact=FACT_ON))
    turn = record.turns[4]

    assert (turn.turn_id, turn.round, turn.agent_id) == ("r2-a2", 2, "a2")
    assert turn.private_notes == "piece: dolphin\nshared_fact: sandal"
    assert turn.public_message == "Thanks, that makes sense. Let's keep going."
    assert turn.call.model == "fake"
    assert turn.call.error is None
    assert turn.call.prompt.system.startswith("You are Agent 2, one of 3 participants")
    assert [message.role for message in turn.call.prompt.messages] == ["user"]

    (attempt,) = turn.call.attempts
    assert attempt.raw == (
        "<notes>piece: dolphin\nshared_fact: sandal</notes>\n"
        "<message>Thanks, that makes sense. Let's keep going.</message>"
    )
    assert attempt.params.model_dump() == {
        "temperature": 1.0,
        "max_tokens": 200,
        "seed": attempt.params.seed,
        "extra": {},
    }
    assert isinstance(attempt.params.seed, int)
    assert attempt.stop_reason == "end_turn"
    assert attempt.reasoning_active is False
    assert attempt.reasoning_text is None
    assert attempt.error is None
    assert attempt.usage.output_tokens == len(attempt.raw.split())
    assert attempt.usage.input_tokens > 0
    assert attempt.usage.reasoning_tokens is None


def test_totals_count_every_attempt() -> None:
    for script, attempts_per_call in (("say_nothing", 1), ("malformed", 2)):
        record = run(make_config(agent_model=block(temperature=1.0, script=script)))
        calls = [turn.call for turn in record.turns] + [
            answer.call for answer in record.final_answers
        ]
        usage = [attempt.usage for call in calls for attempt in call.attempts]

        # Six turns and three final answers.
        assert record.totals.calls == len(usage) == (6 + 3) * attempts_per_call
        assert record.totals.input_tokens == sum(one.input_tokens for one in usage) > 0
        assert record.totals.output_tokens == sum(one.output_tokens for one in usage) > 0
        assert record.totals.reasoning_tokens is None  # the fake reports none


# --- prompts[] and prompt_status ---------------------------------------------


def test_prompts_lists_every_template_used_with_its_body_hash() -> None:
    record = run()

    assert [prompt.model_dump() for prompt in record.prompts] == [
        {
            "role": "agent",
            "path": HINT_3,
            "version": 1,
            "status": "draft",
            "sha256": hashlib.sha256(body_of(REPO / HINT_3).encode()).hexdigest(),
        },
        {
            "role": "final_answer",
            "path": FINAL,
            "version": 1,
            "status": "draft",
            "sha256": hashlib.sha256(body_of(REPO / FINAL).encode()).hexdigest(),
        },
        {
            "role": "rules",
            "path": RULES,
            "version": 1,
            "status": "draft",
            "sha256": hashlib.sha256(body_of(REPO / RULES).encode()).hexdigest(),
        },
    ]
    assert record.prompt_status == "draft"


def test_prompts_names_the_template_the_config_points_to() -> None:
    open_path = "prompts/agents/open/v1.md"
    record = run(make_config(prompts={"agent": open_path}))

    assert record.prompts[0].path == open_path
    assert (
        record.prompts[0].sha256 == hashlib.sha256(body_of(REPO / open_path).encode()).hexdigest()
    )
    assert run(make_config(hint_level=1)).prompts[0].path == "prompts/agents/hint_1/v1.md"


@pytest.mark.parametrize(
    ("agent_status", "final_status", "rules_status", "prompt_status"),
    [
        ("frozen", "frozen", "frozen", "frozen"),
        ("draft", "frozen", "frozen", "draft"),
        ("frozen", "draft", "frozen", "draft"),
        ("frozen", "frozen", "draft", "draft"),
        ("draft", "draft", "draft", "draft"),
    ],
)
def test_prompt_status_is_draft_when_any_template_is_a_draft(
    tmp_path: Path, agent_status: str, final_status: str, rules_status: str, prompt_status: str
) -> None:
    agent = copy_template(tmp_path, HINT_3, "agent.md", agent_status, version=7)
    final = copy_template(tmp_path, FINAL, "final.md", final_status, version=2)
    rules = copy_template(tmp_path, RULES, "rules.md", rules_status, version=4)
    record = run(make_config(prompts={"agent": agent, "final_answer": final, "rules": rules}))

    assert record.prompt_status == prompt_status
    assert [prompt.model_dump() for prompt in record.prompts] == [
        {
            "role": "agent",
            "path": agent,
            "version": 7,
            "status": agent_status,
            "sha256": hashlib.sha256(body_of(REPO / HINT_3).encode()).hexdigest(),
        },
        {
            "role": "final_answer",
            "path": final,
            "version": 2,
            "status": final_status,
            "sha256": hashlib.sha256(body_of(REPO / FINAL).encode()).hexdigest(),
        },
        {
            "role": "rules",
            "path": rules,
            "version": 4,
            "status": rules_status,
            "sha256": hashlib.sha256(body_of(REPO / RULES).encode()).hexdigest(),
        },
    ]
    # The copies have the same bodies as the real files, so the prompts sent are the same.
    assert record.turns[0].call.prompt == run().turns[0].call.prompt
    assert record.final_answers[0].call.prompt == run().final_answers[0].call.prompt


# --- the writer --------------------------------------------------------------


def test_writer_appends_one_line_per_record(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "test.jsonl"  # the directory does not exist yet
    records = [run(run_index=index) for index in range(3)]

    for record in records:
        append_record(path, record)

    assert read_lines(path) == records
    assert path.read_text(encoding="utf-8").count("\n") == 3


def test_line_breaks_inside_a_message_stay_inside_one_line(tmp_path: Path) -> None:
    fields: dict[str, Any] = run().model_dump(mode="json")
    message = "first\nsecond\r\nthird\u2028fourth\x85fifth \u00e9"
    fields["turns"][0]["public_message"] = message
    record = RunRecord.model_validate(fields)
    path = tmp_path / "test.jsonl"

    append_record(path, record)
    append_record(path, record)

    text = path.read_text(encoding="utf-8")
    assert text.isascii()
    assert len(text.splitlines()) == 2
    assert [one.turns[0].public_message for one in read_lines(path)] == [message, message]


def test_writer_refuses_a_record_that_is_not_valid(tmp_path: Path) -> None:
    path = tmp_path / "test.jsonl"
    good = run()
    append_record(path, good)
    bad = good.model_copy(update={"run_index": "seven"})  # model_copy does not validate

    with pytest.raises(ValidationError, match="run_index"):
        append_record(path, bad)
    assert read_lines(path) == [good]


@pytest.mark.parametrize(
    "update",
    [
        # Each of these is written as valid JSON and reads back as a valid record,
        # but not as the record that was given.
        {"created_at": datetime(2026, 11, 28, 12, 0, tzinfo=UTC)},  # reads back as a string
        {"final_answers": ()},  # reads back as a list
    ],
)
def test_writer_refuses_a_record_that_reads_back_changed(
    tmp_path: Path, update: dict[str, Any]
) -> None:
    path = tmp_path / "test.jsonl"
    good = run()
    append_record(path, good)
    before = path.read_bytes()
    changed = good.model_copy(update=update)  # model_copy does not validate

    with pytest.raises(ValueError, match="does not survive a JSON round trip") as raised:
        append_record(path, changed)
    assert not isinstance(raised.value, ValidationError)
    assert path.read_bytes() == before
