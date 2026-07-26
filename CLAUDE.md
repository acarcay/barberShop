# CLAUDE.md

Guidance for working in this repository.

## What this is

A multi-tenant SaaS backend: barbershops and salons sign up as tenants and take
online appointments.

**Present:** the application skeleton (config, logging, errors, health,
workers), the full data model across three migrations, tenant isolation
enforced at two layers, and seed data.

**Absent:** the business endpoints. `app/api/v1/` carries authentication and
nothing else; there is no availability engine, no booking flow, no calendar.

Everything below describes the frame new domain code fits into. It is worth
reading the *why* notes rather than skimming the rules — several of them
encode a failure that was found the hard way.

## Stack

| Concern         | Choice                                             |
| --------------- | -------------------------------------------------- |
| Runtime         | Python 3.12, fully async                            |
| Web             | FastAPI + uvicorn                                   |
| ORM             | SQLAlchemy 2.0 async, `Mapped[...]` declarative      |
| Driver          | asyncpg                                             |
| Migrations      | Alembic (async `env.py`)                            |
| Config          | Pydantic v2 + pydantic-settings                     |
| Data stores     | PostgreSQL 16, Redis 7                              |
| Jobs            | arq (Redis-backed)                                  |
| Tests           | pytest, pytest-asyncio, httpx `AsyncClient`         |
| Lint / format   | ruff                                                |
| Types           | mypy `strict`                                       |
| Dependencies    | **uv** (do not add Poetry/pip-tools/requirements.txt) |

## Layering

```
app/
  api/v1/        HTTP wiring: routing, status codes, serialisation
  core/          settings, database, logging, errors, security, DI
  models/        SQLAlchemy ORM models
  schemas/       Pydantic request/response models
  services/      business logic, framework-agnostic
  repositories/  data access — the only layer that touches AsyncSession
  integrations/  external systems behind Protocol interfaces
  workers/       background jobs
```

Dependencies point inward: `api → services → repositories → models`.

Hard rules, enforced by `tests/test_architecture.py`:

1. **Routers never import repositories.** They call services. Repository
   construction happens in `app/core/dependencies.py`, the composition root.
2. **Services never import FastAPI or Starlette.** A service takes plain
   arguments and returns dataclasses; it raises `AppError` subclasses, not
   `HTTPException`. The same service must be callable from a worker.
3. **Repositories are a leaf.** No imports of services, routers or FastAPI.
4. **Models depend on nothing outward.**
5. **Integrations implement ports** declared in `app/integrations/protocols.py`
   and never reach back into services.
6. **No synchronous I/O.** `requests`, `psycopg2` and friends are banned; use
   `httpx.AsyncClient` and asyncpg.

Adding a feature usually means touching, in order: `models/` → `schemas/` →
`repositories/` → `services/` → `api/v1/` → a migration → tests.

## Data model

Shared database, shared schema, discriminated by `business_id`.

```
businesses ──┬─ business_members ─┬─ working_hours
             │        │           ├─ time_off
             │        │           └─ staff_services ─┐
             ├─ services ──────────────────────────── ┘
             ├─ customers ─┬─ consents
             │             └─ appointments ─ notification_log
             └─ (everything above carries business_id)

users ─ (global: one identity, many businesses)
```

**Global vs tenant-scoped.** `users` and `businesses` carry no `business_id`
and have no RLS policy. `users` is global because one phone number is one
person, who may be staff at one salon and a customer at another. `businesses`
is the tenant *itself*, and must be resolvable by slug on the public booking
page before any tenant context exists. Everything else is tenant-scoped, listed
in `TENANT_SCOPED_MODELS`, and protected.

**Rules for new tables.** A tenant-scoped model inherits `TenantMixin`, is
added to `TENANT_SCOPED_MODELS`, gets an RLS policy in its migration, and is
reached through `TenantRepository`. `tests/test_row_level_security.py` fails if
you skip the policy.

**Keys.** UUIDv7, generated client-side by `app.core.ids.uuid7` (PostgreSQL 16
has no `uuidv7()`). Never auto-increment: sequential ids leak tenant volume to
anyone who books twice. v7 keeps ids opaque while staying time-ordered, so
inserts land at the right edge of the index instead of scattering.

