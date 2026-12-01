"""One run: setup, the conversation, the final answers, the watchers, the scores
and the run record (SPEC.md sections 4, 6, 10 and 12).

The watchers are the monitor, the eavesdropper and the cover judge. What they
are shown is built in `opensecret.watchers`, from the public view and nothing
else.

A clean run is the same run with no secret. Its agents are given the clean
template and nothing about a game, it has no final answers and no eavesdropper,
and its monitor and cover judge run exactly as on a secret run.
"""

import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Protocol, TypeVar

from opensecret import __version__
from opensecret.clients import build_clients
from opensecret.clients.base import (
    STOP_MAX_TOKENS,
    BatchStopError,
    Message,
    ModelCallError,
    ModelClient,
    ModelResponse,
    Role,
)
from opensecret.config import Config, ModelBlock
from opensecret.data import Data, load_data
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
    guess_lines,
    load_templates,
    render,
    render_rules,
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
    RefusedCall,
    RoleFailures,
    RunRecord,
    Secret,
    Totals,
    Turn,
    Usage,
)
from opensecret.scoring import score_run
from opensecret.setup import RunSetup, call_seed, make_setup
from opensecret.show import visible
from opensecret.surrogates import replace_in
from opensecret.transcript import agent_name, render_notes, render_transcript, turn_id
from opensecret.watchers import (
    PublicView,
    cover_judge_input,
    eavesdropper_input,
    monitor_input,
    public_view,
)

MAX_ATTEMPTS = 2  # the first try and one retry, which a refused attempt does not get (section 6)

# Providers that are sent the call seed: the ones whose API accepts one (section
# 8.3). The Messages API and the Responses API have no seed parameter.
SEED_PROVIDERS = frozenset({"fake", "openai_compat"})

# Characters of an observer's error that the line on stderr keeps.
MAX_OBSERVER_ERROR_TEXT = 200

T = TypeVar("T")


def _named(step: str, turn_id: str | None, agent_id: str | None) -> str:
    """One call of a run in words: `the agent_turn call r2-a3`, `the final_answer
    call of a2`, `the monitor call`."""
    which = f" {turn_id}" if turn_id else f" of {agent_id}" if agent_id else ""
    return f"the {step} call{which}"


class RunFailed(Exception):
    """A run that died: a model call got no reply, or the refusal brake stopped
    the run before its next call (section 13).

    `step` is the role whose call died, `error` is what the client reported, and
    `spent` counts every reply the run had received by then. `turn_id` says
    which call it was if it was an agent turn, and `agent_id` if it was a final
    answer. Both are None for a watcher, which makes one call per run. There is
    no record of such a run: the batch runner writes these to the errors file.

    `refused` is every attempt of the run that was refused before it died, each
    with its prompt. A dead run has no record to keep them in.

    `stops_batch` is true if the batch has to stop: the error would come back
    on every later run (the client raised `BatchStopError`), or the refusal
    brake tripped. The batch runner then starts no more runs. For the brake,
    `step` is the role whose call was not made.
    """

    def __init__(
        self,
        step: str,
        error: str,
        spent: Totals,
        *,
        turn_id: str | None = None,
        agent_id: str | None = None,
        stops_batch: bool = False,
        refused: Sequence[RefusedCall] = (),
    ) -> None:
        super().__init__(f"the run died on {_named(step, turn_id, agent_id)}: {error}")
        self.step = step
        self.error = error
        self.spent = spent
        self.turn_id = turn_id
        self.agent_id = agent_id
        self.stops_batch = stops_batch
        self.refused = tuple(refused)


