from hashlib import sha256

from app.core.redis import get_redis

_INCREMENT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""


class LoginRateLimited(Exception):
    pass


def _email_key(email: str) -> str:
    return "auth:login:email:" + sha256(email.casefold().encode()).hexdigest()


async def check_login_limit(ip: str, email: str) -> None:
    redis = get_redis()
    count = await redis.eval(_INCREMENT, 1, f"auth:login:ip:{ip}", 60)
    if count > 10:
        raise LoginRateLimited

    # Reserve the email attempt before checking the password so parallel
    # requests also count toward the same limit. Success clears the counter.
    failures = await redis.eval(_INCREMENT, 1, _email_key(email), 15 * 60)
    if failures > 5:
        raise LoginRateLimited


async def clear_failed_logins(email: str) -> None:
    await get_redis().delete(_email_key(email))
