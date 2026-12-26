"""Places queued calls and takes in what comes back. Decides nothing about consent, errands or what is next.

A call is sent at most once. From the moment its row is `starting` it may have been placed, so anything
unclear is looked up by `ref`, never sent again. `claimed_until` on a `starting` or `active` row is when
`look_up` is due; on an inbox row, when it may be processed again.
"""

import hashlib
import logging
import math
import secrets
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from app import actions, channels, clock, db, guard, results
from app.agent import wording
from app.channels import known_callers, sarvam
from app.config import settings
from app.contracts import ConversationResult, Outgoing, SendRefused

log = logging.getLogger(__name__)

TO_SERVICES = ("ask_service", "commit")
LOOKUPS = 3
YES_LASTS = timedelta(hours=12)  # the same limit as the agent's
TRIES_BEFORE_ALERT = 5  # about 10 minutes
# A call to us may hold a "cancel", so it is tried hourly for longer than a yes given before it can last.
INBOUND_TRIES = TRIES_BEFORE_ALERT + 13
TRIES_FOR_ORIGINAL = 3
HUNG_UP_S = 5


# ---- sending -------------------------------------------------------------------
def deliver(conversation_id: int, build: Callable[[db.Tx, int], Outgoing] | None = None) -> None:
    """`build` replaces agent.wording.build, for scripts/call.py."""
    channel = channels.get_channel()  # first: a missing setting must not use up the call
    call = _claim(conversation_id)
    if call is None:
        return
    try:
        out = _prepare(call, build or wording.build)
    except getattr(wording, "NothingToSay", ()):  # the agent's wording module brings it
        with db.transaction() as tx:
            _cancel(tx, call, "nothing left to say")
            _wake(tx, call, "cancelled")
        return
    except Exception as error:
        log.error("conversation %s could not be prepared: %s", conversation_id, _describe(error))
        _not_placed(call)
        return
    try:
        provider_id = channel.start(out)
    except SendRefused as error:
        log.warning("conversation %s was refused: %s", conversation_id, error)
        _not_placed(call)
        return
    except Exception as error:
        log.warning("conversation %s may have been placed: %s", conversation_id, _describe(error))
        return  # look_up finds out
    with db.transaction() as tx:
        tx.execute(
            "update conversations set state = 'active', provider_id = %s"
            " where id = %s and state = 'starting'",
            [provider_id, conversation_id],
        )


def _claim(conversation_id: int) -> dict | None:
    """The row, now `starting`, if it may go out now. Otherwise None, with something coming next."""
    with db.transaction() as tx:
        call = tx.execute(
            "select person_id from conversations where id = %s and purpose <> 'inbound'", [conversation_id]
        ).fetchone()
        if call is None:
            return None
        db.lock_person(tx, call["person_id"])
        call = tx.execute(
            "select *, ref::text from conversations where id = %s and state = 'queued' for update",
            [conversation_id],
        ).fetchone()
        if call is None:
            return None
        if call["purpose"] == "commit":
            if _yes_is_too_old(tx, call):
                _cancel(tx, call, "the yes is too old")
                _wake(tx, call, "cancelled")
                return None
            if _her_call_is_waiting(tx, call["person_id"]):
                return None  # she may have changed her mind; the scan tries again
        verdict = guard.may_contact(
            tx,
            call["person_id"],
            call["other_number"],
            call["purpose"],
            call["errand_id"],
            _chosen_reminder(tx, conversation_id),
            event_id=call["event_id"],
            conversation_id=conversation_id,
        )
        if verdict.status == "yes":
            minutes = guard.LONGEST_CALL_MINUTES.get(call["purpose"], 5) + 3
            now = clock.now()
            tx.execute(
                "update conversations set state = 'starting', started_at = %s, claimed_until = %s"
                " where id = %s",
                [now, now + timedelta(minutes=minutes), conversation_id],
            )
            return call
        if verdict.status == "not_now" and verdict.until is None:
            return None  # everything is paused; the scan tries again
        _cancel(tx, call, verdict.reason)
        if verdict.status == "not_now":
            actions.defer(tx, call["person_id"], verdict.until)
        else:
            _wake(tx, call, "cancelled")
        return None


def _cancel(tx: db.Tx, call: dict, reason: str) -> None:
    """Only while it certainly was not placed."""
    tx.execute(
        "update conversations set state = 'cancelled', cost_paise = 0, cancel_reason = %s,"
        " started_at = null, claimed_until = null where id = %s",
        [reason, call["id"]],
    )


