"""Who may be contacted, and when. Plain rules, no model."""

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from app import clock
from app.config import settings
from app.contracts import Purpose, Verdict
from app.db import FOREVER, Tx

PAISE_PER_MINUTE = 390
LONGEST_CALL_MINUTES = {"ask_service": 3, "commit": 3}  # 5 for her or her family


class BadNumber(ValueError):
    """Not an Indian mobile or landline number. The message never holds the number."""


def normal_number(text: str) -> str:
    """+91 and 10 digits, or BadNumber. Emergency, toll-free and premium numbers are refused."""
    digits = re.sub(r"[\s().-]", "", text)
    digits = re.sub(r"^00", "+", digits)
    if digits.startswith("+"):
        if not digits.startswith("+91"):
            raise BadNumber("only Indian phone numbers can be used")
        digits = digits[3:]
    elif len(digits) == 12:
        digits = digits.removeprefix("91")
    if len(digits) == 11:
        digits = digits.removeprefix("0")
    if not re.fullmatch(r"(11|[2-9][0-9])[0-9]{8}", digits):
        raise BadNumber("not a 10-digit Indian mobile or landline number")
    return f"+91{digits}"


def worst_cost_paise(purpose: Purpose) -> int:
    """Goes into conversations.cost_paise when a call is queued; the real cost replaces it, 0 if cancelled."""
    return LONGEST_CALL_MINUTES.get(purpose, 5) * PAISE_PER_MINUTE


def block_number(tx: Tx, number: str, direction: str, reason: str) -> bool:
    """direction is 'in' or 'out'. False, and nothing blocked, for the number of a registered
    person or their family: a caller can fake it, and a block would stop red alerts."""
    number = normal_number(number)
    if tx.execute("select 1 from people where %s in (phone, family_phone)", [number]).fetchone():
        return False
    tx.execute(
        "insert into blocked_numbers (phone, direction, reason) values (%s, %s, %s) on conflict do nothing",
        [number, direction, reason],
    )
    return True


def may_contact(
    tx: Tx,
    person_id: int,
    number: str,
    purpose: Purpose,
    errand_id: int | None = None,
    reminder_id: int | None = None,
    *,
    event_id: int | None = None,
    conversation_id: int | None = None,
) -> Verdict:
    """May we ring `number` for this person now?

    event_id: the alert a tell_family call is about; a red one skips her hours, pause and caps.
    conversation_id: the row being delivered, so that it does not count against itself.
    "not_now" is a delay and never a failed try. Its `until` is in her timezone, db.FOREVER while she is
    paused with no end, and None when it depends on another call or on pause_everything.
    """
    try:
        number = normal_number(number)
    except BadNumber as error:
        return Verdict(status="never", reason=str(error))
    ids = {"person": person_id, "number": number, "errand": errand_id, "self": conversation_id}
    person = tx.execute("select timezone, paused_until from people where id = %(person)s", ids).fetchone()
    if person is None:
        raise LookupError(f"no person {person_id}")

    if reason := _never(tx, ids, purpose):
        return Verdict(status="never", reason=reason)

    if tx.execute("select is_on from switches where name = 'pause_everything'").fetchone()["is_on"]:
        return Verdict(status="not_now", reason="everything is paused")

    if not _is_red_alert(tx, person_id, purpose, event_id):
        any_hour = _is_her_own_reminder(tx, person_id, purpose, reminder_id)
        now = clock.now().astimezone(ZoneInfo(person["timezone"]))
        reason, until = _wait(tx, ids, purpose, now, person["paused_until"], any_hour)
        if until > now:
            return Verdict(status="not_now", reason=reason, until=until)

    if tx.execute(
        "select 1 from conversations where other_number = %(number)s and purpose <> 'inbound'"
        " and state in ('queued', 'starting', 'active') and id is distinct from %(self)s::bigint",
        ids,
    ).fetchone():
        return Verdict(status="not_now", reason="another call to that number is waiting or running")
    return Verdict(status="yes")


