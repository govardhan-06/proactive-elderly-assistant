"""How an errand ended, worked out from facts. The model never chooses it."""

from datetime import timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from app import actions, clock, errand_types
from app.config import settings
from app.db import Tx
from app.state import ErrandFacts

MAX_UNANSWERED = 3
MAX_UNCLEAR = 2
MAX_LATER = 2
ALERTS = {
    "unknown": "amber",
    "fraud": "red",
    "stopped_unsure": "amber",
    "needs_family": "amber",
    "not_approved": "amber",
    "unreachable": "amber",
}


def acceptable(errand: ErrandFacts) -> bool:
    """Whether her yes to the newest offer could be acted on at all."""
    amount = errand.offer_amount_paise
    commits = errand_types.load()[errand.kind].commits
    return errand.offer_kind in commits and (amount is None or amount <= settings.max_amount_rs * 100)


def work_out(errand: ErrandFacts, giving_up: bool = False) -> str | None:
    """None while it can still go on. giving_up: name what one failed try already shows."""
    unanswered = 1 if giving_up else MAX_UNANSWERED
    unclear = 1 if giving_up else MAX_UNCLEAR
    later = 1 if giving_up else MAX_LATER
    if errand.kind not in errand_types.load():
        return "needs_family"
    if errand.commitment == "confirmed":
        return "done"
    if errand.commitment == "unknown":
        return "unknown"
    if errand.talking:
        return None
    if errand.commitment == "placing":
        if errand.commit_unsure:
            return "unknown"
        return "unreachable" if errand.commit_failed >= unanswered else None
    if errand.commitment == "not_placed":
        return "unreachable"
    if errand.commitment == "refused":
        return "refused"
    if errand.fraud != "no":
        return "fraud" if errand.fraud == "yes" else "stopped_unsure"
    if errand.commitment == "superseded" and errand.offer_id in (None, errand.commitment_offer_id):
        return "refused"
    if errand.she_said_no:
        return "declined"
    if errand.service_said == "refused":
        return "refused"
    if errand.offer_id and not acceptable(errand):
        return "needs_family"
    if errand.needs_details:
        tries = errand.asked_details
        if tries.unanswered >= unanswered or tries.unclear >= unclear:
            return "needs_family" if errand.contact_id is None else "not_approved"
        return None
    if errand.offer_id:
        tries = errand.asked_offer
        given_up = tries.unanswered >= unanswered or tries.unclear >= unclear
        return "not_approved" if given_up and not errand.consent else None
    if errand.service_said == "answer" and not errand.yes_first:
        return "answered"
    tries = errand.asked_service
    if tries.unclear >= unclear:
        return "needs_family" if tries.no_price else "unclear"
    return "unreachable" if tries.unanswered >= unanswered or tries.later >= later else None


def save(tx: Tx, person_id: int, errand: ErrandFacts, outcome: str) -> None:
    """Before she is told, so that a crash cannot lose it."""
    now = clock.now()
    tx.execute("update errands set outcome = %s where id = %s", [outcome, errand.id])
    if outcome in ("unreachable", "needs_family"):
        tx.execute(
            "update commitments set status = 'not_placed', updated_at = %s"
            " where errand_id = %s and status = 'placing'",
            [now, errand.id],
        )
    tx.execute(
        "update wakeups set status = 'cancelled'"
        " where errand_id = %s and status = 'pending' and reason = 'scheduled'",
        [errand.id],
    )
    if outcome == "done" and errand.memory_id:
        _expect_next(tx, person_id, errand)
    if not tx.execute(  # whoever read the call may already have raised it, and family is rung per alert
        "select 1 from events where errand_id = %s and kind = %s", [errand.id, outcome]
    ).fetchone():
        text = f"{errand.goal}: {outcome.replace('_', ' ')}"
        level = ALERTS.get(outcome, "info")
        actions.record_event(tx, person_id, outcome, text, level=level, errand_id=errand.id)


def close(tx: Tx, errand_id: int) -> None:
    tx.execute("update errands set status = 'closed', closed_at = %s where id = %s", [clock.now(), errand_id])


def _expect_next(tx: Tx, person_id: int, errand: ErrandFacts) -> None:
    """Moves the supply's due date on by how long it lasts, or clears it when nobody knows."""
    supply = tx.execute(
        "select due_on, data->>'lasts_days' as lasts, p.timezone from memory m join people p"
        " on p.id = m.person_id where m.id = %s and person_id = %s",
        [errand.memory_id, person_id],
    ).fetchone()
    due_on, lasts = None, supply["lasts"] or ""
    if lasts.isdecimal() and 0 < int(lasts) <= 3660:
        today = clock.now().astimezone(ZoneInfo(supply["timezone"])).date()
        due_on = max(supply["due_on"] or today, today) + timedelta(days=int(lasts))
    paid = {}
    if errand.offer_amount_paise and not errand.offer_is_limit:
        paid = {"last_price_rs": f"{errand.offer_amount_paise / 100:.2f}".removesuffix(".00")}
    tx.execute(
        "update memory set due_on = %s, contact_id = coalesce(contact_id, %s), data = data || %s"
        " where id = %s",
        [due_on, errand.contact_id, Jsonb(paid), errand.memory_id],
    )