def _yes_is_too_old(tx: db.Tx, call: dict) -> bool:
    """Then nothing was placed, unless an earlier call for the same yes may have done it."""
    old = tx.execute(
        "select 1 from commitments m join consents s on s.id = m.consent_id"
        " where m.id = %s and s.created_at <= %s",
        [call["commitment_id"], clock.now() - YES_LASTS],
    ).fetchone()
    if old:
        tx.execute(
            "update commitments set status = 'not_placed', updated_at = %(now)s"
            " where id = %(id)s and status = 'placing' and not exists (select 1 from conversations"
            "   where commitment_id = %(id)s"
            "   and (state in ('starting', 'active', 'lost') or result = 'connected'))",
            {"now": clock.now(), "id": call["commitment_id"]},
        )
    return bool(old)


def _her_call_is_waiting(tx: db.Tx, person_id: int) -> bool:
    return bool(
        tx.execute(
            "select 1 from inbox i join people p on p.id = %s"
            " where i.processed_at is null and i.dedupe_key like 'inbound:%%'"
            " and right(regexp_replace(coalesce(i.payload->>'user_phone_number', i.payload->>'other_number'),"
            "   '[^0-9]', '', 'g'), 10) = right(p.phone, 10)",
            [person_id],
        ).fetchone()
    )


def _chosen_reminder(tx: db.Tx, conversation_id: int) -> int | None:
    row = tx.execute(
        "select r.id from topics t join reminders r on r.id = t.reminder_id"
        " where t.conversation_id = %s and r.created_by in ('person', 'family') and r.active"
        " order by r.pending_since desc nulls last limit 1",
        [conversation_id],
    ).fetchone()
    return row and row["id"]


def _prepare(call: dict, build: Callable[[db.Tx, int], Outgoing]) -> Outgoing:
    """Who is rung and why comes from the row that was checked, never from the wording."""
    with db.transaction() as tx:
        out = build(tx, call["id"])
        fixed = {
            "ref": call["ref"],
            "purpose": "family_alert" if call["event_id"] else call["purpose"],
        }
        if call["purpose"] not in ("ask_elder", "tell_elder"):
            fixed["known_facts"] = ""
        out = out.model_copy(
            update={
                "ref": call["ref"],
                "agent": "connector" if call["purpose"] in TO_SERVICES else "elder",
                "to_number": call["other_number"],
                "variables": out.variables | fixed,
                "webhook_token": secrets.token_urlsafe(32),
            }
        )
        tx.execute(
            "update conversations set variables = %s, token_hash = %s where id = %s",
            [Jsonb(out.variables), hashlib.sha256(out.webhook_token.encode()).hexdigest(), call["id"]],
        )
    return out


def _not_placed(call: dict) -> None:
    _take_in(call, ConversationResult(ref=call["ref"], other_number=call["other_number"], result="failed"))


def look_up(conversation_id: int) -> None:
    """For a call whose result has not come: found, or `lost` after three tries."""
    with db.transaction() as tx:
        call = tx.execute(
            "select *, ref::text from conversations where id = %s and state in ('starting', 'active')"
            " and claimed_until <= %s for update",
            [conversation_id, clock.now()],
        ).fetchone()
        if call is None:
            return
        if call["lookups"] < LOOKUPS:
            tx.execute(
                "update conversations set lookups = lookups + 1, claimed_until = %s where id = %s",
                [clock.now() + timedelta(minutes=1), conversation_id],
            )
    result = None
    if call["lookups"] < LOOKUPS:
        try:
            # created_at is real time, as the provider's is, and always before the call
            result = channels.get_channel().lookup(call["ref"], call["created_at"])
        except Exception as error:
            log.warning("looking up conversation %s failed: %s", conversation_id, _describe(error))
    if result is not None and result.other_number == call["other_number"]:
        _take_in(call, result)
    elif call["lookups"] + 1 >= LOOKUPS:
        _give_up(call)


def _give_up(call: dict) -> None:
    """Result handling reads `lost` from the row; `failed` is only there because a result needs a value."""
    result = ConversationResult(ref=call["ref"], other_number=call["other_number"], result="failed")
    with db.transaction() as tx:
        lost = tx.execute(
            "update conversations set state = 'lost', ended_at = %s"
            " where id = %s and state in ('starting', 'active')",
            [clock.now(), call["id"]],
        )
        if not lost.rowcount:
            return
        payload = result.model_dump(mode="json")
        inbox_id = receive(tx, "lookup", f"lost:{call['id']}", call["id"], payload)
    if inbox_id:
        process_inbox(inbox_id)


def _take_in(call: dict, result: ConversationResult) -> None:
    with db.transaction() as tx:
        payload = result.model_dump(mode="json")
        inbox_id = receive(tx, "lookup", f"outbound:{call['ref']}", call["id"], payload)
    if inbox_id:
        process_inbox(inbox_id)


