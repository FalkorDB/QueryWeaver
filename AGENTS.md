# AGENTS.md — QueryWeaver (Text2SQL)

## Project Overview

QueryWeaver is an open-source Text2SQL tool that converts natural-language questions into SQL using graph-powered schema understanding backed by FalkorDB. It is a full-stack monorepo with a Python/FastAPI backend (`api/`) and a React/TypeScript frontend (`app/`).

Repository: `FalkorDB/QueryWeaver`

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.12+, FastAPI, Uvicorn |
| Frontend | React 18, TypeScript 5.8, Vite 7, Tailwind CSS |
| Graph DB | FalkorDB |
| LLM | LiteLLM (multi-provider: OpenAI, Gemini, Anthropic, Cohere, Azure, Ollama) |
| Auth | OAuth 2.0 (Google, GitHub) via authlib |
| Package mgmt | uv (Python), npm (Node) |
| Testing | pytest (unit), Playwright (E2E) |
| Linting | pylint (Python), ESLint (TypeScript) |
| CI/CD | GitHub Actions |

## Directory Structure

```
api/              Python backend (FastAPI)
  agents/         AI agents (analysis, healing, relevancy, follow-up)
  analyzers/      Code/syntax analyzers
  auth/           OAuth handlers, user management
  core/           Core text2sql logic, schema loading, errors
  entities/       Data models / DTOs
  loaders/        Database loaders (PostgreSQL, MySQL)
  memory/         Conversation memory management
  routes/         API endpoints (auth, graphs, database, tokens, settings)
  sql_utils/      SQL sanitization
  config.py       LLM provider detection, configuration
  app_factory.py  FastAPI app init, middleware
  index.py        Application entry point
app/              React + Vite frontend
  src/components/ React components
  src/contexts/   React contexts (Auth, Chat, Database, Settings)
  src/services/   API service layer
  src/types/      TypeScript type definitions
tests/            Unit tests (pytest)
e2e/              End-to-end tests (Playwright)
docs/             Documentation
.github/workflows/ CI/CD pipelines
```

## Quick Reference

### Install & Setup

```bash
make install          # uv sync + npm ci
make setup-dev        # install + Playwright browsers
cp .env.example .env  # configure environment
```

### Run

```bash
make run-dev          # dev server with hot reload (localhost:5000)
make run-prod         # production server
make docker-falkordb  # start FalkorDB in Docker
```

### Test

```bash
make test-unit        # pytest unit tests
make test-e2e         # Playwright E2E (headless)
make test-e2e-headed  # Playwright E2E (visible browser)
make test             # build + unit + E2E
```

### Lint

```bash
make lint             # pylint + ESLint
make lint-frontend    # ESLint only
```

### Build

```bash
make build-dev        # Vite dev build
make build-prod       # Vite production build
```

## Code Conventions

### Python (backend)

- PEP 8 with **120-char line limit**
- Type hints throughout
- pylint for linting (docstring checks disabled)
- FastAPI routers split by domain under `api/routes/`
- Custom exceptions in `api/core/errors.py` (GraphNotFoundError, InternalError, InvalidArgumentError)
- Middleware: CSRF (double-submit cookies), HSTS headers
- Environment config via dotenv; see `api/config.py` for defaults and provider detection
- Run backend: `uv run uvicorn api.index:app`

### TypeScript / React (frontend)

- Strict TypeScript
- ESLint with `@typescript-eslint`; unused vars prefixed with `_` are allowed
- State management via React Context API
- API calls through service layer (`app/src/services/`)
- Styling with Tailwind CSS + Radix UI primitives
- Routing with React Router v7
- Forms with React Hook Form + Zod validation
- Build tool: Vite (dev proxy to backend on port 5000)

### Testing

- **Unit tests** (`tests/`): pytest with markers `e2e`, `slow`, `auth`, `integration`, `unit`
- **E2E tests** (`e2e/`): Playwright with Page Object Model pattern; auth setup runs first
- E2E tests tagged `@requires-ai` need LLM secrets (Azure OpenAI) for DB schema loading; non-AI tests run unconditionally in CI
- E2E infra lives in `e2e/infra/`, page objects in `e2e/logic/pom/`
- Test data (SQL init scripts) in `e2e/test-data/`

## Environment Variables

