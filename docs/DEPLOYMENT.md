# Deployment

> **Status: the free demo is live** at <https://autonomous-data-analyst-orcin.vercel.app> (Vercel, Render
> and Neon). It passed the smoke test on 2026-12-22, including a question answered by
> `gemini-3.5-flash-lite`. The images and the base Compose file are verified in CI; the VM,
> Railway and Hugging Face routes have not been deployed publicly.

## Architecture in production

```mermaid
flowchart LR
    U[Browser] -- HTTPS --> E[Caddy edge<br/>TLS, sets X-Forwarded-For]
    E --> F[frontend<br/>Next.js standalone, :3000]
    F -- /api/* rewrite --> B[backend<br/>FastAPI + Uvicorn, :8000]
    B --> P[(PostgreSQL 16)]
    B --> V[(storage volume<br/>Parquet files)]
    B -- HTTPS --> A[LLM API<br/>Gemini or Anthropic]
```

Only the edge publishes ports (80/443). The frontend, backend and database are reachable only on
the private Compose network. In this overlay the backend trusts `X-Forwarded-For` because
nothing but the frontend can reach it, and Caddy replaces any client-supplied value with the real
address. The base `docker-compose.yml` does not trust it: there the frontend is published
directly (on 127.0.0.1 unless `FRONTEND_BIND` says otherwise) and would pass a browser's own
header through, letting a client choose its rate-limit
key. Without the edge, per-IP limits are therefore shared by every browser.

| Container | Image | Runs as | Health check |
|---|---|---|---|
| edge | `caddy:2-alpine` | Caddy default | n/a |
| frontend | built from `frontend/Dockerfile` (Node 24, standalone) | `node` (uid 1000) | `GET /login` |
| backend | built from `backend/Dockerfile` (Python 3.12, uv) | `app` (uid 10001) | `GET /api/health` |
| db | `postgres:16-alpine` | postgres | `pg_isready` |

The backend applies migrations (`alembic upgrade head`) on start and runs **one** Uvicorn worker
per container; see [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md) for why and how to scale.

## Free demo: Vercel, Render and Neon

```mermaid
flowchart LR
    U[Browser] -- HTTPS --> V[Vercel<br/>website]
    V -- /api/* rewrite --> R[Render free<br/>API, 512 MB, 0.1 CPU]
    R --> N[(Neon free<br/>PostgreSQL and dataset copies)]
```

