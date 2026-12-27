"""The website: the front page, both sign-ups, and the pages of families, providers and the operator."""

import logging
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from psycopg.errors import UniqueViolation

from app import actions, clock, db, providers
from app.config import DEMO_LOGIN, DEMO_PASSWORD, settings
from app.contracts import MemoryDraft, ModelUnavailable, ReminderDraft
from app.models import prescription
from app.numbers import BadNumber, normal_number
from app.web import auth, views, words

log = logging.getLogger(__name__)

FOLDER = Path(__file__).parent
STATIC = {"page.css", "page.js", "call-groceries.mp3", "call-medicine.mp3"}
REPEATS = ("none", "daily", "weekly", "monthly")
FURTHEST = timedelta(days=5 * 365)
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self';"
    " form-action 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com;"
    " media-src 'self'; base-uri 'none'; frame-ancestors 'none'",
}
SAID = {  # shown once after a form; the address only carries the name
    "asked": "Sent. The assistant will start on it within a minute.",
    "contact": "Number saved.",
    "rated": "Thank you. It helps to choose who is rung next time.",
    "reported": "Thank you. They are not used for you again, and our team looks into it.",
    "blocked": "Blocked for everybody. Their open requests stop.",
    "cleared": "Closed. That family may get them again.",
    "joined": f"You’ve joined. Keep your phone near: {words.FOR_SERVICES} rings you to say hello.",
    "ringing": f"{words.FOR_SERVICES} is ringing you.",
    "rung_enough": "We are ringing you already, or rang a few times today. Please try again later.",
    "details": "Your details are saved.",
    "open": "You are taking requests again.",
    "shut": "You are not rung about new requests until you switch this on again.",
    "reminder": "Reminder added.",
    "late_reminder": "Reminder added. It rings at the time you chose, which is outside the usual call hours.",
    "medicines": "Saved. They are under Supplies.",
    "reminder_cancelled": "Reminder cancelled.",
    "schedule_cancelled": "Cancelled. The assistant will look at that request again.",
    "errand_cancelled": "Cancelled. Nothing will be ordered, booked or sent.",
    "maybe_done": "This may already have gone through, so nothing was changed. Please check with them.",
    "paused": "Paused. Only urgent alerts still ring the family phone.",
    "resumed": "Resumed. Waiting work continues now.",
    "stopped": "Stopped. No new call is placed. A call that is already going on is not cut off.",
    "started": "Calls have started again. Waiting work continues now.",
    "gone": "That was already finished or cancelled. Nothing was changed.",
    "demo": "This is a demo family, so nothing can be changed here. Log out and sign up to try it yourself.",
    "old_page": "That page was out of date. Nothing was changed. Please try again.",
}
HOME = {"family": "/", "provider": "/provider"}
TOO_FAST = "Too many tries. Please wait {} seconds and try again."

router = APIRouter(dependencies=[Depends(auth.demo_only_looks)])
templates = Jinja2Templates(FOLDER / "templates")
templates.env.filters |= {
    "hide_numbers": words.hide_numbers,
    "mask": words.mask,
    "readable": words.readable,
    "capital": words.capital,
}
templates.env.globals |= {
    "brand": words.NAME,
    "brand_local": words.NAME_LOCAL,
    "for_people": words.FOR_PEOPLE,
    "for_services": words.FOR_SERVICES,
    "only_test_phones": lambda: settings.dial_mode == "test_phones",
    # in a demo, strangers who ring it would only spend our credits
    "our_number": lambda: (
        "" if settings.dial_mode == "test_phones" else words.readable(settings.sarvam_phone_number)
    ),
    "kinds": {kind: label for kind, (label, _) in providers.KINDS.items()},
}

Family = Annotated[dict, Depends(auth.family)]
FamilyForm = Annotated[dict, Depends(auth.family_form)]
Provider = Annotated[dict, Depends(auth.provider)]
ProviderForm = Annotated[dict, Depends(auth.provider_form)]
OperatorForm = Annotated[dict, Depends(auth.operator_form)]
Text = Annotated[str, Form()]
Texts = Annotated[list[str], Form()]


