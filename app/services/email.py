import smtplib
import ssl
from email.message import EmailMessage

from app.core.config import Settings


def send_password_reset_email(settings: Settings, recipient: str, reset_link: str) -> None:
    if not settings.smtp_host:
        raise RuntimeError("SMTP is not configured")

    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = recipient
    message["Subject"] = "Reset your beyondSaving password"
    message.set_content(
        f"Use this link to reset your password:\n\n{reset_link}\n\n"
        "The link expires in one hour. If you did not request a reset, you can ignore this email."
    )

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=5) as client:
        if settings.smtp_starttls:
            client.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password)
        client.send_message(message)
