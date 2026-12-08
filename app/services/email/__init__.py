from app.core.config import Settings
from app.services.email.sender import send_email


def send_password_reset_email(settings: Settings, recipient: str, reset_link: str) -> None:
    send_email(
        settings, recipient, "Reset your Centrail password",
        f"Use this link to reset your password:\n\n{reset_link}\n\n"
        "The link expires in one hour. If you did not request a reset, you can ignore this email.",
        stream=settings.email_account_stream or None,
    )


def send_verification_email(settings: Settings, recipient: str, verification_link: str) -> None:
    send_email(
        settings, recipient, "Confirm your Centrail email",
        f"Use this link to confirm your email address:\n\n{verification_link}\n\n"
        "The link expires in 24 hours. If you did not create a Centrail account, you can ignore this email.",
        stream=settings.email_account_stream or None,
    )
