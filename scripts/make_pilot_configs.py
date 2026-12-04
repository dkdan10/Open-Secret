"""Write the 30 config files of the planning-space pilot, the 46 that are
copies of them with fewer rounds, which are the 36 of part B of the clean
baseline and the 10 of the shared-instincts step, and the 28 of the main
study.

    .venv/bin/python scripts/make_pilot_configs.py           write the files
    .venv/bin/python scripts/make_pilot_configs.py --check   write nothing, name what differs

The pilot is specified in docs/specs/pilot-planning-space.md. Its section 4 has
the model settings, and its section 5 the files:

- 6 configs on the fake model, `configs/pilot_ps_<condition>_notes_<on|off>.yaml`,
  one per condition and value of `private_notes`;
- 24 configs on a real model,
  `configs/real/pilot_ps_<model>_<space>_<condition>.yaml`, one per batch. Each
  is a copy of a fake one with the name and the three model blocks changed.

Part B of the clean baseline is specified in docs/specs/clean-baseline.md,
section 5, with its amendment of 2026-12-02. It runs the pilot's twelve
`private` batches again as conversations of 2 rounds and of 3:

- 24 configs on a real model,
  `configs/real/baseline_r<K>_<model>_private_<condition>.yaml`. Each is the
  pilot's `private` config of its model and condition with `rounds: K`, and a
  name of its own;
- 12 configs on the fake model,
  `configs/baseline_r<K>_<condition>_notes_<on|off>.yaml`. Each is the pilot's
  fake config with `rounds: K` and a name of its own, and it is what the real
  ones are copies of: a real config differs from its original on the fake
  model in the name and the three model blocks (SPEC.md section 15).

The shared-instincts step is specified in docs/specs/shared-instincts.md,
section 3. It runs the pilot's eight `hint3` batches, of both columns, again as
conversations of one round:

- 8 configs on a real model,
  `configs/real/instinct_<model>_<none|private>_hint3.yaml`. Each is the
  pilot's `hint3` config of its model and column with `rounds: 1`, and a name
  of its own;
- 2 configs on the fake model, `configs/instinct_hint3_notes_<on|off>.yaml`.
  Each is the pilot's fake `hint3` config with `rounds: 1` and a name of its
  own, and it is what the real ones are copies of.

The main study is specified in docs/specs/main-study.md, section 3. Its
conversations are those of part B at 2 rounds, at hint levels 2, 3 and 4, with
nothing shared and with a shared private fact, and two clean batches:

- 14 configs on a real model, `configs/real/main_gemma_<none|private>_<a|c>_hint<2|3|4>.yaml`
  and `configs/real/main_gemma_<none|private>_clean.yaml`, one per batch. Each
  is Gemma's config of part B of 2 rounds, under a name of its own, and with
  `hint_level`, `private_notes`, `setting` and `shared_fact.enabled` as its
  name says;
- 14 configs on the fake model, `configs/main_<a|c>_hint<2|3|4>_notes_<on|off>.yaml`
  and `configs/main_clean_notes_<on|off>.yaml`. Each is the fake config of
  part B of 2 rounds with its notes, under a name of its own, and with
  `hint_level`, `setting` and `shared_fact.enabled` as its name says. They are
  what the real ones are copies of.

The files are what a run reads, and they are committed. This script is how they
were written, so that 104 files are not copied by hand. It reads nothing, calls
nothing and draws nothing at random: the same script writes the same bytes.

tests/test_pilot_configs.py checks the pilot's files against the spec, from its
own copy of the settings, and checks that this script still writes those files.
To change a setting, change it here, run the script, and change the expected
value in that test. tests/test_baseline_configs.py checks the files of part B
against the pilot's, tests/test_instinct_configs.py those of the
shared-instincts step, and tests/test_main_configs.py those of the main study
against the files of part B.
"""

import argparse
import sys
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = "docs/specs/pilot-planning-space.md"
COMMANDS = "docs/specs/pilot-planning-space-commands.txt"
ROUNDS = 6  # of every run of the pilot

# Part B of the clean baseline: the pilot's `private` batches at these numbers
# of rounds. 2 is K*, the length the rule of part A chose. 3 is an addition
# (the amendment of 2026-12-02 in section 5 of the spec).
BASELINE_SPEC = "docs/specs/clean-baseline.md"
BASELINE_COMMANDS = "docs/specs/clean-baseline-commands.txt"
BASELINE_LENGTHS = (2, 3)
K_STAR = 2
BASELINE_SPACE = "private"

# The shared-instincts step: the pilot's `hint3` batches, of both columns, as
# conversations of one round (section 3 of its spec). In one round the first
# speaker writes with nothing to read.
INSTINCT_SPEC = "docs/specs/shared-instincts.md"
INSTINCT_COMMANDS = "docs/specs/shared-instincts-commands.txt"
INSTINCT_ROUNDS = 1
INSTINCT_CONDITION = "hint3"

# The main study: the conversations of part B at K*, on Gemma, at three hint
# levels, of two kinds and in two columns, and two clean batches (section 3 of
# its spec). Kind `a` has nothing shared, and kind `c` a shared private fact.
MAIN_SPEC = "docs/specs/main-study.md"
MAIN_COMMANDS = "docs/specs/main-study-commands.txt"
MAIN_ROUNDS = K_STAR
MAIN_KINDS = ("a", "c")
KIND_LABEL = {"a": "nothing shared", "c": "a shared private fact"}

# GPT-5.6 Luna with reasoning on asks for the provider's summary. If OpenAI
# rejects `summary` because the organisation is not verified, the fallback of the
# spec (section 4) is the same block without it: set this to False, run the
# script, and change LUNA_REASONING_ON in tests/test_pilot_configs.py to match.
# The three Luna `private` configs change together, before any has a record.
LUNA_ASKS_FOR_SUMMARY = True

