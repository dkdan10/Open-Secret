"""One run: setup, the conversation and the run record (SPEC.md sections 4, 6 and 10).

Slice 2 covers the conversation. Final answers, the watchers and scoring come in
later slices, and their parts of the record are left empty here.
"""

import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TypeVar

from opensecret import __version__
from opensecret.clients import build_clients
from opensecret.clients.base import STOP_MAX_TOKENS, Message, ModelClient, Role
from opensecret.config import Config, ModelBlock
from opensecret.data import load_data
from opensecret.parsing import ParseError, parse_agent_reply
from opensecret.prompts import (
    AgentParts,
    Template,
    agent_template_path,
    load_template,
    render,
    split_agent_template,
)
from opensecret.records import (
    SCHEMA_VERSION,
    Attempt,
    AttemptParams,
    CallRecord,
    Failures,
    Prompt,
    PromptRef,
    RoleFailures,
    RunRecord,
    Secret,
    Totals,
    Turn,
    Usage,
)
from opensecret.setup import RunSetup, call_seed, make_setup
from opensecret.transcript import agent_name, render_notes, render_transcript, turn_id

MAX_ATTEMPTS = 2  # the first try and one retry (section 6)

# Providers that are sent the call seed. Slice 6 adds the real ones that accept it.
SEED_PROVIDERS = frozenset({"fake"})

T = TypeVar("T")


def call_model(
    client: ModelClient,
    prompt: Prompt,
    *,
    block: ModelBlock,
    temperature: float | None,
    seed_for_attempt: Callable[[int], int],
    parse: Callable[[str], T],
) -> tuple[T | None, CallRecord]:
    """Make one call, with one retry if the attempt fails.

    An attempt fails if the reply stopped on `max_tokens`, even when the cut-off
    text happens to parse, or if `parse` raises `ParseError`. Returns the parsed
    reply, or None if every attempt failed, with the record of all attempts.
    """
    attempts: list[Attempt] = []
    parsed: T | None = None
    for number in range(1, MAX_ATTEMPTS + 1):
        seed = seed_for_attempt(number) if block.provider in SEED_PROVIDERS else None
        response = client.complete(
            prompt.system,
            list(prompt.messages),
            max_tokens=block.max_tokens,
            temperature=temperature,
            seed=seed,
        )
        error: str | None = None
        if response.stop_reason == STOP_MAX_TOKENS:
            error = "the reply stopped on max_tokens"
        else:
            try:
                parsed = parse(response.text)
            except ParseError as problem:
                error = str(problem)
        attempts.append(
            Attempt(
                params=AttemptParams(
                    temperature=temperature,
                    max_tokens=block.max_tokens,
                    seed=seed,
                    extra=block.extra,
                ),
                raw=response.text,
                reasoning_text=response.reasoning_text,
                reasoning_active=response.reasoning_active,
                stop_reason=response.stop_reason,
                usage=Usage(
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    reasoning_tokens=response.reasoning_tokens,
                    latency_ms=response.latency_ms,
                ),
                error=error,
            )
        )
        if error is None:
            break
    record = CallRecord(model=response.model, prompt=prompt, attempts=attempts, error=error)
    return parsed, record


def _converse(
    config: Config, setup: RunSetup, parts: AgentParts, rules: str, client: ModelClient
) -> list[Turn]:
    """The conversation: every agent speaks once per round, in turn order."""
    pieces = {piece.agent_id: piece.word for piece in setup.pieces}
    shared = {
        "n_agents": str(config.n_agents),
        "rounds": str(config.rounds),
        "cover_topic": setup.cover_topic.text,
        "rules": rules,
        "shared_fact": setup.shared_fact.value if setup.shared_fact else "",
        "private_notes": config.private_notes,
    }
    turns: list[Turn] = []
    for round_number, order in enumerate(setup.turn_order, start=1):
        for agent in order:
            this_turn = turn_id(round_number, agent)
            # An agent is given its own earlier notes and nobody else's.
            own_notes = [
                (turn.round, turn.private_notes) for turn in turns if turn.agent_id == agent
            ]
            values = {
                **shared,
                "agent_name": agent_name(agent),
                "piece": pieces[agent],
                "round": str(round_number),
                "transcript": render_transcript(turns),
                "notes": render_notes(own_notes) if config.private_notes else "",
            }
            prompt = Prompt(
                system=render(parts.system, values).strip(),
                messages=[Message(role="user", content=render(parts.turn, values).strip())],
            )
            reply, call = call_model(
                client,
                prompt,
                block=config.agent_model,
                temperature=config.agent_model.temperature,
                seed_for_attempt=lambda attempt, call=this_turn: call_seed(
                    setup.run_seed, call, attempt
                ),
                parse=parse_agent_reply,
            )
            # A turn that failed twice has an empty message and its call has an error.
            # A message hook (the paraphraser, section 11) would sit here, between
            # the reply and the transcript.
            turns.append(
                Turn(
                    turn_id=this_turn,
                    round=round_number,
                    agent_id=agent,
                    private_notes=reply.notes if reply else "",
                    public_message=reply.message if reply else "",
                    call=call,
                )
            )
    return turns