def _wake(tx: db.Tx, call: dict, why: str) -> None:
    """For a call that ends without a result to handle. The key leaves a later real result its own wake-up."""
    tx.execute(
        "insert into wakeups (person_id, errand_id, conversation_id, reason, dedupe_key, due_at)"
        " values (%s, %s, %s, 'conversation_ended', %s, %s) on conflict (dedupe_key) do nothing",
        [call["person_id"], call["errand_id"], call["id"], f"{why}:{call['id']}", clock.now()],
    )


# ---- receiving -----------------------------------------------------------------
def receive(
    tx: db.Tx, source: str, key: str, conversation_id: int | None, payload: dict[str, Any]
) -> int | None:
    """Saves a delivery. None if this call's result was already saved, whatever way it came."""
    row = tx.execute(
        "insert into inbox (source, dedupe_key, conversation_id, payload) values (%s, %s, %s, %s)"
        " on conflict (dedupe_key) do nothing returning id",
        [source, key, conversation_id, Jsonb(payload)],
    ).fetchone()
    return row and row["id"]


def process_inbox(inbox_id: int) -> None:
    now = clock.now()
    with db.transaction() as tx:
        row = tx.execute(
            "update inbox set claimed_until = %s, attempts = attempts + 1"
            " where id = %s and processed_at is null and (claimed_until is null or claimed_until <= %s)"
            " returning *",
            [now + timedelta(minutes=30), inbox_id, now],  # outlasts the slowest AI replies
        ).fetchone()
    if row is None:
        return
    try:
        if row["source"] == "alert":
            results.handle_alert(inbox_id)
        else:
            _record(row)
    except Exception as error:
        _try_later(row, _describe(error))
        return
    with db.transaction() as tx:
        tx.execute(
            "update inbox set processed_at = %s, payload = null, error = null where id = %s",
            [clock.now(), inbox_id],
        )


class WordsNotReady(Exception):
    """The call connected, but what was said is not there yet."""


def _record(row: dict) -> None:
    """Ends the conversation, then has its meaning worked out. Safe to repeat."""
    inbound = row["dedupe_key"].startswith("inbound:")
    with db.transaction() as tx:
        call = tx.execute(
            "select state, other_number from conversations where id = %s", [row["conversation_id"]]
        ).fetchone()
    if row["dedupe_key"].startswith("lost:"):
        if call["state"] == "lost":  # otherwise the real result came after all
            result = ConversationResult.model_validate(row["payload"])
            results.handle_result(row["conversation_id"], result)
        return
    if row["source"] == "webhook" and inbound:
        result = sarvam.read_inbound(row["payload"])
    elif row["source"] == "webhook":
        result = sarvam.read_outbound(row["payload"], call["other_number"])
    else:
        result = ConversationResult.model_validate(row["payload"])
    result = _with_original_text(row, result)
    offset = timedelta(hours=settings.clock_offset_hours)  # provider times are real; ours may be moved
    result.started_at = result.started_at and result.started_at + offset
    result.ended_at = result.ended_at and result.ended_at + offset
    with db.transaction() as tx:
        if inbound:
            conversation_id, ignored = _record_inbound(tx, result)
            tx.execute("update inbox set conversation_id = %s where id = %s", [conversation_id, row["id"]])
        else:
            conversation_id, ignored = row["conversation_id"], False
            tx.execute(
                "update conversations set state = 'ended', result = %s, duration_s = %s, cost_paise = %s,"
                " interaction_id = %s, provider_id = coalesce(provider_id, %s),"
                " started_at = coalesce(%s, started_at), ended_at = %s, claimed_until = null"
                " where id = %s and state in ('starting', 'active', 'lost')",
                [
                    result.result,
                    result.duration_s,
                    _cost_paise(result),
                    result.interaction_id,
                    result.provider_id,
                    result.started_at,
                    result.ended_at or clock.now(),
                    conversation_id,
                ],
            )
    if ignored:
        return
    if result.result == "connected" and not 0 < result.duration_s < HUNG_UP_S:
        # our greeting is always said, so no words at all means they are still being written down
        complete = result.turns and all(turn.original for turn in result.turns)
        if not result.turns or (not complete and row["attempts"] < TRIES_FOR_ORIGINAL):
            raise WordsNotReady
    results.handle_result(conversation_id, result)


