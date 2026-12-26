"""Plain changes shared by the agent's tools, the web page and result handling.

Each takes an open transaction and never commits. Ids of another person's rows are refused.
"""

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from psycopg.types.json import Jsonb

from app import clock
from app.contracts import MemoryDraft, ReminderDraft
from app.db import FOREVER, Tx, lock_person
from app.guard import normal_number


def record_event(
    tx: Tx,
    person_id: int | None,
    kind: str,
    text: str,
    *,
    level: Literal["info", "amber", "red"] = "info",
    errand_id: int | None = None,
    conversation_id: int | None = None,
    evidence: dict[str, Any] | None = None,
) -> int:
    """A line of history. Amber and red are alerts for the family; person_id None is for the operator only."""
    return tx.execute(
        "insert into events (person_id, kind, text, level, errand_id, conversation_id, evidence, created_at)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s) returning id",
        [
            person_id,
            kind,
            text,
            level,
            errand_id,
            conversation_id,
            Jsonb(evidence) if evidence else None,
            clock.now(),
        ],
    ).fetchone()["id"]


def submit_request(
    tx: Tx,
    person_id: int,
    text: str,
    *,
    channel: Literal["phone", "web"],
    from_role: Literal["person", "family"],
    conversation_id: int | None = None,
) -> int:
    """Something somebody asked for, and the one wake-up that will deal with it."""
    request_id = tx.execute(
        "insert into requests (person_id, channel, from_role, text, conversation_id)"
        " values (%s, %s, %s, %s, %s) returning id",
        [person_id, channel, from_role, text, conversation_id],
    ).fetchone()["id"]
    tx.execute(
        "insert into wakeups (person_id, request_id, reason, dedupe_key, due_at)"
        " values (%s, %s, 'request', %s, %s)",
        [person_id, request_id, f"request:{request_id}", clock.now()],
    )
    return request_id


def add_contact(
    tx: Tx,
    person_id: int,
    name: str,
    phone: str,
    *,
    source: Literal["setup", "person", "family", "found"],
    kind: str = "other",
) -> int:
    """A number she already has keeps its row; only setup or family may rename it. Raises BadNumber."""
    phone = normal_number(phone)
    tx.execute(
        "insert into contacts (person_id, name, kind, phone, source) values (%s, %s, %s, %s, %s)"
        " on conflict (person_id, phone) do update"
        " set name = excluded.name, kind = excluded.kind, source = excluded.source, provider_id = null"
        " where excluded.source in ('setup', 'family')",
        [person_id, name, kind, phone, source],
    )
    return tx.execute(
        "select id from contacts where person_id = %s and phone = %s", [person_id, phone]
    ).fetchone()["id"]


def add_memory(
    tx: Tx,
    person_id: int,
    memory: MemoryDraft,
    *,
    source: Literal["setup", "family", "conversation"],
    contact_id: int | None = None,
    source_conversation_id: int | None = None,
) -> int:
    """Replaces what was stored under the same key. The old row stays, inactive."""
    tx.execute(
        "update memory set active = false where person_id = %s and lower(key) = lower(%s) and active",
        [person_id, memory.key],
    )
    return tx.execute(
        "insert into memory (person_id, kind, key, value, data, due_on, expires_on, source, contact_id,"
        " source_conversation_id) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
        [
            person_id,
            memory.kind,
            memory.key,
            memory.value,
            Jsonb(memory.data),
            memory.due_on,
            memory.expires_on,
            source,
            contact_id,
            source_conversation_id,
        ],
    ).fetchone()["id"]


def forget_memory(tx: Tx, person_id: int, memory_id: int) -> bool:
    """False if she has no such active memory."""
    changed = tx.execute(
        "update memory set active = false where id = %s and person_id = %s and active", [memory_id, person_id]
    )
    return changed.rowcount == 1


