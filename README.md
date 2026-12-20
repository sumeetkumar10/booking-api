# booking-api

A REST API for booking shared resources (rooms, desks, equipment) by time slot. Built with FastAPI, PostgreSQL, JWT and Docker.

- **FastAPI** with async **SQLAlchemy 2** + asyncpg on **PostgreSQL 17**
- **Alembic** migrations; the schema is never created from the models at runtime
- **JWT** access tokens plus rotating, revocable refresh tokens; `user` / `admin` roles
- **Postgres prevents double-booking** with an `EXCLUDE` constraint, so it holds under concurrent requests too
- Layered code: `routers → services → repositories`
- Docker Compose, pytest (real Postgres, 95%+ coverage), GitHub Actions CI

## Quickstart (Docker)

```bash
cp .env.example .env          # then set JWT_SECRET_KEY (the app refuses the placeholder):
                              # python -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose up --build -d  # db → migrate (one-shot) → api
docker compose exec api python -m app.cli create-admin --email admin@example.com
open http://localhost:8000/docs   # not served with ENVIRONMENT=production
```

`docker-compose.override.yml` is applied automatically. It mounts `app/` into the container and runs uvicorn with `--reload`. To run without dev overrides, use `docker compose -f docker-compose.yml up`.

## Local development

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.13 itself if it's missing.

```bash
make install                  # uv sync + pre-commit hooks
docker compose up -d db       # Postgres (also creates the booking_test database)
make migrate                  # alembic upgrade head
uv run uvicorn --factory app.main:create_app --reload
```

| Command | What it does |
|---|---|
| `make test` | pytest + coverage (fails under 85%) against `TEST_DATABASE_URL` |
| `make lint` / `make format` | ruff check + format |
| `make typecheck` | mypy (strict) |
| `make revision m="add x"` | autogenerate a migration (always review it) |
| `make create-admin email=…` | create, or promote to, an admin (prompts for the password) |

## Architecture

```
HTTP ─► app/api/v1/*  ─►  app/services/*  ─►  app/repositories/*  ─►  app/models/*  ─► Postgres
        validation,        business rules,      queries only;
        response shape     authorization,       flush, never commit
                           transactions
```

- Services raise **domain exceptions** (`app/core/exceptions.py`). They never raise `HTTPException`. `app/api/errors.py` maps the exceptions to HTTP status codes, and every error body has the same shape: `{"detail": "...", "code": "booking_conflict"}`.
- `create_app()` builds the app from `Settings`, the engine and the session factory. Nothing happens at import time, so tests can build an app with their own settings.
- Each request gets one `AsyncSession` (`get_db`). Services that share a request share that session.

```
app/
├── api/            deps.py (auth guards, DI), errors.py, health.py, v1/ routers
├── core/           config, security (JWT, argon2), exceptions, clock, logging
├── db/             declarative base (naming convention, mixins), engine/session
├── models/         User, RefreshToken, Resource, Booking
├── schemas/        Pydantic request/response models
├── repositories/   data access
├── services/       business logic
└── cli.py          management commands
alembic/versions/   0001 users+tokens · 0002 resources · 0003 bookings
tests/              unit/ and integration/ (real Postgres)
```

## Auth

1. `POST /api/v1/auth/register`: always creates a `user`. Admins come from the CLI, or from another admin promoting a user.
2. `POST /api/v1/auth/login` (form fields `username` = email, `password`): returns `{access_token, refresh_token, expires_in}`. The Swagger **Authorize** button uses this endpoint.
3. Send `Authorization: Bearer <access_token>`. Access tokens are HS256 JWTs and last 15 minutes. Each request reloads the user from the DB, so deactivating or demoting a user takes effect immediately.
4. `POST /api/v1/auth/refresh` with `{refresh_token}`: the refresh token is opaque and stored only as a SHA-256 hash. It is **rotated** on every use. If a rotated-out token is presented again, the whole login chain is revoked.
5. `POST /api/v1/auth/logout` revokes the refresh token. Changing your password or being deactivated revokes all of your refresh tokens.

### Rate limiting

