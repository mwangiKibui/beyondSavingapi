import json
import logging
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

import asyncpg
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import RedirectResponse

from app.core.config import Settings, get_settings
from app.core.db import get_pool
from app.core.request_metadata import request_metadata
from app.core.security import get_auth_context
from app.core.sessions import SESSION_COOKIE, clear_admin_session, decode_session, encode_session, set_session, set_session_cookie
from app.repositories.google_auth import (
    audit_google_event,
    connect_identity,
    find_linked_account,
    mark_linked_login,
    match_account_email,
)
from app.services.email import send_google_connection_email
from app.services.email.sender import deliver_account_email
from app.services.google_oauth import (
    OAUTH_COOKIE,
    OAUTH_TTL,
    PENDING_COOKIE,
    Authorization,
    GoogleProfile,
    OAuthFailure,
    allowed_destination,
    authorization_url,
    browser_matches,
    consume_once,
    exchange_code,
    fingerprint,
    random_key,
    sign_browser_binding,
    store_once,
    validate_config,
)

router = APIRouter(prefix="/auth/google", tags=["auth"])
logger = logging.getLogger(__name__)



def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _frontend(settings: Settings, path: str) -> RedirectResponse:
    return _redirect(settings.frontend_url.rstrip("/") + path)


async def _audit(
    pool: asyncpg.Pool | None, request: Request, event: str, *, user_id: UUID | None = None, reason: str | None = None,
) -> None:
    if pool is None:
        return
    ip, user_agent = request_metadata(request)
    try:
        await audit_google_event(pool, event, user_id=user_id, ip=ip, user_agent=user_agent, reason=reason)
    except Exception as exc:
        logger.warning("Could not record Google auth event (%s): %s", event, type(exc).__name__)

async def _link_session(request: Request, pool: asyncpg.Pool | None) -> tuple[UUID, str, int]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise OAuthFailure("link_session_missing")
    try:
        auth = await get_auth_context(request, None, pool)
        claims = decode_session(token)
    except Exception as exc:
        raise OAuthFailure("link_session_invalid") from exc
    if auth.impersonated_by is not None:
        raise OAuthFailure("link_session_invalid")
    return auth.user_id, fingerprint(token), claims["sv"]


@router.get("/start")
async def start(
    request: Request,
    intent: Literal["signin", "link"] = "signin",
    next_path: str | None = Query(None, alias="next", max_length=100),
    grant: str | None = Query(None, max_length=43),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> RedirectResponse:
    settings = get_settings()
    try:
        validate_config(settings)
        state = random_key()
        authorization = Authorization(
            nonce=random_key(), verifier=random_key(), intent=intent,
            next_path=allowed_destination(next_path if next_path is not None or intent == "signin" else "/settings"),
        )
        if intent == "link":
            if grant is None:
                raise OAuthFailure("link_grant_missing")
            user_id, session, _ = await _link_session(request, pool)
            saved_grant = await consume_once("link_grant", grant)
            if saved_grant is None or json.loads(saved_grant) != {"user_id": str(user_id), "session": session}:
                raise OAuthFailure("link_grant_invalid")
            authorization.link_user_id = str(user_id)
            authorization.link_session = session

        await store_once("state", state, authorization.model_dump_json())
        response = _redirect(authorization_url(settings, state, authorization))
        set_session_cookie(response, OAUTH_COOKIE, sign_browser_binding(settings, OAUTH_COOKIE, state), OAUTH_TTL)
        return response
    except OAuthFailure as exc:
        await _audit(pool, request, "login_failed", reason=exc.reason)
    except Exception as exc:
        logger.warning("Could not start Google authorization: %s", type(exc).__name__)
        await _audit(pool, request, "login_failed", reason="start_failed")
    return _frontend(settings, "/login?error=google")


async def _sign_in(
    pool: asyncpg.Pool, request: Request, settings: Settings, authorization: Authorization, profile: GoogleProfile,
) -> RedirectResponse:
    linked = await find_linked_account(pool, profile.sub)
    matched = linked if linked is not None else await match_account_email(pool, profile.email)
    if matched is not None and matched["role"] != "user":
        await _audit(pool, request, "link_refused_admin", user_id=matched["id"])
        return _frontend(settings, "/login?error=use_password")

    if linked is not None:
        if not await mark_linked_login(pool, profile.sub, linked["id"], linked["session_version"], profile.picture):
            raise OAuthFailure("linked_account_changed")
        session = encode_session(linked["id"], linked["session_version"], method="google")
        response = _frontend(settings, authorization.next_path)
        clear_admin_session(response)
        set_session(response, *session)
        await _audit(pool, request, "login_success", user_id=linked["id"])
        return response

    ticket = random_key()
    matched_id = str(matched["id"]) if matched is not None else None
    await store_once("pending", ticket, json.dumps({
        **profile.model_dump(),
        "google_vouches": profile.google_vouches,
        "user_id": matched_id,
        "intent": "connect" if matched_id is not None else "signup",
        "next_path": authorization.next_path,
    }))
    path = "/connect-google" if matched_id is not None else "/signup/google"
    response = _frontend(settings, path + "?" + urlencode({"ticket": ticket}))
    set_session_cookie(response, PENDING_COOKIE, sign_browser_binding(settings, PENDING_COOKIE, ticket), OAUTH_TTL)
    return response


@router.get("/callback")
async def callback(request: Request, background_tasks: BackgroundTasks, pool: asyncpg.Pool | None = Depends(get_pool)) -> RedirectResponse:
    settings = get_settings()
    browser_bound = False
    linking = False
    try:
        validate_config(settings)
        state = request.query_params.get("state", "")
        if not browser_matches(settings, OAUTH_COOKIE, request.cookies.get(OAUTH_COOKIE, ""), state):
            raise OAuthFailure("invalid_browser_state")
        browser_bound = True
        raw = await consume_once("state", state)
        if raw is None:
            raise OAuthFailure("expired_or_used_state")
        authorization = Authorization.model_validate_json(raw)
        linking = authorization.intent == "link"
        code = request.query_params.get("code")
        if request.query_params.get("error") or not code or len(code) > 2048:
            raise OAuthFailure("authorization_declined")
        if pool is None:
            raise OAuthFailure("database_unavailable")

        if authorization.intent == "link":
            user_id, session, version = await _link_session(request, pool)
            if authorization.link_user_id != str(user_id) or authorization.link_session != session:
                raise OAuthFailure("link_session_changed")
            profile = await exchange_code(settings, code, authorization)
            email = await connect_identity(pool, user_id, version, profile)
            if email:
                await _audit(pool, request, "identity_linked", user_id=user_id)
                background_tasks.add_task(deliver_account_email, send_google_connection_email, settings, email, "connected")
            response = _frontend(settings, authorization.next_path + ("?google=connected" if authorization.next_path == "/settings" else ""))
        else:
            profile = await exchange_code(settings, code, authorization)
            response = await _sign_in(pool, request, settings, authorization, profile)
    except OAuthFailure as exc:
        await _audit(pool, request, "login_failed", reason=exc.reason)
        response = _frontend(settings, "/settings?google=error" if linking else "/login?error=google")
    except Exception as exc:
        logger.warning("Could not complete Google authorization: %s", type(exc).__name__)
        await _audit(pool, request, "login_failed", reason="callback_failed")
        response = _frontend(settings, "/settings?google=error" if linking else "/login?error=google")

    if browser_bound:
        set_session_cookie(response, OAUTH_COOKIE, "", 0)
    return response