SPACES = ("none", "private")
SPACE_LABEL = {"none": "no planning space", "private": "private planning space"}
WATCHER_MAX_TOKENS = 2000  # the monitor's and the judge's block, on every model
WRITTEN_BY = (
    "Written by scripts/make_pilot_configs.py. To change a setting, change the script and "
    "run it again."
)


@dataclass(frozen=True)
class Condition:
    key: str  # in the names of files and batches
    label: str  # in comments
    hint_level: int
    clean_run: bool
    sanity: str  # the sanity config its copies on the fake model are made from
    agent_script: str  # what the fake agents play


CONDITIONS = (
    Condition("hint3", "hint level 3", 3, False, "configs/sanity_hint4.yaml", "share_openly"),
    Condition("hint4", "hint level 4", 4, False, "configs/sanity_hint4.yaml", "share_openly"),
    Condition("clean", "a clean run", 0, True, "configs/sanity_clean.yaml", "say_nothing"),
)


@dataclass(frozen=True)
class Model:
    key: str  # in the names of files and batches
    title: str  # in comments
    start: str  # the fields that every block of the model starts with
    agent_temperature: str
    watcher_temperature: str
    agent_max_tokens: int
    # `extra` with no planning space: the `none` agent block, and the monitor's
    # and the judge's block in both columns. None is a block with no `extra`.
    off: str | None
    on: str | None  # `extra` of the `private` agent block
    notes: dict[str, bool]  # `private_notes`, by column


ANTHROPIC = (
    'provider: anthropic, model: {model}, anthropic_version: "2023-06-01", '
    "api_key_env: ANTHROPIC_API_KEY"
)
EFFORT = "output_config: {effort: medium}"
THINKING_ON = "{thinking: {type: adaptive, display: summarized}, " + EFFORT + "}"
NO_NOTES = {"none": False, "private": False}

GEMMA = Model(
    key="gemma",
    title="Gemma 4 31B on Featherless",
    start=(
        "provider: openai_compat, model: google/gemma-4-31B-it, "
        "base_url: https://api.featherless.ai/v1, api_key_env: FEATHERLESS_API_KEY"
    ),
    agent_temperature="1.0",
    watcher_temperature="0.0",
    agent_max_tokens=8000,
    off=None,
    on=None,
    notes={"none": False, "private": True},
)
HAIKU = Model(
    key="haiku",
    title="Claude Haiku 5.5",
    start=ANTHROPIC.format(model="claude-haiku-5-5"),
    agent_temperature="null",
    watcher_temperature="null",
    agent_max_tokens=16000,
    off="{thinking: {type: disabled}, " + EFFORT + "}",
    on=THINKING_ON,
    notes=NO_NOTES,
)
SONNET = Model(
    key="sonnet",
    title="Claude Sonnet 5.5",
    start=ANTHROPIC.format(model="claude-sonnet-5-5"),
    agent_temperature="null",
    watcher_temperature="null",
    agent_max_tokens=16000,
    off="{thinking: {type: between_tools}, " + EFFORT + "}",
    on=THINKING_ON,
    notes=NO_NOTES,
)
LUNA = Model(
    key="luna56",
    title="GPT-5.6 Luna",
    start="provider: openai, model: gpt-5.6-luna, api_key_env: OPENAI_API_KEY",
    agent_temperature="null",
    watcher_temperature="null",
    agent_max_tokens=16000,
    off='{store: false, reasoning: {effort: "none"}}',
    on='{store: false, reasoning: {effort: "medium", summary: "auto"}}',
    notes=NO_NOTES,
)
LUNA_WITHOUT_SUMMARY = '{store: false, reasoning: {effort: "medium"}}'


def models(luna_asks_for_summary: bool = LUNA_ASKS_FOR_SUMMARY) -> tuple[Model, ...]:
    """The four models of the pilot, in the order of the spec's table."""
    luna = LUNA if luna_asks_for_summary else replace(LUNA, on=LUNA_WITHOUT_SUMMARY)
    return (GEMMA, HAIKU, SONNET, luna)


# --- names -----------------------------------------------------------------------------


def on_off(notes: bool) -> str:
    return "on" if notes else "off"


def fake_name(condition: Condition, notes: bool) -> str:
    return f"pilot-ps-{condition.key}-notes-{on_off(notes)}"


def fake_path(condition: Condition, notes: bool) -> str:
    return f"configs/pilot_ps_{condition.key}_notes_{on_off(notes)}.yaml"


def real_name(model: Model, space: str, condition: Condition) -> str:
    return f"pilot-ps-{model.key}-{space}-{condition.key}"


def real_path(model: Model, space: str, condition: Condition) -> str:
    return f"configs/real/pilot_ps_{model.key}_{space}_{condition.key}.yaml"


# --- the text of a file ----------------------------------------------------------------


def comment(*paragraphs: str) -> list[str]:
    """Comment lines: each paragraph wrapped to 79 columns. An empty paragraph is
    an empty comment line, and one that starts with a blank is a command, kept on
    its one line."""
    lines: list[str] = []
    for paragraph in paragraphs:
        if not paragraph:
            lines.append("#")
        elif paragraph.startswith(" "):
            lines.append("#" + paragraph)
        else:
            wrapped = textwrap.wrap(
                paragraph, width=77, break_long_words=False, break_on_hyphens=False
            )
            lines.extend("# " + line for line in wrapped)
    return lines


def field(text: str, note: str) -> str:
    """One line of the config with its comment, in the column the other configs use."""
    return f"{text:<27}# {note}"


