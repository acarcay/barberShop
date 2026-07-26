"""Typed view over the arq job context.

arq hands each job a plain ``dict``. Rather than sprinkling ``ctx["db"]`` casts
through job bodies, resources are stashed once at start-up and read back
through these accessors.
"""

from __future__ import annotations

from typing import Any, cast

from app.core.database import Database
from app.integrations.protocols import CachePort

type JobContext = dict[Any, Any]

DATABASE_KEY = "database"
CACHE_KEY = "cache"


def get_database(ctx: JobContext) -> Database:
    """Return the shared :class:`Database` bound at worker start-up."""
    return cast(Database, ctx[DATABASE_KEY])


def get_cache(ctx: JobContext) -> CachePort:
    """Return the shared cache client bound at worker start-up."""
    return cast(CachePort, ctx[CACHE_KEY])
