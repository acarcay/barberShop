"""Notification adapters.

No provider is wired up yet, so the only working implementation logs. That is
fine in development and actively dangerous in a deployed environment: the body
of a one-time code message *is* the code, and the body of a reset email *is* a
password-reset capability. Logging either hands every operator with log access a
way into any account.

:func:`build_notification_sender` therefore refuses to hand out the logging
sender outside local and test environments. The alternative — falling back to it
quietly in staging — is how a log ends up being the most sensitive store in the
system.
"""

from __future__ import annotations

from app.core.config import Environment, Settings
from app.core.logging import get_logger
from app.integrations.protocols import NotificationSenderPort
from app.models.enums import NotificationChannel

logger = get_logger("app.notifications")


class LoggingNotificationSender:
    """Writes the message to the log instead of sending it.

    Local and test only. The code or link appears in the log so a developer can
    complete the sign-in flow without a phone or a mailbox — the same way
    ``make logs`` is used locally.
    """

    async def send(
        self,
        *,
        channel: str,
        recipient: str,
        body: str,
        subject: str | None = None,
    ) -> str | None:
        """Log the message and return no provider id."""
        logger.info(
            "notification.logged_not_sent",
            extra={
                "channel": channel,
                "recipient": recipient,
                "subject": subject,
                "body": body,
            },
        )
        return None


class UnconfiguredNotificationSender:
    """Fails loudly. Stands in wherever a real provider has not been wired.

    Raising is the safe failure: an outage is recoverable and visible, whereas a
    silently dropped one-time code looks to the user like a broken login and to
    the operator like nothing at all.
    """

    async def send(
        self,
        *,
        channel: str,
        recipient: str,
        body: str,
        subject: str | None = None,
    ) -> str | None:
        """Always raise: dropping a login code silently is worse than erroring."""
        msg = (
            f"No {channel} provider is configured. Wire one up before enabling "
            "flows that send one-time codes or reset links."
        )
        raise NotImplementedError(msg)


def build_notification_sender(settings: Settings) -> NotificationSenderPort:
    """Pick a notification sender for this environment."""
    if settings.ENVIRONMENT is Environment.LOCAL or settings.ENVIRONMENT is Environment.TEST:
        return LoggingNotificationSender()
    return UnconfiguredNotificationSender()


SMS: str = NotificationChannel.SMS.value
EMAIL: str = NotificationChannel.EMAIL.value
"""Channel names as the port wants them.

Re-exported so services can name a channel without importing the ORM enum —
they are addressing a transport, not writing a ``notification_log`` row.
"""