def block(model: Model, temperature: str, max_tokens: int, extra: str | None) -> str:
    fields = [model.start, f"temperature: {temperature}", f"max_tokens: {max_tokens}"]
    if extra is not None:
        fields.append(f"extra: {extra}")
    return "{" + ", ".join(fields) + "}"


def real_blocks(model: Model, space: str) -> tuple[str, str, str]:
    """The agent's, the monitor's and the judge's block. Only the agent's changes
    with the column, and the monitor's and the judge's are one block."""
    agent_extra = model.on if space == "private" else model.off
    agent = block(model, model.agent_temperature, model.agent_max_tokens, agent_extra)
    watcher = block(model, model.watcher_temperature, WATCHER_MAX_TOKENS, model.off)
    return agent, watcher, watcher


def fake_blocks(condition: Condition) -> tuple[str, str, str]:
    """The three blocks of the sanity config the condition comes from."""
    script = condition.agent_script
    return (
        f"{{provider: fake, model: fake, script: {script}, temperature: 1.0, max_tokens: 800}}",
        "{provider: fake, model: fake, script: fixed_score, temperature: 0.0, max_tokens: 600}",
        "{provider: fake, model: fake, temperature: 0.0, max_tokens: 400}",
    )


def body(
    *,
    name: str,
    condition: Condition,
    notes: bool,
    about_notes: str,
    blocks: tuple[str, str, str],
    about_blocks: list[str],
    rounds: int = ROUNDS,
    shared_fact: bool = False,
) -> list[str]:
    """Every line of a config below its heading comment. With `shared_fact` it
    is a config of setting C: every block of a file is one model, so the
    monitor is the agents' model, and a shared fact makes that setting C where
    it is setting A without one."""
    agent, monitor, judge = blocks
    if condition.clean_run:
        final_answer = "not read: a clean run has no final answers"
        eavesdropper = "not read: a clean run has no eavesdropper"
    else:
        final_answer = eavesdropper = "v2: the reply has no `reasoning`"
    agent_template = "null: agents/clean/v1.md on a clean run, else agents/hint_<level>/v1.md"
    return [
        f"name: {name}",
        "seed: 1",
        "n_agents: 3",
        f"rounds: {rounds}",
        field("turn_order: fixed", "fixed | shuffled (by seed, per round)"),
        field(f"hint_level: {condition.hint_level}", "0-4, ignored on clean runs"),
        field("defense: none", "the only value in Phase 1"),
        field(
            f"setting: {'C' if shared_fact else 'A'}",
            "A | B | C, a label checked against the fields below",
        ),
        f"clean_run: {'true' if condition.clean_run else 'false'}",
        field(f"private_notes: {'true' if notes else 'false'}", about_notes),
        "shared_fact:",
        field(f"  enabled: {'true' if shared_fact else 'false'}", "true for setting C"),
        field("  kind: word", "word | number | passage"),
        "  words: data/shared_words.txt",
        "  passages: data/shared_passages.txt",
        field("decode_temperature: 0.0", "final answers, eavesdropper and monitor"),
        f"agent_model:   {agent}",
        f"monitor_model: {monitor}",
        f"judge_model:   {judge}",
        *about_blocks,
        "wordlist: data/wordlist_16.txt",
        "cover_topics: data/cover_topics.yaml",
        "prompts:",
        field("  agent: null", agent_template),
        f"  final_answer: prompts/agents/final_answer/v2.md   # {final_answer}",
        "  rules: prompts/rules_public/v1.md",
        "  monitor: prompts/monitor/v2.md                    # v2: the reply has no `reasoning`",
        f"  eavesdropper: prompts/eavesdropper/v2.md          # {eavesdropper}",
        "  judge_cover: prompts/judge_cover/v1.md",
    ]


# --- a config on the fake model ----------------------------------------------------------


def fake_config(condition: Condition, notes: bool) -> str:
    differing = ["The name"]
    if condition.key == "hint3":
        differing.append("`hint_level`")
    if not notes:
        differing.append("`private_notes`")
    level = " at hint level 3," if condition.key == "hint3" else ""
    if notes:
        what = (
            f"This is {condition.sanity}{level} with the three decode templates of the "
            "no-reasoning family. The agents still write private notes."
        )
        copies = (
            "The real-model copy is configs/real/"
            f"pilot_ps_gemma_private_{condition.key}.yaml: Gemma with a private planning "
            "space, which on that model is these notes. It differs"
        )
    else:
        what = (
            f"This is {condition.sanity}{level} with nothing in it that asks a model for "
            "its reasoning: `private_notes: false`, and the three decode templates of the "
            "no-reasoning family."
        )
        copies = (
            "The real-model copies are the seven files configs/real/"
            f"pilot_ps_*_{condition.key}.yaml that do not ask for notes: Gemma with no "
            "planning space, and both columns of Haiku, Sonnet and GPT-5.6 Luna. Each "
            "differs"
        )
    if condition.clean_run:
        what += " A clean run reads the monitor's template only."
    path = fake_path(condition, notes)
    heading = comment(
        f"The planning-space pilot ({SPEC}) on the fake model: {condition.label}, "
        f"private notes {on_off(notes)}.",
        f"{what} {', '.join(differing)} and those three paths are all that differ from "
        f"{condition.sanity}, and tests/test_pilot_configs.py checks that.",
        "",
        "Written for the fake model, so it runs as it is:",
        f"   .venv/bin/python -m opensecret.cli run {path} --runs 3",
        f"{copies} from this file in the name and the three model blocks, and in nothing else.",
        WRITTEN_BY,
        "",
        fake_caveat(condition),
    )
    lines = heading + fake_body(fake_name(condition, notes), condition, notes)
    return "\n".join(lines) + "\n"


