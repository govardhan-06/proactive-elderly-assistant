"""Turns time into work: reminders, alerts nobody has heard, the daily review, and anything left waiting.

It runs every 30 seconds and may overlap itself: every change is made under the person's lock or is unique.
"""

import logging
from calendar import monthrange
from collections.abc import Callable
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from psycopg import errors

from app import actions, clock, db, guard, providers
from app.config import DEMO_LOGIN
from app.db import Tx

REVIEW_AT = time(9)
REMINDER_GAP = timedelta(minutes=10)
ALERT_GAP = timedelta(minutes=5)
ALERT_LASTS = timedelta(hours=24)
TRIES = 3
UNKNOWN_HEARD_A_DAY = 5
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
        _greet_again,
        _send_waiting_work,
        _tell_provider_who_we_know,
    ):
        _safely(step)


def scan_soon() -> None:
    """After a commit: do not wait up to 30 seconds. If the queue is down, the next scan does it."""
    from app import tasks  # it imports this module

    try:
        tasks.scan.apply_async(expires=SCAN_SECONDS)
    except Exception:
        log.exception("could not ask for a scan")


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
            "select r.*, p.timezone, p.family_login from reminders r join people p on p.id = r.person_id"
            " where r.id = %s and r.active and r.next_at <= %s",
            [reminder_id, now],
        ).fetchone()
        if reminder is None:
            return
        fired, following = _last_and_next(reminder, now)
        if reminder["family_login"] == DEMO_LOGIN:  # nobody to ring, so no alert that nobody answered
            tx.execute("update reminders set next_at = %s where id = %s", [following, reminder_id])
            return
        if reminder["pending_since"] or fired != reminder["next_at"]:
            _missed(tx, reminder, "A reminder came round again before the last one was heard.")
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
    "select r.id, r.person_id, r.text, r.tries, calls.last_at from reminders r"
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
            # some may ring outside call hours and some may not; one that may is enough
            for row in ready:
                verdict = guard.may_contact(tx, person_id, phone, "tell_elder", reminder_id=row["id"])
                if verdict.status == "yes":
                    break
            if verdict.status == "never":
                for row in ready:
                    _give_up(tx, row)
            if verdict.status != "yes":
                return
            call = tx.execute(
                "insert into conversations (person_id, purpose, other_number, try, state, cost_paise)"
                " values (%s, 'tell_elder', %s, %s, 'queued', %s) returning id",
                [person_id, phone, row["tries"] + 1, guard.worst_cost_paise("tell_elder")],
            ).fetchone()
        for row in ready:
            tx.execute(
                "insert into topics (conversation_id, person_id, reminder_id) values (%s, %s, %s)"
                " on conflict do nothing",
                [call["id"], person_id, row["id"]],
            )


def _missed(tx: Tx, reminder: dict, text: str) -> None:
    """Its own words go in the evidence: the agent reads the text of an event as ours."""
    evidence = {"reminder": reminder["text"]}
    actions.record_event(tx, reminder["person_id"], "reminder_missed", text, level="amber", evidence=evidence)


def _give_up(tx: Tx, reminder: dict) -> None:
    _missed(tx, reminder, "A reminder could not be given: nobody answered. Please pass it on.")
    tx.execute(
        "update reminders set pending_since = null, tries = 0, active = next_at is not null where id = %s",
        [reminder["id"]],
    )


# ---- red alerts --------------------------------------------------------------------