What to expect (measured locally in a container with Render's free limits and a scripted model):

* The API **sleeps after 15 minutes** without visitors. Render takes about a minute to wake it
  and the app about 45 seconds to start, so open the site a few minutes before showing it.
* An analysis spends about 40 seconds on computation, plus the model's own time. With 0.5 CPU
  it was about 3 seconds, so a paid Render instance is the fix if this matters.
* Memory peaked at 403 MB with a 4 MB, 50,000-row file, which took 40 seconds to upload. Hence
  the small limits in
  [`render.yaml`](../render.yaml): 4 MB files, 50,000 rows, one analysis at a time.
* Render's free disk is wiped on every sleep. `STORE_FILES_IN_DATABASE=true` keeps a copy of
  each dataset file in Neon and restores it when needed.
* The API is also reachable directly at its `onrender.com` address. Sign-in, ownership checks and
  per-user limits apply there too.
* Anyone can sign up. Use a Gemini key from a free-tier project, so a busy day exhausts the free
  quota instead of creating a bill.

Steps:

1. **Neon**: create a project in **Singapore** and copy its connection string with **Connection
   pooling off** (the host has no `-pooler`): the app sets a statement timeout that the pooled
   address rejects.
2. **Render**: *New*, *Blueprint*, pick this repository. Fill in `DATABASE_URL` (Neon's string),
   `GEMINI_API_KEY`, and `ALLOWED_ORIGINS` (`https://example.com` for now). Once it is live, note
   its `https://....onrender.com` address.
3. **Vercel**: *Add New*, *Project*, the same repository. Set *Root Directory* to `frontend`,
   ignore the suggested multi-service `vercel.json` (the API needs one long-running process),
   override the *Build Command* with `next build` (the default also prepares the Docker
   server), and add the environment variable `BACKEND_INTERNAL_URL` with the Render address. Deploy, then note
   the production address. The variable is read at build time: redeploy after changing it.
4. **Render** again: set `ALLOWED_ORIGINS` to the Vercel address, without a trailing slash. Until
   then, signing up is refused.
5. **Check it**: `./scripts/smoke_test.sh https://<project>.vercel.app`

## Recommended low-cost path: one small VM

The stack needs persistent disk (PostgreSQL and uploaded datasets) and long-running background
work, which suits a single VM better than serverless platforms.

1. **Server.** A VM with 2 vCPU / 4 GB RAM and Docker Engine with the Compose plugin
   (Compose ≥ 2.24). Examples, all **paid**: Hetzner CX22 (about €4–5/month), DigitalOcean
   or Linode 4 GB (about $24/month), AWS Lightsail 4 GB (about $24/month). Prices change;
   check before buying.
2. **DNS.** Point an `A` record (e.g. `analyst.example.com`) at the server. Open ports 80 and
   443 only.
3. **Configure.**
   ```bash
   git clone https://github.com/param7862989-ops/autonomous-data-analyst.git
   cd autonomous-data-analyst
   cp .env.example .env
   # edit .env:
   #   DOMAIN=analyst.example.com
   #   PUBLIC_ORIGIN=https://analyst.example.com
   #   POSTGRES_PASSWORD=<long random value>
   #   GEMINI_API_KEY=<your key>             # LLM_PROVIDER=gemini (default); see "Costs" below
   #   ALLOW_REGISTRATION=true|false
   chmod 600 .env
   ```
4. **Start.**
   ```bash
   docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up --build -d
   docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml ps
   ```
   The overlay forces `ENVIRONMENT=production` (secure cookies, API docs off) and adds Caddy,
   which obtains a certificate on first start.
5. **Smoke test** from your machine (creates a throwaway account and uploads the sample):
   ```bash
   ./scripts/smoke_test.sh https://analyst.example.com
   ```
6. **Close registration** after creating your accounts, if the deployment is personal:
   set `ALLOW_REGISTRATION=false` and re-run step 4.

### Operations

- **Backups.** `docker compose exec db pg_dump -U ada ada > backup.sql` for metadata, plus the
  `storage` volume (dataset files). Both are needed to restore.
- **Upgrades.** `git pull` then step 4; migrations run on backend start. Take a backup first.
- **Logs.** `docker compose logs -f backend`. Logs carry request ids, never request bodies,
  passwords, tokens or dataset contents.
- **Secrets.** Only in `.env` on the server (not in images, Compose files or Git). Rotate the
  LLM key in Google AI Studio (or the Anthropic console) and restart the backend.

## Hugging Face Spaces (a demo, needs a paid plan)

> Hugging Face now asks for a paid plan (PRO, $9 a month when checked on 2026-12-09) to create a
> Docker Space. Check its pricing before you start.

A basic CPU Space (2 vCPUs, 16 GB of RAM) runs the whole app in one container:
[`deploy/huggingface/Dockerfile`](../deploy/huggingface/Dockerfile) clones this repository from
GitHub, builds the website and the API, and
[`start.sh`](../deploy/huggingface/start.sh) starts PostgreSQL, the API and the website. Only
the website's port is reachable: PostgreSQL listens on a Unix socket and the API on
127.0.0.1.

What a basic Space means for the demo:

* **Data resets** whenever the container restarts (a rebuild, or waking up). Fine for showing
  the app; don't keep anything there you need.
* It **sleeps after 48 hours** without visitors and wakes on the next visit, which takes a
  minute or two.
* It is **public**: anyone with the link can sign up. Analyses use your Gemini key, so use a key
  from a free-tier Google project: then a busy day can only exhaust the free quota, never create
  a bill. The usage limits (30 analyses an hour per user, `ANALYSES_PER_DAY` for everyone
  together) still apply.

Steps:

1. Push this repository to GitHub (the Space builds from `main`).
2. On huggingface.co: *New Space*. Any name; **SDK: Docker**, template **Blank**, hardware
   **CPU basic**, visibility **Public**.
3. In the Space's *Files* tab: *Add file*, *Upload files*, and upload
   `deploy/huggingface/Dockerfile` and `deploy/huggingface/README.md` (it replaces the Space's
   README; its header tells Hugging Face to use port 7860). Commit.
4. *Settings*, *Variables and secrets*, *New secret*: `GEMINI_API_KEY` with your key. Optional
   variables: `LLM_MODEL` (default `gemini-3.5-flash-lite`).
5. The first build takes about 10 minutes (*Logs* shows progress). Then open the app at its
   direct address, `https://<owner>-<space-name>.hf.space` (also under *Embed this Space*).
   Use that link, not the huggingface.co page: browsers block the sign-in cookie inside that
   page's frame.
6. Check it from your machine:

   ```bash
   ./scripts/smoke_test.sh https://<owner>-<space-name>.hf.space
   ```

To deploy a newer version, push to GitHub, then *Settings*, *Factory rebuild* on the Space.

## Railway (paid, about $5 a month)

For an always-on demo whose data persists, Railway builds each service from this repository's
Dockerfiles and adds HTTPS, a managed PostgreSQL and a volume. One project holds four pieces:

```mermaid
flowchart LR
    U[Browser] -- HTTPS --> F[frontend<br/>public domain]
    F -- /api/* over the private network --> B[backend<br/>no public domain]
    B --> P[(Postgres)]
    B --> V[(volume /data/storage)]
```

Cost: Railway's trial credit, then the Hobby plan (about $5 a month for a small, mostly idle
demo; usage-based). Set a usage limit in the workspace's billing settings.

1. **Create the project.** In Railway: *New Project*, *Deploy from GitHub repo*, pick this
   repository. Railway creates a service from the repository root: open its *Settings*, rename
   it `backend`, and set *Root Directory* to `/backend` (it then builds `backend/Dockerfile`).
2. **Add the database.** *Create*, *Database*, *PostgreSQL*. Its service is named `Postgres`.
3. **Add the frontend.** *Create*, *GitHub Repo*, the same repository again. Rename it
   `frontend` and set *Root Directory* to `/frontend`. In *Settings*, *Networking*, *Generate
   Domain* (target port 3000). This is the address you share.
4. **Give the backend a volume.** Right-click the backend service, *Attach volume*, mount path
   `/data/storage`. Uploaded files live there.
5. **Set the backend's variables** (*Variables*, *Raw Editor*):

   ```env
   DATABASE_URL=${{Postgres.DATABASE_URL}}
   ALLOWED_ORIGINS=https://${{frontend.RAILWAY_PUBLIC_DOMAIN}}
   UVICORN_HOST=::
   RAILWAY_RUN_UID=0
   GEMINI_API_KEY=your-key
   LLM_MODEL=gemini-3.5-flash-lite
   REGISTRATIONS_PER_IP_PER_HOUR=200
   LOGIN_ATTEMPTS_PER_IP_PER_MINUTE=200
   ENABLE_API_DOCS=false
   ```

   * `DATABASE_URL`: Railway's `postgresql://` form is accepted; the app switches it to the
     psycopg driver.
   * `UVICORN_HOST=::` makes the backend listen on IPv6 and IPv4. Railway's private network is
     IPv6 in older projects, and IPv4 elsewhere.
   * `RAILWAY_RUN_UID=0`: Railway mounts volumes owned by root, and the image runs as a non-root
     user, which could not write to it. This runs the container as root instead. The analysis
     sandbox keeps its own protections (separate process, secrets removed from its environment,
     no file or network access in DuckDB, a memory cap). If you skip it, readiness reports
     *File storage: unavailable* and uploads fail.
   * The per-IP limits are raised because every request reaches the backend through the
     frontend, so all visitors share one address (see *Architecture in production*). Per-account
     login limits and per-user upload and analysis limits still apply.
   * Use a Gemini key from a free-tier project: a public demo can then never create a bill, only
     hit the free quota.
6. **Set the frontend's variable** (it is passed to `docker build`, because Next.js fixes the
   rewrite target at build time):

   ```env
   BACKEND_INTERNAL_URL=http://${{backend.RAILWAY_PRIVATE_DOMAIN}}:8000
   PORT=3000
   ```

   `PORT=3000` keeps the server on the port the domain from step 3 points at.

