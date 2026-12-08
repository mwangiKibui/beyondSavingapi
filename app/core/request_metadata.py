from ipaddress import ip_address

from fastapi import Request


def request_metadata(request: Request) -> tuple[str | None, str | None]:
    try:
        ip = str(ip_address(request.client.host)) if request.client else None
    except ValueError:
        ip = None

    user_agent = request.headers.get("User-Agent", "")[:512] or None
    return ip, user_agent
