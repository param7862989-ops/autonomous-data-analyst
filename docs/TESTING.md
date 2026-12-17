# Testing

Four layers, all run in CI on every push ([.github/workflows/ci.yml](../.github/workflows/ci.yml)).
None of them calls a paid API: the language model is replaced by a deterministic, scripted
provider that implements the same interface.

| Layer | Tooling | What it covers |
|---|---|---|
| Backend unit + integration | pytest, real PostgreSQL | API, auth, ingestion, profiling, analytics, SQL guard, sandbox, agent, persistence |
| Evaluation (tool mode) | `python -m evals.run --mode tools` | Analytical correctness against ground truth computed with pandas |
| Frontend unit | Vitest + Testing Library | Components, API client, polling, forms, chart translation, theme switch, CSV and report exports |
| End-to-end | Playwright | The full stack in a browser, with a scripted model. CI runs Chromium; the suite also passed in Firefox and WebKit (Safari's engine) on 2026-11-26 |
| Containers | Docker Compose in CI | Images build, stack becomes healthy, upload works through the frontend, non-root |

## Backend (`cd backend`)

```bash
export TEST_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/ada_test
uv run pytest            # ~490 tests
uv run pytest -k sql_guard
```

Database tests migrate the test database from scratch with Alembic (never `create_all`) and
truncate every table after each test. Without `TEST_DATABASE_URL` they are skipped; CI sets
`REQUIRE_DB_TESTS=1`, which turns a skip into a failure.

| File | Focus |
|---|---|
| `test_auth.py`, `test_csrf.py`, `test_rate_limit.py` | Argon2id hashes, hashed session tokens, cookie flags, rotation, revocation, absolute and idle expiry, CSRF header/Origin/Fetch Metadata, per-IP and per-account limits |
| `test_ingest.py`, `test_inference.py`, `test_profiling.py`, `test_storage.py` | Empty, malformed, ragged, binary, oversized, multi-sheet, macro-enabled, zip-bomb and encrypted files; encodings and delimiters; type inference; profile statistics against pandas; storage keys and path traversal |
| `test_datasets_api.py` | Upload flows, sheet selection, pagination, deletion, quotas, body limits, waiting uploads, **cross-user isolation** |
| `test_sql_guard.py`, `test_engine.py` | 74 allowed and rejected queries (DDL/DML, string amplification, CTE scope smuggling, file and network table functions, other tables, qualified names, recursive CTEs, piggybacked statements); the sandbox refusing escapes even without the guard; timeouts; row caps |
| `test_isolation.py` | The engine in its child process: same results as in-process, typed errors across the process boundary, a killed child restarts, a hung query is killed, an engine that ran out of memory is replaced before the next query, secrets scrubbed, and (Linux only, so in CI and WSL, skipped on Windows and macOS) the memory cap stops a string-amplifying query at the production default |
| `test_operations.py`, `test_charts.py` | Every analytical operation compared with an independent pandas computation; values are bound, not interpolated; chart data equals result data |
| `test_anthropic_provider.py`, `test_gemini_provider.py` | The real Anthropic and Google GenAI SDKs through a mock HTTP transport: request shape, tool-call parsing, replay (including Gemini thought signatures), structured output, refusal/safety blocks, truncation, 400/401/403/404/429/5xx, timeouts; provider selection from settings |
| `test_agent.py`, `test_grounding.py` | Workflow routing, unanswerable questions, invalid tool input, rejected SQL, iteration/tool/deadline limits (also during a stuck model call), cancellation, model failures, retry of malformed structured and tool replies, grounding retry and persistent-failure reporting |
| `test_analyses_api.py` | Full flow through the API, follow-ups use only the same conversation, **cross-user isolation on every route**, model not configured, one active run per conversation (including two simultaneous starts), limits per user and per day, cancellation, restart recovery, saving through a short database outage |
| `test_run_events.py` | Live updates: progress through to completion, ownership, sign-out, per-user limit, lifetime, no database connection held while a stream is open |
| `test_migrations.py` | Upgrade/downgrade round trip; models match migrations; migration 0004 resolves pre-existing duplicate active runs |
| `test_evals.py` | Tool-mode evals pass; the scorer rewards a correct run, catches invented figures, lost follow-up scope and failure to recover |
| `test_live_llm.py` | Opt-in: the configured real provider returns a valid plan and completes a tool-call round trip |

## Frontend (`cd frontend`)

```bash
npm test                 # Vitest, 109 tests
npm run lint && npm run typecheck
```

Components are tested with mocked `fetch` (and a mocked Plotly module, since jsdom cannot render
charts): auth forms and safe redirects, the session guard, upload validation and the sheet
selection round trip, dataset list states, row pagination, the run card's polling from running
to completed, failure and cancel states, answer highlighting of verified and unverified
figures, the question composer, starting a conversation from a dataset, the conversation page
(starters, retry, failed refreshes), rename and delete, history and conversation paging, chart
rendering and its fallback, and the Plotly translation (palette order, legends, diverging
colours, heatmaps).

## End-to-end (`cd frontend`)

```bash
npm run build
E2E_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/ada_e2e npx playwright test
```

Playwright starts `backend/tests/e2e_server.py` (the real application with a scripted model) and
the production frontend build. The main test registers, uploads the sample, checks the profile
and rows, asks "Why did revenue decrease in Q3?", checks the grounded answer, highlighted
figures, the rendered chart, the cited result table and the activity trail, asks a follow-up,
reloads and finds both in History, follows a history link to its question, renames the
conversation, signs out, and confirms a second user sees nothing and gets
"not found" for the first user's dataset and conversation URLs. Another test deletes a
conversation and a dataset and checks that the lists follow. Two smaller tests check that
signed-out visitors are redirected to sign in, and that pages from the production build send
the expected security headers (CSP directives without `unsafe-eval`, `X-Frame-Options`,
`X-Content-Type-Options`, `Referrer-Policy`, no `X-Powered-By`).

The tests serve the frontend on port **3100** (`E2E_WEB_PORT` to change) and the test backend on
8000, and refuse to reuse a server that is already running, so they can't write to the app
you have open on 3000 or call its paid model.

## Tests that need a real model

The provider tests are skipped unless requested. They use the provider, model and key from the
environment or the root `.env`, and make three API calls:

```bash
cd backend
RUN_LIVE_LLM_TESTS=1 uv run pytest -m live_llm
```

Agent-mode evaluation (`python -m evals.run --mode agent`) calls the configured provider and
costs money, so it is never part of CI. See [EVALUATION.md](EVALUATION.md).

## Rules followed

- Failing tests are fixed at the cause or, when the test's assumption was wrong, the test is
  corrected with the reason recorded; assertions are never loosened to pass.
- Numbers are checked against independent computations, not against the code under test.
