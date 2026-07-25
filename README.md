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
docker compose up -d db redis
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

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