7. **Health check** (optional): backend *Settings*, *Deploy*, health check path `/api/health`.
8. **Deploy** both services, then check from your machine:

   ```bash
   ./scripts/smoke_test.sh https://<your-frontend-domain>
   ```

   It signs up a throwaway account, uploads the sample dataset and, with a key set, asks one
   question and waits for the answer.

Keep both services at **one replica**: the rate limiter, live updates and the analysis thread
pool live in the backend process (see KNOWN_LIMITATIONS). Railway redeploys both services on
every push to `main`; the backend runs its database migrations on start.

## Alternatives

| Option | Fit | Notes |
|---|---|---|
| Single VM + Compose (above) | Best | Cheapest predictable cost; you manage OS updates and backups |
| Hugging Face Spaces (above) | Paid demo | One container, 2 vCPUs and 16 GB; data resets on restart; sleeps after 48 h idle |
| Railway (above) | Paid demo | No server to manage; about $5 a month; data persists; root-owned volume needs `RAILWAY_RUN_UID=0` |
| Render / Fly.io | Workable | The same two images plus managed PostgreSQL; the backend needs a **persistent volume** for `/data/storage` (a paid add-on on these platforms) and must stay a single instance |
| Vercel + Render + Neon (above) | Free demo | Slow (0.1 CPU) and asleep after 15 idle minutes; all visitors share the per-IP rate limits |

## Costs that can be incurred

- **Server and storage**: billed by the hosting provider.
- **LLM API**: each question makes roughly 3–8 model calls. Gemini's free tier (Google AI
  Studio) covers light use of Flash models within its rate limits; paid tiers bill per token.
  Anthropic bills per token (a few cents per question with `claude-opus-5-5` at medium effort).
  Limit exposure with `ANALYSES_PER_DAY`, `ANALYSES_PER_USER_PER_HOUR`, `AGENT_MAX_ITERATIONS`,
  `AGENT_MAX_TOOL_CALLS`, a cheaper `LLM_MODEL`, and a budget alert in the provider's console.
- **Domain**: from your registrar.

## What CI verifies

The `docker` job in [.github/workflows/ci.yml](../.github/workflows/ci.yml) on every push:
builds both images, starts PostgreSQL, backend and frontend with health checks, then through the
frontend: loads the sign-in page, checks readiness, registers, uploads the sample dataset
(7,620 rows), confirms analysis reports as disabled without a key, and checks both application
containers run as non-root.