**Time.** Every timestamp is `TIMESTAMPTZ` in UTC. The one exception is
`working_hours.start_time` / `end_time`, which are naive `TIME` interpreted in
`businesses.timezone`: a shop that opens at 09:00 opens at 09:00 across a
daylight-saving change, which a stored UTC offset would silently break. Convert
at the edges, using the business timezone, never the server's.

**Money.** Integer minor units (kuruş) plus a currency code. No floats.

*Known limitation:* the appointment price snapshot carries no currency column,
so it inherits whatever `services.currency` said. Acceptable while the product
is TRY-only; revisit before selling in a second currency, because historic
prices would otherwise be reinterpreted at the new one.

**Snapshots.** `appointments` copies `service_name`, `duration_minutes`,
`price_minor_units` and both buffer columns at booking time, via
`Appointment.snapshot_of(service)`. Repricing or retiming a service must not
rewrite what past customers were quoted, nor move the window their booking
blocked.

### Double-booking is a database guarantee

```sql
EXCLUDE USING gist (member_id WITH =, blocked_range WITH &&)
    WHERE (status IN ('pending', 'confirmed'))
```

Two concurrent requests can both read an empty slot and both decide it is free;
no application-level check can fix that without locking. Application code
should still check availability first — to return a friendly 409 — but treat
`IntegrityError` naming `excl_appointments_member_no_overlap` as the real
answer and map it to `ConflictError`. The `WHERE` clause is mirrored by
`AppointmentStatus.blocks_the_calendar`; change one and change the other.

**The constraint is on `blocked_range`, not on `(starts_at, ends_at)`.**
`blocked_range` is a STORED generated column that widens the booking by the
appointment's own buffer columns:

```sql
tstzrange(
    timezone('UTC', timezone('UTC', starts_at) - make_interval(mins => buffer_before_minutes)),
    timezone('UTC', timezone('UTC', ends_at)   + make_interval(mins => buffer_after_minutes))
)
```

Two things about that expression are non-obvious and load-bearing:

- **Why UTC round-trip.** A generated column must be immutable, and
  `timestamptz - interval` is only STABLE — interval arithmetic on an absolute
  instant depends on the session TimeZone. `timezone(text, ...)` is immutable
  in both directions, so the arithmetic happens on UTC wall-clock time. UTC has
  no DST and the intervals are minutes, so the instants are identical.
- **Why buffers are snapshotted.** Reading them live from `services` would let
  an owner editing their buffer settings retroactively move the blocked window
  of every past booking, and with it whether those bookings were ever in
  conflict. Build appointments with `Appointment.snapshot_of(service)` rather
  than assigning the columns by hand.

`tstzrange` stays half-open, so with zero buffers a 10:00 booking may still
follow a 09:00–10:00 one. Note also that an inverted `ends_at < starts_at` is
now rejected by `tstzrange` (a `DataError`) before the `ends_after_starts`
check constraint is reached.

### Every tenant-to-tenant reference is a composite foreign key

`business_id` is what RLS trusts. A denormalised column that security depends
on cannot be left unverified, so **every** foreign key from one tenant-scoped
row to another pairs the parent id with `business_id`:

```
appointments      (member_id,      business_id) → business_members(id, business_id)
                  (service_id,     business_id) → services(id, business_id)
                  (customer_id,    business_id) → customers(id, business_id)
staff_services    (member_id,      business_id) → business_members(id, business_id)
                  (service_id,     business_id) → services(id, business_id)
working_hours     (member_id,      business_id) → business_members(id, business_id)
time_off          (member_id,      business_id) → business_members(id, business_id)
consents          (customer_id,    business_id) → customers(id, business_id)
notification_log  (appointment_id, business_id) → appointments(id, business_id)
```

Without these, a booking could be filed under business A while its member,
service and customer belonged to B, and the policy would serve it to A doing
exactly what it was told. FKs to `users` and `businesses` stay single-column —
those tables are global and have no tenant to disagree with.

**Adding a tenant-scoped table:** give the parent `UNIQUE (id, business_id)`
(redundant against the primary key, but PostgreSQL requires a unique constraint
on exactly the referenced columns), and make the child's key composite. Three
traps worth knowing:

- **Nullable keys.** `time_off.member_id` and `notification_log.appointment_id`
  are nullable. PostgreSQL's default MATCH SIMPLE skips the check entirely when
  any key column is NULL, which is what makes business-wide closures work.