def _record_inbound(tx: db.Tx, result: ConversationResult) -> tuple[int, bool]:
    """The conversation, and whether its words are ignored. A blocked number that is now a registered
    person's or their family's is heard: anybody can fake a number to get it blocked."""
    number = result.other_number
    person = tx.execute("select id from people where phone = %s", [number]).fetchone()
    ignored = tx.execute(
        "select 1 from blocked_numbers where phone = %(n)s and direction = 'in'"
        " and not exists (select 1 from people where %(n)s in (phone, family_phone))",
        {"n": number},
    ).fetchone()
    tx.execute(
        "insert into conversations (person_id, purpose, other_number, state, result, interaction_id,"
        " duration_s, cost_paise, started_at, ended_at)"
        " values (%s, 'inbound', %s, 'ended', 'connected', %s, %s, %s, %s, %s)"
        " on conflict (interaction_id) do nothing",
        [
            person and person["id"],
            number,
            result.interaction_id,
            result.duration_s,
            _cost_paise(result),
            result.started_at,
            result.ended_at or clock.now(),
        ],
    )
    conversation = tx.execute(
        "select id from conversations where interaction_id = %s", [result.interaction_id]
    ).fetchone()
    return conversation["id"], bool(ignored)


def _with_original_text(row: dict, result: ConversationResult) -> ConversationResult:
    """Webhooks may carry English only; the lookups have both. Without them the English is used."""
    if result.result != "connected" or (result.turns and all(turn.original for turn in result.turns)):
        return result
    try:
        channel = channels.get_channel()
        if result.inbound:
            since = row["received_at"] - timedelta(hours=1)
            same = [r for r in channel.recent_inbound(since) if r.interaction_id == result.interaction_id]
            found = same[0] if same else None
        else:
            found = (
                channel.lookup(result.ref, row["received_at"] - timedelta(hours=1)) if result.ref else None
            )
    except Exception as error:
        log.warning("no original text for inbox row %s: %s", row["id"], _describe(error))
        return result
    return result.model_copy(update={"turns": sarvam.join_turns(result.turns, found.turns if found else [])})


def _try_later(row: dict, error: str) -> None:
    log.error("inbox row %s, try %s: %s", row["id"], row["attempts"], error)
    tries = INBOUND_TRIES if row["dedupe_key"].startswith("inbound:") else TRIES_BEFORE_ALERT
    late = row["attempts"] >= TRIES_BEFORE_ALERT
    wait = timedelta(hours=1) if late else timedelta(minutes=row["attempts"])
    now = clock.now()
    with db.transaction() as tx:
        saved = tx.execute(
            "update inbox set claimed_until = %s, error = %s where id = %s returning conversation_id",
            [now + wait, error, row["id"]],
        ).fetchone()
        call = tx.execute(
            "select id, person_id, errand_id from conversations where id = %s", [saved["conversation_id"]]
        ).fetchone() or {"id": None, "person_id": None}
        if row["attempts"] == TRIES_BEFORE_ALERT:
            text = "We could not work out what was said on a call. Please check with them."
            actions.record_event(
                tx, call["person_id"], "call_unread", text, level="amber", conversation_id=call["id"]
            )
        if row["attempts"] < tries:
            return
        tx.execute("update inbox set processed_at = %s, payload = null where id = %s", [now, row["id"]])
        if row["source"] == "alert":
            return  # the call's own result is still to be read
        tx.execute(  # with no reading: it counts as unclear, and nothing waits for it any longer
            "update conversations set read_at = %s where id = %s and state = 'ended' and read_at is null",
            [now, call["id"]],
        )
        if call["person_id"]:
            _wake(tx, call, "unread")


def poll_inbound() -> None:
    """Every 3 minutes: incoming calls whose webhook never came, then changes to the known callers."""
    try:
        # shortcut: a day back, look further if we can be down for longer
        for result in channels.get_channel().recent_inbound(datetime.now(UTC) - timedelta(days=1)):
            with db.transaction() as tx:
                key = f"inbound:{result.interaction_id}"
                inbox_id = receive(tx, "poll", key, None, result.model_dump(mode="json"))
            if inbox_id:
                process_inbox(inbox_id)
    finally:
        known_callers.sync()


def _cost_paise(result: ConversationResult) -> int:
    """Rs 3.50 for each started minute and Rs 0.20 for each started half minute; free if not connected."""
    if result.result != "connected":
        return 0
    return math.ceil(result.duration_s / 60) * 350 + math.ceil(result.duration_s / 30) * 20


def _describe(error: Exception) -> str:
    """Its type and place. Never its message, which can quote a number or what somebody said."""
    where = traceback.extract_tb(error.__traceback__)[-1]
    return f"{type(error).__name__} at {where.filename.rsplit('/', 1)[-1]}:{where.lineno}"
