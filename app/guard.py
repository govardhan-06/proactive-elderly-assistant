"""Who may be contacted, and when. Plain rules, no model."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from app import clock, providers
from app.config import DEMO_SHOPS, settings
from app.contracts import Purpose, Verdict
from app.db import FOREVER, Tx
from app.numbers import BadNumber, normal_number

PAISE_PER_MINUTE = 390
REMINDER_WINDOW = timedelta(hours=1)  # three tries, at least 10 minutes apart
LONGEST_CALL_MINUTES = {"ask_service": 3, "commit": 3, "hello": 3}  # 5 for her or her family


def worst_cost_paise(purpose: Purpose) -> int:
    """Goes into conversations.cost_paise when a call is queued; the real cost replaces it, 0 if cancelled."""
    return LONGEST_CALL_MINUTES.get(purpose, 5) * PAISE_PER_MINUTE


def block_number(tx: Tx, number: str, direction: str, reason: str, report_id: int | None = None) -> bool:
    """direction is 'in' or 'out'. False, and nothing blocked, for the number of a registered
    person or their family: a caller can fake it, and a block would stop red alerts."""
    number = normal_number(number)
    if tx.execute("select 1 from people where %s in (phone, family_phone)", [number]).fetchone():
        return False
    tx.execute(
        "insert into blocked_numbers (phone, direction, reason, report_id) values (%s, %s, %s, %s)"
        " on conflict do nothing",
        [number, direction, reason, report_id],
    )
    return True


NOBODY = {"phone": None, "family_phone": None, "timezone": "Asia/Kolkata", "paused_until": None}


def may_contact(
    tx: Tx,
    person_id: int | None,
    number: str,
    purpose: Purpose,
    errand_id: int | None = None,
    reminder_id: int | None = None,
    *,
    event_id: int | None = None,
    conversation_id: int | None = None,
) -> Verdict:
    """May we ring `number` for this person now?

    The number must be the one that purpose rings: hers, her family's, or one of her contacts'.
    person_id is None only for "hello", which rings a provider who has joined.
    event_id: the alert a tell_family call is about; a red one skips her hours, her pause and every cap.
    reminder_id: one that she or her family set, not the agent, may ring outside call hours within an hour
    of the chosen time, counted from reminders.pending_since. A moved call waits for call hours.
    conversation_id: the row being delivered, so that it does not count against itself.
    "not_now" is a delay and never a failed try. Its `until` is in her timezone, db.FOREVER while she is
    paused with no end, and None when it depends on another call or on pause_everything.
    """
    try:
        number = normal_number(number)
    except BadNumber as error:
        return Verdict(status="never", reason=str(error))
    ids = {"person": person_id, "number": number, "errand": errand_id, "self": conversation_id}
    person = tx.execute(
        "select phone, family_phone, timezone, paused_until from people where id = %(person)s", ids
    ).fetchone()
    if purpose == "hello":
        person = NOBODY
    if person is None:
        raise LookupError(f"no person {person_id}")

    red_alert = _is_red_alert(tx, person_id, purpose, event_id)
    if reason := _never(tx, ids, purpose, person, red_alert):
        return Verdict(status="never", reason=reason)

    if tx.execute("select is_on from switches where name = 'pause_everything'").fetchone()["is_on"]:
        return Verdict(status="not_now", reason="everything is paused")

    if not red_alert:
        now = clock.now().astimezone(ZoneInfo(person["timezone"]))
        any_hour = purpose == "tell_elder" and _is_chosen_time(tx, person_id, reminder_id, now)
        reason, until = _wait(tx, ids, purpose, now, person["paused_until"], any_hour)
        if until > now:
            return Verdict(status="not_now", reason=reason, until=until)

    if tx.execute(
        "select 1 from conversations where purpose <> 'inbound' and"
        " case when %(rings)s <> '' and other_number like %(demo)s then %(rings)s else other_number end"
        " = %(rung)s"
        " and state in ('queued', 'starting', 'active') and id is distinct from %(self)s::bigint"
        " and (purpose <> 'hello' or state <> 'queued')",
        ids | {"rings": settings.demo_shop_phone, "demo": f"{DEMO_SHOPS}%", "rung": settings.rings(number)},
    ).fetchone():
        return Verdict(status="not_now", reason="another call to that number is waiting or running")
    return Verdict(status="yes")


def _never(tx: Tx, ids: dict, purpose: Purpose, person: dict, red_alert: bool) -> str | None:
    number = ids["number"]
    if number == settings.sarvam_phone_number:
        return "that is our own number"
    if settings.dial_mode == "test_phones" and settings.rings(number) not in settings.test_phones.split(","):
        return "not one of the test phones"
    if purpose in ("ask_elder", "tell_elder"):
        if number != person["phone"]:
            return "that is not the person's number"
    elif purpose == "tell_family":
        if number != person["family_phone"]:
            return "that is not the family's number"
    elif purpose in ("ask_service", "commit"):
        if reason := _never_a_service(tx, ids):
            return reason
    elif purpose == "hello":
        if not tx.execute(
            "select 1 from providers v where phone = %(number)s and blocked_at is null and not exists"
            " (select 1 from blocked_numbers b where b.phone = v.phone and direction = 'out')"
            " and not exists (select 1 from people p where p.phone = v.phone)",
            ids,
        ).fetchone():
            return "nobody we may ring has joined with that number"
    else:
        return "not a call we place"
    return None


def _never_a_service(tx: Tx, ids: dict) -> str | None:
    """The block list is only for services: her own and her family's number must always be reachable."""
    if tx.execute("select 1 from people where phone = %(number)s", ids).fetchone():
        return "that number belongs to a registered person"
    if not tx.execute(
        "select 1 from contacts where person_id = %(person)s and phone = %(number)s", ids
    ).fetchone():
        return "that number is not one of their contacts"
    if tx.execute(
        "select 1 from blocked_numbers where phone = %(number)s and direction = 'out'", ids
    ).fetchone():
        return "that number is blocked"
    if providers.is_stopped(tx, ids["person"], ids["number"]):
        return "they reported that provider, or we blocked it"
    return None