# Alerts of one kind share a call, about the newest. Those a stranger caused by ringing us (a caller who is
# not her) are counted per number and day: an emergency rings until somebody answers, at most 3 times, a
# fraud once. Numbers that are not in her contacts also share a ceiling. None of it touches her own alerts.
STRANGER = "coalesce(({0}.evidence->>'stranger')::boolean, false)"
UNKNOWN = STRANGER + " and not coalesce(({0}.evidence->>'known_number')::boolean, false)"
CALLER = "case when " + STRANGER + " then {0}.evidence->>'number' else '' end"
UNHEARD_ALERTS = (
    "select e.*, p.family_phone, calls.newest_try from"
    f" (select distinct on (person_id, kind, {STRANGER.format('events')}, {CALLER.format('events')})"
    f"   id, person_id, kind, {STRANGER.format('events')} as stranger, {UNKNOWN.format('events')} as unknown,"
    f"   {CALLER.format('events')} as caller from events"
    "   where level = 'red' and kind in ('emergency', 'fraud') and created_at > %(day_ago)s"
    f"   order by person_id, kind, {STRANGER.format('events')}, {CALLER.format('events')}, id desc) e"
    " join people p on p.id = e.person_id"
    " cross join lateral (select count(*) filter (where c.state <> 'cancelled') as tries,"
    "   coalesce(max(c.try), 0) as newest_try, coalesce(bool_or(c.heard), false) as heard,"
    "   max(coalesce(c.ended_at, c.started_at)) filter (where c.state <> 'cancelled') as last_at,"
    "   coalesce(bool_or(c.state in ('queued', 'starting', 'active')"
    "     or (c.state = 'ended' and c.result = 'connected' and c.read_at is null)), false) as coming"
    "   from conversations c join events about on about.id = c.event_id"
    "   where about.id = e.id or (e.stranger and about.person_id = e.person_id and about.kind = e.kind"
    f"     and {STRANGER.format('about')} and about.evidence->>'number' = e.caller"
    "     and coalesce(c.ended_at, c.started_at, 'infinity') > %(day_ago)s)) calls"
    " where p.family_phone is not null and not calls.heard and not calls.coming"
    " and calls.tries < case when e.stranger and e.kind = 'fraud' then 1 else %(tries)s end"
    " and (calls.last_at is null or calls.last_at <= %(gap_ago)s)"
    " and (not e.unknown or %(ceiling)s > (select count(*) from conversations c"
    "   join events about on about.id = c.event_id where about.person_id = e.person_id and c.heard"
    f"   and {UNKNOWN.format('about')} and coalesce(c.ended_at, c.started_at) > %(day_ago)s))"
)


def _unheard() -> dict:
    now = clock.now()
    return {
        "day_ago": now - ALERT_LASTS,
        "tries": TRIES,
        "gap_ago": now - ALERT_GAP,
        "ceiling": UNKNOWN_HEARD_A_DAY,
    }


def _ring_family() -> None:
    # her own emergency first, whatever strangers do
    for row in _rows(UNHEARD_ALERTS + " order by e.stranger, e.kind = 'emergency' desc, e.id", _unheard()):
        _safely(_ring_family_about, row["person_id"], row["id"])


def _ring_family_about(person_id: int, event_id: int) -> None:
    with db.transaction() as tx:
        db.lock_person(tx, person_id)
        alert = tx.execute(
            UNHEARD_ALERTS + " and e.id = %(event)s", _unheard() | {"event": event_id}
        ).fetchone()
        if alert is None:
            return
        phone = alert["family_phone"]
        if alert["kind"] == "emergency" and not alert["stranger"]:
            tx.execute(  # a less urgent alert still waiting for that phone gives way, and comes back later
                "update conversations c set state = 'cancelled', cost_paise = 0,"
                " cancel_reason = 'an emergency goes first' from events e where e.id = c.event_id"
                " and c.other_number = %s and c.state = 'queued'"
                f" and (e.kind <> 'emergency' or {STRANGER.format('e')})",
                [phone],
            )
        verdict = guard.may_contact(tx, person_id, phone, "tell_family", event_id=event_id)
        if verdict.status != "yes":
            return
        tx.execute(
            "insert into conversations (person_id, purpose, other_number, event_id, try, state, cost_paise)"
            " values (%s, 'tell_family', %s, %s, %s, 'queued', %s)",
            [person_id, phone, event_id, alert["newest_try"] + 1, guard.worst_cost_paise("tell_family")],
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
            "select id, timezone from people where (paused_until is null or paused_until <= %s)"
            " and family_login is distinct from %s",
            [now, DEMO_LOGIN],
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


def _greet_again() -> None:
    """One more try an hour after a hello call that nobody answered."""
    for row in _rows(
        "select v.id from providers v join conversations c on c.hello_to = v.id where v.greeted_at is null"
        " and v.blocked_at is null group by v.id having count(*) = 1 and bool_and(c.state = 'ended')"
        " and max(c.ended_at) <= %s",
        [clock.now() - timedelta(hours=1)],
    ):
        with db.transaction() as tx:
            providers.greet(tx, row["id"])


def _send_waiting_work() -> None:
    now = clock.now()
    for task, query in (
        ("deliver", "select id from conversations where state = 'queued' order by purpose = 'hello', id"),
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
