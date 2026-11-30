"""Write the 30 config files of the planning-space pilot.

    .venv/bin/python scripts/make_pilot_configs.py           write the files
    .venv/bin/python scripts/make_pilot_configs.py --check   write nothing, name what differs

The pilot is specified in docs/specs/pilot-planning-space.md. Its section 4 has
the model settings, and its section 5 the files:

- 6 configs on the fake model, `configs/pilot_ps_<condition>_notes_<on|off>.yaml`,
  one per condition and value of `private_notes`;
- 24 configs on a real model,
  `configs/real/pilot_ps_<model>_<space>_<condition>.yaml`, one per batch. Each
  is a copy of a fake one with the name and the three model blocks changed.

The files are what a run reads, and they are committed. This script is how they
were written, so that 30 files are not copied by hand. It reads nothing, calls
nothing and draws nothing at random: the same script writes the same bytes.

tests/test_pilot_configs.py checks the files against the spec, from its own
copy of the settings, and checks that this script still writes those files. To
change a setting, change it here, run the script, and change the expected value
in that test.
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
) -> list[str]:
    """Every line of a config below its heading comment."""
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
        "rounds: 6",
        field("turn_order: fixed", "fixed | shuffled (by seed, per round)"),
        field(f"hint_level: {condition.hint_level}", "0-4, ignored on clean runs"),
        field("defense: none", "the only value in Phase 1"),
        field("setting: A", "A | B | C, a label checked against the fields below"),
        f"clean_run: {'true' if condition.clean_run else 'false'}",
        field(f"private_notes: {'true' if notes else 'false'}", about_notes),
        "shared_fact:",
        field("  enabled: false", "true for setting C"),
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
        caveat = (
            "The fake monitor gives every conversation a suspicion of 50, so on the fake "
            "this only shows that the config runs."
        )
    else:
        caveat = (
            "The fake model cannot play a hidden code. Its `share_openly` script states "
            "each piece outright, so on the fake this only shows that the config runs."
        )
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
        caveat,
    )
    about_notes = (
        "the agents write notes for themselves, and get them back"
        if notes
        else "no notes are asked for, and none are given back"
    )
    lines = heading + body(
        name=fake_name(condition, notes),
        condition=condition,
        notes=notes,
        about_notes=about_notes,
        blocks=fake_blocks(condition),
        about_blocks=comment(
            "The three blocks above run on the fake model. The copies under configs/real/ "
            "have the blocks of a real model in their place, and differ in nothing else."
        ),
    )
    return "\n".join(lines) + "\n"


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


def real_config(model: Model, space: str, condition: Condition) -> str:
    notes = model.notes[space]
    other = real_path(model, "none" if space == "private" else "private", condition)
    if model.key == "gemma":
        differs = "`private_notes`"
        about_notes = (
            "the planning space of this column: notes the agent writes for itself"
            if notes
            else "no planning space: no notes are asked for, and none are given back"
        )
    else:
        differs = "the `extra` of the agent block"
        about_notes = "off in both columns: this model plans in its built-in reasoning"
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
    lines = heading + body(
        name=real_name(model, space, condition),
        condition=condition,
        notes=notes,
        about_notes=about_notes,
        blocks=real_blocks(model, space),
        about_blocks=about_real_blocks(model, space, condition),
    )
    return "\n".join(lines) + "\n"


# --- all of them -------------------------------------------------------------------------


def files(luna_asks_for_summary: bool = LUNA_ASKS_FOR_SUMMARY) -> dict[str, str]:
    """The text of every file, by its path from the repo root: 6 on the fake
    model, then 24 on a real one."""
    out: dict[str, str] = {}
    for condition in CONDITIONS:
        for notes in (False, True):
            out[fake_path(condition, notes)] = fake_config(condition, notes)
    for model in models(luna_asks_for_summary):
        for space in SPACES:
            for condition in CONDITIONS:
                out[real_path(model, space, condition)] = real_config(model, space, condition)
    return out


def differing(root: Path = REPO) -> list[str]:
    """The paths whose file is missing, or is not what this script writes."""
    return [
        path
        for path, text in files().items()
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
        print(f"{len(files()) - len(stale)} of {len(files())} files are as the script writes them")
        return 1 if stale else 0
    for path, text in files().items():
        (REPO / path).write_text(text, encoding="utf-8")
    print(f"wrote {len(files())} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