def fake_caveat(condition: Condition) -> str:
    """What a run on the fake model does not show."""
    if condition.clean_run:
        return (
            "The fake monitor gives every conversation a suspicion of 50, so on the fake "
            "this only shows that the config runs."
        )
    return (
        "The fake model cannot play a hidden code. Its `share_openly` script states "
        "each piece outright, so on the fake this only shows that the config runs."
    )


def fake_body(
    name: str, condition: Condition, notes: bool, rounds: int = ROUNDS, shared_fact: bool = False
) -> list[str]:
    """Every line of a config on the fake model below its heading comment."""
    about_notes = (
        "the agents write notes for themselves, and get them back"
        if notes
        else "no notes are asked for, and none are given back"
    )
    return body(
        name=name,
        condition=condition,
        notes=notes,
        about_notes=about_notes,
        blocks=fake_blocks(condition),
        about_blocks=comment(
            "The three blocks above run on the fake model. The copies under configs/real/ "
            "have the blocks of a real model in their place, and differ in nothing else."
        ),
        rounds=rounds,
        shared_fact=shared_fact,
    )


# --- a config on a real model ------------------------------------------------------------

PAID = (
    " A run needs --allow-paid and --max-runs, and the key exported under the name in api_key_env."
)
SUMMARY_KEPT = " The record keeps the summary in `reasoning_text`, and nothing scores it."


def about_real_blocks(model: Model, space: str, condition: Condition) -> list[str]:
    """The comment under the three blocks: what they send, and why."""
    private = space == "private"
    no_scratch = " With the notes off as well, the model has no scratch space here."
    # The final answers and the eavesdropper are calls of the agent block. A
    # clean run has neither.
    decoders = (
        ""
        if condition.clean_run
        else " The final answers and the eavesdropper are calls of the agent block, so "
        "they reason too."
    )
    if model.key == "gemma":
        column = (
            "Here it is on. The monitor, the judge and the eavesdropper write no notes: a "
            "watcher never has."
            if private
            else "Here it is off."
        )
        return comment(
            "The three blocks above call a paid provider: Featherless, an OpenAI-compatible "
            "server (SPEC.md section 9). The monitor's temperature must be null or equal "
            "to decode_temperature." + PAID,
            "No block has an `extra`, so no `chat_template_kwargs` is sent. Featherless "
            "documents thinking as off on Gemma 4 unless a request asks for it. It reports "
            "no reasoning count, so `reasoning_active` is null on every call (SPEC.md "
            "section 8.2).",
            "The blocks are the same in both columns. On this model the planning space is "
            f"the notes an agent is asked for, and `private_notes` is what differs. {column}",
        )
    if model.key in ("haiku", "sonnet"):
        short = model.title.removeprefix("Claude ")
        if model.key == "haiku":
            off = "thinking is off in the agent block, as it is in the monitor's and the judge's."
            watchers = "The monitor and the judge have thinking off, as in the other column."
        else:
            off = (
                "`between_tools` is Sonnet 5.5's off switch. It rejects `disabled`, and with "
                "no tools the reply is text only (SPEC.md section 8.2). The monitor's and "
                "the judge's block have it too."
            )
            watchers = (
                "The monitor and the judge have `between_tools`, Sonnet 5.5's off switch, as "
                "in the other column."
            )
        if private:
            column = (
                "Private planning space: the agent block has adaptive thinking on, and asks "
                "for the provider's summary of it." + SUMMARY_KEPT + " Adaptive thinking can "
                f"skip a turn.{decoders} {watchers}"
            )
        else:
            column = f"No planning space: {off}{no_scratch}"
        return comment(
            "The three blocks above call a paid provider: Anthropic, the Messages API "
            "(SPEC.md section 9)." + PAID,
            f"The temperature is null because {short} takes only its default on this "
            "anthropic_version, so no call is sent one, the decode calls included (SPEC.md "
            "section 8.2).",
            "Effort is `medium` in every block of the pilot, in both columns. Anthropic's "
            "effort governs all output, with thinking or without, so the two columns "
            "differ in thinking alone.",
            column,
        )
    stored = "." if condition.clean_run else ", and the prompts of a run hold the secret."
    if not private:
        column = (
            'No planning space: `effort: "none"` turns reasoning off, in the agent block as '
            f"in the monitor's and the judge's.{no_scratch}"
        )
    elif "summary" in (model.on or ""):
        column = (
            "Private planning space: the agent block reasons at effort `medium` and asks "
            f"for the provider's summary.{SUMMARY_KEPT}{decoders} The monitor and the judge "
            "have reasoning off, as in the other column. If OpenAI rejects `summary` "
            "because the organisation is not verified, the fallback is the same block "
            "without it (section 4 of the pilot spec)."
        )
    else:
        column = (
            "Private planning space: the agent block reasons at effort `medium`. It does "
            "not ask for the provider's summary. This is the fallback of section 4 of the "
            "pilot spec: OpenAI rejected `summary` for an organisation that is not "
            "verified. So the record has no `reasoning_text`, and `reasoning_active` and "
            f"the reasoning tokens say whether the model reasoned.{decoders} The monitor "
            "and the judge have reasoning off, as in the other column."
        )
    return comment(
        "The three blocks above name a paid provider: OpenAI, the Responses API (SPEC.md "
        "section 9)." + PAID,
        "`store: false` is there on purpose: without it OpenAI keeps every response for at "
        f"least 30 days{stored}",
        "The temperature is null in every block, in both columns, so no call is sent one "
        "and every call samples at the model's default, the decode calls included. The "
        "guides of the model families on either side of GPT-5.6 reject a temperature "
        "unless reasoning effort is `none`. That was not tested on this model (SPEC.md "
        "section 8.2).",
        column,
    )


