# Aisolate software factory

An autonomous software factory: give it a feature request (text, Markdown, PDF or Word) and a repository, and it
plans, writes tests, codes, checks and delivers the change on its own, running only on free or open-weight models.

**Step-by-step instructions are in [INSTRUCTION.md](INSTRUCTION.md):** how to set it up, configure the model keys,
start a job and follow it through each stage.

## What it does

The factory is an assembly line of stations. Plain code runs the line and makes every pass/fail decision; AI models
are called only where something has to be written.

| Station | Who | What it does |
|---|---|---|
| scout | code | Maps the codebase: languages, files, public API, an example test. Works out install / test / type check / build / database commands from the repo itself. |
| baseline | code | Starts the database, installs, and runs the existing tests first, so "nothing broke" can be checked test by test. |
| analyst | AI | Turns the request into numbered acceptance criteria and lists its assumptions. Facts about the code are checked by code; real product choices are asked on a decision card with a recommended answer. |
| planner | AI | Splits the work into small tasks. |
| tester | AI | Writes acceptance tests from the ticket (not from the code), plus a held-out set the coder never sees. A different model from the coder. |
| build | AI + code | Codes one task at a time. Every attempt runs the full suite: green → commit and push, red → roll back to the last green commit and retry with the error. |
| ui_check | code + AI | Opens the app like a user at phone, tablet and desktop size: measured layout, accessibility, a vision review. |
| review | code + AI | The repo's linter and the design system's linter, then one AI review of the diff. |
| final | code | Everything again with the held-out tests, the type check and the build; every criterion mapped to the test that proves it. |
| deliver | code | Pushes to the repo, writes `FACTORY.md` and `factory-logs/` (every prompt and log, secrets scrubbed). |

Extra agents (a researcher, a prioritizer, a security reviewer) can be declared in `factory.yaml` without code.

## Guarantees

- **The tests are the judge.** The AI never says "done": the test suite's exit code does.
- **Never worse than it started.** Every green step is a commit; every red step is rolled back. A test that passed
  before the run may not fail after it (checked by name). Only green commits are pushed.
- **Never hangs on one model.** Every call goes through one gateway with a fallback chain of providers and keys,
  a circuit breaker for slow providers, and a token meter.
- **Asks when unsure, writes it down.** Real product questions go to a person on the dashboard; if nobody answers
  in time it takes the recommended option. Every assumption and decision is logged.
- **Leaves a trail.** Status every minute (dashboard, and an HTTP status endpoint if configured), and a full log of
  every step and prompt.

## Requirements

Python 3.12 with [uv](https://docs.astral.sh/uv/), git, the GitHub CLI (`gh`) logged in, Node.js 22+ (and pnpm if
the target repo uses it), Docker when the target repo needs a database, and one or more API keys for an
OpenAI-compatible endpoint serving open-weight models.

## Layout

```
factory/          the engine (stations, gateway, dashboard, reporting)
prompts/          one instruction sheet per AI role (plus prompts/extra/ for declared agents)
standards/        design-system rules pack (applies only when the target repo uses it)
stacks/           how to recognise and test .NET, Java and Go repos
profiles/         per-target settings layered over factory.yaml (profiles/event.yaml: auto-detect everything)
templates/        starting points for a brand-new project
tools/            mock status server for testing the status reports
tests/            the factory's own tests: uv run --with pytest python -m pytest -q tests
factory.yaml      every setting, with a comment for each
```

## Licence

MIT — see [LICENSE](LICENSE).
