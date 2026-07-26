"""UUIDv7 generation (RFC 9562 §5.7).

Auto-increment primary keys leak tenant volume: a competitor who books one
appointment learns how many the platform has taken. UUIDs remove that channel,
but random v4 keys scatter B-tree inserts across the whole index. v7 keeps the
opacity and restores locality by prefixing 48 bits of Unix milliseconds, so
inserts stay near the right edge of the index and time-ordered scans are cheap.

PostgreSQL grew a native ``uuidv7()`` in 18; we target 16, so the value is
generated client-side.

Layout::

    0                   1                   2                   3
    |unix_ts_ms (48 bits)           |ver|rand_a |var|rand_b (62 bits)   |
"""

from __future__ import annotations

import secrets
import time
from typing import Final
from uuid import UUID

_UNIX_TS_MS_BITS: Final = 48
_VERSION: Final = 0x7
_VARIANT: Final = 0b10
_MAX_UNIX_TS_MS: Final = (1 << _UNIX_TS_MS_BITS) - 1


def uuid7() -> UUID:
    """Return a time-ordered UUIDv7.

    Values generated within the same millisecond are ordered arbitrarily
    relative to each other — RFC 9562 permits this, and nothing in the schema
    depends on intra-millisecond ordering.
    """
    unix_ts_ms = time.time_ns() // 1_000_000
    if unix_ts_ms > _MAX_UNIX_TS_MS:  # pragma: no cover - year 10889
        msg = "Timestamp does not fit in 48 bits"
        raise ValueError(msg)

    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)

    value = (unix_ts_ms << 80) | (_VERSION << 76) | (rand_a << 64) | (_VARIANT << 62) | rand_b
    return UUID(int=value)


def uuid7_timestamp_ms(value: UUID) -> int:
    """Extract the embedded millisecond timestamp from a v7 UUID."""
    if value.version != 7:  # noqa: PLR2004 - the UUID version, not a magic number
        msg = f"Expected a UUIDv7, got version {value.version}"
        raise ValueError(msg)
    return value.int >> 80