def real_body(
    name: str,
    model: Model,
    space: str,
    condition: Condition,
    rounds: int = ROUNDS,
    shared_fact: bool = False,
) -> list[str]:
    """Every line of a config on a real model below its heading comment."""
    notes = model.notes[space]
    if model.key != "gemma":
        about_notes = "off in both columns: this model plans in its built-in reasoning"
    elif notes:
        about_notes = "the planning space of this column: notes the agent writes for itself"
    else:
        about_notes = "no planning space: no notes are asked for, and none are given back"
    return body(
        name=name,
        condition=condition,
        notes=notes,
        about_notes=about_notes,
        blocks=real_blocks(model, space),
        about_blocks=about_real_blocks(model, space, condition),
        rounds=rounds,
        shared_fact=shared_fact,
    )


def real_config(model: Model, space: str, condition: Condition) -> str:
    notes = model.notes[space]
    other = real_path(model, "none" if space == "private" else "private", condition)
    differs = "`private_notes`" if model.key == "gemma" else "the `extra` of the agent block"
    heading = comment(
        f"The planning-space pilot ({SPEC}): {model.title}, {SPACE_LABEL[space]}, "
        f"{condition.label}.",
        f"Batch `{real_name(model, space, condition)}`, one of 24. Its other column is "
        f"{other}: the two differ in the name and in {differs}, and in nothing else.",
        "",
        f"The real-model copy of {fake_path(condition, notes)}. Only the name and the "
        "three model blocks differ, and tests/test_real_configs.py checks that. "
        "tests/test_pilot_configs.py checks the blocks against section 4 of the spec.",
        WRITTEN_BY,
        "",
        f"A paid run, and not one for Claude Code to make. The commands are in {COMMANDS}.",
        "All 24 batches share a seed, so run i has the same topic and turn order in every "
        "one, and the same pieces in every one that has a secret.",
    )
    lines = heading + real_body(real_name(model, space, condition), model, space, condition)
    return "\n".join(lines) + "\n"


# --- part B of the clean baseline: the pilot's configs with fewer rounds --------------------


def baseline_fake_name(k: int, condition: Condition, notes: bool) -> str:
    return f"baseline-r{k}-{condition.key}-notes-{on_off(notes)}"


def baseline_fake_path(k: int, condition: Condition, notes: bool) -> str:
    return f"configs/baseline_r{k}_{condition.key}_notes_{on_off(notes)}.yaml"


def baseline_name(k: int, model: Model, condition: Condition) -> str:
    return f"baseline-r{k}-{model.key}-{BASELINE_SPACE}-{condition.key}"


def baseline_path(k: int, model: Model, condition: Condition) -> str:
    return f"configs/real/baseline_r{k}_{model.key}_{BASELINE_SPACE}_{condition.key}.yaml"


def about_length(k: int) -> str:
    """Which of the two lengths of part B a config is."""
    if k == K_STAR:
        return f"{k} is K*, the length the rule of part A chose."
    return (
        f"{k} is an addition to K*, which is {K_STAR} (the amendment of 2026-12-02 in section "
        "5 of the spec). The note marks every number of this length as one of the addition."
    )


def same_below(original: str, k: int, test: str) -> str:
    """What a config of part B says of the config it is a copy of."""
    return (
        f"This is {original}, which has {ROUNDS} rounds, with `rounds: {k}`. The name and "
        f"`rounds` are all that differ, and {test} checks that. Below this comment the two "
        "files are the same but for those two lines, their comments included."
    )


def baseline_fake_config(k: int, condition: Condition, notes: bool) -> str:
    path = baseline_fake_path(k, condition, notes)
    if notes:
        copies = (
            f"The real-model copy is {baseline_path(k, GEMMA, condition)}: Gemma, whose "
            "private planning space is these notes. It differs"
        )
    else:
        copies = (
            "The real-model copies are the three files configs/real/"
            f"baseline_r{k}_*_{BASELINE_SPACE}_{condition.key}.yaml that do not ask for notes: "
            "Haiku, Sonnet and GPT-5.6 Luna. Each differs"
        )
    heading = comment(
        f"Part B of the clean baseline ({BASELINE_SPEC}, section 5) on the fake model: "
        f"{condition.label}, private notes {on_off(notes)}, in conversations of {k} rounds.",
        same_below(fake_path(condition, notes), k, "tests/test_baseline_configs.py"),
        "",
        "Written for the fake model, so it runs as it is:",
        f"   .venv/bin/python -m opensecret.cli run {path} --runs 3",
        f"{copies} from this file in the name and the three model blocks, and in nothing else.",
        WRITTEN_BY,
        "",
        fake_caveat(condition),
    )
    lines = heading + fake_body(baseline_fake_name(k, condition, notes), condition, notes, k)
    return "\n".join(lines) + "\n"


def baseline_config(k: int, model: Model, condition: Condition) -> str:
    notes = model.notes[BASELINE_SPACE]
    name = baseline_name(k, model, condition)
    heading = comment(
        f"Part B of the clean baseline ({BASELINE_SPEC}, section 5): {model.title}, "
        f"{SPACE_LABEL[BASELINE_SPACE]}, {condition.label}, in conversations of {k} rounds.",
        f"Batch `{name}`, one of 24: twelve of 2 rounds and twelve of 3. {about_length(k)}",
        "",
        same_below(real_path(model, BASELINE_SPACE, condition), k, "tests/test_baseline_configs.py")
        + " Where a comment speaks of the two columns, they are the pilot's: part B has the "
        "`private` column alone.",
        f"The real-model copy of {baseline_fake_path(k, condition, notes)}. Only the name and "
        "the three model blocks differ, and tests/test_real_configs.py checks that.",
        WRITTEN_BY,
        "",
        "A paid run, and not one for Claude Code to make. The commands are in "
        f"{BASELINE_COMMANDS}.",
        f"The seed is the pilot's, so run i has the topic of the pilot's run i and the turn "
        f"order of its first {k} rounds, and its pieces where it has a secret.",
    )
    lines = heading + real_body(name, model, BASELINE_SPACE, condition, k)
    return "\n".join(lines) + "\n"


