"""Send one explicitly requested email or Africa's Talking sandbox SMS."""

import argparse
import re

import httpx
from pydantic import EmailStr, TypeAdapter, ValidationError

from app.core.config import Settings, get_settings
from app.services.email.sender import send_email

SMS_SANDBOX = "https://api.sandbox.africastalking.com/version1/messaging"
SMOKE_MESSAGE = "This is a Centrail notification setup test."


class SandboxCheckError(ValueError):
    """A sandbox check failure safe to print locally."""


def send_sandbox_sms(settings: Settings, recipient: str) -> None:
    if settings.at_username != "sandbox" or not settings.at_api_key:
        raise SandboxCheckError("Set AT_USERNAME=sandbox and a sandbox AT_API_KEY.")
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", recipient):
        raise SandboxCheckError("Enter one simulator number in international format, starting with +.")

    response = httpx.post(
        SMS_SANDBOX,
        headers={"apiKey": settings.at_api_key, "Accept": "application/json"},
        data={"username": settings.at_username, "to": recipient, "message": SMOKE_MESSAGE},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    result = payload.get("SMSMessageData") if isinstance(payload, dict) else None
    recipients = result.get("Recipients") if isinstance(result, dict) else None
    if not isinstance(recipients, list) or len(recipients) != 1:
        raise SandboxCheckError("Africa's Talking did not acknowledge a single sandbox recipient.")
    entry = recipients[0]
    if not isinstance(entry, dict) or str(entry.get("statusCode")) not in {"100", "101", "102"}:
        raise SandboxCheckError("Africa's Talking did not accept the SMS. Check the sandbox app activity.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", choices=("email", "sms"))
    parser.add_argument("recipient", help="A test inbox or an Africa's Talking simulator number.")
    args = parser.parse_args()

    try:
        settings = get_settings()
        if args.channel == "email":
            recipient = TypeAdapter(EmailStr).validate_python(args.recipient)
            send_email(settings, recipient, "Centrail notification test", SMOKE_MESSAGE,
                       stream=settings.email_account_stream or None)
            print("SMTP accepted the test email. Check provider Activity and the test inbox.")
        else:
            send_sandbox_sms(settings, args.recipient)
            print("The sandbox accepted the test SMS. Check the Africa's Talking simulator.")
    except SandboxCheckError as exc:
        parser.exit(1, f"{exc}\n")
    except ValidationError:
        parser.exit(1, "Check the provider configuration and recipient format.\n")
    except Exception as exc:
        # Provider errors and settings can contain credentials or a recipient.
        parser.exit(1, f"Notification test failed ({type(exc).__name__}). Check the runbook and provider activity.\n")


if __name__ == "__main__":
    main()
