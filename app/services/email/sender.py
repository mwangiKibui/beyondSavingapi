import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Callable

from app.core.config import Settings

logger = logging.getLogger(__name__)


def send_email(
    settings: Settings,
    to: str,
    subject: str,
    text: str,
    *,
    html: str | None = None,
    headers: dict[str, str] | None = None,
    stream: str | None = None,
    sender: str | None = None,
) -> None:
    if not settings.smtp_host:
        raise RuntimeError("SMTP is not configured")

    message = EmailMessage()
    message["From"] = sender or settings.email_from_account or settings.smtp_from
    message["To"] = to
    message["Subject"] = subject
    for name, value in (headers or {}).items():
        message[name] = value
    if stream:
        message["X-PM-Message-Stream"] = stream
    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")

    try:
        connection = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=5)
    except smtplib.SMTPServerDisconnected:
        # Retry a dropped greeting before any message has been submitted.
        connection = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15)
    with connection as client:
        if settings.smtp_starttls:
            client.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password)
        client.send_message(message)


def deliver_account_email(
    send: Callable[[Settings, str, str], None], settings: Settings, recipient: str, link: str
) -> None:
    try:
        send(settings, recipient, link)
    except Exception as exc:
        # SMTP errors can contain recipient addresses or SMTP authentication details.
        logger.error("Account email delivery failed (%s): %s", send.__name__, type(exc).__name__)