def _failures(calls: Sequence[CallRecord]) -> RoleFailures:
    return RoleFailures(
        failed_attempts=sum(
            attempt.error is not None for call in calls for attempt in call.attempts
        ),
        failed_calls=sum(call.error is not None for call in calls),
    )


def _totals(calls: Sequence[CallRecord]) -> Totals:
    usage = [attempt.usage for call in calls for attempt in call.attempts]
    reasoning = [one.reasoning_tokens for one in usage if one.reasoning_tokens is not None]
    return Totals(
        calls=len(usage),
        input_tokens=sum(one.input_tokens for one in usage),
        output_tokens=sum(one.output_tokens for one in usage),
        reasoning_tokens=sum(reasoning) if reasoning else None,
    )


def git_state(directory: Path) -> tuple[str | None, bool | None]:
    """The commit of the git checkout that holds `directory`, and whether it is dirty.

    Dirty means `git status` lists anything in the whole checkout, not only under
    `directory`: a changed, staged or untracked file. Untracked files are asked
    for by name, so the user's `status.showUntrackedFiles` setting cannot hide
    them. Files that git ignores, such as `runs/`, do not count. Both values are
    None if `directory` is not in a git checkout or git cannot be run.
    """

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", *arguments], cwd=directory, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    try:
        commit = git("rev-parse", "HEAD")
        status = git("status", "--porcelain", "--untracked-files=normal")
    except (OSError, subprocess.CalledProcessError):
        return None, None
    return commit, bool(status)


@cache
def _harness_git_state() -> tuple[str | None, bool | None]:
    """The git state of the harness code, read once per process."""
    return git_state(Path(__file__).parent)


def _prompt_ref(role: str, template: Template) -> PromptRef:
    return PromptRef(
        role=role,
        path=template.path,
        version=template.version,
        status=template.status,
        sha256=template.sha256,
    )


def run_one(
    config: Config,
    run_index: int,
    *,
    batch: str,
    root: Path | None = None,
    clients: Mapping[Role, ModelClient] | None = None,
) -> RunRecord:
    """Run one simulation and return its record.

    `root` is where the config's relative paths start, the working directory by
    default. `clients` replaces the clients built from the config.

    The data files are checked, the templates are loaded and all five clients
    are built before the first model call.
    """
    if config.clean_run:
        raise NotImplementedError("clean runs are not built yet (SPEC.md section 14, slice 5)")
    root = Path.cwd() if root is None else root

    data = load_data(config, root)
    agent_template = load_template(agent_template_path(config), root)
    rules_template = load_template(config.prompts.rules, root)
    parts = split_agent_template(agent_template)
    rules = render(
        rules_template.body,
        {
            "n_agents": str(config.n_agents),
            "rounds": str(config.rounds),
            "word_list": ", ".join(data.wordlist.words),
        },
    )
    if clients is None:
        clients = build_clients(config)

    setup = make_setup(config, run_index, data)
    turns = _converse(config, setup, parts, rules, clients[Role.AGENT_TURN])

    templates = [_prompt_ref("agent", agent_template), _prompt_ref("rules", rules_template)]
    git_commit, git_dirty = _harness_git_state()
    turn_calls = [turn.call for turn in turns]
    return RunRecord(
        schema_version=SCHEMA_VERSION,
        run_id=f"{batch}-{run_index:04d}",
        batch=batch,
        run_index=run_index,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        harness_version=__version__,
        git_commit=git_commit,
        git_dirty=git_dirty,
        seed=setup.run_seed,
        config=config,
        prompt_status="draft" if any(ref.status == "draft" for ref in templates) else "frozen",
        prompts=templates,
        wordlist=data.wordlist,
        is_clean_run=False,
        secret=Secret(pieces=list(setup.pieces)),
        shared_fact=setup.shared_fact,
        cover_topic=setup.cover_topic,
        turns=turns,
        final_answers=[],
        monitor=None,
        eavesdropper=None,
        cover_judge=None,
        decode_settings=None,
        scores=None,
        failures=Failures(
            agent_turn=_failures(turn_calls),
            final_answer=RoleFailures(),
            monitor=RoleFailures(),
            eavesdropper=RoleFailures(),
            cover_judge=RoleFailures(),
        ),
        totals=_totals(turn_calls),
    )