Login, register and refresh are rate-limited against password guessing and abuse. Over a limit, the API returns **429** `rate_limited` with a `Retry-After` header (in seconds).

| Endpoint | Default limit | Counted per |
|---|---|---|
| `POST /auth/login` | 10 / minute | client IP |
| `POST /auth/login` | 5 failed attempts / 15 minutes | account (email, case-insensitive) + client IP |
| `POST /auth/login` | 50 attempts / 15 minutes | account, from all IPs together |
| `POST /auth/register` | 5 / hour | client IP |
| `POST /auth/refresh` | 30 / minute | client IP |

Each limit is a token bucket: "5 / 15 minutes" allows a burst of 5, then refills one attempt every 3 minutes (15 / 5). Unlike a fixed window, there is no window edge where twice the limit can be sent at once, and a locked-out caller gets one attempt back after a refill interval rather than waiting for a whole window. Over time, the rate never exceeds the limit.

- Login has two per-account limits. The strict one counts failures per (account, client IP), so guessing from one network locks that account **for that network only**: the owner can still log in from elsewhere, so an attacker cannot keep a known user locked out by sending a few bad passwords every 15 minutes. A successful login resets the count for its own (account, IP). The looser account-wide cap stops guessing spread over many IPs; attempts refused by the strict limit do not count toward it, so reaching it takes at least 10 different IPs (or IPv6 /64 networks). Unknown emails are counted the same way, so a 429 does not reveal whether an account exists.
- Trade-offs: while a limit applies, even the correct password is refused (from that IP for the strict limit, from everywhere for the cap), so the limiter never confirms a guess. An attacker with 10+ networks can still reach the cap and keep the account locked out while they keep it full. Successful logins count toward the cap and do not reset it, so the owner's own logins cannot refill an attacker's budget. Spread over many networks, guessing is bounded by the cap: about 50 guesses per 15 minutes, against 5 per network.
- Memory is bounded. Account counters are keyed by a SHA-256 hash of the email, and usernames longer than 320 characters are rejected (401) before anything is stored. Each scope (login IP, login account + IP, login account, register IP, refresh IP) holds at most `RATE_LIMIT_MAX_KEYS_PER_SCOPE` (100k) live counters. A live counter is never evicted, so a flood of new keys cannot reset anyone's counter. When a scope is full, new keys get 429 until counters expire (one window after their last allowed hit), and a warning is logged. Request bodies are capped too: anything over `MAX_REQUEST_BODY_BYTES` (1 MiB) gets **413** `payload_too_large` before it is read in full or parsed, whether or not it declares a `Content-Length`.
- The counters live **in process memory**: they reset on restart and are not shared between workers or replicas, so each process enforces the limits on its own. Running more than one process needs a shared store (e.g. Redis) behind the `RateLimitStore` interface in `app/core/rate_limit.py`.
- Per-IP limits count IPv6 clients per /64 network (`RATE_LIMIT_IPV6_PREFIX`), because one subscriber usually controls a whole /64 and could otherwise rotate addresses to get a fresh counter for every request. IPv4-mapped IPv6 addresses count as their IPv4 address. If the server provides no client address, per-IP limits are skipped for that request (and a warning is logged once) rather than putting all such requests into one shared bucket; the account-wide login cap still applies.
- The client IP comes from the connection. Behind a reverse proxy or load balancer, set `FORWARDED_ALLOW_IPS` to the proxy's address so uvicorn (started with `--proxy-headers`) uses `X-Forwarded-For`. Otherwise every request appears to come from the proxy and all clients share one per-IP limit. Do not set it to `*` unless the API is reachable only through the proxy. With `ENVIRONMENT=production` and rate limiting on, the app logs a warning at startup when `FORWARDED_ALLOW_IPS` is not in its environment. Set it as an environment variable (e.g. in `.env`, which Compose passes to the container): uvicorn does not read `.env` itself, and the check does not see the `--forwarded-allow-ips` CLI flag.

## API

