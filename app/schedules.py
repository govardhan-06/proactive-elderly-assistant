"""Turns time into work: reminders, alerts nobody has heard, the daily review, and anything left waiting.

It runs every 30 seconds and may overlap itself: every change is made under the person's lock or is unique.
"""

import logging
from calendar import monthrange
from collections.abc import Callable
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from psycopg import errors

from app import actions, clock, db, guard
from app.db import Tx

REVIEW_AT = time(9)
REMINDER_GAP = timedelta(minutes=10)
ALERT_GAP = timedelta(minutes=5)
ALERT_LASTS = timedelta(hours=24)
TRIES = 3
SCAN_SECONDS = 30

log = logging.getLogger(__name__)


def scan() -> None:
    for step in (
        _reopen_abandoned_wakeups,
        _expire_memory,
        _fire_reminders,
        _ring_family,
        _ring_reminders,
        _daily_reviews,
        _send_waiting_work,
        _tell_provider_who_we_know,
    ):
        _safely(step)


def _safely(step: Callable, *args) -> None:
    """One bad row or a provider that is down must not stop everybody else's work."""
    try:
        step(*args)
    except errors.UniqueViolation:  # somebody else queued a call to that number first; next scan
        log.info("%s waits for another call", step.__name__)
    except Exception:
        log.exception("%s failed", step.__name__)


def _rows(query: str, values: list | dict | None = None) -> list[dict]:
    with db.transaction() as tx:
        return tx.execute(query, values).fetchall()


# ---- reminders ---------------------------------------------------------------------


def _fire_reminders() -> None:
    for row in _rows(
        "select id, person_id from reminders where active and next_at <= %s order by next_at", [clock.now()]
    ):
        _safely(_fire, row["person_id"], row["id"])


def _fire(person_id: int, reminder_id: int) -> None:
    now = clock.now()
    with db.transaction() as tx:
        db.lock_person(tx, person_id)
        reminder = tx.execute(
            "select r.*, p.timezone from reminders r join people p on p.id = r.person_id"
            " where r.id = %s and r.active and r.next_at <= %s",
            [reminder_id, now],
        ).fetchone()
        if reminder is None:
            return
        fired, following = _last_and_next(reminder, now)
        if reminder["pending_since"] or fired != reminder["next_at"]:
            text = f"A reminder came round again before she heard the last one: {reminder['text']}"
            actions.record_event(tx, person_id, "reminder_missed", text, level="amber")
        tx.execute(
            "update reminders set pending_since = %s, tries = 0, next_at = %s where id = %s",
            [fired, following, reminder_id],
        )
        if reminder["task"]:
            _add_wakeup(
                tx, person_id, "reminder_due", f"reminder:{reminder_id}:{fired.isoformat()}", reminder_id
            )


def _last_and_next(reminder: dict, now: datetime) -> tuple[datetime, datetime | None]:
    """The newest time that has passed, and the one after it, at the same time of day where she lives."""
    start = reminder["next_at"].astimezone(ZoneInfo(reminder["timezone"]))
    fired, n = reminder["next_at"], 0
    while following := _repeat(start, reminder["repeat"], n := n + 1):
        if reminder["ends_on"] and following.date() > reminder["ends_on"]:
            return fired, None
        if following > now:
            return fired, following
        fired = following
    return fired, None


def _repeat(start: datetime, repeat: str, n: int) -> datetime | None:
    if repeat == "daily":
        return start + timedelta(days=n)
    if repeat == "weekly":
        return start + timedelta(weeks=n)
    if repeat == "monthly":
        # shortcut: after a short month a reminder for the 31st stays on that month's last day, because the
        # day she chose is not stored. Add a column for it when month-end reminders matter.
        years, month = divmod(start.month - 1 + n, 12)
        year, month = start.year + years, month + 1
        return start.replace(year=year, month=month, day=min(start.day, monthrange(year, month)[1]))
    return None


