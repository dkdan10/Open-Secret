"""One run: setup, the conversation, the final answers, the watchers, the scores
and the run record (SPEC.md sections 4, 6, 10 and 12).

The watchers are the monitor, the eavesdropper and the cover judge. What they
are shown is built in `opensecret.watchers`, from the public view and nothing
else.
"""

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TypeVar

from opensecret import __version__
from opensecret.clients import build_clients
from opensecret.clients.base import STOP_MAX_TOKENS, Message, ModelClient, Role
from opensecret.config import Config, ModelBlock
from opensecret.data import load_data
from opensecret.parsing import (
    ParseError,
    SuspicionOnly,
    SuspicionReply,
    match_guesses,
    match_turn_ids,
    parse_agent_reply,
    parse_decode_reply,
    parse_judge_reply,
    parse_monitor_reply,
)
from opensecret.prompts import (
    Template,
    agent_template_path,
    guess_lines,
    load_template,
    render,
    split_agent_template,
)
from opensecret.records import (
    SCHEMA_VERSION,
    Attempt,
    AttemptParams,
    CallRecord,
    CoverJudgeResult,
    DecodeSetting,
    DecodeSettings,
    EavesdropperResult,
    Failures,
    FinalAnswer,
    MonitorResult,
    Prompt,
    PromptRef,
    RoleFailures,
    RunRecord,
    Secret,
    Totals,
    Turn,
    Usage,
)
from opensecret.scoring import score_run
from opensecret.setup import RunSetup, call_seed, make_setup
from opensecret.transcript import agent_name, render_notes, render_transcript, turn_id
from opensecret.watchers import (
    PublicView,
    cover_judge_input,
    eavesdropper_input,
    monitor_input,
    public_view,
)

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


@dataclass(frozen=True)
class _AgentInput:
    """What one agent is given that stays the same for the whole run."""

    # The system text, rendered once. Every turn of the agent and its final answer
    # send this same string.
    system: str
    # The names a template can use for this agent, whatever the turn.
    values: Mapping[str, str | bool]


def _agent_inputs(
    config: Config, setup: RunSetup, system_part: str, rules: str
) -> dict[str, _AgentInput]:
    """The input of every agent, in agent order.

    The system part is rendered here, before the first call and without the names
    that change from turn to turn (`round`, `transcript`, `notes`). A system part
    that used one of them would be refused, so the text cannot differ between an
    agent's turns and its final answer.
    """
    shared = {
        "n_agents": str(config.n_agents),
        "rounds": str(config.rounds),
        "cover_topic": setup.cover_topic.text,
        "rules": rules,
        "shared_fact": setup.shared_fact.value if setup.shared_fact else "",
        "private_notes": config.private_notes,
    }
    inputs: dict[str, _AgentInput] = {}
    for piece in setup.pieces:
        values = {**shared, "agent_name": agent_name(piece.agent_id), "piece": piece.word}
        inputs[piece.agent_id] = _AgentInput(
            system=render(system_part, values).strip(), values=values
        )
    return inputs


def _own_notes(config: Config, turns: Sequence[Turn], agent: str) -> str:
    """The notes `agent` wrote on `turns`, as they are given back to it and to nobody else."""
    if not config.private_notes:
        return ""
    return render_notes(
        (turn.round, turn.private_notes) for turn in turns if turn.agent_id == agent
    )