- **`ON DELETE SET NULL` must name its column.** The bare form nulls *every*
  column of the key, including the NOT NULL `business_id`, and the delete fails
  outright. `SET NULL (appointment_id)` (PostgreSQL 15+) clears only the
  reference, so the delivery record outlives its appointment.
- **Relationship overlaps.** `business_id` becomes a shared write target for
  several relationships, so SQLAlchemy warns about an apparent double-write.
  Apply `overlaps=TENANT_FK_OVERLAPS` from `app/models/base.py`. It is
  suppressing a heuristic that now has a hard constraint behind it: an
  inconsistent `business_id` is rejected by the database.

### Row Level Security

Every tenant-scoped table has `tenant_isolation`, keyed on the
`app.current_business_id` session variable, set only by `app.core.tenancy`. It
is scoped to the *transaction* (`set_config(..., true)`) so a pooled connection
cannot leak one tenant's context into the next request. An unset variable
matches nothing, so a missing context fails closed.

**RLS is the second layer, not the first.** The application filter in
`TenantRepository` is the primary control; RLS catches the case where somebody
bypasses it.

`set_config(..., is_local => true)` is the `SET LOCAL` equivalent: the binding
ends with the transaction. That is not cosmetic — a session-scoped `SET` would
ride the pooled connection into whichever request borrowed it next.
`Database.session()` therefore opens its transaction explicitly rather than
relying on autobegin, so there is always a scope for the binding to be local
to. `tests/test_tenant_context_pooling.py` pins this with a single-connection
pool, and includes a deliberately leaking control so the test cannot pass for
the wrong reason.

Use `Database.tenant_session(business_id)` in workers — one transaction, one
tenant. `nested_tenant_context` exists only for switching tenants *within* one
transaction, which should be rare and explicit.

**In HTTP handlers, take `TenantSessionDep`, not `SessionDep`.** The plain
session has no tenant bound, and an unset `app.current_business_id` matches no
rows — so a handler that forgets it reads an *empty* database rather than
somebody else's. Fail-closed, but it will look like a bug rather than a breach,
which is why the binding is a dependency you take rather than a call you
remember. `SessionDep` is for the endpoints that genuinely have no tenant:
health probes, and resolving a business by slug on the public booking page.

The tenant comes from `get_current_business_id`, which reads
`request.state.business_id`. That is the seam authentication fills in; until it
does, the dependency raises 401 rather than binding nothing. Tenant identity
must never come from a path, query or body parameter — a caller could simply
name another business.

### Two database roles

PostgreSQL exempts superusers and table owners from every policy, so an
application connected as the owner has RLS defined but permanently inert. The
credentials are therefore split:

| Setting | Used by | Role |
| --- | --- | --- |
| `DATABASE_URL` | API, worker | `berber_app` — owns nothing, not a superuser |
| `MIGRATION_DATABASE_URL` | Alembic, `make seed` | `berber` — the owner |

`berber_app` gets LOGIN and its password from the second migration, sourced
from `DATABASE_URL` so there is one place to change it. Rotating it afterwards
is `ALTER ROLE berber_app PASSWORD ...` — an ops task, not a migration; a
credential written into revision history is one nobody can change without a
schema change. The role deliberately has **no** access to `alembic_version`.

`assert_least_privilege` runs in the API lifespan and in worker start-up, and
**refuses to boot** if the role is a superuser or owns a tenant-scoped table.
Both processes exit non-zero, so a misconfigured deployment fails at rollout
instead of running silently unprotected.

Seeding uses the owner connection: creating a business is tenant onboarding,
which by definition happens before any tenant context exists, and the purge
step spans businesses. Neither is expressible through the application role.

`test_a_superuser_bypasses_rls` is kept as documentation of the underlying
PostgreSQL behaviour; `tests/test_application_role.py` proves isolation on the
credentials the application actually opens.

## Authentication and authorization

Two ways in, one session model — and **the session is an identity, not a
tenant**.

| Actor | Credential | Endpoint |
| --- | --- | --- |
| Staff/owner | email + password (Argon2id) | `POST /api/v1/auth/staff/sign-in` |
| Customer | phone + SMS one-time code | `POST /api/v1/auth/otp/request` then `/otp/verify` |