| Endpoint | Access |
|---|---|
| `POST /auth/register`, `/auth/login`, `/auth/refresh`, `/auth/logout` | public |
| `GET/PATCH /users/me` | user |
| `GET /users`, `GET/PATCH /users/{id}` | admin |
| `GET /resources`, `GET /resources/{id}`, `GET /resources/{id}/availability?start&end` | user (active resources) |
| `POST /resources`, `PATCH/DELETE /resources/{id}` (DELETE deactivates) | admin |
| `POST /bookings`, `GET /bookings`, `GET /bookings/{id}`, `POST /bookings/{id}/cancel` | owner, or admin |
| `GET /health`, `GET /health/ready` | public |

All paths except health are under `/api/v1`. List endpoints accept `limit` (≤100) and `offset`, and return `{items, total, limit, offset}`. An admin can filter `GET /bookings` by `user_id`, `resource_id`, `status`, `from` and `to`. Users only ever see their own bookings, and other users' bookings return 404.

### Booking rules

- Times must be timezone-aware and are stored in UTC. A slot is half-open, `[start_at, end_at)`, so back-to-back bookings are allowed.
- A booking must start in the future, at most `BOOKING_MAX_DAYS_AHEAD` (90) days ahead, and last between `BOOKING_MIN_MINUTES` (15) and `BOOKING_MAX_MINUTES` (480) minutes.
- The resource must exist and be active.
- Overlapping a confirmed booking returns **409** `booking_conflict`. The service checks first so it can give a clear error. The guarantee itself is the Postgres constraint
  `EXCLUDE USING gist (resource_id WITH =, tstzrange(start_at, end_at, '[)') WITH &&) WHERE (status = 'confirmed')`.
- Cancelling sets `status=cancelled`, which frees the slot. Users can't cancel a booking that has already started; admins can.

## Configuration

See [.env.example](.env.example). `JWT_SECRET_KEY` is required and must be at least 32 characters. Other settings: `DATABASE_URL`, `TEST_DATABASE_URL`, token lifetimes, booking limits, `CORS_ORIGINS` (comma-separated) and the `RATE_LIMIT_*` settings (`RATE_LIMIT_ENABLED=false` turns rate limiting off).

In every environment except `test`, the app refuses to start with a `JWT_SECRET_KEY` committed to this repository: the placeholder from `.env.example`, the CI secret or a test secret (also when wrapped in quotes or whitespace). Anyone who has read the repo could sign tokens with them.

`ENVIRONMENT` is `local` (default), `test` or `production`. The Docker image sets `ENVIRONMENT=production`, so a container started without it gets the production checks; a value from `.env` or the environment overrides it. With `ENVIRONMENT=production`:

- The app refuses to start while `CORS_ORIGINS` is empty or has an entry that is not written exactly as a browser sends it in the `Origin` header, because entries are compared as exact strings. Each entry must be lowercase `scheme://host[:port]` with scheme `http` or `https`: no path, trailing slash, query, wildcard, credentials, default port (`:443`/`:80`) or empty or zero-padded port. Hosts must be ASCII (punycode `xn--…` for internationalized names) or a canonical IP address (`[::1]`, not `[0:0::1]`). `*` and `null` are refused. The error suggests the correct form where there is one.
- `/docs`, `/redoc` and `/openapi.json` are not served (404).

In every environment, all configuration problems are reported at once, and configuration errors never echo the settings' values (`hide_input_in_errors`), so secrets and the database password stay out of the logs. Migrations and the CLI load the same settings, so a misconfigured deploy fails at the `migrate` step, before the API starts.

## Testing

The tests run against a real Postgres (`booking_test`), because the overlap guarantee is a Postgres feature. At the start of a session the schema is rebuilt by running the real migrations. Each test then runs inside a transaction that is rolled back afterwards; services' `commit()` calls become savepoints.

- `tests/integration/test_booking_concurrency.py` fires parallel bookings for the same slot on separate connections and asserts that exactly one succeeds. One variant disables the service pre-check, so only the DB constraint is being tested.
- `tests/integration/test_migrations.py` runs downgrade → upgrade and `alembic check`, which fails if the models and migrations have drifted.

## CI

`.github/workflows/ci.yml` runs on pushes to `main` and on pull requests:
**lint** (ruff, mypy) · **test** (Postgres service container, coverage gate) · **docker** (image build).

## License

MIT
