"""Account email: invites, password reset, address verification.

One small interface so the transport can change without touching the routers. Three backends:

- :class:`ConsoleEmailSender`: development. Logs the message. In production it logs only that a
  message was suppressed, because the body carries a live token.
- :class:`SmtpEmailSender`: sends through ``SMTP_*`` settings with STARTTLS. Not exercised
  against a real server in this repository (see docs/VERIFICATION.md).
- :class:`FakeEmailSender`: collects messages in memory for tests.

Callers never put a token in a subject line, and links point at ``WEB_BASE_URL``.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Protocol

from ..config import Settings

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OutboundEmail:
    to: str
    subject: str
    text: str


class EmailSender(Protocol):
    async def send(self, message: OutboundEmail) -> None: ...


class ConsoleEmailSender:
    def __init__(self, *, production: bool = False) -> None:
        self.production = production

    async def send(self, message: OutboundEmail) -> None:
        if self.production:
            log.warning("account email suppressed (EMAIL_BACKEND=console): %s", message.subject)
            return
        log.info("account email to=%s subject=%s\n%s", message.to, message.subject, message.text)


@dataclass(slots=True)
class FakeEmailSender:
    sent: list[OutboundEmail] = field(default_factory=list)
    fail: bool = False

    async def send(self, message: OutboundEmail) -> None:
        if self.fail:
            raise RuntimeError("simulated mail failure")
        self.sent.append(message)


class SmtpEmailSender:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        starttls: bool,
        sender: str,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.starttls = starttls
        self.sender = sender

    def _send_blocking(self, message: OutboundEmail) -> None:
        mail = EmailMessage()
        mail["From"] = self.sender
        mail["To"] = message.to
        mail["Subject"] = message.subject
        mail.set_content(message.text)
        with smtplib.SMTP(self.host, self.port, timeout=10) as smtp:
            if self.starttls:
                smtp.starttls(context=ssl.create_default_context())
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(mail)

    async def send(self, message: OutboundEmail) -> None:
        await asyncio.to_thread(self._send_blocking, message)


def build_sender(settings: Settings) -> EmailSender:
    if settings.EMAIL_BACKEND == "smtp":
        sender = settings.ACCOUNT_FROM_EMAIL or settings.ALERT_FROM_EMAIL
        if not settings.SMTP_HOST or not sender:
            log.error("EMAIL_BACKEND=smtp needs SMTP_HOST and ACCOUNT_FROM_EMAIL; using console")
        else:
            return SmtpEmailSender(
                host=settings.SMTP_HOST,
                port=settings.SMTP_PORT,
                username=settings.SMTP_USERNAME,
                password=settings.SMTP_PASSWORD,
                starttls=settings.SMTP_STARTTLS,
                sender=sender,
            )
    return ConsoleEmailSender(production=settings.is_production)


async def send_safely(sender: EmailSender, message: OutboundEmail) -> bool:
    """Send, never raising. A mail outage must not change an enumeration-safe response."""
    try:
        await sender.send(message)
    except Exception:
        log.exception("account email failed to send")
        return False
    return True
