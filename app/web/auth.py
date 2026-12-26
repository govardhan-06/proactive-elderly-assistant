"""Who is looking at the page: passwords, signed cookies, form tokens and limited attempts."""

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta
from functools import cache
from typing import Annotated, Literal

from fastapi import Depends, Form, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeSerializer

from app import clock, db
from app.config import settings

log = logging.getLogger(__name__)

Who = Literal["family", "operator"]
LASTS = timedelta(days=14)
MAX_TRIES, TRIES_WINDOW = 5, timedelta(minutes=15)

# shortcut: kept in this process, so a restart forgets them; move to Redis if the web app ever runs twice
attempts: dict[tuple[str, str], list[datetime]] = {}


@cache
def _signer() -> URLSafeSerializer:
    secret = settings.session_secret.get_secret_value()
    if not secret:
        log.warning("SESSION_SECRET is empty: everyone is logged out when the web app restarts")
    return URLSafeSerializer(secret or secrets.token_hex(32), salt="family page")


def password_matches(password: str, stored: str | None) -> bool:
    """stored is scrypt$<salt hex>$<hash hex>. As slow when there is none, so logins cannot be guessed."""
    try:
        scheme, salt, wanted = (stored or "").split("$")
        salt, wanted = bytes.fromhex(salt), bytes.fromhex(wanted)
        usable = scheme == "scrypt" and len(salt) >= 8 and len(wanted) >= 32
    except ValueError:
        usable = False
    if not usable:
        salt, wanted = b"no such login", bytes(64)
    found = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=len(wanted))
    return hmac.compare_digest(found, wanted) and usable


def may_try(request: Request, name: str) -> bool:
    """Counts this try. False after too many from one address for one name."""
    now = clock.now()
    for key, times in list(attempts.items()):
        if times[-1] <= now - TRIES_WINDOW:
            attempts.pop(key, None)
    times = attempts.setdefault((request.client.host if request.client else "", name), [])
    if len(times) >= MAX_TRIES:
        return False
    times.append(now)
    return True


def forget_tries(request: Request, name: str) -> None:
    attempts.pop((request.client.host if request.client else "", name), None)


def _mark(secret: str) -> str:
    """Changes with the password, which logs out everyone who used the old one."""
    return hashlib.sha256(secret.encode()).hexdigest()[:16]


def set_cookie(request: Request, response: Response, who: Who, **session) -> None:
    https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto"))
    until = int((clock.now() + LASTS).timestamp())
    response.set_cookie(
        who,
        _signer().dumps({"who": who, "until": until} | session),
        max_age=int(LASTS.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=https,
    )


def start_session(request: Request, response: Response, who: Who, secret: str, person_id: int | None = None):
    set_cookie(request, response, who, csrf=secrets.token_urlsafe(24), mark=_mark(secret), id=person_id)


def read_cookie(request: Request, who: Who) -> dict:
    """{} unless it is ours, for this page and not too old. One without a mark is not logged in."""
    try:
        session = _signer().loads(request.cookies.get(who, ""))
    except BadSignature:
        return {}
    return session if session["who"] == who and session["until"] > clock.now().timestamp() else {}


def token_matches(session: dict, csrf: str) -> bool:
    return bool(session) and hmac.compare_digest(session["csrf"].encode(), csrf.encode())


def _go(where: str) -> HTTPException:
    return HTTPException(303, headers={"Location": where})


def family(request: Request) -> dict:
    """The session of a logged-in family member. Its id is the only person this request may touch."""
    session = read_cookie(request, "family")
    if session.get("mark"):
        with db.transaction() as tx:
            person = tx.execute(
                "select family_password_hash as hash from people where id = %s", [session["id"]]
            ).fetchone()
        if person and person["hash"] and session["mark"] == _mark(person["hash"]):
            return session
    raise _go("/login")


def family_form(session: Annotated[dict, Depends(family)], csrf: Annotated[str, Form()] = "") -> dict:
    if not token_matches(session, csrf):
        raise _go("/?said=old_page")
    return session


def operator(request: Request) -> dict:
    password = settings.operator_password.get_secret_value()
    if not password:
        raise HTTPException(404)
    session = read_cookie(request, "operator")
    if session.get("mark") != _mark(password):
        raise _go("/operator/login")
    return session
