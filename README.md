# Autonomous Data Analyst

Upload a CSV or Excel file, review an automatic profile of it, and ask questions in plain
language, such as *"Why did revenue decrease in Q3?"*. A bounded agent plans the analysis, runs
real computations on your data with validated tools, draws charts from the computed results,
and answers with evidence. Every figure in the answer is checked against the numbers it
computed.

**[Live demo](https://autonomous-data-analyst-orcin.vercel.app)**: sign up with any email address (nothing is sent to it)
and upload a CSV, such as [the sample dataset](data/samples/sales.csv). It runs on free hosting:
after a quiet spell the first visit can take about two minutes to wake up, and an answer about a
minute. Please don't upload private data.

![An answer with highlighted, verified figures](docs/images/analysis-answer.png)

## What it does

- **Safe ingestion** of CSV and XLSX: size, row, column and cell limits; macro-enabled,
  encrypted and legacy workbooks rejected; zip bombs caught before parsing; formulas never
  evaluated; encodings, delimiters, duplicate and empty headers handled; sheet selection for
  multi-sheet workbooks.
- **Automatic profiling**: inferred types (numbers with currency/thousands formats, dates with
  ambiguity warnings, booleans, codes with leading zeros, categories, free text), missing
  values, duplicates, statistics, histograms, top values and data-quality warnings.
- **An analysis agent** (LangGraph) that plans, chooses tools, runs them, inspects the results,
  does more analysis when justified, and stops within explicit limits on turns, tool calls and
  time. It shows high-level activity derived from the operations that actually ran, never its
  reasoning.
- **Validated analytical tools**: typed operations (aggregate, time series, period comparison
  with contribution analysis, distribution, correlation, outliers, missing values, row lookup)
  and guarded read-only SQL, all executed in a per-analysis DuckDB sandbox that can only see
  the one dataset, inside a separate, memory-capped process.
- **Grounded answers**: facts cite the results they come from; possible explanations are
  labelled as hypotheses; figures that match computed numbers are highlighted, and any that
  don't are flagged.
- **Charts from results only**: the model chooses the chart's shape, while the data points are
  copied from a computed result (Plotly, with a colour-blind-checked palette and a table view).
- **Conversations** with follow-up questions, renaming and deletion, paginated history,
  cancellation, retry, and persistence.
- **Accounts** with Argon2id passwords, server-side sessions in HttpOnly cookies, CSRF
  protection, rate limits, and strict per-user isolation.

![Computed evidence behind the answer](docs/images/analysis-evidence.png)

> The screenshots show the app running locally. The numbers are real computations on the
> sample dataset; the answer's wording comes from the deterministic test model used in
> development and CI (see [Status](#status)).

## Architecture

```mermaid
flowchart LR
    B[Browser] --> N[Next.js<br/>App Router, Tailwind, Plotly]
    N -- "/api/* (same origin, HttpOnly cookie)" --> F[FastAPI]
    F --> P[(PostgreSQL<br/>users, sessions, datasets,<br/>conversations, runs, events)]
    F --> S[(Private storage<br/>one Parquet file per dataset)]
    F --> W[Background runner<br/>bounded thread pool]
    W --> G[LangGraph agent<br/>plan, act, tools, answer, validate]
    G --> T[Validated tools]
    T --> D[DuckDB sandbox<br/>one dataset, no file/network access]
    G --> L[LLM provider interface<br/>Google Gemini or Anthropic Claude]
```

Key decisions (details in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):

| Decision | Why |
|---|---|
| One in-memory DuckDB per analysis, holding only that dataset, external access disabled and config locked | Model-written SQL physically cannot reach application tables, other users' data, files or the network |
| SQL checked as an allowlist over the parsed syntax tree, and the re-generated SQL is what runs | A "starts with SELECT" check is trivially bypassed; executing the validated tree avoids parser differentials |
| Typed operations preferred over SQL | Deterministic, testable without an LLM, identifiers schema-checked and values bound |
| Charts copy data from results | The model can't plot numbers it didn't compute |
| Deterministic grounding check with one corrective retry | Figures that match no computed number at the precision written are flagged, not trusted |
| No arbitrary Python execution | Not needed for the features; avoids a code sandbox |
| Live updates with a polling fallback, and an in-process worker pool | Simple and robust on one node; the trade-offs are documented |

## Tech stack

| Area | Technology |
|---|---|
| Frontend | Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS 4, TanStack Query, Plotly.js, typed client generated from OpenAPI |
| Backend | Python 3.12, FastAPI, Pydantic 2, SQLAlchemy 2, Alembic, PostgreSQL 16, pandas, PyArrow, DuckDB, sqlglot |
| AI | LangGraph; Google Gemini (`google-genai`, default) or Anthropic Claude (`anthropic`) behind a provider interface; structured outputs, tool use |
| Quality | pytest, Vitest, Testing Library, Playwright, ruff, mypy, ESLint, GitHub Actions |
| Infrastructure | Docker, Docker Compose, Caddy (TLS edge), uv, npm |

## Quick start

With Docker:

```bash
git clone https://github.com/param7862989-ops/autonomous-data-analyst.git
cd autonomous-data-analyst
cp .env.example .env     # set POSTGRES_PASSWORD; set GEMINI_API_KEY to enable questions
docker compose up --build -d
```

Open <http://localhost:3000> (published to this machine only), create an account, upload
[`data/samples/sales.csv`](data/samples/sales.csv) (a synthetic dataset with a planted Q3 2024
revenue drop), and ask *"Why did revenue decrease in Q3?"*.

Without Docker, see [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md): run PostgreSQL, then
`uv sync && uv run alembic upgrade head && uv run uvicorn app.asgi:app` in `backend/` and
`npm ci && npm run dev` in `frontend/`.

### Configuration

All settings are environment variables, documented in [`.env.example`](.env.example). The ones
that matter most:

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER` | `gemini` (default) or `anthropic` |
| `GEMINI_FALLBACK_MODEL` | Used for the rest of a run when the Gemini model is overloaded or out of quota (default `gemini-3.5-flash-lite`; empty disables) |
| `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` | The selected provider's key enables analysis. Without it, upload and profiling work and the UI says analysis is unavailable |
| `LLM_MODEL`, `LLM_EFFORT` | Model (default `gemini-3.8-flash` or `claude-opus-5-5`) and Anthropic effort (`medium`) |
| `POSTGRES_PASSWORD` / `DATABASE_URL` | Database (Compose builds the URL itself) |
| `ALLOWED_ORIGINS` / `PUBLIC_ORIGIN` | The browser origin, used for CORS and CSRF checks |
| `ALLOW_REGISTRATION` | Turn off open sign-up for private deployments |
| `AGENT_MAX_ITERATIONS`, `AGENT_MAX_TOOL_CALLS`, `AGENT_DEADLINE_SECONDS` | Agent bounds |
| `ANALYSES_PER_DAY`, `ANALYSES_PER_USER_PER_HOUR`, `MAX_ACTIVE_ANALYSES_PER_USER` | Usage limits: the whole server (default 500 a day), and each user (30 an hour, 2 at once) |
| `MAX_UPLOAD_BYTES`, `MAX_DATASET_ROWS`, ... | Upload limits |

### Database

The schema is managed only by Alembic migrations; the backend container applies them on start.
Locally: `cd backend && uv run alembic upgrade head`. See [docs/DATA_MODEL.md](docs/DATA_MODEL.md).

## Testing

```bash
export TEST_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/ada_test
./scripts/check.sh       # backend lint/types/tests, tool-mode evals, API contract, frontend lint/types/tests/build
```

About 490 backend tests (against real PostgreSQL), 109 frontend tests, a Playwright
end-to-end suite, the evaluation suite and a Docker smoke test all run in CI on every push, with
no paid API calls. Highlights: 74 SQL-injection and sandbox-escape cases; every analytical
operation checked against independent pandas computations; cross-user isolation on every
route, in the API and in the browser. See [docs/TESTING.md](docs/TESTING.md).

## Evaluation

The evaluation suite asks 18 questions about three datasets with planted facts, with ground
truth computed independently from the raw data. **Tool mode passes 14/14 cases** in CI: the
analytical layer computes every ground-truth figure correctly. **Agent mode** (the full workflow
with a real model, scoring numeric accuracy, tool choice, columns, grounding, chart/data
consistency, ambiguity and unanswerable handling, follow-up context and failure recovery) is implemented
and tested with a scripted model. Three full live runs (2026-11-22 to 26, `gemini-3.5-flash-lite`)
completed all 18 cases, each answer reviewed by hand against the data. The second scored 1.000
on almost everything while a wrong figure, a wrong trend direction, a missed cause and two false
explanations got through. That led to checking figures at the precision written and to a
`change_drivers` operation. In the third run both "why" questions named both planted causes,
and grounding scored 0.938. Review still found one wrong figure (from a partly shown outlier
table, now fixed) and one hypothesis the data contradicts. See [docs/EVALUATION.md](docs/EVALUATION.md).

## Deployment

The [live demo](https://autonomous-data-analyst-orcin.vercel.app) runs on free plans: the website on
Vercel, the API on Render and the database on Neon.

A production Compose overlay adds Caddy for automatic TLS on one small VM; Railway, or one
container on Hugging Face Spaces, are alternatives; those cost money. Images build and the
stack is smoke-tested in CI. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md), including which services cost money.

## Security

Threat model, controls and their tests: [docs/SECURITY.md](docs/SECURITY.md). In short:
private-by-default data with owner checks on every query (others get `404`), sandboxed and
allowlisted analytics, hardened uploads, Argon2id and hashed session tokens in HttpOnly
cookies, CSRF checks, rate limits, request-size limits, safe errors, non-root containers, pinned
CI actions and a runtime dependency audit.

## Status

| Area | State |
|---|---|
| Upload, profiling, auth, conversations, history | Working and tested (unit, integration, E2E) |
| Agent workflow, tools, sandbox, charts, grounding | Working and tested with a scripted model |
| Answer quality with a real model | Three runs of 18 synthetic cases with `gemini-3.5-flash-lite`, reviewed by hand; `gemini-3.8-flash` **not yet measured** |
| Containers | Built and smoke-tested in CI |
| Public deployment | [Live demo](https://autonomous-data-analyst-orcin.vercel.app) on free hosting; passed the smoke test on 2026-12-22 |

Known limitations are listed honestly in
[docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md). Build history and learning checkpoints:
[docs/PROJECT_PROGRESS.md](docs/PROJECT_PROGRESS.md).

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [API](docs/API.md) · [Data model](docs/DATA_MODEL.md) ·
[Security](docs/SECURITY.md) · [Testing](docs/TESTING.md) · [Evaluation](docs/EVALUATION.md) ·
[Deployment](docs/DEPLOYMENT.md) · [Development](docs/DEVELOPMENT.md) ·
[Known limitations](docs/KNOWN_LIMITATIONS.md) · [Progress](docs/PROJECT_PROGRESS.md)