def add_reminder(
    tx: Tx, person_id: int, reminder: ReminderDraft, *, created_by: Literal["person", "agent", "family"]
) -> int:
    if reminder.at.tzinfo is None:
        raise ValueError("a reminder time needs a timezone")
    return tx.execute(
        "insert into reminders (person_id, text, repeat, next_at, ends_on, task, created_by)"
        " values (%s, %s, %s, %s, %s, %s, %s) returning id",
        [
            person_id,
            reminder.text,
            reminder.repeat,
            reminder.at,
            reminder.ends_on,
            Jsonb(reminder.task.model_dump(mode="json")) if reminder.task else None,
            created_by,
        ],
    ).fetchone()["id"]


def cancel_reminder(tx: Tx, person_id: int, reminder_id: int) -> bool:
    """False if she has no such active reminder. One already added to a queued call keeps its topic:
    whoever builds the wording skips inactive reminders."""
    changed = tx.execute(
        "update reminders set active = false, pending_since = null"
        " where id = %s and person_id = %s and active",
        [reminder_id, person_id],
    )
    tx.execute(
        "update wakeups set status = 'cancelled'"
        " where reminder_id = %s and person_id = %s and status = 'pending'",
        [reminder_id, person_id],
    )
    return changed.rowcount == 1


def pause(tx: Tx, person_id: int, until: datetime = FOREVER) -> None:
    """No calls for her until then, or until resumed. Never shortens a pause: resume first."""
    tx.execute(
        "update people set paused_until = greatest(paused_until, %s) where id = %s", [until, person_id]
    )


def resume(tx: Tx, person_id: int) -> None:
    """Work the pause put off is due again now; if it is still too early it is simply put off again."""
    tx.execute("update people set paused_until = null where id = %s", [person_id])
    tx.execute(
        "update wakeups set due_at = least(due_at, %s)"
        " where person_id = %s and status = 'pending' and reason = 'deferred'",
        [clock.now(), person_id],
    )


def stop_everything(tx: Tx) -> None:
    """No call for anybody until start_everything. The agents' waiting work is put off with no end."""
    tx.execute("update switches set is_on = true where name = 'pause_everything'")


def start_everything(tx: Tx) -> None:
    """Turn the switch off here, not in SQL: this also wakes what the stop put off."""
    tx.execute("update switches set is_on = false where name = 'pause_everything'")
    tx.execute(
        "update wakeups set due_at = %s"
        " where status = 'pending' and reason = 'deferred' and due_at = 'infinity'",
        [clock.now()],
    )


def defer(tx: Tx, person_id: int, until: datetime) -> None:
    """One pending `deferred` wake-up per person, at the earliest time asked for."""
    tx.execute(
        "insert into wakeups (person_id, reason, dedupe_key, due_at) values (%s, 'deferred', %s, %s)"
        " on conflict (person_id) where status = 'pending' and reason = 'deferred'"
        " do update set due_at = least(wakeups.due_at, excluded.due_at)",
        [person_id, f"deferred:{uuid4()}", until],
    )


def cancel_errand(tx: Tx, person_id: int, errand_id: int) -> bool:
    """True: it is closed and nothing will be ordered, booked or sent. False: a commit may already have
    happened, so nothing changed and the family has an alert."""
    errand = _lock_errand(tx, person_id, errand_id)
    if _alert_if_committed(tx, errand):
        return False
    if errand["status"] == "open":
        _close_as_cancelled(tx, person_id, errand_id)
    return True