def _is_red_alert(tx: Tx, person_id: int, purpose: Purpose, event_id: int | None) -> bool:
    return purpose == "tell_family" and bool(
        tx.execute(
            "select 1 from events where id = %s and person_id = %s and level = 'red'", [event_id, person_id]
        ).fetchone()
    )


def _is_chosen_time(tx: Tx, person_id: int, reminder_id: int | None, now: datetime) -> bool:
    reminder = tx.execute(
        "select coalesce(pending_since, next_at) as chosen from reminders"
        " where id = %s and person_id = %s and created_by in ('person', 'family')",
        [reminder_id, person_id],
    ).fetchone()
    if reminder is None or reminder["chosen"] is None:
        return False
    chosen = reminder["chosen"].astimezone(now.tzinfo)
    # the same day: the daily limit starts again at midnight, and must not ring her then
    return chosen <= now <= chosen + REMINDER_WINDOW and chosen.date() == now.date()


def _wait(
    tx: Tx, ids: dict, purpose: Purpose, now: datetime, paused_until: datetime | None, any_hour: bool
) -> tuple[str, datetime]:
    """The first moment her pause, the daily caps and her call hours all allow; `now` if they do already."""
    if paused_until == FOREVER:
        return "calls are paused", FOREVER
    reason, until = "", now
    if paused_until and paused_until > now:
        reason, until = "calls are paused", paused_until.astimezone(now.tzinfo)
    midnight = datetime.combine(now.date() + timedelta(days=1), time(), now.tzinfo)
    if until < midnight and _budget_is_spent(tx, ids, purpose, midnight - timedelta(days=1)):
        reason, until = "the daily limit is reached", midnight
    opens, closes = settings.call_window
    if not (any_hour and until == now) and not opens <= until.time() < closes:
        day = until.date() + timedelta(days=until.time() >= closes)
        reason, until = reason or "outside call hours", datetime.combine(day, opens, now.tzinfo)
    return reason, until


def _budget_is_spent(tx: Tx, ids: dict, purpose: Purpose, since: datetime) -> bool:
    """What all calls together may cost in a day. A call counts on the day it started, a waiting one now.
    shortcut: two people queued at the same instant can pass it by one call, lock the switches row here if
    that ever matters."""
    spent = tx.execute(
        "select coalesce(sum(cost_paise), 0) as paise from conversations"
        " where state <> 'cancelled' and id is distinct from %(self)s::bigint"
        " and (purpose <> 'hello' or state <> 'queued')"  # it waits behind everybody's calls
        " and (state in ('queued', 'starting', 'active')"
        "      or coalesce(started_at, ended_at, created_at) >= %(since)s)",
        ids | {"since": since},
    ).fetchone()["paise"]
    return spent + worst_cost_paise(purpose) > settings.max_spend_rs_per_day * 100