# a plain reminder is waiting when it fired, was not heard, and no call that carries it is still coming
WAITING_REMINDERS = (
    "select r.id, r.person_id, r.text, r.tries, r.created_by, calls.last_at from reminders r"
    " cross join lateral (select max(coalesce(c.ended_at, c.started_at)) as last_at,"
    "   coalesce(bool_or(c.state in ('queued', 'starting', 'active')"
    "     or (c.state = 'ended' and c.result = 'connected' and c.read_at is null)), false) as coming"
    "   from topics t join conversations c on c.id = t.conversation_id"
    "   where t.reminder_id = r.id and c.state <> 'cancelled') calls"
    " where r.active and r.task is null and r.pending_since is not null and not calls.coming"
)


def _ring_reminders() -> None:
    for person_id in sorted({row["person_id"] for row in _rows(WAITING_REMINDERS)}):
        _safely(_ring_her, person_id)


def _ring_her(person_id: int) -> None:
    now = clock.now()
    with db.transaction() as tx:
        db.lock_person(tx, person_id)
        ready = []
        for row in tx.execute(
            WAITING_REMINDERS + " and r.person_id = %s order by r.pending_since", [person_id]
        ).fetchall():
            if row["tries"] >= TRIES:
                _give_up(tx, row)
            elif row["last_at"] is None or row["last_at"] + REMINDER_GAP <= now:
                ready.append(row)
        if not ready:
            return
        phone = tx.execute("select phone from people where id = %s", [person_id]).fetchone()["phone"]
        call = tx.execute(  # locked, so that delivery cannot start it before our lines are in it
            "select id from conversations where person_id = %s and other_number = %s and state = 'queued'"
            " and purpose in ('ask_elder', 'tell_elder') for update",
            [person_id, phone],
        ).fetchone()
        if call is None:
            # one she chose herself may ring outside call hours, so ask about that one
            asked = next((row for row in ready if row["created_by"] == "person"), ready[0])
            verdict = guard.may_contact(tx, person_id, phone, "tell_elder", reminder_id=asked["id"])
            if verdict.status == "never":
                for row in ready:
                    _give_up(tx, row)
            if verdict.status != "yes":
                return
            call = tx.execute(
                "insert into conversations (person_id, purpose, other_number, try, state, cost_paise)"
                " values (%s, 'tell_elder', %s, %s, 'queued', %s) returning id",
                [person_id, phone, asked["tries"] + 1, guard.worst_cost_paise("tell_elder")],
            ).fetchone()
        for row in ready:
            tx.execute(
                "insert into topics (conversation_id, person_id, reminder_id) values (%s, %s, %s)"
                " on conflict do nothing",
                [call["id"], person_id, row["id"]],
            )


def _give_up(tx: Tx, reminder: dict) -> None:
    text = f"We could not reach her with this reminder. Please tell her: {reminder['text']}"
    actions.record_event(tx, reminder["person_id"], "reminder_missed", text, level="amber")
    tx.execute(
        "update reminders set pending_since = null, tries = 0, active = next_at is not null where id = %s",
        [reminder["id"]],
    )


# ---- red alerts --------------------------------------------------------------------

UNHEARD_ALERTS = (
    "select e.id, e.person_id, p.family_phone, calls.tries, calls.newest_try from events e"
    " join people p on p.id = e.person_id"
    " cross join lateral (select count(*) filter (where state <> 'cancelled') as tries,"
    "   coalesce(max(try), 0) as newest_try, coalesce(bool_or(heard), false) as heard,"
    "   max(coalesce(ended_at, started_at)) filter (where state <> 'cancelled') as last_at,"
    "   coalesce(bool_or(state in ('queued', 'starting', 'active')"
    "     or (state = 'ended' and result = 'connected' and read_at is null)), false) as coming"
    "   from conversations where event_id = e.id) calls"
    " where e.level = 'red' and e.kind in ('emergency', 'fraud') and e.created_at > %s"
    " and p.family_phone is not null and not calls.heard and not calls.coming and calls.tries < %s"
    " and (calls.last_at is null or calls.last_at <= %s)"
)


def _unheard() -> list:
    now = clock.now()
    return [now - ALERT_LASTS, TRIES, now - ALERT_GAP]


