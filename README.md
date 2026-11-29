# Finance Tracker API

Personal finance API: a multi-currency ledger with accounts, categories, transactions, exchange
rates, computed balances, net worth and reports. Built with FastAPI, SQLAlchemy 2 and
SQLite/Turso (libSQL). See [`docs/rebuild-plan.md`](docs/rebuild-plan.md) for the roadmap.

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
| `API_KEY_RATE_LIMIT_PER_MINUTE` | `60` | Requests per minute per API key, counted per process |
| `CORS_ORIGINS` | `http://localhost:5173` in development, none otherwise | Comma-separated; `*` allows any origin (auth uses Bearer headers, never cookies) |
| `DEFAULT_TIMEZONE` | `America/Bogota` | IANA name; new users get it unless one is given |
| `SQL_ECHO` | `false` | Logs SQL **with parameters**: local debugging only |
| `LOG_LEVEL` | `INFO` | |

## Migrations

Alembic reads the database URL from the same settings as the app.

```bash
uv run alembic upgrade head                         # apply all migrations
uv run alembic revision --autogenerate -m "<slug>"  # new migration from model changes
uv run alembic downgrade base                       # drop everything (local only)
```

`tests/test_migrations.py` fails when the models and the migrations drift apart.

## Admin commands

All commands use the same settings as the app (`DATABASE_URL`, ...).

```bash
# Users. There is no public sign-up; admins can also use POST /v1/users.
uv run python -m app.cli create-user --email E --name N [--role ADMIN|USER] [--timezone TZ]
echo "$PASSWORD" | uv run python -m app.cli create-user --email E --name N --password-stdin

# Default category tree for users that have no categories yet (idempotent).
uv run python -m app.cli categories seed-defaults

# Official COP/USD TRM from datos.gov.co (idempotent; manual rates are kept).
uv run python -m app.cli fx sync-trm --from 2026-01-01 --to 2026-01-31

# Recompute base-currency amounts of movements in a currency, e.g. after fixing a rate.
uv run python -m app.cli fx recalculate-base --currency USD --from 2026-01-01 [--to 2026-01-31]

# Phase 3: import the legacy database (read-only) with a settings file kept outside the repo.
uv run python -m app.cli migrate-legacy --source legacy.sqlite --config migration.json \
  --report ../migration-report.md [--dry-run]
```

`create-user` prompts for the password twice unless `--password-stdin` is given. New users
start with the default category tree (Spanish names, editable).

`migrate-legacy` is idempotent: a re-run skips the records it already imported and keeps one
reconciliation adjustment per account. `--dry-run` rolls everything back. The Markdown report
(balances, decisions to review, anomalies) holds personal data, so it is written with mode 600
and must be outside the repository. See
[`docs/design/phase-3-migration.md`](docs/design/phase-3-migration.md) for the mapping rules and
the settings file schema.

## How the ledger works

- **Balances are never stored.** An account's balance is the sum of its movements' entries.
  Assets are positive; credit cards (the only liability) are negative.
- **Movements** are `income`, `expense`, `refund`, `transfer` or `adjustment`. Each one has one
  entry (or two for a transfer) with a signed amount in the account currency. Paying a card
  is a transfer, not an expense. Loan installments are expenses in the "Créditos" category.
- **Exact amounts.** Amounts are integers in minor units (COP and USD use 2 decimals) and
  travel as decimal strings (`"45000"`, `"12.50"`), never as JSON numbers.
- **Multi-currency.** Each entry also stores `amount_base`, its value in the user's base
  currency (COP) with the rate of its date or the most recent previous one. A movement in a
  currency without any rate is rejected. Writing a rate (`PUT` or the TRM sync) revalues the
  movements that use it. Exchange rates are public data, quoted in COP per unit.
- **Net worth** values foreign balances with the most recent rate. **Reports** use
  `amount_base`: refunds reduce spending; transfers and adjustments are excluded.

## API (v1)