Required:
- `FASTAPI_SECRET_KEY` — session secret
- `FALKORDB_URL` — FalkorDB connection string (e.g. `redis://localhost:6379/0`)

LLM provider (set one): `OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `COHERE_API_KEY`, `AZURE_API_KEY`, or `OLLAMA_MODEL`

Optional overrides: `COMPLETION_MODEL`, `EMBEDDING_MODEL` (must match provider), `APP_ENV` (anything that does not read as `development` once trimmed and lower-cased marks the session cookie Secure, so a missing value fails secure), `BROWSER_SESSION_TTL_HOURS` (browser login lifetime, default 24)

Authentication is deliberately split three ways — a signed session cookie for the browser login (no FalkorDB dependency, see `api/auth/browser_session.py`), FalkorDB-backed API tokens for programmatic clients, and per-request data-source credentials. `validate_user` in `api/auth/user_management.py` owns the precedence between them.

Email/password signup is verified before the account exists: `POST /signup/email` parks the details on a `PendingSignup` node (`api/auth/email_verification.py`) and mails a six-digit code, and `POST /signup/email/verify` is what creates the `User` and establishes the session. A code rather than a link, so that confirmation has to come back through the session that submitted the form — an emailed link can be opened by a victim who never signed up, which would create an account under a password the sender chose. Holding the code is not on its own enough: every submission also mints a ticket that stays in the submitting browser's session (`remember_signup_ticket` in `api/auth/browser_session.py`) and is matched, hashed, inside the same query that spends the code, so a code read out of another person's inbox cannot be redeemed. Wrong guesses are charged against a per-record attempt budget, checked and charged in the same query so concurrent guesses cannot outrun it -- only guesses carrying the record's current ticket, since no other guess can redeem it and charging them would let the ticket from an older signup void a newer one; running it out voids the pending signup -- code, ticket and details are dropped, but the send counters stay, so it is no way around the send limit. That budget, not the six digits, is what makes a short code safe. The send budget is likewise per record and resets when the record expires, so exhausting it cannot lock an address out permanently. A redeemed code whose account write then fails is put back with its snapshot, unless a newer signup holds the address; when it cannot be, the verify route answers `restart_signup` rather than asking for a retry that cannot work. There is therefore no `email_verified` flag anywhere — an unconfirmed address is simply absent from the account graph. Every branch of `POST /signup/email` answers the same 202, so nothing about a pending signup is observable from outside. Mail goes through `api/mail.py`, which picks a transport from the environment: a file outbox (`MAIL_OUTBOX_DIR`, used by the Playwright suite to read the code back), SMTP (`MAIL_SERVER`), or — only when `APP_ENV=development` — the console; an unconfigured process anywhere else fails the send rather than logging the code.

See `.env.example` for the full list.

## CI/CD

GitHub Actions workflows (`.github/workflows/`):
- **tests.yml** — unit tests, SDK tests and lint (its own job, run once) on push/PR to main/staging
- **playwright.yml** — dedicated Playwright E2E suite; non-AI tests always run, `@requires-ai` tests only when LLM secrets are available (secrets are unavailable for Dependabot and fork PRs)
- Both run as a matrix over FalkorDB images: the newest 4.x, the newest 6.x and `latest`. FalkorDB has no tag that tracks a major version, so `.github/scripts/falkordb_tags.py` looks the newest `v4.x.y` / `6.x.y` tags up on Docker Hub at the start of each run (4.x tags carry a `v` prefix, 6.x tags do not); add a major version there to test it
- Both also run nightly (02:00 UTC) against `falkordb/falkordb:edge` only, and on manual dispatch against a chosen `falkordb_image_tag` (empty runs the matrix). The nightly fails rather than skips when LLM secrets are missing, and failures in `FalkorDB/QueryWeaver` are reported through the shared `report-scheduled-failure` workflow. Locally, `FALKORDB_TAG=edge` selects the image for `make docker-falkordb`, `docker-compose.test.yml` and `setup_e2e_tests.sh`
- **pylint.yml** — Python linting
- **spellcheck.yml** — docs spellcheck
- **publish-docker.yml** — build & push Docker image to DockerHub
- **dependency-review.yml** — dependency security review

## Branching

- `main` — production branch, target for PRs
- `staging` — integration branch