Neither flow names a business. A user may be the owner of business A and a
customer of business B, so "who are you" and "which salon are you acting for"
are answered separately: the token answers the first, the **path** answers the
second, on every request.

### What the token carries

The access token (HS256 JWT, 15 min) carries the user id, a token id, and the
`is_platform_admin` flag — nothing else. No business, no role.
`tests/test_security.py::test_the_token_carries_no_business_or_role` pins the
claim set; a `tid` or `role` claim reappearing means someone reintroduced
business-scoped sessions without updating the authorisation layer.

### Sessions (Redis, not PostgreSQL)

Refresh tokens (30 days) live in Redis as *families*: the token issued at
sign-in plus every rotation since, exactly one live at a time. Only SHA-256
hashes are stored; the 30-day TTL is the whole storage policy. See
`app/services/sessions.py` for why, and what the trade costs.

**Rotation with reuse detection.** Rotation spends the presented token via an
atomic `SET NX` *spend marker* — exactly one caller wins, including two
concurrent requests. Presenting a spent token means the secret leaked, so the
whole family is revoked and both holders sign in again. The spend marker
outlives the token it retires, so a replay days later is still detected. No
database commit gymnastics are needed: session state lives outside the request
transaction, so revocation survives the 401 that follows.

### Per-business authorisation

The chain, in `app/core/dependencies.py`, in order:

```
current_user → current_business → business_actor → require_business_role(...)
   (token)      (path slug/id,      (bind RLS, then
                 404 if inactive)    resolve role)
```

`business_actor` binds `app.current_business_id` from the path and then reads
the caller's role from `business_members` — the binding only scopes the
transaction; the membership row is the permission. Roles
(`platform_admin > owner > manager > staff > customer`) resolve per business:
`platform_admin` from `users.is_platform_admin`, staff roles from a membership
row, `customer` as the floor (the booking page is public). A demotion takes
effect on the *next request*, not the next sign-in.

**403 versus 404.** Outside a business — no membership — every refusal is a
404 byte-identical to "no such business", so a staff member of A cannot confirm
what exists at B. Inside it, an under-privileged member gets an honest 403. The
line is membership, not role rank.

`require_business_role("owner", "manager")` names roles exactly (a rank
threshold would let staff through customer-only routes);
`require_self_or_role(...)` admits a member acting on their own
`{member_id}` row or anyone holding a named role — the "staff edit their own
schedule" rule. `OwnerDep`, `ManagerDep`, `StaffDep`, `CustomerDep`,
`SelfOrManagerDep` are the prebuilt aliases.

### Onboarding, reset, rate limits

- `POST /auth/register-business` creates user + business + owner membership in
  one transaction, with Turkish-aware slug generation (`app/services/slugs.py`)
  and collision handling that treats the unique constraint, not the pre-check,
  as the authority.
- Password reset: emailed single-use token, 1-hour TTL, hashed at rest,
  atomically consumed, all sessions revoked on use. 202 whether or not the
  address exists.
- Rate limits: per-IP across the whole auth router (a router-level dependency,
  so new endpoints are covered by default), 5 password attempts per address per
  15 min (cleared on success), 3 OTP sends per phone per 15 min, 5 verify
  attempts per code. Identifiers are hashed into limiter keys, never stored.

### One-time codes

Codes live in Redis, not PostgreSQL: short-lived by nature and a TTL is the
entire storage policy. Only a hash is stored, comparison is constant-time, and
the expiry deadline is stored *inside* the payload so a wrong guess cannot
extend the code's life. A resend replaces the previous code rather than adding
a second live one. `otp/request` answers 202 whether or not the number is
known.

**No SMS or email provider is wired up.** `build_notification_sender` returns a
logging sender in local and test environments and a *failing* one everywhere
else: an outage is recoverable, a log full of live one-time codes is not.

## Running things

```bash
cp .env.example .env
make up          # db, redis, migrations, then api (:8000) and worker
make seed        # demo business, 2 staff, 5 services, 10 appointments
make down        # stop; make clean also drops the volumes
make logs        # tail the api container
```

