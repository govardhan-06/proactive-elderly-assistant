"""The family page and the operator page. Nothing here can record her yes: a request only asks for work."""

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import actions, clock, db
from app.config import settings
from app.contracts import ReminderDraft
from app.numbers import BadNumber, normal_number
from app.web import auth, views, words

FOLDER = Path(__file__).parent
STATIC = {"page.css", "page.js"}
REPEATS = ("none", "daily", "weekly", "monthly")
FURTHEST = timedelta(days=5 * 365)
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self';"
    " form-action 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com;"
    " base-uri 'none'; frame-ancestors 'none'",
}
SAID = {  # shown once after a form; the address only carries the name
    "asked": "Sent. The assistant will start on it within a minute.",
    "contact": "Contact saved.",
    "reminder": "Reminder added.",
    "late_reminder": "Reminder added. It rings at the time you chose, which is outside the usual call hours.",
    "reminder_cancelled": "Reminder cancelled.",
    "schedule_cancelled": "Cancelled. The assistant will look at that errand again.",
    "errand_cancelled": "Cancelled. Nothing will be ordered, booked or sent.",
    "maybe_done": "This may already have gone through, so nothing was changed. Please check with them.",
    "paused": "Paused. Only urgent alerts still ring the family phone.",
    "resumed": "Resumed. Waiting work continues now.",
    "stopped": "Stopped. No new call is placed. A call that is already going on is not cut off.",
    "started": "Calls have started again. Waiting work continues now.",
    "gone": "That was already finished or cancelled. Nothing was changed.",
    "old_page": "That page was out of date. Nothing was changed. Please try again.",
}
TOO_FAST = "Too many tries. Please wait {} seconds and try again."

router = APIRouter()
templates = Jinja2Templates(FOLDER / "templates")
templates.env.filters |= {"hide_numbers": words.hide_numbers, "mask": words.mask}

Family = Annotated[dict, Depends(auth.family)]
FamilyForm = Annotated[dict, Depends(auth.family_form)]
OperatorForm = Annotated[dict, Depends(auth.operator_form)]
Text = Annotated[str, Form()]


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
        "contacts": views.contacts_page,
        "history": views.history_page,
    }[name](v, *args)
    return show(
        request,
        name,
        400 if problem else 200,
        here=name,
        csrf=session["csrf"],
        person=v.person["name"],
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
    login = clean(login)[:200]
    if not auth.token_matches(auth.read_cookie(request, "family"), csrf):
        return _login_page(request, "family", SAID["old_page"], 400)
    with db.transaction() as tx:
        person = tx.execute(
            "select id, family_password_hash as hash from people where family_login = %s", [login]
        ).fetchone()
    stored = person and person["hash"]
    if wait := auth.seconds_to_wait(request, "family", login, stored):
        return _login_page(request, "family", TOO_FAST.format(wait), 429)
    if not auth.password_matches(password[:1000], stored):
        return _login_page(request, "family", "The login and password do not match.", 401)
    answer = RedirectResponse("/", 303, HEADERS)
    auth.start_session(request, answer, "family", login, stored, person["id"])
    return answer


@router.post("/logout")
def log_out(session: FamilyForm):
    answer = RedirectResponse("/login", 303, HEADERS)
    answer.delete_cookie("family")
    return answer


def _login_page(request: Request, who: auth.Who, problem: str = "", status_code: int = 200) -> HTMLResponse:
    session = auth.read_cookie(request, who)
    csrf = session.get("csrf") or auth.secrets.token_urlsafe(24)
    answer = show(request, "login", status_code, who=who, csrf=csrf, problem=problem)
    if not session:
        auth.set_token(request, answer, who, csrf)
    return answer


# ---- pages
@router.get("/")
def now_page(request: Request, session: Family):
    with db.transaction() as tx:
        return person_page(request, session, "now", tx)


@router.get("/plans")
def plans_page(request: Request, session: Family):
    with db.transaction() as tx:
        return person_page(request, session, "plans", tx)


@router.get("/contacts")
def contacts_page(request: Request, session: Family):
    with db.transaction() as tx:
        return person_page(request, session, "contacts", tx)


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
        actions.submit_request(tx, session["id"], text, channel="web", from_role="family", trust="family")
    return go("/", "asked")


@router.post("/contacts")
def add_contact(request: Request, session: FamilyForm, name: Text = "", phone: Text = "", kind: Text = ""):
    form = {"name": clean(name), "phone": clean(phone), "kind": clean(kind)}
    with db.transaction() as tx:
        if problem := _contact_problem(tx, session["id"], **form):
            return person_page(request, session, "contacts", tx, problem=problem, form=form)
        kind = form["kind"].lower() or "other"
        actions.add_contact(tx, session["id"], form["name"], form["phone"], source="family", kind=kind)
    return go("/contacts", "contact")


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