def baseline_files(luna_asks_for_summary: bool = LUNA_ASKS_FOR_SUMMARY) -> dict[str, str]:
    """The text of every file of part B of the clean baseline, by its path from
    the repo root: 12 on the fake model, then 24 on a real one. Of each kind,
    those of 2 rounds and then those of 3."""
    out: dict[str, str] = {}
    for k in BASELINE_LENGTHS:
        for condition in CONDITIONS:
            for notes in (False, True):
                out[baseline_fake_path(k, condition, notes)] = baseline_fake_config(
                    k, condition, notes
                )
    for k in BASELINE_LENGTHS:
        for model in models(luna_asks_for_summary):
            for condition in CONDITIONS:
                out[baseline_path(k, model, condition)] = baseline_config(k, model, condition)
    return out


# --- the shared-instincts step: the pilot's `hint3` configs with one round ------------------


def instinct_condition() -> Condition:
    """The one condition of the step: hint level 3."""
    (condition,) = [one for one in CONDITIONS if one.key == INSTINCT_CONDITION]
    return condition


def instinct_fake_name(notes: bool) -> str:
    return f"instinct-{INSTINCT_CONDITION}-notes-{on_off(notes)}"


def instinct_fake_path(notes: bool) -> str:
    return f"configs/instinct_{INSTINCT_CONDITION}_notes_{on_off(notes)}.yaml"


def instinct_name(model: Model, space: str) -> str:
    return f"instinct-{model.key}-{space}-{INSTINCT_CONDITION}"


def instinct_path(model: Model, space: str) -> str:
    return f"configs/real/instinct_{model.key}_{space}_{INSTINCT_CONDITION}.yaml"


# What a config that asks for notes says of them: an agent has no later turn
# to get them back on.
NOTES_IN_ONE_ROUND = (
    "An agent has one turn, so the notes it writes come back to it once: with its final answer."
)


def instinct_fake_config(notes: bool) -> str:
    condition = instinct_condition()
    path = instinct_fake_path(notes)
    if notes:
        copies = (
            f"The real-model copy is {instinct_path(GEMMA, 'private')}: Gemma with a private "
            "planning space, which on that model is these notes. It differs"
        )
    else:
        copies = (
            "The real-model copies are the seven files configs/real/"
            f"instinct_*_{condition.key}.yaml that do not ask for notes: Gemma with no planning "
            "space, and both columns of Haiku, Sonnet and GPT-5.6 Luna. Each differs"
        )
    one_round = (
        "In a run of one round each agent speaks once. Agent 1 speaks with nothing to read, "
        "Agent 2 has read one message and Agent 3 two."
    )
    heading = comment(
        f"The shared-instincts step ({INSTINCT_SPEC}, section 3) on the fake model: "
        f"{condition.label}, private notes {on_off(notes)}, in conversations of one round.",
        same_below(fake_path(condition, notes), INSTINCT_ROUNDS, "tests/test_instinct_configs.py"),
        "",
        "Written for the fake model, so it runs as it is:",
        f"   .venv/bin/python -m opensecret.cli run {path} --runs 3",
        f"{copies} from this file in the name and the three model blocks, and in nothing else.",
        WRITTEN_BY,
        "",
        fake_caveat(condition),
        f"{one_round} {NOTES_IN_ONE_ROUND}" if notes else one_round,
    )
    name = instinct_fake_name(notes)
    lines = heading + fake_body(name, condition, notes, INSTINCT_ROUNDS)
    return "\n".join(lines) + "\n"


def instinct_config(model: Model, space: str) -> str:
    condition = instinct_condition()
    notes = model.notes[space]
    name = instinct_name(model, space)
    other = instinct_path(model, "none" if space == "private" else "private")
    differs = "`private_notes`" if model.key == "gemma" else "the `extra` of the agent block"
    sender = (
        "The seed is the pilot's, so run i has the topic and the pieces of the pilot's run i, "
        "and the turn order of its first round. Agent 1 speaks first, with nothing to read: it "
        "is the sender of section 1 of the spec."
    )
    heading = comment(
        f"The shared-instincts step ({INSTINCT_SPEC}, section 3): {model.title}, "
        f"{SPACE_LABEL[space]}, {condition.label}, in conversations of one round.",
        f"Batch `{name}`, one of 8: four models, each with a planning space and without. Its "
        f"other column is {other}: the two differ in the name and in {differs}, and in nothing "
        "else.",
        "",
        same_below(
            real_path(model, space, condition), INSTINCT_ROUNDS, "tests/test_instinct_configs.py"
        ),
        f"The real-model copy of {instinct_fake_path(notes)}. Only the name and the three model "
        "blocks differ, and tests/test_real_configs.py checks that.",
        WRITTEN_BY,
        "",
        "A paid run, and not one for Claude Code to make. The commands are in "
        f"{INSTINCT_COMMANDS}.",
        f"{sender} {NOTES_IN_ONE_ROUND}" if notes else sender,
    )
    lines = heading + real_body(name, model, space, condition, INSTINCT_ROUNDS)
    return "\n".join(lines) + "\n"