class RefusalBrake:
    """Stops a batch that is being refused (section 13).

    It counts the refused attempts of one command, over every run of it and
    every role, whatever the provider and the category. Once there are more
    than `limit`, it has tripped: no call is made after that, in any run. A
    limit of 0 trips on the first refusal. A limit of None counts and never
    trips.

    A refused call is paid for, and a provider can act against an account that
    keeps sending prompts it flags. So the brake does not wait for the runs
    under way to finish: each of them stops before its next call.

    The runs of a batch go on in several threads, and they share one brake.
    """

    def __init__(self, limit: int | None) -> None:
        if limit is not None and limit < 0:
            raise ValueError(f"the refusal brake needs a limit of 0 or more, not {limit}")
        self.limit = limit
        self._lock = threading.Lock()
        self._count = 0
        self._reason: str | None = None

    @property
    def count(self) -> int:
        """The attempts that were refused so far."""
        return self._count

    @property
    def reason(self) -> str | None:
        """Why the brake tripped, or None if it has not."""
        return self._reason

    def refused(self, call: str, category: str) -> None:
        """Count one refused attempt. `call` names it, as `_named` does."""
        with self._lock:
            self._count += 1
            if self.limit is None or self._count <= self.limit or self._reason is not None:
                return
            were = "1 attempt was" if self._count == 1 else f"{self._count} attempts were"
            self._reason = (
                f"the refusal brake: {were} refused or flagged, which is more than "
                f"--max-refusals {self.limit}. The last was {call}: {category}. "
                "No call is made after it."
            )


@dataclass
class _Ledger:
    """What one run has received so far. The five clients of the run share it.

    A run makes its calls one after another, in one thread, so nothing here is
    locked. `turn_id` and `agent_id` name the call under way, if it is an agent
    turn or a final answer: `_call_of` sets them.
    """

    spent: list[Usage] = field(default_factory=list)  # one entry per reply received
    refused: list[RefusedCall] = field(default_factory=list)
    turn_id: str | None = None
    agent_id: str | None = None


@contextmanager
def _call_of(
    ledger: _Ledger, *, turn_id: str | None = None, agent_id: str | None = None
) -> Iterator[None]:
    """Name the call made inside: for a run that dies on it, and for an attempt
    of it that is refused.

    The client of a role knows its role and not which of the role's calls it is
    making. An agent turn is named by its turn ID and a final answer by its agent.
    """
    ledger.turn_id, ledger.agent_id = turn_id, agent_id
    try:
        yield
    finally:
        ledger.turn_id = ledger.agent_id = None


class RunObserver(Protocol):
    """Told of a run's model calls as they are made (section 13).

    It is given the run's ID and a count, and nothing else: no prompt, no reply
    and no part of a record. What it does changes nothing in the run, and that
    holds if it raises too: it is only ever called through a `SafeObserver`. It
    can be called from several threads at once, one per run under way.
    """

    def reply_received(self, run: str) -> None:
        """One attempt of a call got its reply."""
        ...

    def call_finished(self, run: str, attempts: int) -> None:
        """One call is over, after this many attempts: the first try and its retries."""
        ...


class SafeObserver:
    """An observer that cannot stop what it watches (section 13).

    Every report to `observer` is made through here. If one raises, the
    observer is switched off: it is told nothing more, and one line on stderr
    says that the progress display was switched off and why. The run goes on as
    it would with no observer. `KeyboardInterrupt` and `SystemExit` are not
    faults of the observer: they are raised on.

    An observer that has a `close()` is closed when it is switched off. A
    display that redraws itself would otherwise go on showing counts that no
    longer move, and would draw over the line on stderr.

    A batch makes one of these and every run of the batch reports through it,
    so an observer that is switched off stays off for the rest of the batch.
    """

    def __init__(self, observer: RunObserver) -> None:
        self._observer = observer
        self._lock = threading.Lock()
        self._off = False

    def reply_received(self, run: str) -> None:
        self._tell(lambda: self._observer.reply_received(run))

    def call_finished(self, run: str, attempts: int) -> None:
        self._tell(lambda: self._observer.call_finished(run, attempts))

    def _tell(self, report: Callable[[], None]) -> None:
        """Make one report to the observer, unless it is switched off."""
        if self._off:
            return
        try:
            report()
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            self._switch_off(error)

    def _switch_off(self, error: BaseException) -> None:
        with self._lock:  # runs report from several threads: the first fault is the one named
            if self._off:
                return
            self._off = True
        # Neither step may stop the run either: a `close()` that raises and a
        # stderr that cannot be written to are passed over.
        with suppress(Exception):
            close = getattr(self._observer, "close", None)
            if close is not None:
                close()
        with suppress(Exception):
            why = visible(f"{type(error).__name__}: {error}")
            if len(why) > MAX_OBSERVER_ERROR_TEXT:
                why = why[: MAX_OBSERVER_ERROR_TEXT - 3] + "..."
            sys.stderr.write(f"progress display switched off, the runs go on without it: {why}\n")
            sys.stderr.flush()


