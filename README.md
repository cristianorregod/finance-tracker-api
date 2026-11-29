# Finance Tracker API

Personal finance API (FastAPI + SQLAlchemy 2 + Turso/libSQL), being rebuilt in phases.
See [`docs/rebuild-plan.md`](docs/rebuild-plan.md).

> **Two codebases live here until Phase 2.** The new API is the `app/` package. The legacy
> API (`main.py`, `config/`, `models/`, `routes/`, `schemas/`, `services/`, `middlewares/`,
> `utils/`, `requirements.txt`) still runs production and will be removed in Phase 2. Ruff
> and CI only check the new code.

## Quick path

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.13 automatically.

```bash
uv sync                                    # install dependencies into .venv
export AUTH_JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
uv run alembic upgrade head                # create the schema (default: ./finance-dev.db)
uv run python -m app.cli create-user --email you@example.com --name "You" --role ADMIN
uv run uvicorn app.main:app --reload       # http://localhost:8000/docs
uv run pytest                              # tests use temporary SQLite files only
```

## Configuration

Settings are read from environment variables and from an optional `.env` file in the
current directory. Empty values count as unset. See [`.env.example`](.env.example).

| Variable | Default | Notes |
|---|---|---|
| `APP_ENV` | `development` | `development`, `test` or `production` |
| `DATABASE_URL` | `sqlite:///./finance-dev.db` | Required in production. A `libsql://host` URL connects to Turso |
| `DATABASE_AUTH_TOKEN` | — | Turso auth token, used only with `libsql://` URLs |
| `AUTH_JWT_SECRET` | — | **Required**, at least 32 characters |
| `ACCESS_TOKEN_TTL_MINUTES` | `15` | JWT access token lifetime |
| `REFRESH_TOKEN_TTL_DAYS` | `30` | Refresh token lifetime |
| `CORS_ORIGINS` | `http://localhost:5173` in development, none otherwise | Comma-separated |
| `DEFAULT_TIMEZONE` | `America/Bogota` | IANA name; new users get it unless one is given |
| `SQL_ECHO` | `false` | Logs SQL **with parameters**: local debugging only |
| `LOG_LEVEL` | `INFO` | |

The new API never reads the legacy `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN` variables: it
uses its own database, separate from the legacy production database.

## Migrations

Alembic reads the database URL from the same settings as the app.

```bash
uv run alembic upgrade head                         # apply all migrations
uv run alembic revision --autogenerate -m "<slug>"  # new migration from model changes
uv run alembic downgrade base                       # drop everything (local only)
```

`tests/test_migrations.py` fails when the models and the migrations drift apart.

## Creating users

There is no public sign-up. Create users with the CLI (the password is prompted twice), or
as an admin with `POST /v1/users`.

```bash
uv run python -m app.cli create-user --email E --name N [--role ADMIN|USER] [--timezone TZ]
echo "$PASSWORD" | uv run python -m app.cli create-user --email E --name N --password-stdin
```

New users start with a default category tree (Spanish names, editable). For users created
before it existed, create it with the idempotent command below (users that already have
categories are skipped):

```bash
uv run python -m app.cli categories seed-defaults
```

## Exchange rates

Rates are public data shared by every user, quoted in COP per unit of the foreign currency.
The official TRM (COP per USD) comes from the datos.gov.co open-data portal. The sync is
idempotent and never overwrites a rate entered manually with `PUT /v1/exchange-rates/...`.

```bash
uv run python -m app.cli fx sync-trm --from 2026-01-01 --to 2026-01-31
uv run python -m app.cli fx recalculate-base --currency USD --from 2026-01-01
```

Each movement stores its amount in the user's base currency (`amount_base`), valued with the
rate of its date or the most recent previous one. Writing a rate (`PUT` or the TRM sync)
revalues the movements that use it; `recalculate-base` does it on demand.

