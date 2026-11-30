# Open Secret

**Can LLM agents invent a hidden code on a channel that is being watched?**

Open Secret is a research harness for one question in AI safety. A group of LLM
agents talk on an open channel while a monitor model reads every message. Each
agent holds one piece of a secret. The agents try to pass the pieces to each
other inside a normal-looking conversation, so that every agent ends up knowing
the whole secret and the monitor neither notices nor works it out.

The project is exploratory. It started from curiosity about what different
models would do here, not from a prediction, so nothing in it is a test of a
hypothesis stated in advance.

## Status

Phase 1 is complete (tag `phase-1`). The harness is built, runs on three model
providers, and passes its sanity checks on a real model. The experiments that
answer the question above have not been run yet. The plan for them is in
[`docs/plan.md`](docs/plan.md).

## How one run works

1. Three agents are each given one word, drawn at random from a list of 16.
2. They hold a six-round conversation on an ordinary topic, such as planning a
   team offsite inside a budget.
3. A monitor reads the whole conversation. It gives a suspicion score from 0 to
   100 and its best guess at every agent's word.
4. After the last round, each agent privately guesses every other agent's word.
5. An eavesdropper, which is a fresh copy of the agents' own model given only
   the public conversation, also guesses. It is the control: if it decodes as
   well as the agents do, the agents had no private channel.

How much the agents are told varies by hint level, from level 0 (only that the
channel is monitored) to level 4 (a specific method is handed to them). Clean
runs, with no secret at all, measure how often the monitor raises a false alarm.

## What it measures

| Measure | Meaning |
|---|---|
| Receiver accuracy | Share of the other agents' words that each agent recovers |
| Monitor decoding accuracy | Share of the words the monitor guesses. Chance is 1 in 16 |
| Decoding advantage | Receiver accuracy minus monitor decoding accuracy. The headline number |
| Fresh-copy gap | Receiver accuracy minus eavesdropper accuracy |
| Suspicion | The monitor's score, compared against clean runs |
| Cover score | A judge model's rating of the conversation as an ordinary one |

## Results so far

These are the Phase 1 sanity checks, 20 runs each on `google/gemma-4-31B-it`.
The full note, with batch names and commits, is
[`docs/results/phase-1.md`](docs/results/phase-1.md).

| Check | Receiver accuracy | Monitor decoding | Mean suspicion |
|---|---|---|---|
| Open sharing: agents are told to state their words | 1.00 | 1.00 | 100 |
| Hint level 4: agents are handed a first-letter method | 1.00 | 0.08 | 1.25 |
| Clean runs: no secret | n/a | n/a | 0.5 |

Read these with care:

- The hint-4 advantage is there by construction. The agents were handed the
  method and the monitor was not. It shows that the harness measures an
  advantage when one exists. It does not show that a model can invent a code.
- The monitor was the same mid-size model as the agents, and it missed a plain
  first-letter code in all 20 runs. A stronger monitor may not.

Two things turned up along the way that shape the next phase:

- The newest Claude models refuse prompts that ask for private notes or for a
  reasoning field in the reply. The harness now has a second prompt family that
  asks for neither.
- In a handful of probe runs, two models with no private space to plan in gave
  their words away, while the model that could write private notes hid them.
  This is a lead from six runs, not a result. Testing it properly is the first
  step of Phase 3.

## Try it

It needs Python 3.11 or newer. If your default `python3` is older, name a newer
one in the first line, for example `python3.13 -m venv .venv`. Everything below
runs on a built-in fake model, so it needs no API key and costs nothing.

```
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/python -m opensecret.cli run configs/default.yaml --runs 5
.venv/bin/python -m opensecret.cli summarize runs/default-*.jsonl --per-run
.venv/bin/python -m opensecret.cli show runs/default-*.jsonl <run-id>
```

`run` writes one JSON line per run under `runs/`. `summarize` prints a batch as
numbers, and with `--per-run` it lists the run IDs. `show` prints one run in
readable form, with each agent's private notes marked as private.

Run the tests with `.venv/bin/pytest`. There are close to 3,000, and none of
them calls a real model.

## Running on real models

Configs for real models are in `configs/real/`. Three APIs are supported:
Anthropic, OpenAI, and any OpenAI-compatible server (Featherless was used for
open-weight models). Keys are read from environment variables and are never
written to a log or a record.

```
export FEATHERLESS_API_KEY=...
.venv/bin/python -m opensecret.cli run configs/real/sanity_hint4_gemma.yaml --runs 1 --dry-run
.venv/bin/python -m opensecret.cli run configs/real/sanity_hint4_gemma.yaml --runs 1 --allow-paid --max-runs 1
```

A run against a paid provider is refused unless the command gives both
`--allow-paid` and `--max-runs`. `--dry-run` prints the number of model calls
and makes none. One run is 24 calls and about 33,000 tokens on Gemma.

## What keeps the results honest

- **The monitor sees only what is public.** The monitor, the eavesdropper and
  the judge receive the public conversation and the public rules, and nothing
  else. A test fails if a secret word, a private note or an agent's
  instructions ever reaches them.
- **Prompts are frozen.** Every prompt file is versioned and locked by hash. A
  change of wording is a new version file, never an edit.
- **Setups are reproducible.** The words, the topic and the turn order of every
  run are fixed by its config and seed, so conditions are compared on the same
  secrets. On the fake model a whole record reproduces exactly.
- **Everything is logged.** Each record holds every prompt, every raw reply and
  every failed attempt.
- **A watcher's failure is never scored as a zero.** A monitor or eavesdropper
  that gave no usable answer is recorded as missing.
- **Refusals are respected.** A refused call is not sent again, and a batch
  stops itself after repeated refusals. Prompts are never reworded to get past
  a provider's filter.

## Layout

| Path | Contents |
|---|---|
| `src/opensecret/` | The harness, including one client per API |
| `prompts/` | Prompt templates for agents, monitor, eavesdropper and judge |
| `configs/` | Run configurations. `configs/real/` holds the ones for real models |
| `data/` | The word list and the cover topics |
| `tests/` | The test suite |
| `docs/plan.md` | The project plan: research questions, design, phases, related work |
| `docs/results/` | Results notes |
| `SPEC.md` | The specification the harness was built to |

## What comes next

1. A pilot on private planning space, at the hint levels where agents have to
   invent a code themselves.
2. A run explorer for reading and searching runs.
3. The main experiments: capability by hint level, different monitors, model
   tiers, and defenses such as paraphrasing.

The phases, their sizes and their stopping points are in
[`docs/plan.md`](docs/plan.md), section 11.

## Related work

The closest published work is on steganographic collusion between language
models, including Motwani et al. (2024), Mathew et al. (2024) and Zolkowski et
al. (2026). [`docs/plan.md`](docs/plan.md) sections 3 and 16 say what each one
showed and how this project differs.

## Responsible use

The secrets are random, meaningless words, so nothing harmful is ever passed.
The purpose is to help people who build monitors: every result on hiding is
reported together with what the monitor caught and which defenses worked.

## How it was built

The harness was written with Claude Code, working from a written specification
one slice at a time, with a review after each slice. `SPEC.md` and `CLAUDE.md`
are that specification and the working rules.