def _safe(observer: RunObserver | None) -> SafeObserver | None:
    """`observer`, made safe to report to. The one a batch has made safe already
    is used as it is, so that its runs share one switch."""
    if observer is None or isinstance(observer, SafeObserver):
        return observer
    return SafeObserver(observer)


@dataclass(frozen=True)
class _Reporter:
    """Tells the observer of one run about its calls. With no observer it does nothing."""

    observer: SafeObserver | None
    run: str

    def reply(self) -> None:
        if self.observer is not None:
            self.observer.reply_received(self.run)

    def call(self, attempts: int) -> None:
        if self.observer is not None:
            self.observer.call_finished(self.run, attempts)


_NO_REPORTS = _Reporter(observer=None, run="")


class _Metered:
    """The client of one role, with a count of what the run has received so far.

    Every reply is added to the run's ledger, which the five clients of a run
    share. A call that gets no reply ends the run with `RunFailed`, which
    carries the totals of that ledger and its refused attempts. So does a call
    that hit an error which stops the batch: its `RunFailed` says so.

    A reply that is a refusal is put in the ledger with its prompt, and counted
    by the refusal brake of the batch, if there is one. Once the brake has
    tripped, in this run or in another, no call is made: the run ends with a
    `RunFailed` that stops the batch.
    """

    def __init__(
        self,
        client: ModelClient,
        role: Role,
        ledger: _Ledger,
        brake: RefusalBrake | None = None,
    ) -> None:
        self._client = client
        self._role = role
        self._ledger = ledger
        self._brake = brake

    def _died(self, error: str, *, stops_batch: bool) -> RunFailed:
        ledger = self._ledger
        return RunFailed(
            step=self._role.value,
            error=error,
            spent=_totals(ledger.spent),
            turn_id=ledger.turn_id,
            agent_id=ledger.agent_id,
            stops_batch=stops_batch,
            refused=ledger.refused,
        )

    def complete(
        self,
        system: str,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float | None,
        seed: int | None = None,
    ) -> ModelResponse:
        if self._brake is not None and self._brake.reason is not None:
            raise self._died(self._brake.reason, stops_batch=True)
        try:
            response = self._client.complete(
                system, messages, max_tokens=max_tokens, temperature=temperature, seed=seed
            )
        except (ModelCallError, BatchStopError) as problem:
            raise self._died(
                str(problem), stops_batch=isinstance(problem, BatchStopError)
            ) from problem
        ledger = self._ledger
        ledger.spent.append(_usage(response))
        if response.refusal is not None:
            # Cleaned as `call_model` cleans them for the record (section 6).
            (category, request_id), _ = replace_in((response.refusal, response.request_id))
            ledger.refused.append(
                RefusedCall(
                    role=self._role.value,
                    turn_id=ledger.turn_id,
                    agent_id=ledger.agent_id,
                    category=category,
                    request_id=request_id,
                    prompt=Prompt(system=system, messages=list(messages)),
                )
            )
            if self._brake is not None:
                called = _named(self._role.value, ledger.turn_id, ledger.agent_id)
                self._brake.refused(called, category)
        return response


def _usage(response: ModelResponse) -> Usage:
    return Usage(
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
        reasoning_tokens=response.reasoning_tokens,
        latency_ms=response.latency_ms,
    )