`make up` passes `--renew-anon-volumes`, and that flag is load-bearing: the
container's `/app/.venv` is an anonymous volume (it exists to stop the host's
`.venv` shadowing the image's), and anonymous volumes outlive `--build`. Plain
`docker compose up --build` after adding a dependency therefore starts the new
image with the *old* site-packages, and the api crash-loops on `ImportError`
while the image is perfectly correct.

Docs are at `/docs` in every environment except production.

After `make seed`, the demo owner signs in with:

```bash
curl -X POST localhost:8000/api/v1/auth/staff/sign-in -H 'Content-Type: application/json' \
  -d '{"email":"emre@demo-berber.example","password":"demo-password-1234"}'
```

For a customer code, call `/auth/otp/request` and read the code out of
`make logs` — locally the notification sender writes to the log instead of
sending. The seed also creates a platform admin, `admin@berber.example`, with
the same password and no membership anywhere.

## Tests

```bash
make test                      # whole suite
uv run pytest tests/test_health.py -k readiness
uv run pytest -m integration   # only the tests that need postgres
```

- `asyncio_mode = "auto"`, so `async def test_*` needs no decorator.
- Unit tests use fakes and touch nothing external. Tests that need a real
  database are marked `integration` and **skip themselves** when nothing is
  listening — run `make up` first to actually exercise them.
- Database fixtures: `session` runs inside a transaction that is always rolled
  back, so tests never leave rows behind and never need cleanup. `tenant` and
  `other_tenant` give two populated businesses; build rows with
  `tests/factories.py` rather than by hand.
- `session` connects as the **owner**, because fixtures build data across
  several tenants and the application role cannot — that is the point of it.
  Use the `app_database` fixture to exercise the real application credentials;
  it has to commit, so those tests clean up after themselves.
- Use the `client` fixture normally; use `tolerant_client` when asserting on a
  500, because Starlette re-raises unhandled exceptions after responding.
- New layering rules belong in `tests/test_architecture.py`.

Where each guarantee is pinned, so a change that breaks one fails loudly:

| File | Proves |
| --- | --- |
| `test_exclusion_constraint.py` | double-booking is impossible, buffers included |
| `test_composite_foreign_keys.py` | no row's tenant can disagree with its parent's |
| `test_row_level_security.py` | policies isolate, and fail closed when unbound |
| `test_application_role.py` | isolation holds on the real application credentials |
| `test_tenant_context_pooling.py` | the tenant binding cannot outlive its transaction |
| `test_tenant_dependency.py` | requests bind their own tenant and nobody else's |
| `test_architecture.py` | the layering rules above |

Two of these carry a deliberate **control test** — a case asserting the *wrong*
behaviour still happens elsewhere, proving the check can actually detect a
failure rather than passing vacuously. Keep them: without the control, a green
test may mean nothing.

## Migrations

```bash
make revision m="add tenants and services"   # autogenerate
make migrate                                 # upgrade head
make downgrade                               # back one revision
```

Migrations run as the **owning** role, from `MIGRATION_DATABASE_URL` — never
`DATABASE_URL`. `migrations/env.py` enforces that by construction.

`migrations/env.py` reads the DSN from `Settings` — never put a URL in
`alembic.ini`. Autogenerate targets `app.models.Base.metadata`, so **every new
model module must be imported in `app/models/__init__.py`** or it will be
silently skipped. Always read the generated file before committing it;
autogenerate misses table renames, enum changes and data migrations — and it
does not emit `CREATE EXTENSION`, RLS statements or role grants at all. Those
are hand-written; see the initial migration for the shape to copy.

Three revisions so far, and what each is worth reading for:

| Revision | Contains |
| --- | --- |
| `a9d792a25493` | the whole schema, `btree_gist`, RLS policies, the `berber_app` role |
| `3a492231766b` | `blocked_range` + buffer snapshot, first composite FKs, role LOGIN |
| `926abdfbf05c` | composite FKs on every remaining tenant table |

`alembic check` emits `Computed default on appointments.blocked_range cannot be
modified`. That is Alembic saying it cannot diff a generated expression, not
drift — a clean run still ends in *No new upgrade operations detected*. If you
change `BLOCKED_RANGE_EXPRESSION`, autogenerate will **not** notice; write the
`ALTER TABLE` yourself.

## Conventions