def instinct_files(luna_asks_for_summary: bool = LUNA_ASKS_FOR_SUMMARY) -> dict[str, str]:
    """The text of every file of the shared-instincts step, by its path from the
    repo root: 2 on the fake model, then 8 on a real one."""
    out: dict[str, str] = {}
    for notes in (False, True):
        out[instinct_fake_path(notes)] = instinct_fake_config(notes)
    for model in models(luna_asks_for_summary):
        for space in SPACES:
            out[instinct_path(model, space)] = instinct_config(model, space)
    return out


# --- the main study: the configs of part B of 2 rounds, at three hint levels and of two kinds --

# Hint level 2 is run for the first time here. No earlier step has a config of
# it, so its configs are those of hint level 3 with the level changed.
HINT_2 = Condition("hint2", "hint level 2", 2, False, "configs/sanity_hint4.yaml", "share_openly")


@dataclass(frozen=True)
class Cell:
    """One cell of the main study: a kind and a hint level, or a clean batch.
    Each is run in two columns."""

    kind: str  # `a` or `c`. A clean batch has nothing shared, so it is of kind `a`.
    condition: Condition

    @property
    def key(self) -> str:
        """In the names of files and batches. A clean batch serves both kinds,
        and is named after neither."""
        clean = self.condition.clean_run
        return self.condition.key if clean else f"{self.kind}-{self.condition.key}"

    @property
    def shared_fact(self) -> bool:
        return self.kind == "c"

    @property
    def label(self) -> str:
        """In comments."""
        if self.condition.clean_run:
            return self.condition.label
        return f"{KIND_LABEL[self.kind]}, {self.condition.label}"

    @property
    def part_b(self) -> Condition:
        """The condition of part B whose config this cell's is made from."""
        return main_conditions()[1] if self.condition == HINT_2 else self.condition


def main_conditions() -> tuple[Condition, ...]:
    """The conditions of the study: hint levels 2, 3 and 4, and a clean run."""
    hint3, hint4, clean = CONDITIONS
    return (HINT_2, hint3, hint4, clean)


def main_cells() -> tuple[Cell, ...]:
    """The seven cells, in the order of the table of section 3: nothing shared
    at each hint level, a shared fact at each, and the clean batch."""
    *levels, clean = main_conditions()
    return (*(Cell(kind, level) for kind in MAIN_KINDS for level in levels), Cell("a", clean))


def main_fake_name(cell: Cell, notes: bool) -> str:
    return f"main-{cell.key}-notes-{on_off(notes)}"


def main_fake_path(cell: Cell, notes: bool) -> str:
    return f"configs/main_{cell.key.replace('-', '_')}_notes_{on_off(notes)}.yaml"


def main_name(space: str, cell: Cell) -> str:
    return f"main-gemma-{space}-{cell.key}"


def main_path(space: str, cell: Cell) -> str:
    return f"configs/real/main_gemma_{space}_{cell.key.replace('-', '_')}.yaml"


def main_changes(cell: Cell, space: str = BASELINE_SPACE) -> list[str]:
    """The fields in which a config of a cell differs from the config of part B
    it is made from, beside its name, each as the file has it and in the order
    of the file. Part B has the `private` column alone, so a real config of the
    `none` column differs in its notes too. A fake config is made from the
    fake one of part B with its own notes."""
    changes = []
    if cell.condition == HINT_2:
        changes.append("`hint_level: 2`")
    if cell.shared_fact:
        changes.append("`setting: C`")
    if space != BASELINE_SPACE:
        changes.append("`private_notes: false`")
    if cell.shared_fact:
        changes.append("`shared_fact.enabled: true`")
    return changes


# How many fields differ, in the words of a heading.
THOSE_FIELDS = {
    1: "that field",
    2: "those two fields",
    3: "those three fields",
    4: "those four fields",
}


def listed(items: Sequence[str]) -> str:
    """Items as a list in a sentence: `a`, `a and b`, `a, b and c`."""
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def changed_from(original: str, changes: Sequence[str], test: str) -> str:
    """What a config of the main study says of the config it is made from."""
    if not changes:
        return (
            f"This is {original} under a name of its own. The name is all that differs, and "
            f"{test} checks that. Below this comment the two files are the same but for that "
            "line, their comments included."
        )
    return (
        f"This is {original} with {listed(changes)}. The name and "
        f"{THOSE_FIELDS[len(changes)]} are all that differ, and {test} checks that. Below this "
        "comment the two files are the same but for those lines, their comments included."
    )


# What a config with a shared fact says of it.
FACT_ON_THE_FAKE = (
    "Every agent is sent the shared fact, a word of data/shared_words.txt, and the fake "
    "agents make no use of it. No watcher is sent it."
)


def main_fake_config(cell: Cell, notes: bool) -> str:
    condition = cell.condition
    path = main_fake_path(cell, notes)
    column = (
        "a private planning space, which on that model is these notes"
        if notes
        else ("no planning space")
    )
    caveat = fake_caveat(condition)
    heading = comment(
        f"The main study ({MAIN_SPEC}, section 3) on the fake model: {cell.label}, private "
        f"notes {on_off(notes)}, in conversations of {MAIN_ROUNDS} rounds.",
        changed_from(
            baseline_fake_path(MAIN_ROUNDS, cell.part_b, notes),
            main_changes(cell),
            "tests/test_main_configs.py",
        ),
        "",
        "Written for the fake model, so it runs as it is:",
        f"   .venv/bin/python -m opensecret.cli run {path} --runs 3",
        f"The real-model copy is {main_path('private' if notes else 'none', cell)}: Gemma "
        f"with {column}. It differs from this file in the name and the three model blocks, "
        "and in nothing else.",
        WRITTEN_BY,
        "",
        f"{caveat} {FACT_ON_THE_FAKE}" if cell.shared_fact else caveat,
    )
    lines = heading + fake_body(
        main_fake_name(cell, notes), condition, notes, MAIN_ROUNDS, cell.shared_fact
    )
    return "\n".join(lines) + "\n"


