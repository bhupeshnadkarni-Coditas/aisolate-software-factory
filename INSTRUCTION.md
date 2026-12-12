# INSTRUCTION — run the factory, start a job, follow it

## 1. Set up (once)

```bash
git clone <this repository>
cd aisolate-software-factory
uv sync                                   # Python 3.12 + dependencies
cd factory/ui && npm install && npx playwright install chromium && cd ../..   # browser checks
gh auth login                             # lets the factory clone private repos and push
cp .env.example .env                      # then put your keys in .env (never commit it)
uv run factory doctor                     # checks every provider, key and tool; fix any FAIL line
```

### Model keys

The factory talks to any **OpenAI-compatible** endpoint. Providers are listed in `factory.yaml` under
`providers:` and tried in order; each reads its key from `.env`:

| Provider (free tiers, open-weight models) | `.env` variable |
|---|---|
| NVIDIA NIM (build.nvidia.com) | `NVIDIA_API_KEY` (and `NVIDIA_API_KEY2` to rotate) |
| Groq | `GROQ_API_KEY` (`GROQ_API_KEY2`, `GROQ_API_KEY3`) |
| Google AI Studio (Gemma models only) | `GoogleAI` |
| Z.ai (GLM Flash) | `ZAI_API_KEY` |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID` |

To use another endpoint, add one entry at the top of `providers:` (name, `base_url`, `api_key_env`) and the
model names under `models:`. A provider whose key is missing is skipped.

### Status endpoint (optional)

If a status server is given (an HTTP endpoint that takes JSON events), set in `.env`:

```
FLOOR_URL=http://SERVER:8787/v1/events
FLOOR_TOKEN=<team token>
```

The factory then sends its stages at the start of a job, a heartbeat every 60 seconds (stage, status, what it is
doing, tests, tokens per model, human interventions) and `done` at the end. Try it locally first:
`uv run python tools/mock_floor.py` and `FLOOR_URL=http://localhost:8787/v1/events`.

## 2. Start the control screen

```bash
uv run factory dashboard --profile profiles/event.yaml      # http://localhost:5050
```

(On Windows, double-click `start-dashboard.bat`.) Keep it running: it shows the job live, asks you the factory's
questions, and keeps the status heartbeat going between runs.

## 3. Give it a job

**From the dashboard:** tab **New run** → paste the problem statement or upload it (`.md`, `.txt`, `.pdf`,
`.docx`) → put the repository in **Codebase** (a GitHub URL, `owner/name`, or a local folder) → **Start**.

**From the command line:**

```bash
uv run factory run --profile profiles/event.yaml --repo https://github.com/owner/app --request-file problem.pdf
uv run factory run --profile profiles/event.yaml --repo owner/app --request "Add a CSV export of the orders list"
uv run factory run --requirements-file requirements.pdf --template react-sunset --new-project playground/app   # new project
```

With `profiles/event.yaml` the factory clones the repo (or pulls it if it is already there), then works out from
the repo itself how to install, start the database (docker compose), set up and seed it, test, type-check, lint
and build. It works directly on `main` and pushes every green commit.

New stories that arrive as **GitHub issues** in the repo are picked up on their own: each becomes its own run, and
its last commit closes the issue.

## 4. Follow the job through each stage

The dashboard's **Overview** tab shows the stage strip (scout → baseline → analyst → planner → tester → build →
ui_check → review → final → deliver), the task in progress, tests passing, tokens and time, and a plain-language
"what do I need to do?" panel. **Requirements** shows the acceptance criteria, assumptions and decisions;
**Build & evidence** shows commits, test results and screenshots; **Models & cost** shows tokens per model.

The same is on disk in `runs/<run-id>/`: `events.jsonl` (every step), `status.md`, `llm_calls.jsonl` (every model
call with tokens), `handoffs/` (who did what and why), `prompts/`, `verification.md` (criterion → test → result).
At delivery these go into the target repo as `factory-logs/<run-id>/`, with `FACTORY.md` summarising every run.

## 5. When it needs you

- **A question** (only real product choices): a red bar and a decision card on the **Requirements** tab, with a
  recommended option pre-selected. Answer, or let the timer run out and it takes the recommendations.
- **A change** to the job that is running: **New run** → "A change to the job that is running", paste the
  paragraph; or `uv run factory change --text "…"`. It is applied between tasks.
- **Pause / Stop & deliver**: buttons on the dashboard, or `uv run factory control pause|resume|stop`.
  Stop & deliver finishes the current attempt, runs the final check and delivers the last green commit.

Every one of these counts as a human intervention and is reported as such.
