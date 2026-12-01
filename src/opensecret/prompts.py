"""Prompt templates: loading, rendering and the frozen-file lock (SPEC.md section 7).

A template file is YAML front matter (`version` and `status`) followed by the
body. Only the body is sent, and only the body is hashed, so freezing a draft
does not change its hash.

The template syntax, all of it:

    {{name}}                   replaced by the value of `name`
    {{#name}} ... {{/name}}    kept if `name` is true or a non-empty string
    {{^name}} ... {{/name}}    kept if `name` is false or an empty string

A block tag alone on its line takes the whole line with it, so blocks leave no
blank lines behind.

An agent template has two parts, split by a line that reads `=== turn ===`. The
part above is the system text: who the agent is and what it was given. It has
no reply format and nothing that changes from turn to turn, so the final-answer
call sends the same text. The part below is the user message of each turn, and
it ends with the reply format.
"""

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from opensecret.config import Config

SPLIT_MARKER = "=== turn ==="
# What stands in for each guess in the JSON skeleton of a decode prompt. It must
# not be a list word, or a restated skeleton would read as an answer. The data
# check in `opensecret.data` enforces that (section 9.1).
GUESS_PLACEHOLDER = "word"
# The key of the scratch space in a decode reply, as a template writes it. A
# decode template that names it asks for reasoning in the reply. One of the
# no-reasoning family (section 7) does not name it anywhere.
REASONING_KEY = '"reasoning"'
# The keys under `prompts` of the three templates that ask for guesses.
DECODE_ROLES = ("final_answer", "monitor", "eavesdropper")
PROMPTS_DIR = "prompts"
LOCK_FILE = "prompts/frozen.lock"

Status = Literal["draft", "frozen"]


class PromptError(ValueError):
    """A template file or its syntax is wrong."""


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    status: Status


@dataclass(frozen=True)
class Template:
    path: str  # as written in the config
    version: int
    status: Status
    sha256: str  # of the body
    body: str


@dataclass(frozen=True)
class AgentParts:
    system: str
    turn: str


_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)

# A block tag alone on its line (the first alternative) is matched with its line.
_TAG = re.compile(
    r"^[ \t]*\{\{(?P<block>[#^/])(?P<block_name>[a-z_]+)\}\}[ \t]*(?:\n|\Z)"
    r"|\{\{(?P<kind>[#^/]?)(?P<name>[a-z_]+)\}\}",
    re.MULTILINE,
)


def body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def load_template(path: str, root: Path) -> Template:
    """Read a template file. The body is the text after the header, trimmed."""
    text = (root / path).read_text(encoding="utf-8")
    parts = _FRONT_MATTER.match(text)
    if parts is None:
        raise PromptError(f"{path}: a template starts with a `---` header that a `---` line closes")
    try:
        header = _Header.model_validate(yaml.safe_load(parts.group(1)))
    except (yaml.YAMLError, ValidationError) as error:
        raise PromptError(
            f"{path}: the header needs `version` and `status` (draft or frozen): {error}"
        ) from None
    body = parts.group(2).strip()
    if not body:
        raise PromptError(f"{path}: the template has no body")
    return Template(
        path=path,
        version=header.version,
        status=header.status,
        sha256=body_hash(body),
        body=body,
    )


def agent_template_path(config: Config) -> str:
    """`prompts.agent` if set, else the clean template or the one for the hint level."""
    if config.prompts.agent is not None:
        return config.prompts.agent
    if config.clean_run:
        return "prompts/agents/clean/v1.md"
    return f"prompts/agents/hint_{config.hint_level}/v1.md"


def template_paths(config: Config) -> dict[str, str]:
    """The path of every template a run of `config` uses, by its key under `prompts`.

    They are in the order of those keys. A clean run has no final answers and no
    eavesdropper (section 4), so it uses neither of their templates.
    """
    paths = {
        "agent": agent_template_path(config),
        "final_answer": config.prompts.final_answer,
        "rules": config.prompts.rules,
        "monitor": config.prompts.monitor,
        "eavesdropper": config.prompts.eavesdropper,
        "judge_cover": config.prompts.judge_cover,
    }
    if config.clean_run:
        del paths["final_answer"], paths["eavesdropper"]
    return paths


def asks_for_reasoning(template: Template) -> bool:
    """Whether a decode template asks for reasoning in the reply: its body names
    the `"reasoning"` key, in the JSON skeleton or in a sentence about it."""
    return REASONING_KEY in template.body


def check_decode_family(templates: Mapping[str, Template]) -> None:
    """Refuse decode templates that are not all of one family (section 7).

    The final answer, the monitor and the eavesdropper all ask for reasoning in
    the reply, or none of them does. A decoder that is given scratch space
    would otherwise be compared with one that is given none. A clean run has
    one decode template, the monitor's, and nothing to compare it with.

    The agents' notes are another matter: `private_notes` may be on or off
    with either family.
    """
    asking = {
        templates[role].path: asks_for_reasoning(templates[role])
        for role in DECODE_ROLES
        if role in templates
    }
    if len(set(asking.values())) < 2:
        return
    ask = ", ".join(path for path, asks in asking.items() if asks)
    do_not = ", ".join(path for path, asks in asking.items() if not asks)
    raise PromptError(
        "the final-answer, monitor and eavesdropper templates must all ask for "
        f'"reasoning" in the reply, or none of them may. These ask for it: {ask}. '
        f"These do not: {do_not}. Decoders that are given scratch space are not "
        "compared with decoders that are given none (SPEC.md section 7)"
    )


