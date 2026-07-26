"""Session lifecycle against a real PostgreSQL.

Skipped automatically when no database is reachable, so ``make test`` still
works on a laptop with the stack down; in CI the service container is present
and these run for real.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.core.database import Database
from app.repositories.health import HealthRepository

pytestmark = pytest.mark.integration


async def test_session_commits_on_success(database: Database) -> None:
    async with database.session() as session:
        result = await session.execute(text("SELECT 1"))
        assert result.scalar_one() == 1
        assert session.is_active

    assert not session.in_transaction()


async def test_session_rolls_back_and_closes_on_error(database: Database) -> None:
    async def failing_handler() -> None:
        async with database.session() as session:
            await session.execute(text("CREATE TEMP TABLE probe (id int)"))
            msg = "handler blew up"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="handler blew up"):
        await failing_handler()

    # A fresh session must not observe anything from the rolled-back one.
    async with database.session() as fresh:
        exists = await fresh.execute(text("SELECT to_regclass('pg_temp.probe')"))
        assert exists.scalar_one() is None


async def test_health_repository_pings(database: Database) -> None:
    async with database.session() as session:
        await HealthRepository(session).ping()
