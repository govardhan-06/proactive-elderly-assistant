"""Who is looking at the page: passwords, signed cookies, form tokens and limited attempts."""

import hashlib
import hmac
import logging
import math
import secrets
from datetime import datetime, timedelta
from functools import cache
from threading import Lock
from typing import Annotated, Literal

from fastapi import Depends, Form, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeSerializer

from app import clock, db
from app.config import DEMO_LOGIN, settings

log = logging.getLogger(__name__)

Who = Literal["family", "provider", "operator"]
STORED = {  # where the password of a signed-in account is, by the id in its session
    "family": "select family_password_hash as hash from people where id = %s",
    "provider": "select password_hash as hash from providers where id = %s",
}
LASTS, KNOWN_LASTS = timedelta(days=14), timedelta(days=365)
FREE_TRIES, FREE_TRIES_KNOWN = 5, 30  # one count, and all known browsers of one login together
LONGEST_WAIT, FORGET_AFTER = 60, timedelta(hours=1)  # the wait is in seconds

# Wrong tries by login, or by known browser: how many and the last one. Never by address: behind a tunnel
# everybody has the same one, and a forwarded address can be made up.
# shortcut: kept in this process, so a restart forgets them; move to Redis if the web app ever runs twice
attempts: dict[tuple[str, str], tuple[int, datetime]] = {}
_counting = Lock()


@cache
def _secret() -> str:
    secret = settings.session_secret.get_secret_value()
    if not secret:
        log.warning("SESSION_SECRET is empty: everyone is logged out when the web app restarts")
    return secret or secrets.token_hex(32)


@cache
def _signer() -> URLSafeSerializer:
    return URLSafeSerializer(_secret(), salt="family page")


def _keyed(purpose: str, text: str) -> str:
    """Only this server can work it out, so a cookie holding it does not help to guess `text`."""
    return hmac.new(_secret().encode(), f"{purpose}:{text}".encode(), hashlib.sha256).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${key.hex()}"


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


def _known_browser(request: Request, who: Who, name: str, secret: str | None) -> str | None:
    """Its id, if it was logged in as `name` with the password that is still the right one."""
    known = _read(request, f"{who}_known")
    if secret and same(known.get("mark", ""), _keyed(f"{who} known", f"{name}:{secret}")):
        return known["browser"]
    return None


def _counts(request: Request, who: Who, name: str, secret: str | None) -> dict[tuple[str, str], int]:
    """Where a try is counted, and how many are free there. A known browser has its own count, so strangers
    cannot make it wait."""
    if browser := _known_browser(request, who, name, secret):
        return {("browser", browser): FREE_TRIES, (f"{who} known", name): FREE_TRIES_KNOWN}
    return {(who, name): FREE_TRIES}


def seconds_to_wait(request: Request, who: Who, name: str, secret: str | None) -> int:
    """0: this try may go on, and is counted. Otherwise it is refused and not counted.
    secret is what the right password is stored as, None when there is no such login."""
    now = clock.now()
    with _counting:
        for old in [key for key, (_, last) in attempts.items() if last <= now - FORGET_AFTER]:
            del attempts[old]
        counts = _counts(request, who, name, secret)
        left = max(_left(key, free, now) for key, free in counts.items())
        if left > 0:
            return math.ceil(left)
        for key in counts:
            attempts[key] = (attempts.get(key, (0, now))[0] + 1, now)
    return 0


def _left(key: tuple[str, str], free: int, now: datetime) -> float:
    tries, last = attempts.get(key, (0, now))
    if tries < free:
        return 0
    wait = min(2 ** min(tries - free + 1, 10), LONGEST_WAIT)
    return (last + timedelta(seconds=wait) - now).total_seconds()


