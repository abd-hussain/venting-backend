# Venting Backend

FastAPI backend for the **Venting** mobile app — a two-sided product where:

- **Ventors** seek emotional support (home, discovery, sessions, mood journey, rewards, invites)
- **Listeners** offer paid listening sessions (onboarding, availability, dashboard, earnings, training)

This API is the contract the Flutter app will call once mocks are replaced. Today the mobile client has a Dio stack and `MainAPIException` parsing, but **0 live HTTP endpoints** wired to screens — this repo implements that contract.

---

## Specs (source of truth)

Keep these open while implementing. Do not invent paths, fields, or tables that contradict them.

| Document | What it defines | Use it when… |
|----------|-----------------|--------------|
| [**docs/api-endpoints.md**](docs/api-endpoints.md) | **73** HTTP endpoints, auth mode, request/response shapes, envelopes, efficiency rules | Adding or changing any route, schema, or status code |
| [**docs/database-schema.md**](docs/database-schema.md) | **43** PostgreSQL tables, enums, indexes, ER relationships, API↔table map | Adding models, migrations, queries, or money/ledger logic |

### How we use them day to day

1. Pick an endpoint from the **master checklist** in `api-endpoints.md` (e.g. `#2 POST /v1/auth/login`).
2. Find the matching **tables** in the API↔tables map at the bottom of `database-schema.md`.
3. Implement in a domain package under `app/api/v1/<domain>/` (`router` → `service` → `models`/`db`).
4. Return the **standard success envelope** or raise **`MainAPIException`**-shaped errors (both docs + mobile client expect this).
5. Prefer aggregates, `PATCH` partial updates, pagination, and idempotent writes as listed in the API efficiency guidelines.

If mobile UI and these docs disagree, **update the docs first**, then the backend — the Flutter app was designed against this contract.

---

## Stack

| Layer | Choice |
|-------|--------|
| API | FastAPI + Uvicorn |
| Language | Python 3.11+ (local venv may be newer) |
| Database | PostgreSQL 15+ (per schema doc) |
| Auth | Bearer access token + refresh tokens |
| Deploy | `Procfile` → `uvicorn app.main:app` |

---

## Quick start

```bash
cd venting_backend
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install "fastapi[all]"        # quote extras on zsh

uvicorn app.main:app --reload
```

- API docs (Swagger): http://127.0.0.1:8000/docs  
- Health probe: `GET /`  
- Versioned API prefix: `/v1`  
- Demo error shape: `GET /demo/error`

---

## Response contract

Matches Flutter `MainAPIException` / recommended success envelope in the API spec.

**Success**

```json
{ "status": "success", "data": { } }
```

**Error**

```json
{
  "status": "failed",
  "error": {
    "type": "auth",
    "code": 100,
    "message": "Invalid credentials",
    "localized_message": { "en": "...", "ar": "..." }
  }
}
```

In code:

```python
from app.core.responses import success_response
from app.core.errors import invalid_credentials

return success_response({"access_token": "..."})
raise invalid_credentials()
```

Shared conventions from the API spec:

- `Content-Type: application/json; charset=UTF-8`
- Auth: `Authorization: Bearer {accessToken}`
- Dates: ISO-8601 UTC
- Money: USD `number`, 2 decimal places (DB: `NUMERIC(12,2)`)
- IDs: strings in JSON (DB: UUID PKs)

---

## Project layout

