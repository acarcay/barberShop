"""UUIDv7 generation."""

from __future__ import annotations

import time
from uuid import UUID

import pytest

from app.core.ids import uuid7, uuid7_timestamp_ms

UUID_VERSION_7 = 7
RFC_VARIANT = "specified in RFC 4122"


def test_version_and_variant_are_correct() -> None:
    value = uuid7()

    assert value.version == UUID_VERSION_7
    assert value.variant == RFC_VARIANT


def test_values_are_unique() -> None:
    assert len({uuid7() for _ in range(10_000)}) == 10_000


def test_values_are_time_ordered() -> None:
    """The property that makes v7 worth the trouble: index locality."""
    first = uuid7()
    time.sleep(0.005)
    second = uuid7()

    assert first < second
    assert first.hex < second.hex  # ordering survives text representation


def test_the_embedded_timestamp_tracks_wall_clock() -> None:
    before = time.time_ns() // 1_000_000
    value = uuid7()
    after = time.time_ns() // 1_000_000

    assert before <= uuid7_timestamp_ms(value) <= after


def test_extracting_a_timestamp_from_a_non_v7_uuid_is_rejected() -> None:
    with pytest.raises(ValueError, match="Expected a UUIDv7"):
        uuid7_timestamp_ms(UUID(int=0))