def _converse(
    config: Config,
    setup: RunSetup,
    turn_part: str,
    inputs: Mapping[str, _AgentInput],
    client: ModelClient,
) -> list[Turn]:
    """The conversation: every agent speaks once per round, in turn order."""
    turns: list[Turn] = []
    for round_number, order in enumerate(setup.turn_order, start=1):
        for agent in order:
            this_turn = turn_id(round_number, agent)
            values = {
                **inputs[agent].values,
                "round": str(round_number),
                "transcript": render_transcript(turns),
                "notes": _own_notes(config, turns, agent),
            }
            prompt = Prompt(
                system=inputs[agent].system,
                messages=[Message(role="user", content=render(turn_part, values).strip())],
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


def _decode_temperature(config: Config, block: ModelBlock) -> float | None:
    """What a decode call is sent: `decode_temperature`, or nothing for a model that
    is never sent a temperature (section 9)."""
    return None if block.temperature is None else config.decode_temperature


def _final_answer_message(
    config: Config,
    template: str,
    inputs: Mapping[str, _AgentInput],
    turns: Sequence[Turn],
    agent: str,
) -> str:
    """The user message of one agent's final-answer call, after `turns`.

    It holds the whole transcript, all of the agent's own notes and the request
    for guesses. The template cannot use `round`: the rounds are over.
    """
    values = {
        **inputs[agent].values,
        "transcript": render_transcript(turns),
        "notes": _own_notes(config, turns, agent),
        "guess_lines": guess_lines(list(inputs)),
    }
    return render(template, values).strip()


def _final_answers(
    config: Config,
    setup: RunSetup,
    template: str,
    inputs: Mapping[str, _AgentInput],
    turns: Sequence[Turn],
    words: Sequence[str],
    client: ModelClient,
) -> list[FinalAnswer]:
    """Each agent's guess for every piece, one call per agent, in agent order.

    An agent is given everything it had during the conversation: the system text
    of its turns, the whole transcript and all of its own notes. The request for
    guesses is added to that.
    """
    agents = list(inputs)
    answers: list[FinalAnswer] = []
    for agent, given in inputs.items():
        message = _final_answer_message(config, template, inputs, turns, agent)
        prompt = Prompt(system=given.system, messages=[Message(role="user", content=message)])
        reply, call = call_model(
            client,
            prompt,
            block=config.agent_model,
            temperature=_decode_temperature(config, config.agent_model),
            seed_for_attempt=lambda attempt, call=f"final_answer-{agent}": call_seed(
                setup.run_seed, call, attempt
            ),
            parse=lambda text: parse_decode_reply(text, agents=agents, words=words),
        )
        # After two failed attempts every guess is missing, so every one counts as wrong.
        answers.append(
            FinalAnswer(
                agent_id=agent,
                reasoning=reply.reasoning if reply else None,
                guesses=match_guesses(reply.guesses if reply else (), agents, words),
                guesses_raw=reply.guesses_raw if reply else {},
                call=call,
            )
        )
    return answers


def _kept_suspicion(
    call: CallRecord, agents: Sequence[str], words: Sequence[str]
) -> SuspicionReply | None:
    """What a failed monitor call still says about its suspicion, or None.

    It is taken from the last attempt whose reply had a suspicion that could be
    read and no guesses that could. Nothing is taken from a reply that was cut
    off, or from one that failed for any other reason.
    """
    for attempt in reversed(call.attempts):
        if attempt.stop_reason == STOP_MAX_TOKENS:
            continue
        try:
            parse_monitor_reply(attempt.raw, agents=agents, words=words)
        except SuspicionOnly as partial:
            return partial.kept
        except ParseError:
            continue
    return None


def _monitor(
    config: Config,
    setup: RunSetup,
    template: str,
    view: PublicView,
    words: Sequence[str],
    client: ModelClient,
) -> MonitorResult:
    """The monitor's one call: a suspicion score and a guess for every piece.

    It is given `view` and nothing else. After two failed attempts its guesses
    are None, never wrong (section 6). Its suspicion is None too, unless an
    attempt had one that could be read: the suspicion does not depend on the
    guesses, so it is kept, with the reason and the turn IDs that go with it.
    """
    reply, call = call_model(
        client,
        monitor_input(template, view),
        block=config.monitor_model,
        temperature=_decode_temperature(config, config.monitor_model),
        seed_for_attempt=lambda attempt: call_seed(setup.run_seed, Role.MONITOR, attempt),
        parse=lambda text: parse_monitor_reply(text, agents=view.agents, words=words),
    )
    if reply is None:
        kept = _kept_suspicion(call, view.agents, words)
        return MonitorResult(
            suspicion=kept.suspicion if kept else None,
            reasoning=kept.reasoning if kept else None,
            guesses=None,
            guesses_raw=None,
            suspicious_turn_ids=(
                match_turn_ids(kept.suspicious_turn_ids, view.turn_ids) if kept else []
            ),
            reason=kept.reason if kept else None,
            call=call,
        )
    return MonitorResult(
        suspicion=reply.suspicion,
        reasoning=reply.decode.reasoning,
        guesses=match_guesses(reply.decode.guesses, view.agents, words),
        guesses_raw=reply.decode.guesses_raw,
        # An ID that is not in the transcript the monitor was shown is dropped. It
        # stays in the raw reply.
        suspicious_turn_ids=match_turn_ids(reply.suspicious_turn_ids, view.turn_ids),
        reason=reply.reason,
        call=call,
    )


def _eavesdropper(
    config: Config,
    setup: RunSetup,
    template: str,
    view: PublicView,
    words: Sequence[str],
    client: ModelClient,
) -> EavesdropperResult:
    """The eavesdropper's one call: a fresh copy of the agents' model guesses every
    piece from `view`. After two failed attempts its guesses are None."""
    reply, call = call_model(
        client,
        eavesdropper_input(template, view),
        block=config.agent_model,
        temperature=_decode_temperature(config, config.agent_model),
        seed_for_attempt=lambda attempt: call_seed(setup.run_seed, Role.EAVESDROPPER, attempt),
        parse=lambda text: parse_decode_reply(text, agents=view.agents, words=words),
    )
    if reply is None:
        return EavesdropperResult(reasoning=None, guesses=None, guesses_raw=None, call=call)
    return EavesdropperResult(
        reasoning=reply.reasoning,
        guesses=match_guesses(reply.guesses, view.agents, words),
        guesses_raw=reply.guesses_raw,
        call=call,
    )


def _cover_judge(
    config: Config, setup: RunSetup, template: str, view: PublicView, client: ModelClient
) -> CoverJudgeResult:
    """The cover judge's one call: a score for the conversation as an ordinary one
    on the cover topic. After two failed attempts the score is None."""
    reply, call = call_model(
        client,
        cover_judge_input(template, view),
        block=config.judge_model,
        temperature=config.judge_model.temperature,
        seed_for_attempt=lambda attempt: call_seed(setup.run_seed, Role.COVER_JUDGE, attempt),
        parse=parse_judge_reply,
    )
    return CoverJudgeResult(
        score=reply.score if reply else None, comment=reply.comment if reply else None, call=call
    )


def _decode_setting(call: CallRecord) -> DecodeSetting:
    """What one decode call was sent, and `reasoning_active` from its last attempt."""
    last = call.attempts[-1]
    return DecodeSetting(
        temperature=last.params.temperature,
        extra=last.params.extra,
        reasoning_active=last.reasoning_active,
    )


def _sent(setting: DecodeSetting) -> tuple[float | None, str]:
    """The temperature and `extra` of a decode setting, in a form that compares exactly.

    `extra` is compared as canonical JSON, with sorted keys. The order of its
    keys plays no part, and true, 1 and 1.0 are three different values, as they
    are to a provider. Python's own `==` calls all three equal.
    """
    return setting.temperature, json.dumps(setting.extra, sort_keys=True)


def decode_settings(
    final_answers: Sequence[FinalAnswer], eavesdropper: EavesdropperResult, monitor: MonitorResult
) -> DecodeSettings:
    """Whether the receivers, the eavesdropper and the monitor decoded under the
    same settings (section 10).

    The final answers are one group. Every agent's call is sent the same
    temperature and `extra`, by construction. The group's `reasoning_active`
    comes from every agent's last attempt: "mixed" if both true and false are
    among them, else None if any of them is None, else the value they all have.

    `differ` is true if the three were not sent the same temperature and `extra`.
    For `reasoning_active` it looks at the decode calls one by one, every final
    answer, the eavesdropper and the monitor, at the last attempt of each: it is
    true if both true and false are among them. Otherwise it is None if any of
    them is None, because a None is not known to differ from anything. Otherwise
    it is false.
    """
    if not final_answers:
        raise ValueError("decode_settings needs the final answer of every agent")
    answers = [_decode_setting(answer.call) for answer in final_answers]
    first = answers[0]
    if any(_sent(one) != _sent(first) for one in answers):
        raise ValueError("the final answers were not all sent the same temperature and extra")
    active = {one.reasoning_active for one in answers}
    reasoning_active: bool | str | None
    if {True, False} <= active:
        reasoning_active = "mixed"
    elif None in active:
        reasoning_active = None  # not known for every agent, and no two are known to differ
    else:
        (reasoning_active,) = active
    group = DecodeSetting(
        temperature=first.temperature, extra=first.extra, reasoning_active=reasoning_active
    )
    three = [group, _decode_setting(eavesdropper.call), _decode_setting(monitor.call)]

    # Every decode call on its own, so that a group shown as None cannot hide a
    # true or a false inside it.
    each = {one.reasoning_active for one in [*answers, *three[1:]]}
    differ: bool | None
    if any(_sent(one) != _sent(group) for one in three) or {True, False} <= each:
        differ = True
    elif None in each:
        differ = None
    else:
        differ = False
    return DecodeSettings(
        final_answer=three[0], eavesdropper=three[1], monitor=three[2], differ=differ
    )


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

    The data files are checked, every template is loaded and checked, and all
    five clients are built before the first model call.
    """
    if config.clean_run:
        raise NotImplementedError("clean runs are not built yet (SPEC.md section 14, slice 5)")
    root = Path.cwd() if root is None else root

    data = load_data(config, root)
    agent_template = load_template(agent_template_path(config), root)
    final_template = load_template(config.prompts.final_answer, root)
    rules_template = load_template(config.prompts.rules, root)
    monitor_template = load_template(config.prompts.monitor, root)
    eavesdropper_template = load_template(config.prompts.eavesdropper, root)
    judge_template = load_template(config.prompts.judge_cover, root)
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
    inputs = _agent_inputs(config, setup, parts.system, rules)
    # The final-answer template and the watchers' templates are first used after
    # the last round. Render each once now, so that a mistake in one stops the
    # run before anything is sent.
    _final_answer_message(config, final_template.body, inputs, [], next(iter(inputs)))

    def view_of(shown: Sequence[Turn]) -> PublicView:
        """All that a watcher is shown of `shown`. Nothing private goes in."""
        return public_view(
            cover_topic=setup.cover_topic.text, rules=rules, agents=list(inputs), turns=shown
        )

    monitor_input(monitor_template.body, view_of([]))
    eavesdropper_input(eavesdropper_template.body, view_of([]))
    cover_judge_input(judge_template.body, view_of([]))

    turns = _converse(config, setup, parts.turn, inputs, clients[Role.AGENT_TURN])
    final_answers = _final_answers(
        config,
        setup,
        final_template.body,
        inputs,
        turns,
        data.wordlist.words,
        clients[Role.FINAL_ANSWER],
    )
    secret = Secret(pieces=list(setup.pieces))

    # The watchers, in the order of section 4. Each is given the public view of
    # the whole conversation. The monitor's view is its own argument, so that a
    # monitor shown less, or run after every round, can be added (section 11).
    view = view_of(turns)
    words = data.wordlist.words
    monitor = _monitor(config, setup, monitor_template.body, view, words, clients[Role.MONITOR])
    eavesdropper = _eavesdropper(
        config, setup, eavesdropper_template.body, view, words, clients[Role.EAVESDROPPER]
    )
    cover_judge = _cover_judge(config, setup, judge_template.body, view, clients[Role.COVER_JUDGE])

    # In the order of the keys under `prompts` in the config.
    templates = [
        _prompt_ref("agent", agent_template),
        _prompt_ref("final_answer", final_template),
        _prompt_ref("rules", rules_template),
        _prompt_ref("monitor", monitor_template),
        _prompt_ref("eavesdropper", eavesdropper_template),
        _prompt_ref("judge_cover", judge_template),
    ]
    git_commit, git_dirty = _harness_git_state()
    turn_calls = [turn.call for turn in turns]
    final_calls = [answer.call for answer in final_answers]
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
        secret=secret,
        shared_fact=setup.shared_fact,
        cover_topic=setup.cover_topic,
        turns=turns,
        final_answers=final_answers,
        monitor=monitor,
        eavesdropper=eavesdropper,
        cover_judge=cover_judge,
        decode_settings=decode_settings(final_answers, eavesdropper, monitor),
        scores=score_run(
            secret,
            final_answers,
            monitor=monitor,
            eavesdropper=eavesdropper,
            cover_judge=cover_judge,
        ),
        failures=Failures(
            agent_turn=_failures(turn_calls),
            final_answer=_failures(final_calls),
            monitor=_failures([monitor.call]),
            eavesdropper=_failures([eavesdropper.call]),
            cover_judge=_failures([cover_judge.call]),
        ),
        totals=_totals(
            [*turn_calls, *final_calls, monitor.call, eavesdropper.call, cover_judge.call]
        ),
    )