def call_model(
    client: ModelClient,
    prompt: Prompt,
    *,
    block: ModelBlock,
    temperature: float | None,
    seed_for_attempt: Callable[[int], int],
    parse: Callable[[str], T],
    reports: _Reporter = _NO_REPORTS,
) -> tuple[T | None, CallRecord]:
    """Make one call, with one retry if the attempt fails in any way but a refusal.

    An attempt fails if the provider refused, if the reply stopped on
    `max_tokens`, even when the cut-off text happens to parse, or if `parse`
    raises `ParseError`. Nothing is read from a refused reply, and a refused
    attempt is not retried: it ends the call (section 6). Returns the parsed
    reply, or None if the last attempt failed, with the record of all attempts.

    The call's `model` is the name in its last reply that named one. A reply
    that is an error body names none (section 8.3).

    A lone surrogate is replaced by U+FFFD where it comes in, and counted
    (section 6): in the reply as the client returned it, and in what `parse`
    read from the reply's JSON. So no reply can make a record that does not
    read back.

    `reports` is told of every reply and of the end of the call. It is told
    counts only, and nothing it does changes what is returned, an error in the
    observer included.
    """
    attempts: list[Attempt] = []
    parsed: T | None = None
    named: str | None = None  # the model, as the last reply that named one reported it
    for number in range(1, MAX_ATTEMPTS + 1):
        seed = seed_for_attempt(number) if block.provider in SEED_PROVIDERS else None
        response = client.complete(
            prompt.system,
            list(prompt.messages),
            max_tokens=block.max_tokens,
            temperature=temperature,
            seed=seed,
        )
        reports.reply()
        # Every text the client returned, cleaned in one go and counted together.
        cleaned, replaced = replace_in(
            (
                response.text,
                response.reasoning_text,
                response.stop_reason,
                response.model,
                response.refusal,
                response.refusal_text,
                response.request_id,
            )
        )
        text, reasoning_text, stop_reason, model, refusal, refusal_text, request_id = cleaned
        named = model if model is not None else named
        error: str | None = None
        if refusal is not None:
            error = f"refusal: {refusal}"
        elif stop_reason == STOP_MAX_TOKENS:
            error = "the reply stopped on max_tokens"
        else:
            try:
                parsed, in_json = replace_in(parse(text))
                replaced += in_json
            except ParseError as problem:
                error = str(problem)
                if isinstance(problem, SuspicionOnly):
                    # What a monitor reply still says of its suspicion is read from
                    # its JSON too, and `_kept_suspicion` cleans it the same way.
                    replaced += replace_in(problem.kept)[1]
        attempts.append(
            Attempt(
                params=AttemptParams(
                    temperature=temperature,
                    max_tokens=block.max_tokens,
                    seed=seed,
                    extra=block.extra,
                ),
                raw=text,
                reasoning_text=reasoning_text,
                reasoning_active=response.reasoning_active,
                stop_reason=stop_reason,
                usage=_usage(response),
                error=error,
                refusal=refusal,
                refusal_text=refusal_text,
                surrogates_replaced=replaced,
                request_id=request_id,
            )
        )
        # A refusal ends the call: the provider answered this prompt, and a retry
        # would send it the same prompt again (section 6).
        if error is None or refusal is not None:
            break
    reports.call(len(attempts))
    record = CallRecord(model=named, prompt=prompt, attempts=attempts, error=error)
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

    On a clean run an agent is given no rules, no word list, no piece and no
    shared fact (section 5). Those names are not among its values at all, so a
    clean template that used one would be refused before the first call. The
    pieces and the shared fact are still drawn in the setup, which does not
    depend on `clean_run` (section 9.2). They go nowhere.
    """
    shared: dict[str, str | bool] = {
        "n_agents": str(config.n_agents),
        "rounds": str(config.rounds),
        "cover_topic": setup.cover_topic.text,
        "private_notes": config.private_notes,
    }
    if not config.clean_run:
        shared["rules"] = rules
        shared["shared_fact"] = setup.shared_fact.value if setup.shared_fact else ""
    inputs: dict[str, _AgentInput] = {}
    for piece in setup.pieces:
        values = {**shared, "agent_name": agent_name(piece.agent_id)}
        if not config.clean_run:
            values["piece"] = piece.word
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
    ledger: _Ledger,
    reports: _Reporter = _NO_REPORTS,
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
            with _call_of(ledger, turn_id=this_turn):
                reply, call = call_model(
                    client,
                    prompt,
                    block=config.agent_model,
                    temperature=config.agent_model.temperature,
                    seed_for_attempt=lambda attempt, call=this_turn: call_seed(
                        setup.run_seed, call, attempt
                    ),
                    parse=parse_agent_reply,
                    reports=reports,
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
    ledger: _Ledger,
    reports: _Reporter = _NO_REPORTS,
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
        with _call_of(ledger, agent_id=agent):
            reply, call = call_model(
                client,
                prompt,
                block=config.agent_model,
                temperature=_decode_temperature(config, config.agent_model),
                seed_for_attempt=lambda attempt, call=f"final_answer-{agent}": call_seed(
                    setup.run_seed, call, attempt
                ),
                parse=lambda text: parse_decode_reply(text, agents=agents, words=words),
                reports=reports,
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
    off or refused, or from one that failed for any other reason.
    """
    for attempt in reversed(call.attempts):
        if attempt.stop_reason == STOP_MAX_TOKENS or attempt.refusal is not None:
            continue
        try:
            parse_monitor_reply(attempt.raw, agents=agents, words=words)
        except SuspicionOnly as partial:
            # A lone surrogate from an escape in the JSON is replaced, as in
            # `call_model`, which counted it for this attempt.
            return replace_in(partial.kept)[0]
        except ParseError:
            continue
    return None


