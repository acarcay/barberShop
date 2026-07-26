"""Database liveness probe."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class HealthRepository:
    """Issues the cheapest possible round-trip to PostgreSQL."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def ping(self) -> None:
        """Raise if the database is unreachable.

        A failed statement leaves the session in a state where the request's
        closing ``commit()`` would raise ``PendingRollbackError``, masking the
        real error, so the rollback happens here before the exception escapes.
        """
        try:
            await self.session.execute(text("SELECT 1"))
        except Exception:
            await self.session.rollback()
            raise
