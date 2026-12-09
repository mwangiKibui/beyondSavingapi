import httpx

from app.core.config import Settings


class SMSUnavailable(Exception):
    pass


class SMSRejected(SMSUnavailable):
    """The SMS provider could not have accepted this message."""


async def send_sms(settings: Settings, recipient: str, text: str) -> None:
    if not settings.at_api_key or not settings.at_username:
        raise SMSRejected("SMS delivery is unavailable.")
    host = "api.sandbox.africastalking.com" if settings.at_username == "sandbox" else "api.africastalking.com"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"https://{host}/version1/messaging",
                headers={"apiKey": settings.at_api_key, "Accept": "application/json"},
                data={"username": settings.at_username, "to": recipient, "message": text},
            )
            if 400 <= response.status_code < 500:
                raise SMSRejected("SMS request was rejected.")
            response.raise_for_status()
            entries = response.json()["SMSMessageData"]["Recipients"]
            if len(entries) == 1:
                code = str(entries[0]["statusCode"])
                if code in {"100", "101", "102"}:
                    return
                if code.isdigit() and int(code) >= 400:
                    raise SMSRejected("SMS recipient was rejected.")
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise SMSRejected("SMS provider could not be reached.") from None
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        pass
    raise SMSUnavailable("SMS delivery could not be confirmed.")