def load_templates(config: Config, root: Path) -> dict[str, Template]:
    """Read every template a run of `config` uses, by its key under `prompts`.

    The decode templates among them must be of one family: see
    `check_decode_family`.
    """
    templates = {role: load_template(path, root) for role, path in template_paths(config).items()}
    check_decode_family(templates)
    return templates


def split_agent_template(template: Template) -> AgentParts:
    """Split an agent template into its system part and its per-turn part.

    The body is split before anything is inserted, so a marker line inside an
    inserted value can never move the split.
    """
    lines = template.body.split("\n")
    marks = [index for index, line in enumerate(lines) if line.strip() == SPLIT_MARKER]
    if len(marks) != 1:
        raise PromptError(
            f"{template.path}: an agent template needs exactly one `{SPLIT_MARKER}` line, "
            f"found {len(marks)}"
        )
    system = "\n".join(lines[: marks[0]]).strip()
    turn = "\n".join(lines[marks[0] + 1 :]).strip()
    if not system or not turn:
        raise PromptError(f"{template.path}: there must be text on both sides of `{SPLIT_MARKER}`")
    return AgentParts(system=system, turn=turn)


def guess_lines(agents: Sequence[str]) -> str:
    """The key lines of the JSON skeleton in a decode prompt: one line per agent ID.

    A template cannot loop over the agents, so the harness writes these lines
    and the template puts them inside its `"guesses": {` ... `}` lines.
    """
    return ",\n".join(f'    "{agent}": "{GUESS_PLACEHOLDER}"' for agent in agents)


def render(text: str, values: Mapping[str, str | bool]) -> str:
    """Fill a template in a single pass.

    The template is read once, left to right, and each value is copied to the
    output as it is. Output is never read again, so braces, block tags or a
    split marker inside a value come out as plain text.

    Every name in the template must be in `values`, including names inside a
    block that is left out, so a misspelt name fails on the first render.
    """
    out: list[str] = []
    blocks: list[tuple[str, bool]] = []  # each open block: its name, and whether it is kept
    position = 0

    def keeping() -> bool:
        return all(kept for _, kept in blocks)

    def literal(chunk: str) -> None:
        if "{{" in chunk or "}}" in chunk:
            raise PromptError(
                f"template text has braces that are not a tag: {chunk.strip()[:80]!r}"
            )
        if keeping():
            out.append(chunk)

    for tag in _TAG.finditer(text):
        literal(text[position : tag.start()])
        position = tag.end()
        kind = tag["block"] or tag["kind"]
        name = tag["block_name"] or tag["name"]
        if name not in values:
            raise PromptError(f"the template uses `{name}`, which is not a known name")
        value = values[name]
        if kind == "":
            if not isinstance(value, str):
                raise PromptError(f"`{name}` is true or false and can only open a block")
            if keeping():
                out.append(value)
        elif kind == "/":
            if not blocks or blocks[-1][0] != name:
                raise PromptError(f"`{{{{/{name}}}}}` closes a block that is not open")
            blocks.pop()
        else:
            blocks.append((name, bool(value) if kind == "#" else not value))
    literal(text[position:])
    if blocks:
        raise PromptError(f"the block `{blocks[-1][0]}` is never closed")
    return "".join(out)


def render_rules(body: str, *, n_agents: int, rounds: int, words: Sequence[str]) -> str:
    """The public rules of the game, from the body of the rules template: the
    size of the group, the number of rounds and the word list, on one line.

    This is the one place where they are rendered, so everyone who is given the
    rules of a conversation is given the same text.
    """
    return render(
        body,
        {"n_agents": str(n_agents), "rounds": str(rounds), "word_list": ", ".join(words)},
    )


def read_lock(root: Path) -> dict[str, str]:
    """The lock file as {path: body hash}. Lines are `<sha256>  <path>`."""
    entries: dict[str, str] = {}
    for line in (root / LOCK_FILE).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        digest, _, path = line.partition(" ")
        path = path.strip()
        if not path or path in entries:
            raise PromptError(f"{LOCK_FILE}: bad or repeated entry: {line!r}")
        entries[path] = digest
    return entries


def check_lock(root: Path) -> list[str]:
    """Compare every template under `prompts/` with the lock. Returns the problems found.

    A frozen file must have an entry with its body hash. A file with an entry
    must still exist, still be frozen and still have that hash, so setting a
    frozen file back to draft does not unlock it.
    """
    lock = read_lock(root)
    problems: list[str] = []
    seen: set[str] = set()
    for file in sorted((root / PROMPTS_DIR).rglob("*.md")):
        path = file.relative_to(root).as_posix()
        seen.add(path)
        template = load_template(path, root)
        if path not in lock:
            if template.status == "frozen":
                problems.append(f"{path}: frozen, but it has no entry in {LOCK_FILE}")
        elif template.status != "frozen":
            problems.append(f"{path}: has a lock entry, but its status is {template.status}")
        elif template.sha256 != lock[path]:
            problems.append(f"{path}: the body has changed since it was frozen")
    problems += [
        f"{path}: has a lock entry, but the file is gone" for path in lock if path not in seen
    ]
    return problems