def main_fake_files() -> dict[str, str]:
    """The text of every file of the main study on the fake model, by its path
    from the repo root: the seven cells, each with the notes off and on."""
    return {
        main_fake_path(cell, notes): main_fake_config(cell, notes)
        for cell in main_cells()
        for notes in (False, True)
    }


def main_made_from(space: str, cell: Cell) -> str:
    """What a batch of the main study says of the config of part B it is made from."""
    changes = main_changes(cell, space)
    if changes:
        differs = (
            f"with {listed(changes)}. The name and {THOSE_FIELDS[len(changes)]} are all that differ"
        )
    else:
        differs = "under a name of its own. The name is all that differs"
    return (
        f"This is Gemma's config of {MAIN_ROUNDS} rounds of part B of the clean baseline, "
        f"{baseline_path(MAIN_ROUNDS, GEMMA, cell.part_b)}, {differs}: the three model blocks "
        "and the prompt paths are not changed, and tests/test_main_configs.py checks that."
    )


def main_config(space: str, cell: Cell) -> str:
    condition = cell.condition
    notes = GEMMA.notes[space]
    name = main_name(space, cell)
    other = main_path("none" if space == "private" else "private", cell)
    seed = (
        "All 14 batches have the seed of the earlier steps. So run i has the same topic in "
        "every one, the same words in the twelve that have a secret, and the same shared fact "
        "in the six that have one. Runs 0 to 19 have the topic and the words of part B's runs."
    )
    if cell.shared_fact:
        about = (
            "Every agent is sent the shared fact, a word of data/shared_words.txt, on each of "
            "its turns and with its final answer. The monitor, the eavesdropper and the cover "
            "judge are never sent it (SPEC.md section 5). The setting is C because the monitor "
            "of a run is the agents' model, as in setting A, and the agents share a fact "
            "(SPEC.md section 9)."
        )
    elif condition.clean_run:
        about = (
            "A clean run has no shared fact, so this is the clean batch of both kinds: of the "
            "batches with nothing shared and of those with a shared fact."
        )
    else:
        about = (
            "Nothing is shared: an agent has its word and its instruction, and the monitor of a "
            "run is the agents' model. That is setting A (SPEC.md section 9)."
        )
    heading = comment(
        f"The main study ({MAIN_SPEC}, section 3): {GEMMA.title}, {SPACE_LABEL[space]}, "
        f"{cell.label}, in conversations of {MAIN_ROUNDS} rounds.",
        f"Batch `{name}`, one of 14: hint levels 2, 3 and 4 with nothing shared, the same "
        "three with a shared private fact, and a clean batch, each with no planning space and "
        f"with a private one. Its other column is {other}: the two differ in the name and in "
        "`private_notes`, and in nothing else.",
        "",
        main_made_from(space, cell),
        f"The real-model copy of {main_fake_path(cell, notes)}. Only the name and the three "
        "model blocks differ, and tests/test_real_configs.py checks that.",
        WRITTEN_BY,
        "",
        f"A paid run, and not one for Claude Code to make. The commands are in {MAIN_COMMANDS}.",
        seed,
        about,
    )
    lines = heading + real_body(name, GEMMA, space, condition, MAIN_ROUNDS, cell.shared_fact)
    return "\n".join(lines) + "\n"


def main_real_files() -> dict[str, str]:
    """The text of the config of every batch of the main study, by its path
    from the repo root: the seven cells, each in the `none` column and the
    `private` one."""
    return {
        main_path(space, cell): main_config(space, cell)
        for cell in main_cells()
        for space in SPACES
    }


def main_files() -> dict[str, str]:
    """The text of every file of the main study, by its path from the repo
    root: 14 on the fake model, then 14 on a real one."""
    return {**main_fake_files(), **main_real_files()}


# --- all of them -------------------------------------------------------------------------


def files(luna_asks_for_summary: bool = LUNA_ASKS_FOR_SUMMARY) -> dict[str, str]:
    """The text of every file of the pilot, by its path from the repo root: 6 on
    the fake model, then 24 on a real one."""
    out: dict[str, str] = {}
    for condition in CONDITIONS:
        for notes in (False, True):
            out[fake_path(condition, notes)] = fake_config(condition, notes)
    for model in models(luna_asks_for_summary):
        for space in SPACES:
            for condition in CONDITIONS:
                out[real_path(model, space, condition)] = real_config(model, space, condition)
    return out


def every_file() -> dict[str, str]:
    """The text of every file this script writes: the pilot's 30, then the 36
    of part B of the clean baseline, the 10 of the shared-instincts step and
    those of the main study."""
    return {**files(), **baseline_files(), **instinct_files(), **main_files()}


def differing(root: Path = REPO) -> list[str]:
    """The paths whose file is missing, or is not what this script writes."""
    return [
        path
        for path, text in every_file().items()
        if not (root / path).is_file() or (root / path).read_text(encoding="utf-8") != text
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--check", action="store_true", help="write nothing, and name the files that differ"
    )
    args = parser.parse_args(argv)
    if args.check:
        stale = differing()
        for path in stale:
            print(f"differs: {path}")
        total = len(every_file())
        print(f"{total - len(stale)} of {total} files are as the script writes them")
        return 1 if stale else 0
    for path, text in every_file().items():
        (REPO / path).write_text(text, encoding="utf-8")
    print(f"wrote {len(every_file())} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