def restart_errand(
    tx: Tx, person_id: int, errand_id: int, new_details: dict[str, str], item_id: int | None
) -> int | None:
    """Cancels the errand and opens a copy with new_details on top of the old ones. A change they asked for on
    a call is their word for the new one; after one from the page they are asked. Returns the new id, or None
    when a commit may already have happened: then nothing changed and the family has an alert. ValueError if
    it is closed."""
    errand = _lock_errand(tx, person_id, errand_id)
    if _alert_if_committed(tx, errand):
        return None
    if errand["status"] == "closed":
        raise ValueError("this errand is already closed")
    _close_as_cancelled(tx, person_id, errand_id)
    asked = tx.execute(
        "select r.conversation_id from items i join requests r on r.id = i.request_id where i.id = %s",
        [item_id],
    ).fetchone()
    asked_in = asked and asked["conversation_id"]
    new_id = tx.execute(
        "insert into errands (person_id, kind, goal, details, contact_id, memory_id, memory_due_on,"
        " reminder_id, item_id, after_errand_id, replaces_errand_id, started_by, wants, confirmed_at,"
        " asked_in) select person_id, kind, goal, details || %s, contact_id, memory_id, memory_due_on,"
        " reminder_id, %s, after_errand_id, id, started_by, wants,"
        " case when %s::bigint is not null then %s end, %s"
        " from errands where id = %s returning id",
        [Jsonb(new_details), item_id, asked_in, clock.now(), asked_in, errand_id],
    ).fetchone()["id"]
    tx.execute(
        "update items set after_errand_id = %s where after_errand_id = %s and status = 'open'",
        [new_id, errand_id],
    )
    return new_id


def _lock_errand(tx: Tx, person_id: int, errand_id: int) -> dict:
    lock_person(tx, person_id)  # the agent holds this while it adds a commitment
    errand = tx.execute(
        "select id, person_id, status from errands where id = %s and person_id = %s for update",
        [errand_id, person_id],
    ).fetchone()
    if errand is None:
        raise LookupError(f"person {person_id} has no errand {errand_id}")
    return errand


def _alert_if_committed(tx: Tx, errand: dict) -> bool:
    """Whether a commit connected or may have. Locks the calls, so none can start until we are done."""
    calls = tx.execute(
        "select commitment_id, state, result from conversations where errand_id = %s order by id for update",
        [errand["id"]],
    ).fetchall()
    live = tx.execute(
        "select m.id, m.status, c.name from commitments m join contacts c on c.id = m.contact_id"
        " where m.errand_id = %s and m.status in ('placing', 'confirmed', 'unknown')",
        [errand["id"]],
    ).fetchone()
    if live is None:
        return False
    may_have_connected = any(
        call["state"] in ("starting", "active", "lost") or call["result"] == "connected"
        for call in calls
        if call["commitment_id"] == live["id"]
    )
    if live["status"] == "placing" and not may_have_connected:
        return False
    kind = "cancel_after_commit"
    if not tx.execute(
        "select 1 from events where errand_id = %s and kind = %s", [errand["id"], kind]
    ).fetchone():
        text = f"Someone asked to cancel. Please check with {live['name']}."
        record_event(tx, errand["person_id"], kind, text, level="amber", errand_id=errand["id"])
    return True


def _close_as_cancelled(tx: Tx, person_id: int, errand_id: int) -> None:
    now = clock.now()
    cancelled = tx.execute(
        "update conversations set state = 'cancelled', cost_paise = 0, cancel_reason = 'errand cancelled'"
        " where errand_id = %s and state = 'queued' returning id",
        [errand_id],
    ).fetchall()
    if tx.execute(  # it would also have told her something else, which now needs another call
        "select 1 from topics where conversation_id = any(%s) and errand_id is distinct from %s",
        [[call["id"] for call in cancelled], errand_id],
    ).fetchone():
        defer(tx, person_id, now)
    tx.execute(
        "update commitments set status = 'not_placed', updated_at = %s"
        " where errand_id = %s and status = 'placing'",
        [now, errand_id],
    )
    tx.execute(
        "update wakeups set status = 'cancelled'"
        " where errand_id = %s and status = 'pending' and reason = 'scheduled'",
        [errand_id],
    )
    tx.execute(
        "update errands set status = 'closed', outcome = 'cancelled', closed_at = %s where id = %s",
        [now, errand_id],
    )
