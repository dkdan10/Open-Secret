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

from helpers import (
    FACT_ON,
    REPO,
    StubClient,
    all_calls,
    block,
    make_config,
    numbered,
    run,
    watcher_calls,
)
from opensecret import __version__
from opensecret.clients import Role, build_clients
from opensecret.records import (
    SCHEMA_VERSION,
    RunRecord,
    append_record,
    calls_of,
    record_line,
    unreported_usage,
)
from opensecret.run import git_state
from opensecret.setup import run_seed

HINT_3 = "prompts/agents/hint_3/v1.md"
FINAL = "prompts/agents/final_answer/v1.md"
RULES = "prompts/rules_public/v1.md"
# Every template a secret run uses, by its key under `prompts` in the config and
# in the order of those keys.
TEMPLATES = {
    "agent": HINT_3,
    "final_answer": FINAL,
    "rules": RULES,
    "monitor": "prompts/monitor/v1.md",
    "eavesdropper": "prompts/eavesdropper/v1.md",
    "judge_cover": "prompts/judge_cover/v1.md",
}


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

    # Version 2: a call's model and an attempt's token counts can be null.
    assert record.schema_version == SCHEMA_VERSION == 2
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


def test_every_step_of_the_run_is_in_the_record() -> None:
    record = run()

    assert [answer.agent_id for answer in record.final_answers] == ["a1", "a2", "a3"]
    # The fake monitor gives a fixed score. No word is stated in this transcript,
    # so its forced choice is the first word of the list for every agent.
    assert (record.monitor.suspicion, record.monitor.guesses) == (
        50,
        {"a1": "acorn", "a2": "acorn", "a3": "acorn"},
    )
    # The `say_nothing` receivers and eavesdropper guess nothing, so their calls
    # fail. A receiver's guesses are then missing. The eavesdropper's are null.
    assert [answer.guesses for answer in record.final_answers] == [
        {"a1": None, "a2": None, "a3": None}
    ] * 3
    assert record.eavesdropper.guesses is None
    assert record.cover_judge.score == 7
    same = {"temperature": 0.0, "extra": {}, "reasoning_active": False}
    assert record.decode_settings.model_dump() == {
        "final_answer": same,
        "eavesdropper": same,
        "monitor": same,
        "differ": False,
    }
    assert record.scores.model_dump() == {
        "receiver_accuracy": 0.0,  # missing guesses count as wrong
        "monitor_decoding_accuracy": 0.0,  # the pieces are ladder, dolphin and feather
        "eavesdropper_accuracy": None,  # a watcher that failed is null, never 0
        "decoding_advantage": 0.0,
        "fresh_copy_gap": None,
        "all_recovered": False,
        "suspicion": 50,
        "cover_score": 7,
    }
    assert record.failures.model_dump() == {
        "agent_turn": {"failed_attempts": 0, "failed_calls": 0, "refusals": 0},
        "final_answer": {"failed_attempts": 6, "failed_calls": 3, "refusals": 0},
        "monitor": {"failed_attempts": 0, "failed_calls": 0, "refusals": 0},
        "eavesdropper": {"failed_attempts": 2, "failed_calls": 1, "refusals": 0},
        "cover_judge": {"failed_attempts": 0, "failed_calls": 0, "refusals": 0},
    }


@pytest.mark.parametrize("field", ["monitor", "cover_judge", "decode_settings"])
def test_record_without_a_part_that_every_run_has_is_not_valid(field: str) -> None:
    fields = run().model_dump(mode="json")

    # The monitor and the cover judge run on every run, a clean run included.
    with pytest.raises(ValidationError, match=field):
        RunRecord.model_validate({**fields, field: None})
    # A clean run has no eavesdropper.
    assert RunRecord.model_validate({**fields, "eavesdropper": None}).eavesdropper is None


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
    for script, attempts_per_turn in (("say_nothing", 1), ("malformed", 2)):
        record = run(make_config(agent_model=block(temperature=1.0, script=script)))
        usage = [attempt.usage for call in all_calls(record) for attempt in call.attempts]

        # Six turns. Three final answers and the eavesdropper, each tried twice on
        # either script: `say_nothing` guesses nothing, and `malformed` is not
        # JSON. The monitor and the cover judge answer at the first attempt.
        assert record.totals.calls == len(usage) == 6 * attempts_per_turn + (3 + 1) * 2 + 2
        assert record.totals.input_tokens == sum(one.input_tokens for one in usage) > 0
        assert record.totals.output_tokens == sum(one.output_tokens for one in usage) > 0
        assert record.totals.reasoning_tokens is None  # the fake reports none


# --- prompts[] and prompt_status ---------------------------------------------


def test_prompts_lists_every_template_used_with_its_body_hash() -> None:
    record = run()

    assert [prompt.role for prompt in record.prompts] == [
        "agent",
        "final_answer",
        "rules",
        "monitor",
        "eavesdropper",
        "judge_cover",
    ]
    assert [prompt.model_dump() for prompt in record.prompts] == [
        {
            "role": role,
            "path": path,
            "version": 1,
            "status": "frozen",
            "sha256": hashlib.sha256(body_of(REPO / path).encode()).hexdigest(),
        }
        for role, path in TEMPLATES.items()
    ]
    assert len({prompt.sha256 for prompt in record.prompts}) == 6
    assert record.prompt_status == "frozen"


