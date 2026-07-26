# berber

Multi-tenant appointment booking backend for barbershops and salons.

## Quick start

```bash
cp .env.example .env
make up
curl -s localhost:8000/health | jq
curl -s localhost:8000/health/ready | jq
```

Interactive docs: <http://localhost:8000/docs>

## Local development without Docker

```bash
uv sync
cp .env.example .env          # defines both database URLs
docker compose up -d db redis
uv run alembic upgrade head   # as the owner; also grants berber_app LOGIN
uv run uvicorn app.main:app --reload
```

The API connects as the unprivileged `berber_app` role and refuses to start if
given owner credentials — see the two-role model in [CLAUDE.md](CLAUDE.md).

## Common tasks

```bash
make help        # list every target
make test        # pytest
make lint        # ruff format --check, ruff check, mypy --strict
make format      # ruff format + safe autofixes
make migrate     # alembic upgrade head
make revision m="add tenants"
make worker      # arq background worker
```

Architecture, layering rules and coding conventions: see [CLAUDE.md](CLAUDE.md).
# barberShop
