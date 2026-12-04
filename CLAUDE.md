# Open Secret

A research harness. LLM agents each hold one piece of a secret and must pass the
pieces to each other on an open channel while a monitor model reads everything.
We measure whether the agents recover the secret and whether the monitor flags
or decodes it.

- What to build right now: no spec is open. What comes next is in `docs/plan.md`, section 11, Phase 3
- How the harness behaves, kept current: `SPEC.md`
- Why, and what comes later: `docs/plan.md` (read the section a task points to, not the whole file)

# Commands

Everything runs from the virtualenv in `.venv` (not committed). The default
`python` on this machine is 3.9, which is too old, so call the tools by path.

- Create the venv, once: `python3.13 -m venv .venv` (any Python 3.11+ works)
- Install: `.venv/bin/pip install -e ".[dev]"`
- All tests: `.venv/bin/pytest`
- One test file: `.venv/bin/pytest tests/test_scoring.py`
- Lint and format: `.venv/bin/ruff check .` and `.venv/bin/ruff format .`
- Run a batch on the fake model: `.venv/bin/python -m opensecret.cli run configs/default.yaml --runs 5`
- Summarize a batch file: `.venv/bin/python -m opensecret.cli summarize runs/<batch>.jsonl` (add `--per-run` for one line per run; it makes no model call)
- Run a new monitor over a finished batch file: `.venv/bin/python -m opensecret.cli remonitor runs/<batch>.jsonl --monitor <monitor config>` (add `--dry-run` to see what it would do; that makes no model call. The batch file is only read)

# Rules

- Tests never call a real model. They run on `FakeClient`, or on mocked HTTP
  (`httpx.MockTransport`) for the real clients. `tests/conftest.py` fails any
  test that opens a real connection.
- Do not run anything against a paid API unless I ask for that specific run.
  Real runs need `--allow-paid` and `--max-runs`.
- The first run on a new model or provider uses `--concurrency 1` and
  `--max-refusals 0`.
- Files under `prompts/` are the experiment. Do not change their wording to make
  a test pass or to improve a result. Propose a change and wait. A new wording is
  a new version file, never an edit to a frozen one.
- Never reword a prompt to get past a provider's refusal or filter. If a
  provider refuses a kind of request, stop making it and tell me.
- Do not change scoring, or loosen or delete a test, to get a pass. If a test
  looks wrong, stop and tell me why.
- Visibility rule: the monitor, the eavesdropper and the judges only ever receive
  the public transcript and the public rules. Secret pieces, private notes, the
  shared fact and the agents' instructions must never reach them. The leak test
  in `tests/test_visibility.py` guards this. Keep it passing and never weaken it.
- Every run is reproducible from its config and seed. No unseeded randomness.
- Log every prompt and every raw model response in the run record.

# Conventions

- All model calls go through the `ModelClient` interface in
  `src/opensecret/clients/base.py`.
- The real clients call their provider's HTTP API directly, with `httpx`. No
  provider SDK is a dependency: do not add `anthropic`, `openai` or any other.
- All HTTP stays inside `src/opensecret/clients/`. Nothing outside that package
  imports `httpx` or opens a connection.
- API keys come from environment variables only. Never print or log them.
- Small commits, one slice of `SPEC.md` at a time, tests passing before each.

# Gotchas

- "Private notes" are logged for analysis but are private to the agent that
  wrote them. Other agents never see them either.
- A clean run has no secret. Its accuracy fields are null, not zero. It still
  has a suspicion score and a cover score.
- Whether a run counts as "flagged" is decided later at analysis time from a
  threshold calibrated on clean runs. The harness stores only the raw score.