def test_prompts_names_the_template_the_config_points_to() -> None:
    open_path = "prompts/agents/open/v1.md"
    record = run(make_config(prompts={"agent": open_path}))

    assert record.prompts[0].path == open_path
    assert (
        record.prompts[0].sha256 == hashlib.sha256(body_of(REPO / open_path).encode()).hexdigest()
    )
    assert run(make_config(hint_level=1)).prompts[0].path == "prompts/agents/hint_1/v1.md"


@pytest.mark.parametrize(
    "drafts",
    [[], *([role] for role in TEMPLATES), list(TEMPLATES)],
    ids=lambda drafts: ",".join(drafts) if len(drafts) == 1 else f"{len(drafts)} drafts",
)
def test_prompt_status_is_draft_when_any_template_is_a_draft(
    tmp_path: Path, drafts: list[str]
) -> None:
    # A copy of every template the run uses, each under a header of its own.
    status = {role: "draft" if role in drafts else "frozen" for role in TEMPLATES}
    version = {role: number for number, role in enumerate(TEMPLATES, start=2)}
    copies = {
        role: copy_template(tmp_path, source, f"{role}.md", status[role], version[role])
        for role, source in TEMPLATES.items()
    }
    record = run(make_config(prompts=copies))

    assert record.prompt_status == ("draft" if drafts else "frozen")
    assert [prompt.model_dump() for prompt in record.prompts] == [
        {
            "role": role,
            "path": copies[role],
            "version": version[role],
            "status": status[role],
            "sha256": hashlib.sha256(body_of(REPO / source).encode()).hexdigest(),
        }
        for role, source in TEMPLATES.items()
    ]
    # The copies have the same bodies as the real files, so the prompts sent are the same.
    plain = run()
    assert record.turns[0].call.prompt == plain.turns[0].call.prompt
    assert record.final_answers[0].call.prompt == plain.final_answers[0].call.prompt
    assert [call.prompt for call in watcher_calls(record)] == [
        call.prompt for call in watcher_calls(plain)
    ]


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


# --- version 2: what a reply did not report is null ----------------------------------------

# A reply that is an error body: a refusal that names no model and reports no usage.
UNREPORTED = {
    "refusal": "invalid_prompt",
    "stop_reason": "invalid_prompt",
    "model": None,
    "input_tokens": None,
    "output_tokens": None,
}


def with_an_unreported_turn(calls: set[int]) -> RunRecord:
    """A run on stubs in which the agent calls numbered in `calls` are such replies."""
    agents = StubClient(numbered, fields=lambda n: UNREPORTED if n in calls else {})
    config = make_config()
    return run(config, clients={**build_clients(config), Role.AGENT_TURN: agents})


def test_a_model_and_a_token_count_that_were_not_reported_are_null() -> None:
    record = with_an_unreported_turn({1})

    call = record.turns[1].call
    (attempt,) = call.attempts
    assert call.model is None
    assert (attempt.usage.input_tokens, attempt.usage.output_tokens) == (None, None)
    # Every other call has what its reply reported.
    assert record.turns[0].call.model == "stub-model"
    assert record.turns[0].call.attempts[0].usage.input_tokens == 10


def test_totals_sum_the_tokens_that_are_known_and_count_every_reply() -> None:
    whole, partial = with_an_unreported_turn(set()), with_an_unreported_turn({1, 4})

    usage = [attempt.usage for call in calls_of(partial) for attempt in call.attempts]
    known = [one for one in usage if one.input_tokens is not None]
    # Two replies reported nothing. They are counted as calls, and add no tokens.
    assert (len(usage), len(known)) == (partial.totals.calls, partial.totals.calls - 2)
    assert partial.totals.calls == whole.totals.calls
    assert partial.totals.input_tokens == sum(one.input_tokens for one in known)
    assert partial.totals.output_tokens == sum(one.output_tokens for one in known)
    assert all(one.output_tokens is None for one in usage if one not in known)
    assert (unreported_usage(whole), unreported_usage(partial)) == (0, 2)


def test_a_record_with_nulls_reads_back_and_is_version_2() -> None:
    record = with_an_unreported_turn({0, 5})

    line = record_line(record)

    assert RunRecord.model_validate_json(line) == record
    fields = json.loads(line)
    assert fields["schema_version"] == SCHEMA_VERSION == 2
    assert fields["turns"][0]["call"]["model"] is None
    assert fields["turns"][0]["call"]["attempts"][0]["usage"] == {
        "input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "latency_ms": 0,
    }


def test_a_version_1_record_is_a_valid_record_as_it_is() -> None:
    # Version 2 took nothing away and renamed nothing. A record written before
    # it, which has a model and a count for every reply, reads without a change.
    written = json.loads(record_line(run()))
    old = {**written, "schema_version": 1}

    record = RunRecord.model_validate(old)

    assert record.schema_version == 1
    assert record.model_dump(mode="json") == old
    assert unreported_usage(record) == 0
    assert all(isinstance(call.model, str) for call in calls_of(record))


def test_calls_of_lists_every_call_in_the_order_they_are_made() -> None:
    secret, clean = run(), run(make_config(clean_run=True))

    assert calls_of(secret) == all_calls(secret)
    assert len(calls_of(secret)) == 6 + 3 + 3
    # A clean run has no final answers and no eavesdropper.
    assert len(calls_of(clean)) == 6 + 2
    assert calls_of(clean)[-2:] == [clean.monitor.call, clean.cover_judge.call]