```
venting_backend/
├── app/
│   ├── main.py                 # create_app() — wiring only
│   ├── api/
│   │   ├── deps.py             # shared Depends (auth, db, settings)
│   │   └── v1/
│   │       ├── router.py       # mounts domain routers under /v1
│   │       ├── health.py
│   │       └── auth/           # template domain package
│   │           ├── router.py   # HTTP only
│   │           ├── schemas.py  # request/response models
│   │           └── service.py  # business logic
│   ├── core/                   # config, envelopes, MainAPIException, handlers
│   ├── schemas/envelope.py     # shared success/error models only
│   ├── db/                     # Base, engine, SessionLocal, get_db
│   ├── models/                 # SQLAlchemy ORM — one module per schema doc §
│   └── services/               # shared infra (email, storage, …)
├── alembic/                    # migrations (versions/)
├── alembic.ini
│   ├── api-endpoints.md        # ← HTTP contract (73 endpoints)
│   └── database-schema.md      # ← data model (43 tables)
├── static/
├── Procfile
└── README.md
```

Cursor rules in `.cursor/rules/` encode the same architecture and API conventions for agents.

---

## Domains (API ↔ code ↔ DB)

Implement one domain package at a time. Register each router in `app/api/v1/router.py`.

| Domain | API sections (endpoints) | Primary tables (schema doc) | Suggested package |
|--------|--------------------------|-----------------------------|-------------------|
| Auth & account | 1–7 | `users`, `refresh_tokens` | `api/v1/auth/` |
| Ventors | 8–21, rewards/invites 63–67 | `ventor_profiles`, mood, favorites, settings | `api/v1/ventors/` |
| Listeners | 22–36, availability 37–39 | `listener_profiles`, identity, tags, settings | `api/v1/listeners/` |
| Sessions / discovery | 40–55 | `session_requests`, `sessions`, payments, ratings, reports | `api/v1/sessions/` |
| Earnings & payouts | 56–62 | wallets, ledger, `payout_methods`, `payouts` | `api/v1/earnings/` |
| Notifications | 68–70 | `notifications` | `api/v1/notifications/` |
| Training | 71–72 | `training_modules`, progress | `api/v1/training/` |
| Promo | 73 | `promo_codes`, `promo_redemptions` | `api/v1/promo/` |

Lookups (`languages`, `comfort_areas`, …) are seeded catalogs — see schema doc §3.

---

## Suggested implementation order

Aligned with mobile flows and foreign-key dependencies:

1. **Auth** — register / login / refresh / me (`users`, `refresh_tokens`)
2. **Profiles** — ventor + listener register & `me` (+ lookups seed)
3. **Availability & discovery** — slots + `GET /v1/listeners`
4. **Sessions** — request → accept/decline → join/end → pay
5. **Feedback & reports** — ratings, listener feedback, reports
6. **Earnings & payouts** — wallet ledger (append-only), payouts
7. **Rewards, invites, notifications, training, promo**

For each endpoint: **spec → tables → model → service → router → envelope**.

---

## Layering rules

| Layer | Responsibility |
|-------|----------------|
| `router.py` | Validate input, call service, `success_response` / raise `MainAPIException` |
| `service.py` | Business rules; no FastAPI `Request`/`Response` |
| `models/` | Persistence matching `database-schema.md` |
| `core/` | Cross-cutting only (config, errors, handlers) |

Do not put domain schemas in `app/schemas/` — only shared envelopes live there.

---

## Database & migrations

PostgreSQL schema is defined in [**docs/database-schema.md**](docs/database-schema.md). ORM models mirror that doc under `app/models/`.

### Where tables go

| Schema doc | Model file |
|------------|------------|
| § 1 Auth | `app/models/auth.py` |
| § 2 Profiles | `app/models/profiles.py` |
| § 3 Lookups | `app/models/lookups.py` |
| § 4–12 … | `availability.py`, `ventor_wellness.py`, `settings.py`, `sessions.py`, `earnings.py`, `rewards.py`, `notifications.py`, `training.py`, `promo.py` |

Shared enums → `app/models/enums.py`. Register new model modules in `app/models/__init__.py`.

### Local Postgres (Docker)

```bash
docker compose -f docker-compose-dev.yml up -d postgres
```

Default connection (see `docker-compose-dev.yml`):