def _ring_family() -> None:
    # an emergency goes before a fraud when both wait for the same phone
    for row in _rows(UNHEARD_ALERTS + " order by e.kind = 'emergency' desc, e.id", _unheard()):
        _safely(_ring_family_about, row["person_id"], row["id"])


def _ring_family_about(person_id: int, event_id: int) -> None:
    with db.transaction() as tx:
        db.lock_person(tx, person_id)
        alert = tx.execute(UNHEARD_ALERTS + " and e.id = %s", [*_unheard(), event_id]).fetchone()
        if alert is None:
            return
        verdict = guard.may_contact(tx, person_id, alert["family_phone"], "tell_family", event_id=event_id)
        if verdict.status != "yes":
            return
        tx.execute(
            "insert into conversations (person_id, purpose, other_number, event_id, try, state, cost_paise)"
            " values (%s, 'tell_family', %s, %s, %s, 'queued', %s)",
            [
                person_id,
                alert["family_phone"],
                event_id,
                alert["newest_try"] + 1,
                guard.worst_cost_paise("tell_family"),
            ],
        )


# ---- the daily review, memory and wake-ups -----------------------------------------


def _add_wakeup(tx: Tx, person_id: int, reason: str, key: str, reminder_id: int | None = None) -> None:
    tx.execute(
        "insert into wakeups (person_id, reminder_id, reason, dedupe_key, due_at) values (%s, %s, %s, %s, %s)"
        " on conflict (dedupe_key) do nothing",
        [person_id, reminder_id, reason, key, clock.now()],
    )


def _daily_reviews() -> None:
    now = clock.now()
    with db.transaction() as tx:
        for person in tx.execute(  # a paused person gets no pile of old reviews when the pause ends
            "select id, timezone from people where paused_until is null or paused_until <= %s", [now]
        ).fetchall():
            local = now.astimezone(ZoneInfo(person["timezone"]))
            if local.time() >= REVIEW_AT:
                _add_wakeup(tx, person["id"], "daily_review", f"review:{person['id']}:{local.date()}")


def _expire_memory() -> None:
    with db.transaction() as tx:
        tx.execute(
            "update memory m set active = false from people p"
            " where p.id = m.person_id and m.active and m.expires_on < (%s at time zone p.timezone)::date",
            [clock.now()],
        )


def _reopen_abandoned_wakeups() -> None:
    """Whoever was working on it is gone. Giving up after too many attempts is up to run_wakeup."""
    now = clock.now()
    abandoned = "status = 'running' and claimed_until <= %s"
    for row in _rows(f"select id from wakeups where {abandoned}", [now]):
        with db.transaction() as tx:
            reopen = f"update wakeups set status = %s, claimed_until = null where id = %s and {abandoned}"
            try:
                with tx.transaction():
                    tx.execute(reopen, ["pending", row["id"], now])
            except errors.UniqueViolation:  # another one like it is already waiting
                tx.execute(reopen, ["cancelled", row["id"], now])


def _send_waiting_work() -> None:
    now = clock.now()
    for task, query in (
        ("deliver", "select id from conversations where state = 'queued' order by id"),
        # it may have been placed, so it is looked up and never sent again
        (
            "look_up",
            "select id from conversations where state in ('starting', 'active') and claimed_until <= %(now)s"
            " order by id",
        ),
        (
            "process_inbox",
            "select id from inbox where processed_at is null"
            " and coalesce(claimed_until, '-infinity') <= %(now)s"
            " order by id",
        ),
        (
            "run_wakeup",
            "select w.id from wakeups w join people p on p.id = w.person_id where w.status = 'pending'"
            " and greatest(w.due_at, p.paused_until) <= %(now)s order by w.due_at, w.id",
        ),
    ):
        for row in _rows(query, {"now": now}):
            _send(task, row["id"])


def _send(task: str, row_id: int) -> None:
    from app import tasks  # it imports this module

    # the next scan sends it again, so an old copy must not wait in the queue as well
    getattr(tasks, task).apply_async([row_id], expires=SCAN_SECONDS)


def _tell_provider_who_we_know() -> None:
    from app.channels import known_callers

    known_callers.sync()