Interactive docs at `/docs`. Every `/v1` endpoint except login, refresh and logout needs
`Authorization: Bearer <token>`, where the token is a JWT access token or an API key
(`ftk_...`). Users only ever see their own data (other users' resources are 404).

| Area | Endpoints |
|---|---|
| Health | `GET /health` |
| Auth | `POST /v1/auth/login`, `/v1/auth/refresh`, `/v1/auth/logout` · `GET /v1/me` |
| Users (admin) | `POST /v1/users` |
| API keys (session only) | `GET`/`POST /v1/api-keys` · `DELETE /v1/api-keys/{id}` (revoke) |
| Exchange rates | `GET /v1/exchange-rates?currency&from&to` · `PUT /v1/exchange-rates/{currency}/{date}` (admin) |
| Accounts | `GET /v1/accounts?include_archived` · `POST /v1/accounts` (optional `opening_balance`) · `GET`/`PATCH`/`DELETE /v1/accounts/{id}` · `POST /v1/accounts/{id}/archive`, `/unarchive` |
| Categories | `GET /v1/categories?include_archived` (tree) · `POST /v1/categories` · `PATCH`/`DELETE /v1/categories/{id}` · `POST /v1/categories/{id}/archive`, `/unarchive`, `/merge` |
| Transactions | `GET /v1/transactions` (filters, cursor pagination) · `POST /v1/transactions` · `POST /v1/transactions/batch` · `GET`/`PATCH`/`DELETE /v1/transactions/{id}` (`?delete_group=true`) |
| Reports | `GET /v1/net-worth` · `GET /v1/reports/cash-flow?from&to` · `GET /v1/reports/spending-by-category?from&to` · `GET /v1/reports/daily-spending?from&to` (max 92 days) · `GET /v1/reports/card-statements` |
| Quick entries | `POST /v1/quick-entries` (`Idempotency-Key` optional) · `POST /v1/quick-entries/preview` |
| Budgets | `GET`/`PUT /v1/budget-settings` · `PUT /v1/budgets/{starts_on}/lines` · `PUT`/`DELETE /v1/budgets/{starts_on}/lines/{category_id}` · `GET /v1/reports/budget-status?on` |
| Funds | `GET`/`PUT /v1/accounts/{id}/fund-categories` · `GET /v1/reports/funds?on` |
| Goals | `GET /v1/goals?include_archived` · `POST /v1/goals` · `PATCH`/`DELETE /v1/goals/{id}` · `POST /v1/goals/{id}/archive` |
| Loans | `GET /v1/loans?include_archived` · `POST /v1/loans` (optional `add_to_upcoming`) · `PATCH`/`DELETE /v1/loans/{id}` · `POST /v1/loans/{id}/archive` |
| Recurrences | `GET`/`POST /v1/recurrences` · `PATCH`/`DELETE /v1/recurrences/{id}` · `POST /v1/recurrences/{id}/occurrences/{due_on}/confirm`, `/skip` · `DELETE /v1/recurrences/{id}/occurrences/{due_on}` · `GET /v1/reports/upcoming?days` |

Account responses include `balance`, `balance_base` and, for credit cards, `available_credit`.
Accounts also take `aliases` (e.g. `visa`, `bdb`, `1234`), stored as lowercase words without
accents and unique among the user's accounts; quick entries use them to find the account.
Transaction filters: `from`, `to`, `account_id`, `category_id` (includes child categories),
`kind`, `q` (description, payee, notes), `min_amount`/`max_amount` (absolute, base currency),
`group_id`, `cursor` and `limit` (max 100).

**Quick entries** record a movement from one line (`{"text": "45k almuerzo visa"}`) or from an
Apple Pay purchase (`{"amount", "merchant", "card"}`) with a deterministic parser: the amount,
the account (aliases, then names, then the most recently used one) and the category
(keywords, then history, then "Otros gastos"). The response includes the created transaction
and `confirmation`, a short Spanish sentence for Siri. A repeated `Idempotency-Key` (kept 24 h
per user) returns the first response without creating another movement.

Errors always use the same shape: `{"error": {"code": "...", "message": "..."}}`. Validation
errors (422) also include `details`.

**API keys** are for integrations such as iPhone Shortcuts. The key is returned once, on
creation; only its SHA-256 hash is stored. Each key has scopes: `transactions:write`,
`transactions:read`, `accounts:read` and `reports:read` (categories, exchange rates and
`/v1/me` only need a valid key). Managing keys, accounts, categories and admin resources needs
a signed-in session. Keys are rate limited per process (429 with `Retry-After`). See
[`docs/design/phase-4-capture.md`](docs/design/phase-4-capture.md).

**Planning** (Phase 5, see [`docs/design/phase-5-planning.md`](docs/design/phase-5-planning.md))
never changes balances: spending, pace, rollover, a fund's available money, goal progress and
loan installments are computed when read. A budget period is saved only when it gets lines of
its own; until then it inherits the last saved one. Confirming a recurrence is the only planning
action that writes to the ledger (`source=recurrence`). Reads use `reports:read` (fund links,
`accounts:read`), planning writes need a session, and confirming or skipping an occurrence
needs `transactions:write`.

Refresh tokens are single-use. Presenting one that was already rotated is treated as theft:
every token of that session (its "family") is revoked.

## Layout

```
app/
  core/          config, database, errors, security, clock, rate limiting, text, HTTP helpers
  identity/      users, auth (JWT and API keys) and scopes
  currencies/    currency registry, Money, exchange rates and the TRM sync (trm.py)
  accounts/      bank accounts, cash, wallets, investments, funds (assets) and credit cards
  categories/    income and expense categories (group → category) and the default tree
  transactions/  movements and their account entries (the ledger)
  reports/       computed balances, net worth, cash flow, spending and card statements
  migration/     Phase 3 import of the legacy database, reconciliation and report
  quick_entries/ Phase 4 one-line capture (iPhone Shortcuts): parser, Siri reply, idempotency
  budgets/       Phase 5 budget settings, periods and lines; budget status (pace, rollover)
  funds/         fund accounts that cover categories: available money and what they owe
  goals/         savings goals on an asset account
  loans/         loan cards that count installments by calendar
  recurrences/   recurring templates, their occurrences and upcoming payments
  health.py      GET /health
  main.py        create_app() factory
  cli.py         admin commands
migrations/      Alembic
tests/           pytest
```

Each area is a module named by domain: `domain.py` (model and ports), `service.py` (use
cases), `infrastructure.py` (SQLAlchemy) and `api.py` (HTTP). Business rules live in plain
Python services that only depend on ports, so they can be tested without HTTP or a database.

## Checks (same as CI)

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```