def _never(tx: Tx, ids: dict, purpose: Purpose) -> str | None:
    number = ids["number"]
    if settings.sarvam_phone_number and number == normal_number(settings.sarvam_phone_number):
        return "that is our own number"
    if settings.dial_mode == "test_phones":
        allowed = {normal_number(phone) for phone in settings.test_phones.split(",") if phone.strip()}
        if number not in allowed:
            return "not one of the test phones"
    service = purpose in ("ask_service", "commit")
    # a number blocked before it was registered is still hers or her family's to be rung on
    if tx.execute(
        "select 1 from blocked_numbers where phone = %(number)s and direction = 'out' and (%(service)s or"
        " not exists (select 1 from people where id = %(person)s and %(number)s in (phone, family_phone)))",
        ids | {"service": service},
    ).fetchone():
        return "that number is blocked"
    if service and tx.execute("select 1 from people where phone = %(number)s", ids).fetchone():
        return "that number belongs to a registered person"
    if ids["errand"] is not None:
        made = tx.execute(
            "select count(*) as n from conversations where errand_id = %(errand)s and purpose <> 'inbound'"
            " and state <> 'cancelled' and id is distinct from %(self)s::bigint",
            ids,
        ).fetchone()["n"]
        kept_for_telling_her = 1 if purpose in ("ask_service", "commit", "ask_elder") else 0
        if made >= settings.max_calls_per_errand - kept_for_telling_her:
            return "this errand has used all its calls"
    return None


def _is_red_alert(tx: Tx, person_id: int, purpose: Purpose, event_id: int | None) -> bool:
    return purpose == "tell_family" and bool(
        tx.execute(
            "select 1 from events where id = %s and person_id = %s and level = 'red'", [event_id, person_id]
        ).fetchone()
    )


def _is_her_own_reminder(tx: Tx, person_id: int, purpose: Purpose, reminder_id: int | None) -> bool:
    return purpose == "tell_elder" and bool(
        tx.execute(
            "select 1 from reminders where id = %s and person_id = %s and created_by = 'person'",
            [reminder_id, person_id],
        ).fetchone()
    )


def _wait(
    tx: Tx, ids: dict, purpose: Purpose, now: datetime, paused_until: datetime | None, any_hour: bool
) -> tuple[str, datetime]:
    """The first moment her pause, the daily caps and her call hours all allow; `now` if they do already."""
    if paused_until == FOREVER:
        return "she is paused", FOREVER
    reason, until = "", now
    if paused_until and paused_until > now:
        reason, until = "she is paused", paused_until.astimezone(now.tzinfo)
    midnight = datetime.combine(now.date() + timedelta(days=1), time(), now.tzinfo)
    if until < midnight and _cap_reached(tx, ids, purpose, midnight - timedelta(days=1)):
        reason, until = "the daily limit is reached", midnight
    opens, closes = settings.call_window
    if not any_hour and not opens <= until.time() < closes:
        day = until.date() + timedelta(days=until.time() >= closes)
        reason, until = reason or "outside call hours", datetime.combine(day, opens, now.tzinfo)
    return reason, until


def _cap_reached(tx: Tx, ids: dict, purpose: Purpose, since: datetime) -> bool:
    """Calls count on the day they started; waiting ones count now. Inbound calls cost money but are not
    calls we made. shortcut: two people queued at the same instant can pass the shared cap by one call,
    lock the switches row here if that ever matters."""
    used = tx.execute(
        "select count(*) filter (where person_id = %(person)s and purpose <> 'inbound') as calls,"
        " coalesce(sum(cost_paise) filter (where person_id = %(person)s), 0) as hers,"
        " coalesce(sum(cost_paise), 0) as everybodys"
        " from conversations where state <> 'cancelled' and id is distinct from %(self)s::bigint"
        " and (state in ('queued', 'starting', 'active')"
        "      or coalesce(started_at, ended_at, created_at) >= %(since)s)",
        ids | {"since": since},
    ).fetchone()
    cost = worst_cost_paise(purpose)
    return (
        used["calls"] >= settings.max_calls_per_person_per_day
        or used["hers"] + cost > settings.max_spend_rs_per_person_per_day * 100
        or used["everybodys"] + cost > settings.max_spend_rs_per_day * 100
    )