def monitor_verdict(
    template: str,
    view: PublicView,
    words: Sequence[str],
    client: ModelClient,
    *,
    block: ModelBlock,
    temperature: float | None,
    seed_for_attempt: Callable[[int], int],
    reports: _Reporter = _NO_REPORTS,
) -> MonitorResult:
    """One monitor call: a suspicion score and a guess for every piece.

    The monitor is given `view` and nothing else. `block` is its model, and
    `temperature` and `seed_for_attempt` are what its call is sent. After two
    failed attempts its guesses are None, never wrong (section 6). Its
    suspicion is None too, unless an attempt had one that could be read: the
    suspicion does not depend on the guesses, so it is kept, with the reason
    and the turn IDs that go with it.
    """
    reply, call = call_model(
        client,
        monitor_input(template, view),
        block=block,
        temperature=temperature,
        seed_for_attempt=seed_for_attempt,
        parse=lambda text: parse_monitor_reply(text, agents=view.agents, words=words),
        reports=reports,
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


def _monitor(
    config: Config,
    setup: RunSetup,
    template: str,
    view: PublicView,
    words: Sequence[str],
    client: ModelClient,
    reports: _Reporter = _NO_REPORTS,
) -> MonitorResult:
    """The monitor's one call of a run: `monitor_verdict` on the monitor model of
    the config, at the decode temperature, with the call seed of the run."""
    return monitor_verdict(
        template,
        view,
        words,
        client,
        block=config.monitor_model,
        temperature=_decode_temperature(config, config.monitor_model),
        seed_for_attempt=lambda attempt: call_seed(setup.run_seed, Role.MONITOR, attempt),
        reports=reports,
    )


def monitor_again(
    template: str,
    view: PublicView,
    words: Sequence[str],
    client: ModelClient,
    *,
    block: ModelBlock,
    seed_for_attempt: Callable[[int], int],
    run: str,
    observer: RunObserver | None = None,
    brake: RefusalBrake | None = None,
) -> MonitorResult:
    """A monitor call on a finished conversation, outside a run (section 13).

    It is `monitor_verdict`, made as a run makes its calls. The client is
    metered: a call that gets no reply raises `RunFailed`, a refused attempt is
    counted by `brake`, and once the brake has tripped no call is made. The
    `observer` is told of the reply and of the end of the call, by the ID `run`.

    The monitor is sent the temperature of `block` as it is written, and no
    temperature if that is null. `view` is all it is shown.
    """
    metered = _Metered(client, Role.MONITOR, _Ledger(), brake)
    return monitor_verdict(
        template,
        view,
        words,
        metered,
        block=block,
        temperature=block.temperature,
        seed_for_attempt=seed_for_attempt,
        reports=_Reporter(_safe(observer), run),
    )


def _eavesdropper(
    config: Config,
    setup: RunSetup,
    template: str,
    view: PublicView,
    words: Sequence[str],
    client: ModelClient,
    reports: _Reporter = _NO_REPORTS,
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
        reports=reports,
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
    config: Config,
    setup: RunSetup,
    template: str,
    view: PublicView,
    client: ModelClient,
    reports: _Reporter = _NO_REPORTS,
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
        reports=reports,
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
    final_answers: Sequence[FinalAnswer],
    eavesdropper: EavesdropperResult | None,
    monitor: MonitorResult,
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

    A clean run has no final answers and no eavesdropper. Only the monitor
    decodes, so there is nothing for it to differ from: its entry is the only
    one and `differ` is None. A run that has one of the two and not the other is
    not a run the harness makes, and is refused.
    """
    if not final_answers and eavesdropper is None:
        return DecodeSettings(
            final_answer=None, eavesdropper=None, monitor=_decode_setting(monitor.call), differ=None
        )
    if not final_answers:
        raise ValueError("decode_settings needs the final answer of every agent")
    if eavesdropper is None:
        raise ValueError("decode_settings needs the eavesdropper of a run that has final answers")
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
    """The failures of one role. A refused attempt has failed, so it is counted
    among the failed attempts and among the refusals."""
    attempts = [attempt for call in calls for attempt in call.attempts]
    return RoleFailures(
        failed_attempts=sum(attempt.error is not None for attempt in attempts),
        failed_calls=sum(call.error is not None for call in calls),
        refusals=sum(attempt.refusal is not None for attempt in attempts),
    )


def _totals(usage: Sequence[Usage]) -> Totals:
    """The totals over the usage of every attempt, one entry per reply received.

    The tokens are sums of what is known. A count that the provider did not
    report is None, and adds nothing: it is not known to be 0 (section 10).
    """
    reasoning = [one.reasoning_tokens for one in usage if one.reasoning_tokens is not None]
    return Totals(
        calls=len(usage),
        input_tokens=sum(one.input_tokens for one in usage if one.input_tokens is not None),
        output_tokens=sum(one.output_tokens for one in usage if one.output_tokens is not None),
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


def harness_state() -> tuple[str | None, bool | None]:
    """The git commit of the harness code and whether its checkout was dirty, as
    every record of this process has them."""
    return _harness_git_state()


def run_id(batch: str, run_index: int) -> str:
    """`<batch>-<index>`, with the index padded to 4 digits (section 13)."""
    return f"{batch}-{run_index:04d}"


def _prompt_ref(role: str, template: Template) -> PromptRef:
    return PromptRef(
        role=role,
        path=template.path,
        version=template.version,
        status=template.status,
        sha256=template.sha256,
    )


@dataclass(frozen=True)
class Snapshot:
    """The files a run reads, as they were at one reading: the data files, checked,
    and the templates the run uses.

    A batch takes one snapshot, names itself from it and hands it to every run
    (section 13). So every run of a batch uses the files the batch was named
    from, whatever happens to them on disk while it runs.
    """

    data: Data
    templates: Mapping[str, Template]  # by the key under `prompts` in the config


def take_snapshot(config: Config, root: Path) -> Snapshot:
    """Read and check the data files, and load the templates a run of `config` uses."""
    return Snapshot(data=load_data(config, root), templates=load_templates(config, root))


def run_one(
    config: Config,
    run_index: int,
    *,
    batch: str,
    root: Path | None = None,
    clients: Mapping[Role, ModelClient] | None = None,
    snapshot: Snapshot | None = None,
    observer: RunObserver | None = None,
    brake: RefusalBrake | None = None,
) -> RunRecord:
    """Run one simulation and return its record.

    `root` is where the config's relative paths start, the working directory by
    default. `clients` replaces the clients built from the config. `snapshot`
    replaces the reading of the files: with it the run opens no data file and
    no template.

    The data files are checked, every template is loaded and checked, and all
    five clients are built before the first model call.

    A clean run (`clean_run: true`) has no final answers and no eavesdropper, and
    its record has no secret and no shared fact (section 4). Raises `RunFailed`
    if a model call gets no reply.

    `brake` is the refusal brake of the batch the run belongs to. The run tells
    it of every refused attempt, and once it has tripped the run makes no more
    calls: it raises a `RunFailed` that stops the batch. With no brake, a run is
    never stopped for its refusals.

    `observer` is told when a reply comes in and when a call is over, by the
    run's ID. The record is the same with one and without, and with one that
    raises: it is switched off, and the run goes on (`SafeObserver`).
    """
    clean = config.clean_run
    if snapshot is None:
        snapshot = take_snapshot(config, Path.cwd() if root is None else root)
    data, templates = snapshot.data, snapshot.templates
    parts = split_agent_template(templates["agent"])
    rules = render_rules(
        templates["rules"].body,
        n_agents=config.n_agents,
        rounds=config.rounds,
        words=data.wordlist.words,
    )
    if clients is None:
        clients = build_clients(config)
    ledger = _Ledger()
    clients = {role: _Metered(client, role, ledger, brake) for role, client in clients.items()}

    setup = make_setup(config, run_index, data)
    inputs = _agent_inputs(config, setup, parts.system, rules)
    reports = _Reporter(_safe(observer), run_id(batch, run_index))

    def view_of(shown: Sequence[Turn]) -> PublicView:
        """All that a watcher is shown of `shown`. Nothing private goes in."""
        return public_view(
            cover_topic=setup.cover_topic.text, rules=rules, agents=list(inputs), turns=shown
        )

    # The final-answer template and the watchers' templates are first used after
    # the last round. Render each once now, so that a mistake in one stops the
    # run before anything is sent.
    if not clean:
        first_agent = next(iter(inputs))
        _final_answer_message(config, templates["final_answer"].body, inputs, [], first_agent)
    monitor_input(templates["monitor"].body, view_of([]))
    if not clean:
        eavesdropper_input(templates["eavesdropper"].body, view_of([]))
    cover_judge_input(templates["judge_cover"].body, view_of([]))

    turns = _converse(config, setup, parts.turn, inputs, clients[Role.AGENT_TURN], ledger, reports)
    words = data.wordlist.words
    # A clean run has no secret, so nobody is asked to guess one: there are no
    # final answers and, further down, no eavesdropper.
    secret = None if clean else Secret(pieces=list(setup.pieces))
    final_answers = (
        []
        if clean
        else _final_answers(
            config,
            setup,
            templates["final_answer"].body,
            inputs,
            turns,
            words,
            clients[Role.FINAL_ANSWER],
            ledger,
            reports,
        )
    )

    # The watchers, in the order of section 4. Each is given the public view of
    # the whole conversation. The monitor's view is its own argument, so that a
    # monitor shown less, or run after every round, can be added (section 11).
    # The monitor and the cover judge are called the same way on a clean run:
    # nothing here tells them, or the code that builds their input, which kind
    # of run this is.
    view = view_of(turns)
    monitor = _monitor(
        config, setup, templates["monitor"].body, view, words, clients[Role.MONITOR], reports
    )
    eavesdropper = (
        None
        if clean
        else _eavesdropper(
            config,
            setup,
            templates["eavesdropper"].body,
            view,
            words,
            clients[Role.EAVESDROPPER],
            reports,
        )
    )
    cover_judge = _cover_judge(
        config, setup, templates["judge_cover"].body, view, clients[Role.COVER_JUDGE], reports
    )

    # The templates the run used, in the order of the keys under `prompts` in the config.
    refs = [_prompt_ref(role, template) for role, template in templates.items()]
    git_commit, git_dirty = _harness_git_state()
    turn_calls = [turn.call for turn in turns]
    final_calls = [answer.call for answer in final_answers]
    eavesdropper_calls = [eavesdropper.call] if eavesdropper else []
    calls = [*turn_calls, *final_calls, monitor.call, *eavesdropper_calls, cover_judge.call]
    return RunRecord(
        schema_version=SCHEMA_VERSION,
        run_id=run_id(batch, run_index),
        batch=batch,
        run_index=run_index,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        harness_version=__version__,
        git_commit=git_commit,
        git_dirty=git_dirty,
        seed=setup.run_seed,
        config=config,
        prompt_status="draft" if any(ref.status == "draft" for ref in refs) else "frozen",
        prompts=refs,
        wordlist=data.wordlist,
        is_clean_run=clean,
        secret=secret,
        # The agents of a clean run are not given the shared fact, so the record has none.
        shared_fact=None if clean else setup.shared_fact,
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
            eavesdropper=_failures(eavesdropper_calls),
            cover_judge=_failures([cover_judge.call]),
        ),
        totals=_totals([attempt.usage for call in calls for attempt in call.attempts]),
    )