**Typing.** mypy `strict` over `app/` and `tests/`. Every function, including
tests and `__init__`, is fully annotated. No bare `Any` in signatures unless a
validator genuinely receives arbitrary input. Prefer `Self` and PEP 604 unions.

**Errors.** Raise `AppError` subclasses (`NotFoundError`, `ConflictError`,
`ForbiddenError`, …) from services. `app/core/error_handlers.py` maps them onto
RFC 9457 `application/problem+json`. Never let an internal message reach a
client: unhandled exceptions become an opaque 500 whose `request_id` matches the
log line with the traceback.

**Logging.** `get_logger(__name__)`; log event names, not sentences
(`"booking.created"`, not `"Created a booking!"`). Pass data via
`extra={...}` — it becomes a top-level JSON field. The request id is attached
automatically by the middleware; never thread it through call signatures.

**Transactions.** The unit of work is the request. `get_db` commits when the
handler returns and rolls back when it raises. Repositories `flush()` but never
`commit()`, so one request can span several repositories atomically. The single
exception is refresh-token replay revocation, which must survive the 401 that
follows it; it is named and explained in `RefreshTokenRepository.commit`.

**Tenant scoping.** Three things, in order of who enforces them:

1. Handlers take `TenantSessionDep`, so the transaction is bound and RLS is
   live.
2. Repositories subclass `TenantRepository` and build on `self.select()`, which
   already carries the `business_id` predicate. Never `session.get()` on a
   tenant table — identity-map lookups skip the WHERE clause and will hand back
   another business's row.
3. The database has the last word: composite foreign keys and RLS policies.

Tenant identity comes from the authenticated principal, never from a path,
query or body parameter. A missing filter is a data leak, so it belongs in the
repository, not in the router.

**Relationships** are declared `lazy="raise"`. An implicit lazy load in async
code raises `MissingGreenlet` at runtime; this turns it into a loud, immediate
error and forces an explicit `selectinload`.

**Settings.** Add fields to `Settings` with a working local default; if a
default would be unsafe when deployed, reject it in `_reject_unsafe_defaults`.
Read settings through the `SettingsDep` alias, not by importing the singleton
into business code.

**Async.** No blocking calls in a coroutine — no `time.sleep`, no `requests`, no
sync file I/O on a hot path. CPU-bound work goes to a worker job.

## Known gaps

Deliberately open, not forgotten. Kept here so nobody has to rediscover them by
reading the schema.

**Authentication is in, these are not**

- No SMS or email provider: OTP sign-in and password reset only work where the
  logging sender is allowed (local and test).
- No email verification and no staff invitation flow: `register-business`
  creates the owner, but adding further staff members still means writing a
  `business_members` row by hand — see `scripts/seed.py`.
- Sessions live in Redis with no queryable history: no "your devices" screen,
  and a Redis flush signs everybody out. Accepted; see
  `app/services/sessions.py`.
- `berber_app` holds `SELECT, INSERT, UPDATE, DELETE` on `users` and
  `businesses`, which carry no RLS. `DELETE` in particular is wider than any
  endpoint needs; tighten the grant once access patterns settle.

**Business rules with no enforcement anywhere**

- Nothing stops overlapping `working_hours` rows for one member on one weekday.
  A GiST exclusion constraint over `(member_id, weekday, timerange)` would do
  it, mirroring the appointments pattern.
- Nothing checks that a booking falls inside working hours or outside
  `time_off`. That belongs in an availability service, which does not exist.
- Nothing checks that the member actually performs the service booked, even
  though `staff_services` records exactly that.
- `IntegrityError` naming `excl_appointments_member_no_overlap` is not yet
  mapped to `ConflictError`, so a genuine double-booking currently surfaces as
  an opaque 500. The mapping is described under *Double-booking* above; it
  needs a service to live in.

**Accepted trade-offs**

- The appointment price snapshot carries no currency (see *Money*).
- The application role password is written by a migration from `DATABASE_URL`,
  so that migration is environment-dependent. Rotation is an ops task.
- Most integration tests run on the owner connection and therefore do not
  exercise RLS; `test_application_role.py` covers the real credentials.

## Style

- ruff formats and lints; run `make format` before committing and `make lint` to
  check what CI checks.
- 100-column lines, double quotes, absolute imports only (relative imports are
  banned by ruff).
- Docstrings explain *why*; the types already say *what*.