def show(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    context.setdefault("said", SAID.get(request.query_params.get("said", "")))
    return templates.TemplateResponse(request, f"{name}.html", context, status_code, HEADERS)


def go(path: str, said: str) -> RedirectResponse:
    return RedirectResponse(f"{path}?said={said}", 303, HEADERS)


def clean(text: str) -> str:
    return text.replace("\x00", "").strip()


def person_page(
    request: Request,
    session: dict,
    name: str,
    tx: db.Tx,
    *args: Any,
    problem: str = "",
    form: dict | None = None,
) -> HTMLResponse:
    """One page about her. With a problem: the same page again, with what was typed."""
    v = views.Viewer(tx, session["id"])
    content = {
        "now": views.now_page,
        "plans": views.plans_page,
        "medicines": lambda _, medicines: {"medicines": medicines},
        "places": views.places_page,
        "history": views.history_page,
    }[name](v, *args)
    return show(
        request,
        name,
        400 if problem else 200,
        here="plans" if name == "medicines" else name,
        csrf=session["csrf"],
        person=v.person["name"],
        person_id=v.id,
        called=v.person["called"] or v.person["name"],
        family=views.looked_after(v),
        lang=v.lang,
        updated=words.clock_time(v.now),
        stopped=views.stopped_line(tx, v.now),
        problem=problem,
        form=form or {},
        when=v.when,
        **content,
    )


# ---- login
@router.get("/login")
def login_form(request: Request) -> HTMLResponse:
    return _login_page(request, "family")


@router.post("/login")
def log_in(request: Request, login: Text = "", password: Text = "", csrf: Text = ""):
    login = _login_name(login)
    if not auth.token_matches(auth.read_cookie(request, "family"), csrf):
        return _login_page(request, "family", SAID["old_page"], 400)
    with db.transaction() as tx:
        accounts = tx.execute(  # one phone may be the login of a family and of a provider
            "(select 'family' as who, id, family_password_hash as hash from people where family_login = %s"
            " order by id limit 1) union all select 'provider', id, password_hash from providers"
            " where phone = %s",
            [login, login],
        ).fetchall() or [{"who": "family", "id": None, "hash": None}]
    first = accounts[0]
    if wait := auth.seconds_to_wait(request, first["who"], login, first["hash"]):
        return _login_page(request, "family", TOO_FAST.format(wait), 429)
    for found in accounts:
        if auth.password_matches(password[:1000], found["hash"]):
            answer = RedirectResponse(HOME[found["who"]], 303, HEADERS)
            auth.start_session(request, answer, found["who"], login, found["hash"], found["id"])
            return answer
    return _login_page(request, "family", "The phone number and password do not match.", 401)


def _login_name(typed: str) -> str:
    try:
        return normal_number(clean(typed))
    except BadNumber:  # logins made before the phone number was the login
        return clean(typed)[:200]


@router.post("/logout")
def log_out(session: FamilyForm):
    answer = RedirectResponse("/login", 303, HEADERS)
    answer.delete_cookie("family")
    return answer


def _login_page(request: Request, who: auth.Who, problem: str = "", status_code: int = 200) -> HTMLResponse:
    return _open_form(request, "login", who, problem, status_code, who=who, demo=_demo_login())


def _demo_login() -> tuple[str, str] | None:
    with db.transaction() as tx:
        found = tx.execute("select 1 from people where family_login = %s", [DEMO_LOGIN]).fetchone()
    return (DEMO_LOGIN, DEMO_PASSWORD) if found else None


def _open_form(
    request: Request, page: str, account: auth.Who, problem: str = "", status_code: int = 200, **context: Any
) -> HTMLResponse:
    """A form for somebody who may not be signed in yet: its token is in a cookie without a mark."""
    session = auth.read_cookie(request, account)
    csrf = session.get("csrf") or auth.secrets.token_urlsafe(24)
    answer = show(request, page, status_code, csrf=csrf, problem=problem, **context)
    if not session:
        auth.set_token(request, answer, account, csrf)
    return answer


# ---- signing up
FIELDS = {  # what each answer is called in a message, how long it may be, and whether it is needed
    "name": ("the name", 100, True),
    "called": ("what you call them", 40, False),
    "address": ("their home address", 300, True),
    "area": ("their town or area", 100, True),
    "family_name": ("your name", 100, True),
    "areas": ("the areas you serve", 300, True),
    "hours": ("your opening hours", 100, False),
}


def _check(typed: dict[str, str], password: str | None = None) -> tuple[dict[str, str], str]:
    """The answers as they are stored, phone numbers in their one form, and the first thing wrong with them.
    password: only when one is chosen on this form."""
    form, problems = {name: clean(value) for name, value in typed.items()}, []
    for name, value in form.items():
        if name in ("phone", "family_phone"):
            try:
                form[name] = normal_number(value)
            except BadNumber as error:
                problems.append(f"That phone number cannot be used: {error}.")
        elif name == "language" and value not in words.LANG:
            problems.append("Please choose the language they speak.")
        elif name == "kind" and value not in providers.KINDS:
            problems.append("Please choose what you do.")
        elif name in FIELDS:
            label, longest, needed = FIELDS[name]
            if needed and not value:
                problems.append(f"Please fill in {label}.")
            elif len(value) > longest:
                problems.append(f"Please keep {label} under {longest} characters.")
    if password is not None and not 8 <= len(password) <= 1000:
        problems.append("Please choose a password of at least 8 characters.")
    return form, next(iter(problems), "")


@router.get("/join/family")
def join_family_form(request: Request):
    return _join_family_page(request)


def _join_family_page(request: Request, problem: str = "", form: dict | None = None) -> HTMLResponse:
    another = auth.signed_in(request, "family") is not None
    context = {"form": form or {}, "languages": list(words.LANG), "another": another}
    return _open_form(request, "join_family", "family", problem, 400 if problem else 200, **context)


@router.post("/join/family")
def join_family(
    request: Request,
    name: Text = "",
    called: Text = "",
    phone: Text = "",
    language: Text = "",
    address: Text = "",
    area: Text = "",
    family_name: Text = "",
    family_phone: Text = "",
    password: Text = "",
    csrf: Text = "",
):
    """Adds a person, and the family member too when nobody is signed in. Then the person is rung."""
    typed = {"name": name, "called": called, "phone": phone, "language": language}
    typed |= {"address": address, "area": area}
    session = auth.signed_in(request, "family")
    if session is None:
        typed |= {"family_name": family_name, "family_phone": family_phone}
    form, problem = _check(typed, None if session else password)
    if not auth.token_matches(auth.read_cookie(request, "family"), csrf):
        problem = SAID["old_page"]
    if problem:
        return _join_family_page(request, problem, typed)
    try:
        with db.transaction() as tx:
            row = _add_person(tx, form, session and session["id"], password)
    except UniqueViolation:
        return _join_family_page(request, "Somebody already looks after that phone number.", typed)
    if row is None:
        problem = "Your phone number is already signed up. Please log in to add another person."
        return _join_family_page(request, problem, typed)
    answer = RedirectResponse("/", 303, HEADERS)
    auth.start_session(request, answer, "family", row["family_login"], row["family_password_hash"], row["id"])
    return answer


def _add_person(tx: db.Tx, form: dict, same_family_as: int | None, password: str) -> dict | None:
    """None: that family member has a login already, and is not signed in."""
    if same_family_as:
        family = tx.execute(
            "select family_name, family_phone, family_login, family_password_hash from people where id = %s",
            [same_family_as],
        ).fetchone()
    else:
        login = form["family_phone"]
        if tx.execute("select 1 from people where family_login = %s", [login]).fetchone():
            return None
        family = {"family_login": login, "family_password_hash": auth.hash_password(password)}
    row = tx.execute(
        "insert into people (name, called, phone, language, address, area, family_name, family_phone,"
        " family_login, family_password_hash) values (%(name)s, nullif(%(called)s, ''), %(phone)s,"
        " %(language)s, %(address)s, %(area)s, %(family_name)s, %(family_phone)s, %(family_login)s,"
        " %(family_password_hash)s) returning *",
        form | family,
    ).fetchone()
    hello = (
        f"{row['family_name'] or 'Their family'} has set up this phone helper, and they can ring this number"
        " whenever they need something: a shop, a repair, a visit or anything else."
    )
    # not by the family: such a reminder may ring at night
    draft = ReminderDraft(text=hello, at=clock.now())
    actions.add_reminder(tx, row["id"], draft, created_by="agent")
    return row


@router.post("/switch")
def switch_person(request: Request, session: FamilyForm, person: Text = ""):
    """To another person the same login looks after, or to the form that adds one."""
    if person == "another":
        return RedirectResponse("/join/family", 303, HEADERS)
    answer = RedirectResponse("/", 303, HEADERS)
    with db.transaction() as tx:
        row = tx.execute(
            "select o.id, o.family_login as login, o.family_password_hash as hash from people p"
            " join people o on o.family_login = p.family_login where p.id = %s and o.id::text = %s",
            [session["id"], person],
        ).fetchone()
    if row:
        auth.start_session(request, answer, "family", row["login"], row["hash"], row["id"])
    return answer


@router.get("/join/provider")
def join_provider_form(request: Request):
    return _open_form(request, "join_provider", "provider", form={})


@router.post("/join/provider")
def join_provider(
    request: Request,
    name: Text = "",
    kind: Text = "",
    phone: Text = "",
    areas: Text = "",
    hours: Text = "",
    password: Text = "",
    csrf: Text = "",
):
    typed = {"name": name, "kind": kind, "phone": phone, "areas": areas, "hours": hours}
    form, problem = _check(typed, password)
    if not auth.token_matches(auth.read_cookie(request, "provider"), csrf):
        problem = SAID["old_page"]
    if not problem:
        form["hash"] = auth.hash_password(password)
        with db.transaction() as tx:
            row = (
                providers.may_have(tx, form["phone"])
                and tx.execute(
                    "insert into providers (name, kind, phone, areas, hours, password_hash) values (%(name)s,"
                    " %(kind)s, %(phone)s, %(areas)s, %(hours)s, %(hash)s) on conflict (phone) do nothing"
                    " returning id",
                    form,
                ).fetchone()
            )
            if row:
                providers.greet(tx, row["id"])
        if row:
            answer = go("/provider", "joined")
            auth.start_session(request, answer, "provider", form["phone"], form["hash"], row["id"])
            return answer
        problem = "That phone number has already joined, or cannot be used. Please log in."
    return _open_form(request, "join_provider", "provider", problem, 400, form=typed)


# ---- the provider's own page
@router.get("/provider")
def provider_page(request: Request, session: Provider):
    return _provider_page(request, session, "requests")


@router.get("/provider/details")
def provider_details(request: Request, session: Provider):
    return _provider_page(request, session, "details")


def _provider_page(
    request: Request, session: dict, here: str, problem: str = "", form: dict | None = None
) -> HTMLResponse:
    with db.transaction() as tx:
        content = views.provider_page(tx, session["id"])
    content |= {"here": here, "csrf": session["csrf"], "form": form or content["provider"]}
    return show(request, "provider", 400 if problem else 200, problem=problem, **content)


@router.post("/provider/details")
def change_provider(
    request: Request,
    session: ProviderForm,
    name: Text = "",
    kind: Text = "",
    phone: Text = "",
    areas: Text = "",
    hours: Text = "",
):
    typed = {"name": name, "kind": kind, "phone": phone, "areas": areas, "hours": hours}
    form, problem = _check(typed)
    if not problem:
        try:
            with db.transaction() as tx:
                changed = providers.change(tx, form | {"id": session["id"]})
            if changed:
                return go("/provider/details", "details")
            problem = "That phone number cannot be used."
        except UniqueViolation:
            problem = "Another shop or service has already joined with that phone number."
    return _provider_page(request, session, "details", problem, typed)


@router.post("/provider/open")
def open_or_shut(session: ProviderForm, is_open: Text = ""):
    with db.transaction() as tx:
        tx.execute("update providers set is_open = %s where id = %s", [is_open == "yes", session["id"]])
    return go("/provider", "open" if is_open == "yes" else "shut")


@router.post("/provider/hello")
def ring_me_now(session: ProviderForm):
    with db.transaction() as tx:
        rung = providers.greet(tx, session["id"])
    return go("/provider", "ringing" if rung else "rung_enough")


@router.post("/provider/logout")
def log_out_provider(session: ProviderForm):
    answer = RedirectResponse("/login", 303, HEADERS)
    answer.delete_cookie("provider")
    return answer


# ---- pages
@router.get("/")
def front_page(request: Request):
    session = auth.signed_in(request, "family")
    if session is None:
        if auth.signed_in(request, "provider"):
            return RedirectResponse(HOME["provider"], 303, HEADERS)
        return _open_form(request, "front", "family", demo=_demo_login())
    with db.transaction() as tx:
        return person_page(request, session, "now", tx)


@router.get("/plans")
def plans_page(request: Request, session: Family):
    with db.transaction() as tx:
        return person_page(request, session, "plans", tx)


@router.get("/places")
def places_page(request: Request, session: Family):
    with db.transaction() as tx:
        return person_page(request, session, "places", tx)


@router.get("/history")
def history_page(request: Request, session: Family, page: Annotated[int, Query(ge=1, le=10_000)] = 1):
    with db.transaction() as tx:
        return person_page(request, session, "history", tx, page)


@router.get("/static/{name}")
def static(name: str):
    if name not in STATIC:
        raise HTTPException(404)
    return FileResponse(FOLDER / "static" / name, headers={"Cache-Control": "no-cache"})


# ---- forms
@router.post("/ask")
def ask(request: Request, session: FamilyForm, text: Text = ""):
    text = clean(text)
    problem = "Please write what you need." if not text else ""
    if len(text) > 2000:
        problem = "Please keep it under 2,000 characters."
    with db.transaction() as tx:
        if problem:
            return person_page(request, session, "now", tx, problem=problem, form={"text": text})
        actions.submit_request(tx, session["id"], text, channel="web", from_role="family")
    return go("/", "asked")


@router.post("/places")
def add_contact(request: Request, session: FamilyForm, name: Text = "", phone: Text = "", kind: Text = ""):
    form = {"name": clean(name), "phone": clean(phone), "kind": clean(kind)}
    with db.transaction() as tx:
        if problem := _contact_problem(tx, session["id"], **form):
            return person_page(request, session, "places", tx, problem=problem, form=form)
        kind = form["kind"].lower() or "other"
        actions.add_contact(tx, session["id"], form["name"], form["phone"], source="family", kind=kind)
    return go("/places", "contact")


def _contact_problem(tx: db.Tx, person_id: int, name: str, phone: str, kind: str) -> str:
    if not name or len(name) > 100:
        return "Please give a name of up to 100 characters."
    if len(kind) > 40:
        return "Please keep what they are under 40 characters."
    try:
        number = normal_number(phone)
    except BadNumber as error:
        return f"That phone number cannot be used: {error}."
    her = tx.execute("select phone, family_phone from people where id = %s", [person_id]).fetchone()
    if number in her.values():
        return "That is the person's own number or the family phone. A contact needs a different one."
    return ""


@router.post("/reminders")
def add_reminder(
    request: Request,
    session: FamilyForm,
    text: Text = "",
    at: Text = "",
    repeat: Text = "none",
    ends_on: Text = "",
):
    form = {"text": clean(text), "at": at, "repeat": repeat, "ends_on": ends_on}
    with db.transaction() as tx:
        tz = ZoneInfo(
            tx.execute("select timezone from people where id = %s", [session["id"]]).fetchone()["timezone"]
        )
        reminder = _reminder(tz, **form)
        if isinstance(reminder, str):
            return person_page(request, session, "plans", tx, problem=reminder, form=form)
        actions.add_reminder(tx, session["id"], reminder, created_by="family")
    opens, closes = settings.call_window
    usual = opens <= reminder.at.time() < closes
    return go("/plans", "reminder" if usual else "late_reminder")


def _reminder(tz: ZoneInfo, text: str, at: str, repeat: str, ends_on: str) -> ReminderDraft | str:
    """The reminder, or what is wrong with it. The time is the person's own."""
    if not text or len(text) > 300:
        return "Please say what to remind about, in up to 300 characters."
    try:
        moment = datetime.fromisoformat(at).replace(tzinfo=tz)
        last_day = date.fromisoformat(ends_on) if ends_on else None
    except ValueError:
        return "Please choose a day and a time."
    now = clock.now()
    if moment <= now:
        return "That time has already passed. Please choose a later one."
    if moment.year > (now + FURTHEST).year:
        return "Please choose a time in the next five years."
    if repeat not in REPEATS:
        return "Please choose how often."
    if last_day and last_day < moment.date():
        return "The last day is before the first reminder."
    return ReminderDraft(text=text, at=moment, repeat=repeat, ends_on=last_day)


# ---- medicines from a photo
LARGEST_PHOTO = 10 * 1024 * 1024
PHOTOS_A_DAY = 10  # for one person, as each one costs money
PHOTOS_A_DAY_FOR_ALL = 60
BY_HAND = " You can also type it in here."
MEDICINE = {  # what each answer is called in a message, and how long it may be
    "name": ("the name of the medicine", 60),
    "strength": ("the strength", 19),  # with the name it is the supply's key, of at most 80
    "how_often": ("how often it is taken", 100),
    "count": ("how much to buy", 60),
}


@router.post("/medicines/photo")
def read_photo(request: Request, session: FamilyForm, photo: Annotated[UploadFile | None, File()] = None):
    """Shows what was read, in a form. Nothing is saved, and the picture is dropped."""
    found = []
    data = photo.file.read(LARGEST_PHOTO + 1) if photo else b""
    problem = _photo_problem(data)
    if not problem and (reserved := _reserve_photo(session["id"])) is None:
        problem = "No more photos can be read today."
    if not problem:
        try:
            found, usage = prescription.read(data)
            with db.transaction() as tx:
                tx.execute("update usage set latency_ms = %s where id = %s", [usage.latency_ms, reserved])
            problem = "" if found else "No medicine was found in that photo. Please try a clearer one."
        except ModelUnavailable as error:
            log.warning("a photo was not read: %s", error)
            problem = "The photo could not be read just now. Please try again in a few minutes."
    problem = problem and problem + BY_HAND
    with db.transaction() as tx:
        return person_page(request, session, "medicines", tx, found or [{}], problem=problem)


def _reserve_photo(person_id: int) -> int | None:
    """Its usage row, written before Sarvam is asked, so that a failed try counts too. None: enough today."""
    now = clock.now()
    today = now.astimezone(ZoneInfo("Asia/Kolkata")).replace(hour=0, minute=0, second=0, microsecond=0)
    with db.transaction() as tx:
        db.lock_person(tx, person_id)
        tx.execute("select pg_advisory_xact_lock(hashtext('photos'))")  # two people at once count one by one
        read = tx.execute(
            "select count(*) as by_all, count(*) filter (where person_id = %s) as by_them from usage"
            " where model = %s and created_at >= %s",
            [person_id, prescription.MODEL, today],
        ).fetchone()
        if read["by_them"] >= PHOTOS_A_DAY or read["by_all"] >= PHOTOS_A_DAY_FOR_ALL:
            return None
        return tx.execute(
            "insert into usage (person_id, what, model, latency_ms, cost_paise, created_at)"
            " values (%s, 'read', %s, 0, %s, %s) returning id",
            [person_id, prescription.MODEL, prescription.PAISE, now],
        ).fetchone()["id"]


def _photo_problem(data: bytes) -> str:
    if not data:
        return "Please choose a photo."
    if len(data) > LARGEST_PHOTO:
        return "That file is too big. Please choose one under 10 MB."
    if prescription.mime_type(data) is None:
        return "That file cannot be used. Please choose a JPG or PNG photo."
    return ""


@router.post("/medicines")
def save_medicines(
    request: Request,
    session: FamilyForm,
    keep: Texts = (),
    name: Texts = (),
    strength: Texts = (),
    how_often: Texts = (),
    count: Texts = (),
    days: Texts = (),
    days_left: Texts = (),
    remind_at: Texts = (),
    check: Texts = (),
):
    """The ticked ones become supplies, as the family corrected them: all of them, or none."""
    answers = zip(name, strength, how_often, count, days, days_left, remind_at, check, strict=False)
    fields = ("name", "strength", "how_often", "count", "days", "days_left", "remind_at", "check")
    rows = [dict(zip(fields, map(clean, row), strict=True)) for row in answers]
    rows = [row | {"check": row["check"].split(), "skip": str(n) not in keep} for n, row in enumerate(rows)]
    ticked = [row for row in rows if not row["skip"]]
    problem = next(filter(None, map(_medicine_problem, ticked)), "")
    if not ticked:
        problem = "Nothing was saved. Tick the medicines to save."
    with db.transaction() as tx:
        if problem:
            return person_page(request, session, "medicines", tx, rows or [{}], problem=problem)
        db.lock_person(tx, session["id"])
        her = tx.execute("select timezone from people where id = %s", [session["id"]]).fetchone()
        for row in ticked:
            _save_medicine(tx, session["id"], clock.now().astimezone(ZoneInfo(her["timezone"])), row)
    return go("/plans", "medicines")


def _medicine_problem(row: dict) -> str:
    if not row["name"]:
        return "Please fill in the name of each ticked medicine."
    for field, (label, longest) in MEDICINE.items():
        if len(row[field]) > longest:
            return f"Please keep {label} under {longest + 1} characters."
    for field, least in (("days", 1), ("days_left", 0)):
        typed = row[field]
        if typed and not (re.fullmatch("[0-9]{1,4}", typed) and least <= int(typed) <= 3660):
            return f"Please give the days as a whole number, from {least} to 3660."
    opens, closes = settings.call_window
    try:
        usual = not row["remind_at"] or opens <= time.fromisoformat(row["remind_at"]) < closes
    except (ValueError, TypeError):  # not a time, or one with a timezone
        usual = False
    return "" if usual else f"Please choose a reminder time between {opens:%H:%M} and {closes:%H:%M}."


def _save_medicine(tx: db.Tx, person_id: int, now: datetime, row: dict) -> None:
    called = f"{row['name']} {row['strength']}".strip()
    data = {  # by the names a refill uses
        "medicine": row["name"],
        "strength": row["strength"],
        "quantity": row["count"],
        "lasts_days": row["days"],
    }
    supply = MemoryDraft(
        kind="supply",
        key=called,
        value=", ".join(filter(None, [called, row["how_often"]])),
        data={name: value for name, value in data.items() if value},
        due_on=now.date() + timedelta(days=int(row["days_left"])) if row["days_left"] else None,
    )
    saved = actions.add_memory(tx, person_id, supply, source="family")
    if supply.due_on:  # it may run out before tomorrow's daily look
        tx.execute(
            "insert into wakeups (person_id, reason, dedupe_key, due_at) values (%s, 'daily_review', %s, %s)",
            [person_id, f"supply:{saved}", clock.now()],
        )
    if row["remind_at"]:
        at = datetime.combine(now.date(), time.fromisoformat(row["remind_at"]), now.tzinfo)
        at += timedelta(days=at <= now)
        reminder = ReminderDraft(text=f"Take {called}", at=at, repeat="daily")
        actions.add_reminder(tx, person_id, reminder, created_by="family")


@router.post("/reminders/{row_id}/cancel")
def cancel_reminder(row_id: int, session: FamilyForm):
    with db.transaction() as tx:
        db.lock_person(tx, session["id"])
        done = actions.cancel_reminder(tx, session["id"], row_id)
    return go("/plans", "reminder_cancelled" if done else "gone")


@router.post("/schedules/{row_id}/cancel")
def cancel_schedule(row_id: int, session: FamilyForm):
    with db.transaction() as tx:
        db.lock_person(tx, session["id"])
        done = tx.execute(
            "update wakeups set status = 'cancelled' where id = %s and person_id = %s"
            " and status = 'pending' and reason = 'scheduled'",
            [row_id, session["id"]],
        ).rowcount
        if done:  # its errand would otherwise stay open with nothing coming
            actions.defer(tx, session["id"], clock.now())
    return go("/plans", "schedule_cancelled" if done else "gone")


@router.post("/errands/{row_id}/cancel")
def cancel_errand(row_id: int, session: FamilyForm):
    with db.transaction() as tx:
        db.lock_person(tx, session["id"])
        errand = tx.execute(
            "select outcome from errands where id = %s and person_id = %s", [row_id, session["id"]]
        ).fetchone()
        if errand is None or errand["outcome"]:
            return go("/", "gone")
        done = actions.cancel_errand(tx, session["id"], row_id)
        if done:  # something else may have been waiting for it
            actions.defer(tx, session["id"], clock.now())
    return go("/", "errand_cancelled" if done else "maybe_done")


@router.post("/errands/{row_id}/stars")
def rate_provider(row_id: int, session: FamilyForm, stars: Text = "", back: Text = "/"):
    with db.transaction() as tx:
        db.lock_person(tx, session["id"])
        done = stars in ("1", "2", "3", "4", "5") and providers.rate(tx, session["id"], row_id, int(stars))
    return go("/history" if back == "/history" else "/", "rated" if done else "gone")


@router.get("/places/{row_id}/report")
def report_form(request: Request, row_id: int, session: Family):
    return _report_page(request, session, row_id)


def _report_page(request: Request, session: dict, row_id: int, problem: str = "") -> HTMLResponse:
    with db.transaction() as tx:
        contact = views.provider_contact(views.Viewer(tx, session["id"]), row_id)
    if contact is None:
        raise HTTPException(404)
    status_code = 400 if problem else 200
    return show(request, "report", status_code, csrf=session["csrf"], contact=contact, problem=problem)


@router.post("/places/{row_id}/report")
def report_provider(request: Request, row_id: int, session: FamilyForm, text: Text = ""):
    text = clean(text)
    if not text or len(text) > 1000:
        return _report_page(request, session, row_id, "Please say what happened, in up to 1,000 characters.")
    with db.transaction() as tx:
        db.lock_person(tx, session["id"])
        if not providers.report(tx, session["id"], row_id, text):
            raise HTTPException(404)
        actions.defer(tx, session["id"], clock.now())  # what is open with them ends now
    return go("/places", "reported")


@router.post("/pause")
def pause(session: FamilyForm):
    with db.transaction() as tx:
        actions.pause(tx, session["id"])
    return go("/", "paused")


@router.post("/resume")
def resume(session: FamilyForm):
    with db.transaction() as tx:
        actions.resume(tx, session["id"])
    return go("/", "resumed")


# ---- operator
@router.get("/operator")
def operator_page(request: Request, session: Annotated[dict, Depends(auth.operator)]):
    return _operator_page(request, session)


def _operator_page(request: Request, session: dict, problem: str = "") -> HTMLResponse:
    with db.transaction() as tx:
        content = views.operator_page(tx)
    status_code = 400 if problem else 200
    return show(request, "operator", status_code, csrf=session["csrf"], problem=problem, **content)


@router.post("/operator/stop")
def stop_calls(session: OperatorForm):
    with db.transaction() as tx:
        if not _calls_stopped(tx):
            actions.stop_everything(tx)
            actions.record_event(tx, None, "calls_stopped", "The operator stopped all calls.")
    return go("/operator", "stopped")


@router.post("/operator/start")
def start_calls(request: Request, session: OperatorForm, sure: Text = ""):
    if sure != "yes":
        return _operator_page(request, session, "Nothing was changed. Tick the box to start calls again.")
    with db.transaction() as tx:
        if _calls_stopped(tx):
            actions.start_everything(tx)
            actions.record_event(tx, None, "calls_started", "The operator started calls again.")
    return go("/operator", "started")


@router.post("/operator/reports/{row_id}")
def settle_report(row_id: int, session: OperatorForm, what: Text = ""):
    if what not in ("block", "clear"):
        return go("/operator", "gone")
    with db.transaction() as tx:
        for person_id in providers.close_report(tx, row_id, block=what == "block"):
            actions.defer(tx, person_id, clock.now())
    return go("/operator", "blocked" if what == "block" else "cleared")


def _calls_stopped(tx: db.Tx) -> bool:
    """Locked, so that two clicks at once are recorded once."""
    row = tx.execute("select is_on from switches where name = 'pause_everything' for update").fetchone()
    return row["is_on"]


@router.get("/operator/login")
def operator_login_form(request: Request):
    _operator_password()
    return _login_page(request, "operator")


@router.post("/operator/login")
def operator_log_in(request: Request, password: Text = "", csrf: Text = ""):
    wanted = _operator_password()
    if not auth.token_matches(auth.read_cookie(request, "operator"), csrf):
        return _login_page(request, "operator", SAID["old_page"], 400)
    if wait := auth.seconds_to_wait(request, "operator", "operator", wanted):
        return _login_page(request, "operator", TOO_FAST.format(wait), 429)
    if not auth.same(password, wanted):
        return _login_page(request, "operator", "That password does not match.", 401)
    answer = RedirectResponse("/operator", 303, HEADERS)
    auth.start_session(request, answer, "operator", "operator", wanted)
    return answer


def _operator_password() -> str:
    password = settings.operator_password.get_secret_value()
    if not password:
        raise HTTPException(404)
    return password