def _set(request: Request, response: Response, cookie: str, lasts: timedelta, **content) -> None:
    https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto"))
    until = int((clock.now() + lasts).timestamp())
    response.set_cookie(
        cookie,
        _signer().dumps({"who": cookie, "until": until} | content),
        max_age=int(lasts.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=https,
    )


def _read(request: Request, cookie: str) -> dict:
    """{} unless we signed it, as this cookie, and it is not too old."""
    try:
        content = _signer().loads(request.cookies.get(cookie, ""))
    except BadSignature:
        return {}
    return content if content["who"] == cookie and content["until"] > clock.now().timestamp() else {}


def set_token(request: Request, response: Response, who: Who, csrf: str) -> None:
    """For the login and sign-up forms: a session without a mark is not logged in."""
    _set(request, response, who, LASTS, csrf=csrf)


def start_session(
    request: Request, response: Response, who: Who, name: str, secret: str, row_id: int | None = None
) -> None:
    """Logged in. The browser stays known after logging out, until the password changes."""
    with _counting:
        for key in _counts(request, who, name, secret):
            attempts.pop(key, None)
    content = {"csrf": secrets.token_urlsafe(24), "mark": _keyed(who, secret), "id": row_id}
    _set(request, response, who, LASTS, **content)
    browser = _known_browser(request, who, name, secret) or secrets.token_urlsafe(16)
    known = {"mark": _keyed(f"{who} known", f"{name}:{secret}"), "browser": browser}
    _set(request, response, f"{who}_known", KNOWN_LASTS, **known)


def read_cookie(request: Request, who: Who) -> dict:
    return _read(request, who)


def same(one: str, other: str) -> bool:
    return hmac.compare_digest(one.encode(), other.encode())


def token_matches(session: dict, csrf: str) -> bool:
    return bool(session) and same(session["csrf"], csrf)


def _go(where: str) -> HTTPException:
    return HTTPException(303, headers={"Location": where})


def signed_in(request: Request, who: Who) -> dict | None:
    """The session of a family member or a provider. Its id is the only person or provider it may touch."""
    session = read_cookie(request, who)
    if session.get("mark"):
        with db.transaction() as tx:
            row = tx.execute(STORED[who], [session["id"]]).fetchone()
        if row and row["hash"] and same(session["mark"], _keyed(who, row["hash"])):
            return session
    return None


def family(request: Request) -> dict:
    if session := signed_in(request, "family"):
        return session
    raise _go("/login")


def family_form(session: Annotated[dict, Depends(family)], csrf: Annotated[str, Form()] = "") -> dict:
    if not token_matches(session, csrf):
        raise _go("/?said=old_page")
    return session


def demo_only_looks(request: Request) -> None:
    """Before every form on the site: the demo family's login changes nothing. Providers and the operator have
    logins of their own, so a browser that also looks at the demo keeps those."""
    if request.method != "POST" or request.url.path.startswith(("/logout", "/provider/", "/operator/")):
        return
    if session := signed_in(request, "family"):
        with db.transaction() as tx:
            row = tx.execute("select family_login from people where id = %s", [session["id"]]).fetchone()
        if row and row["family_login"] == DEMO_LOGIN:
            raise _go("/?said=demo")


def provider(request: Request) -> dict:
    if session := signed_in(request, "provider"):
        return session
    raise _go("/login")


def provider_form(session: Annotated[dict, Depends(provider)], csrf: Annotated[str, Form()] = "") -> dict:
    if not token_matches(session, csrf):
        raise _go("/provider?said=old_page")
    return session


def operator(request: Request) -> dict:
    password = settings.operator_password.get_secret_value()
    if not password:
        raise HTTPException(404)
    session = read_cookie(request, "operator")
    if not same(session.get("mark", ""), _keyed("operator", password)):
        raise _go("/operator/login")
    return session


def operator_form(session: Annotated[dict, Depends(operator)], csrf: Annotated[str, Form()] = "") -> dict:
    if not token_matches(session, csrf):
        raise _go("/operator?said=old_page")
    return session