```env
DATABASE_HOSTNAME=localhost
DATABASE_PORT=5432
DATABASE_USERNAME=postgres
DATABASE_PASSWORD=password123
DATABASE_NAME=ventingDB
```

Or set a single `DATABASE_URL=postgresql+psycopg://postgres:password123@localhost:5432/ventingDB`.

### Alembic commands

```bash
source venv/bin/activate
pip install -r requirements.txt   # includes alembic, SQLAlchemy, psycopg

alembic upgrade head              # apply migrations
alembic current                   # show revision
alembic history                   # list revisions

# after adding/changing models in app/models/
alembic revision --autogenerate -m "profiles: ventor and listener tables"
alembic upgrade head
```

**Workflow per domain:** read schema doc → add ORM classes → import in `models/__init__.py` → autogenerate migration → review → upgrade.

Initial migration `001_auth` creates `users` and `refresh_tokens`.

### Demo data

```bash
python -m scripts.seed_demo_data
```

Seeds lookup catalogs (languages, comfort areas, …) plus demo accounts:

| Email | Role | Password |
|-------|------|----------|
| `ventor@venting.app` | ventor | `Password123!` |
| `listener@venting.app` | listener (online) | `Password123!` |
| `listener2@venting.app` | listener | `Password123!` |

Safe to re-run (idempotent).

---

## Configuration

Settings live in `app/core/config.py` (`pydantic-settings`). Use a local `.env` (gitignored), for example:

```env
APP_ENV=development
DEBUG=true
API_V1_PREFIX=/v1
DATABASE_HOSTNAME=localhost
DATABASE_PORT=5432
DATABASE_USERNAME=postgres
DATABASE_PASSWORD=password123
DATABASE_NAME=ventingDB
# DATABASE_URL=postgresql+psycopg://postgres:password123@localhost:5432/ventingDB
```

---

### Booking deadlines

Apply migration `036_session_attendance` before starting the API. Each API
process with lifespan enabled scans up to 100 overdue scheduled bookings at
startup and every five seconds, independently of LiveKit room deletion. Unanswered
requests expire at the start. At the join cutoff a booking without any shared
time becomes `no_show`. See the two absence flags in the schema before using
this information for payments. A webhook outage can hide attendance. Delayed
signed events can correct the result. No payment changes are made here.
Failed transactions roll back and retry on the next pass. Watch for repeated
`Booking deadline scan failed` errors.

### LiveKit call cutoff

Configure
`LIVEKIT_URL` (the project's `wss://` URL), `LIVEKIT_API_KEY` and
`LIVEKIT_API_SECRET` and point the signed webhook at `/v1/webhooks/livekit`.
Keep at least one API process running with FastAPI lifespan enabled. Each process
checks for overdue rooms at startup and waits five seconds between scans.
No separate scheduler is needed.

The deadline is the scheduled start plus the booked minutes and 30 seconds.
Failed deletions remain pending for the next scan. Downtime delays disconnection.
Watch for repeated `Room deletion failed` or `Room deadline scan failed` warnings.
The worker does not award points or calculate talk time. If the finish webhook
never arrives and neither client ends the call, the session can still show as live.

To verify on dev, keep two test clients connected past the deadline with their
local timers disabled. Check that both disconnect, another join returns 409,
and the signed room finish event completes the session once.

---

## Related repos

| Repo | Role |
|------|------|
| `venting_mobile_app` | Flutter client; parses `MainAPIException`; screens still mostly mocked |
| `venting_backend` (this) | HTTP API + PostgreSQL |

Mobile API base URL: `String.fromEnvironment('BASE_URL')` pointing at this service.

---

## Status

| Area | State |
|------|--------|
| Project scaffold + response envelopes | Done |
| Domain routers beyond health / auth stub | In progress |
| DB models & migrations (43 tables) | Done — all tables from `docs/database-schema.md` applied |
| Endpoint coverage vs 73 | Track against master checklist in `docs/api-endpoints.md` |
