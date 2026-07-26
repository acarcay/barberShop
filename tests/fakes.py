"""Test doubles for the ports the auth stack depends on.

Both fakes implement the real ``Protocol`` structurally, so nothing here imports
:mod:`app.integrations.protocols` — which is the point of declaring those ports
as protocols in the first place.

:class:`FakeCache` is deliberately *not* a live Redis. Two reasons, and both bite
in practice: the rate-limit windows are minutes long, so a shared instance would
carry state between runs and fail whenever the suite ran twice inside a window;
and expiry has to be steppable, because a test for "the code expires after five
minutes" cannot take five minutes.
"""

from __future__ import annotations

from dataclasses import dataclass, field


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        """Return the current time, in the shape ``time.time`` has."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move time forward."""
        self.now += seconds


@dataclass
class FakeCache:
    """In-memory :class:`CachePort` with real expiry and atomicity semantics.

    ``increment`` and ``add_if_absent`` are genuinely single-threaded here rather
    than genuinely atomic, which is all a fake can offer — a test proving the
    *race* is safe would have to run against real Redis. What these do preserve is
    the contract the callers rely on: the TTL on a counter is set once at
    creation, and exactly one ``add_if_absent`` on a given key returns True.
    """

    clock: FakeClock = field(default_factory=FakeClock)
    entries: dict[str, tuple[bytes, float | None]] = field(default_factory=dict)

    async def ping(self) -> None:
        """Always reachable."""
        return

    async def get(self, key: str) -> bytes | None:
        """Return the value, honouring expiry."""
        entry = self.entries.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and expires_at <= self.clock():
            del self.entries[key]
            return None
        return value

    async def set(self, key: str, value: bytes, *, ttl_seconds: int | None = None) -> None:
        """Store a value, replacing any existing one and its expiry."""
        expiry = self.clock() + ttl_seconds if ttl_seconds is not None else None
        self.entries[key] = (value, expiry)

    async def delete(self, key: str) -> None:
        """Remove a key."""
        self.entries.pop(key, None)

    async def increment(self, key: str, *, ttl_seconds: int) -> int:
        """Add one, setting the expiry only when the key is created."""
        current = await self.get(key)
        if current is None:
            await self.set(key, b"1", ttl_seconds=ttl_seconds)
            return 1
        # Existing expiry is preserved: the window is anchored to the first hit,
        # which is the behaviour the real adapter's `EXPIRE ... NX` gives.
        _, expires_at = self.entries[key]
        count = int(current) + 1
        self.entries[key] = (str(count).encode(), expires_at)
        return count

    async def add_if_absent(self, key: str, value: bytes, *, ttl_seconds: int) -> bool:
        """Store only if absent; report whether this call was the one that stored."""
        if await self.get(key) is not None:
            return False
        await self.set(key, value, ttl_seconds=ttl_seconds)
        return True

    async def close(self) -> None:
        """Nothing to release."""
        return


@dataclass
class RecordingNotificationSender:
    """Captures messages instead of sending them, and digs out the secret.

    Reading the code back out of the message is how these tests complete the
    sign-in flow — the same thing a developer does with ``make logs`` locally, and
    the reason the logging sender exists at all.
    """

    sent: list[tuple[str, str, str]] = field(default_factory=list)
    """``(channel, recipient, body)`` for every message."""

    async def send(
        self,
        *,
        channel: str,
        recipient: str,
        body: str,
        subject: str | None = None,
    ) -> str | None:
        """Record the message and return a stand-in provider id."""
        self.sent.append((channel, recipient, body))
        return "fake-provider-id"

    @property
    def last_code(self) -> str:
        """The digits from the most recent message."""
        return "".join(character for character in self.sent[-1][2] if character.isdigit())

    @property
    def last_reset_token(self) -> str:
        """The ``?token=`` value from the most recent reset email."""
        body = self.sent[-1][2]
        _, _, remainder = body.partition("token=")
        return remainder.split()[0]

    def to(self, recipient: str) -> list[tuple[str, str, str]]:
        """Every message sent to one address."""
        return [message for message in self.sent if message[1] == recipient]
