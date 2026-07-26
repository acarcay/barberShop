"""One-time codes: rate limiting, attempt caps and expiry.

Unit-level, against the service and a fake cache, because every property here is
about *time* or *counting* — a five-minute expiry and a fifteen-minute window are
not things an HTTP test can wait out. The fake cache's clock is stepped instead.
"""

from __future__ import annotations

import pytest

from app.core.exceptions import RateLimitedError, UnauthorizedError
from app.services.otp import OtpPolicy, OtpService
from app.services.rate_limit import RateLimiter
from tests.fakes import FakeCache, RecordingNotificationSender

PHONE = "+905321112233"
OTHER_PHONE = "+905321112244"

POLICY = OtpPolicy(
    ttl_seconds=300,
    length=6,
    max_attempts=5,
    max_requests=3,
    request_window_seconds=900,
)


@pytest.fixture
def otp(cache: FakeCache, notifications: RecordingNotificationSender) -> OtpService:
    """A code service whose only real dependency is the steppable clock."""
    return OtpService(
        cache=cache,
        notifications=notifications,
        limiter=RateLimiter(cache),
        policy=POLICY,
    )


@pytest.fixture(autouse=True)
def _freeze_otp_clock(cache: FakeCache, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the service's own ``time.time`` at the fake clock.

    The service stores an absolute deadline *inside* the payload as well as relying
    on the cache TTL. Both have to move together, or a test that steps the clock
    would see the payload survive its own stated expiry.
    """
    monkeypatch.setattr("app.services.otp.time.time", cache.clock)


async def _request(otp: OtpService, phone: str = PHONE) -> None:
    await otp.request(phone_e164=phone, sender_name="Test Salon")


# --- sending ----------------------------------------------------------------
async def test_a_code_is_sent_and_is_the_configured_length(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    await _request(otp)

    assert len(notifications.sent) == 1
    channel, recipient, _ = notifications.sent[0]
    assert channel == "sms"
    assert recipient == PHONE
    assert len(notifications.last_code) == POLICY.length


async def test_only_a_hash_of_the_code_is_stored(
    otp: OtpService, notifications: RecordingNotificationSender, cache: FakeCache
) -> None:
    """A Redis dump must not be a list of live credentials."""
    await _request(otp)

    stored = b"".join(value for value, _ in cache.entries.values())
    assert notifications.last_code.encode() not in stored


async def test_a_correct_code_verifies(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    await _request(otp)

    await otp.verify(phone_e164=PHONE, code=notifications.last_code)


# --- request rate limiting --------------------------------------------------
async def test_three_codes_are_allowed_and_the_fourth_is_not(otp: OtpService) -> None:
    """Otherwise the endpoint is a free SMS cannon aimed at any number."""
    for _ in range(POLICY.max_requests):
        await _request(otp)

    with pytest.raises(RateLimitedError):
        await _request(otp)


async def test_the_limit_is_per_number(otp: OtpService) -> None:
    """One number being blocked must not block everyone else's sign-in."""
    for _ in range(POLICY.max_requests):
        await _request(otp, PHONE)

    await _request(otp, OTHER_PHONE)


async def test_the_window_reopens_once_it_has_passed(otp: OtpService, cache: FakeCache) -> None:
    for _ in range(POLICY.max_requests):
        await _request(otp)

    cache.clock.advance(POLICY.request_window_seconds + 1)

    await _request(otp)


async def test_hammering_the_endpoint_does_not_extend_the_window(
    otp: OtpService, cache: FakeCache
) -> None:
    """The window is anchored to the first request, not the most recent one.

    If a refused attempt pushed the deadline out, a caller retrying steadily would
    never be allowed through again.
    """
    for _ in range(POLICY.max_requests):
        await _request(otp)

    for _ in range(5):
        cache.clock.advance(100)
        with pytest.raises(RateLimitedError):
            await _request(otp)

    # 500s in, and the original 900s window is still the one that matters.
    cache.clock.advance(POLICY.request_window_seconds - 500 + 1)
    await _request(otp)


async def test_the_rate_limit_error_says_how_long_to_wait(otp: OtpService) -> None:
    for _ in range(POLICY.max_requests):
        await _request(otp)

    with pytest.raises(RateLimitedError) as raised:
        await _request(otp)

    assert raised.value.extra["retry_after_seconds"] == POLICY.request_window_seconds


# --- attempt cap ------------------------------------------------------------
async def test_a_wrong_code_is_refused(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    await _request(otp)

    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code="000000")


async def test_the_code_survives_a_wrong_guess(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    """A control for the cap test below: burning on the *first* wrong guess would
    make "burns after five" pass for the wrong reason."""
    await _request(otp)
    code = notifications.last_code

    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code="000000")

    await otp.verify(phone_e164=PHONE, code=code)


async def test_the_code_is_burned_after_the_attempt_cap(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    """Six digits is one in a million only while guessing is bounded."""
    await _request(otp)
    code = notifications.last_code

    for _ in range(POLICY.max_attempts):
        with pytest.raises(UnauthorizedError):
            await otp.verify(phone_e164=PHONE, code="000000")

    # Even the correct code no longer works.
    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code=code)


async def test_a_correct_code_is_consumed(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    await _request(otp)
    code = notifications.last_code

    await otp.verify(phone_e164=PHONE, code=code)

    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code=code)


# --- expiry -----------------------------------------------------------------
async def test_a_code_expires(
    otp: OtpService, notifications: RecordingNotificationSender, cache: FakeCache
) -> None:
    await _request(otp)
    code = notifications.last_code

    cache.clock.advance(POLICY.ttl_seconds + 1)

    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code=code)


async def test_a_wrong_guess_cannot_extend_a_codes_life(
    otp: OtpService, notifications: RecordingNotificationSender, cache: FakeCache
) -> None:
    """The deadline lives inside the payload, so rewriting it after a failed
    attempt carries the original expiry rather than restarting the TTL.

    Without that, guessing would buy an attacker more time to guess.
    """
    await _request(otp)
    code = notifications.last_code

    # Four wrong guesses, spread across most of the code's life.
    for _ in range(4):
        cache.clock.advance(POLICY.ttl_seconds // 5)
        with pytest.raises(UnauthorizedError):
            await otp.verify(phone_e164=PHONE, code="000000")

    cache.clock.advance(POLICY.ttl_seconds // 5 + 1)

    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code=code)


async def test_issuing_a_second_code_invalidates_the_first(
    otp: OtpService, notifications: RecordingNotificationSender
) -> None:
    """Only the newest code is live.

    Otherwise every resend widens the set of valid secrets, and the attempt cap
    starts applying per code rather than per number.
    """
    await _request(otp)
    first_code = notifications.last_code
    await _request(otp)
    second_code = notifications.last_code
    assert first_code != second_code

    with pytest.raises(UnauthorizedError):
        await otp.verify(phone_e164=PHONE, code=first_code)