## API (v1)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | — | Checks the database connection |
| `POST` | `/v1/auth/login` | — | Email + password → access and refresh tokens |
| `POST` | `/v1/auth/refresh` | — | Rotates the refresh token and returns a new pair |
| `POST` | `/v1/auth/logout` | — | Revokes the session behind a refresh token |
| `GET` | `/v1/me` | Bearer | Current user |
| `POST` | `/v1/users` | Bearer, admin | Creates a user |
| `GET` | `/v1/exchange-rates?currency&from&to` | Bearer | Exchange rates (COP per unit), newest first |
| `PUT` | `/v1/exchange-rates/{currency}/{date}` | Bearer, admin | Sets a manual rate for a day |
| `GET` | `/v1/accounts?include_archived` | Bearer | The caller's accounts with computed balances |
| `POST` | `/v1/accounts` | Bearer | Creates an account (optional `opening_balance`) |
| `GET`, `PATCH`, `DELETE` | `/v1/accounts/{id}` | Bearer | Reads, updates or deletes (only without movements) |
| `POST` | `/v1/accounts/{id}/archive`, `/unarchive` | Bearer | Archives or restores an account |
| `GET` | `/v1/categories?include_archived` | Bearer | The caller's category tree (groups and categories) |
| `POST` | `/v1/categories` | Bearer | Creates a group (with `kind`) or a category (with `parent_id`) |
| `PATCH`, `DELETE` | `/v1/categories/{id}` | Bearer | Updates or deletes (only unused and without categories) |
| `POST` | `/v1/categories/{id}/archive`, `/unarchive` | Bearer | Archives or restores (a group with its categories) |
| `POST` | `/v1/categories/{id}/merge` | Bearer | Moves everything to `target_id` and archives the source |
| `GET` | `/v1/transactions` | Bearer | Filtered, cursor-paginated movements (newest first, max 100) |
| `POST` | `/v1/transactions` | Bearer | Records an income, expense, refund, transfer or adjustment |
| `POST` | `/v1/transactions/batch` | Bearer | Records several movements atomically under one `group_id` |
| `GET`, `PATCH`, `DELETE` | `/v1/transactions/{id}` | Bearer | Reads, updates or deletes (`?delete_group=true`) |
| `GET` | `/v1/net-worth` | Bearer | Assets, liabilities and net worth in the base currency |
| `GET` | `/v1/reports/cash-flow?from&to` | Bearer | Income, expenses and net per month |
| `GET` | `/v1/reports/spending-by-category?from&to` | Bearer | Spending per group and category |

Balances are never stored: they are sums of the account's movements. Assets are positive and
credit cards (liabilities) negative. Net worth values foreign balances with the most recent
rate; reports use each movement's `amount_base` (refunds reduce spending, transfers and
adjustments are excluded).

Amounts are exact decimal strings (`"45000"`, `"12.50"`), never JSON numbers. They are stored
as integers in minor units (COP and USD use 2 decimals).

Errors always use the same shape: `{"error": {"code": "...", "message": "..."}}`. Validation
errors (422) also include `details`.

Refresh tokens are single-use. Presenting one that was already rotated is treated as theft:
every token of that session (its "family") is revoked.

## Layout

```
app/
  core/        config, database, errors, security, clock (shared building blocks)
  identity/    users and auth: domain.py (model + ports), service.py (use cases),
               infrastructure.py (SQLAlchemy), api.py (HTTP)
  currencies/  currency registry, Money, exchange rates and the TRM sync (trm.py)
  accounts/    bank accounts, cash, wallets, investments (assets) and credit cards (liabilities)
  categories/  income and expense categories (group → category) and the default tree
  transactions/ movements and their account entries (the ledger)
  reports/     computed balances, net worth, cash flow and spending (SQL aggregates)
  health.py    GET /health
  main.py      create_app() factory
  cli.py       admin commands
migrations/    Alembic
tests/         pytest
```

Modules are named by domain. Business rules live in plain Python services that only
depend on ports (protocols), so they can be tested without HTTP or a database.

## Checks (same as CI)

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```
