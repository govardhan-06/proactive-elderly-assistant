"""Turns a finished call into facts: what was asked for, placed, answered, heard, and what went wrong.

It writes facts and one wake-up. What to do next is the agent's choice, never made here.
Words from outside go into `evidence` or an answer, never into an event's text: the agent reads that.
"""

import re
import unicodedata
from collections.abc import Iterable
from datetime import datetime, timedelta
from itertools import accumulate
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from app import actions, clock, db, errand_types, guard, models, providers, schedules, state
from app.contracts import (
    ConversationResult,
    ErrandType,
    Item,
    ModelUnavailable,
    Reading,
    ReadInput,
    Safety,
    Turn,
)
from app.db import FOREVER, Tx
from app.numbers import BadNumber, normal_number

EMERGENCY_PAUSE = timedelta(hours=2)
COMMIT_TRIES = 3
REMINDER_TRIES = 3
LONGEST_CALL = timedelta(minutes=10)  # an alert from this number within it is about the same call
SERVICE = ("ask_service", "commit")
TO_HER = ("ask_elder", "tell_elder")


def handle_result(conversation_id: int, result: ConversationResult) -> None:
    """The conversation is already saved as ended or lost. Running it again changes nothing."""
    with db.transaction() as tx:
        conv = _conversation(tx, conversation_id)
        if conv["state"] not in ("ended", "lost"):
            raise ValueError(f"conversation {conversation_id} is still {conv['state']}")
        if conv["read_at"]:
            return
        if conv["purpose"] == "hello":  # nothing in it to read, and nobody's errand waits for it
            tx.execute("update conversations set read_at = %s where id = %s", [clock.now(), conversation_id])
            if conv["state"] == "ended" and conv["result"] == "connected":
                providers.greeted(tx, conv)
            return
        connected = conv["state"] == "ended" and conv["result"] == "connected"
        question = _read_input(tx, conv, result) if connected else None
    reading = _read(question) if question else None  # may take a while, so nothing is locked
    with db.transaction() as tx:
        person_id = conv["person_id"]
        if person_id is None and connected:
            person_id = _whose_message(tx, conv["other_number"], reading and reading.caller_claims)
        if person_id:
            db.lock_person(tx, person_id)
        conv = _conversation(tx, conversation_id, lock=True)
        if conv["read_at"]:
            return
        if connected:
            _connected(tx, conv, person_id, result.turns, reading)
        else:
            _not_connected(tx, conv)
    schedules.scan_soon()


def handle_alert(inbox_id: int) -> None:
    """A red alert raised by the voice agent. Its call may still be going on, or be long finished and read."""
    with db.transaction() as tx:
        payload = tx.execute("select payload from inbox where id = %s", [inbox_id]).fetchone()["payload"]
        if payload is None:
            return
        if payload["kind"] not in ("emergency", "fraud"):
            raise ValueError("an alert is an emergency or a fraud")
        conv = tx.execute(
            "select * from conversations where ref::text = %s or interaction_id = %s",
            [payload.get("ref") or None, payload.get("interaction_id") or None],
        ).fetchone()
        if conv and conv["purpose"] in (
            "tell_family",
            "hello",
        ):  # nobody in danger
            return
        if conv is None:  # a call to us has no row until it ends
            number = payload.get("number") or ""
            conv = {
                "id": None,
                "purpose": "inbound",
                "person_id": _person_with_phone(tx, number),
                "other_number": number,
                "interaction_id": payload.get("interaction_id"),
                "errand_id": None,
                "contact_id": None,
            }
        her = _is_her(tx, conv)
        if conv["person_id"] is None:
            conv["person_id"] = _whose_message(tx, conv["other_number"], None)
        if conv["person_id"]:
            db.lock_person(tx, conv["person_id"])
        _red_alert(tx, payload["kind"], conv, clock.now() - LONGEST_CALL, her)
    schedules.scan_soon()


# ---- before and during the judging -------------------------------------------------


def _conversation(tx: Tx, conversation_id: int, lock: bool = False) -> dict:
    query = "select * from conversations where id = %s" + (" for update" if lock else "")
    if not (conv := tx.execute(query, [conversation_id]).fetchone()):
        raise LookupError(f"no conversation {conversation_id}")
    return conv


def _person_with_phone(tx: Tx, number: str) -> int | None:
    row = tx.execute("select id from people where phone = %s", [_tidy_number(number)]).fetchone()
    return row and row["id"]


def _tidy_number(number: str) -> str:
    try:
        return normal_number(number)
    except BadNumber:  # hidden, or from abroad
        return number


def _is_her(tx: Tx, conv: dict) -> bool:
    """A call we placed to her, or one from her own number. Who really spoke is another question."""
    if conv["purpose"] == "inbound":
        return conv["person_id"] is not None and conv["person_id"] == _person_with_phone(
            tx, conv["other_number"]
        )
    return conv["purpose"] in TO_HER


def _read_input(tx: Tx, conv: dict, result: ConversationResult) -> ReadInput:
    person = tx.execute("select * from people where id = %s", [conv["person_id"]]).fetchone()
    errand = state.errand_view(tx, conv["errand_id"]) if conv["errand_id"] else None
    kind = errand_types.load().get(errand.kind) if errand else None
    contact = tx.execute("select name from contacts where id = %s", [conv["contact_id"]]).fetchone()
    about_her: dict[str, Any] = {}
    if person and _is_her(tx, conv):  # only a call with her may refer to these
        ids = [person["id"]]
        about_her = {
            "contacts": providers.contacts_to_use(tx, person["id"]),
            "errands": [
                state.errand_view(tx, row["id"])
                for row in tx.execute(
                    "select id from errands where person_id = %s and status = 'open' order by id", ids
                ).fetchall()
            ],
            "memory": tx.execute(
                "select id, kind, key, value from memory where person_id = %s and active order by id", ids
            ).fetchall(),
            "reminders": tx.execute(
                "select id, text, repeat from reminders where person_id = %s and active order by id", ids
            ).fetchall(),
        }
    language = "English"
    if person:
        language = person["family_language"] if conv["purpose"] == "tell_family" else person["language"]
    return ReadInput(
        purpose=conv["purpose"],
        now=clock.now().astimezone(ZoneInfo(person["timezone"] if person else "Asia/Kolkata")),
        language=language,
        person_name=person and person["name"],
        turns=result.turns,
        output_variables=result.output_variables,
        errand=errand,
        errand_type=kind,
        contact_name=contact and contact["name"],
        **about_her,
    )


def _read(question: ReadInput) -> Reading | None:
    """None: the judge is down."""
    for _ in range(3):
        try:
            return models.get_models().read(question)
        except ModelUnavailable:
            continue
    return None


# ---- unknown callers ---------------------------------------------------------------


def _whose_message(tx: Tx, number: str, claims: str | None) -> int | None:
    """The one person a stranger's call is about: whoever they named, or whose only contact it is.
    None when that is not certain. shortcut: compares with every person's name, index it for many people."""
    owners = {
        row["person_id"]
        for row in tx.execute("select person_id from contacts where phone = %s", [_tidy_number(number)])
    }
    said = _words(claims or "")
    named = {
        row["id"]
        for row in tx.execute("select id, name from people")
        if (name := _words(row["name"]))
        and any(said[i : i + len(name)] == name for i in range(len(said) - len(name) + 1))
    }
    matches = (named & owners or named) if named else owners
    return matches.pop() if len(matches) == 1 else None


def _message_from_outside(tx: Tx, conv: dict, person_id: int | None, reading: Reading) -> None:
    contact = tx.execute(
        "select name from contacts where person_id = %s and phone = %s",
        [person_id, _tidy_number(conv["other_number"])],
    ).fetchone()
    who = contact["name"] if contact else "Someone we do not know"
    actions.record_event(
        tx,
        person_id,
        "caller_message",
        f"{who} rang and left a message.",
        level="amber" if person_id else "info",
        conversation_id=conv["id"],
        evidence={"claims": reading.caller_claims, "lines": _lines(reading)},
    )


# ---- a call that connected ---------------------------------------------------------


def _connected(tx: Tx, conv: dict, person_id: int | None, turns: list[Turn], read: Reading | None) -> None:
    her = _is_her(tx, conv)
    purpose = conv["purpose"]
    kind = None
    if conv["errand_id"]:
        errand = tx.execute("select kind from errands where id = %s", [conv["errand_id"]]).fetchone()
        kind = errand_types.load().get(errand["kind"])
    # without a judge a service is not trusted either
    reading = read or Reading(safety=Safety(fraud="unsure" if purpose in SERVICE else "no"))
    there = her and not reading.wrong_person
    heard = reading.heard and (there or purpose == "tell_family")
    tx.execute(
        "update conversations set person_id = %s, reading = %s, read_at = %s, heard = %s, reaction = %s"
        " where id = %s",
        [
            person_id,
            Jsonb(reading.model_dump(mode="json")),
            clock.now(),
            heard,
            ((reading.reaction if there else None) or "ignored") if conv["unprompted"] else None,
            conv["id"],
        ],
    )
    conv = conv | {"person_id": person_id}
    _save_usage(tx, conv, reading)
    if read is None:
        _not_checked(tx, conv, her)
    else:
        _safety(tx, conv, reading, her)

    if purpose in SERVICE:
        _look_for_leaks(tx, conv, turns)
    if purpose == "ask_service":
        _service_said(tx, conv, reading)
    elif purpose == "commit":
        _commit_said(tx, conv, reading)
    elif her:
        _told(tx, conv, heard)
        if there:
            _she_asked(tx, conv, reading)
        if there and purpose == "ask_elder":
            _details(tx, conv, reading, kind)
    elif purpose == "inbound":
        if read is not None and reading.safety.fraud == "no":
            _message_from_outside(tx, conv, person_id, reading)
        return  # a stranger's call is a line on the page; it never sets the agent to work
    _wake(tx, conv)


def _save_usage(tx: Tx, conv: dict, reading: Reading) -> None:
    for use in reading.usage:
        tx.execute(
            "insert into usage (person_id, errand_id, conversation_id, what, model, tokens_in, tokens_out,"
            " latency_ms, cost_paise) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                conv["person_id"],
                conv["errand_id"],
                conv["id"],
                use.what,
                use.model,
                use.tokens_in,
                use.tokens_out,
                use.latency_ms,
                use.cost_paise,
            ],
        )


def _wake(tx: Tx, conv: dict) -> bool:
    """One per call; False if it was there. A lost call that turns up after all gets a second one."""
    key = "lost" if conv["state"] == "lost" else "ended"
    return (
        tx.execute(
            "insert into wakeups (person_id, errand_id, conversation_id, reason, dedupe_key, due_at)"
            " values (%s, %s, %s, 'conversation_ended', %s, %s) on conflict (dedupe_key) do nothing",
            [conv["person_id"], conv["errand_id"], conv["id"], f"{key}:{conv['id']}", clock.now()],
        ).rowcount
        == 1
    )


def _lines(reading: Reading) -> list[dict]:
    return [line.model_dump() for line in reading.key_lines]


def _name(tx: Tx, person_id: int) -> str:
    return tx.execute("select name from people where id = %s", [person_id]).fetchone()["name"]


def _contact_name(tx: Tx, conv: dict) -> str:
    row = tx.execute("select name from contacts where id = %s", [conv["contact_id"]]).fetchone()
    return row["name"] if row else "a service"


# ---- danger ------------------------------------------------------------------------


def _safety(tx: Tx, conv: dict, reading: Reading, her: bool) -> None:
    safety, purpose = reading.safety, conv["purpose"]
    if purpose == "tell_family":  # they repeat our own alert back to us
        return
    evidence = {
        "line": safety.evidence and safety.evidence.model_dump(),
        "reason": safety.fraud_reason,
        "asked": [item.text for item in reading.items],
    }
    ended = conv["ended_at"] or clock.now()
    since = (conv["started_at"] or ended - LONGEST_CALL) - timedelta(minutes=1)
    if safety.emergency:
        _red_alert(tx, "emergency", conv, since, her, evidence)
    if safety.fraud == "no":
        return
    if safety.fraud == "yes" and not her:
        _red_alert(tx, "fraud", conv, since, her, evidence)
        report_id = None
        if purpose in SERVICE:
            why = safety.fraud_reason or "We stopped a call with them as a scam."
            report_id = providers.report(tx, conv["person_id"], conv["contact_id"], why, automatic=True)
        try:
            direction = "in" if purpose == "inbound" else "out"
            guard.block_number(tx, conv["other_number"], direction, "fraud on a call", report_id)
        except BadNumber:  # a hidden number cannot be blocked
            pass
        return
    if her:
        who = f"{_name(tx, conv['person_id'])}'s own phone"
    else:
        who = "someone we do not know" if purpose == "inbound" else _contact_name(tx, conv)
    actions.record_event(
        tx,
        conv["person_id"],
        "stopped_unsure",
        f"A call with {who} may not have been honest. Please check.",
        level="amber",
        errand_id=conv["errand_id"],
        conversation_id=conv["id"],
        evidence=evidence,
    )


def _red_alert(
    tx: Tx, kind: str, conv: dict, since: datetime, her: bool, evidence: dict | None = None
) -> None:
    """Once per call and kind, whether it was raised during the call or read afterwards, in any order.
    A call to us has no row until it ends, so the provider's id says which call it was, or else the number
    and the time. conv["id"] is None while it has no row."""
    person_id, inbound = conv["person_id"], conv["purpose"] == "inbound"
    number = _tidy_number(conv["other_number"])
    call = {
        "kind": kind,
        "person": person_id,
        "id": conv["id"],
        "interaction": conv["interaction_id"],
        "inbound": inbound,
        "number": number,
        "since": since,
    }
    if tx.execute(
        "select 1 from events where kind = %(kind)s and level = 'red'"
        " and person_id is not distinct from %(person)s::bigint and (conversation_id = %(id)s::bigint"
        " or evidence->>'interaction_id' = %(interaction)s::text"
        " or (%(inbound)s and (evidence->>'inbound')::boolean and evidence->>'number' = %(number)s"
        "   and created_at >= %(since)s"
        "   and (evidence->>'interaction_id' is null or %(interaction)s::text is null)))",
        call,
    ).fetchone():
        return
    if kind == "emergency" and her:
        actions.pause(tx, person_id, clock.now() + EMERGENCY_PAUSE)
    if kind == "emergency":
        text = "An unknown caller spoke of an emergency."
        if person_id:
            name = _name(tx, person_id)
            said = f"{name} may need help" if her else f"A caller said that {name} may need help"
            text = f"{said}. Please ring them now."
    elif conv["contact_id"]:
        text = f"We stopped a suspicious call with {_contact_name(tx, conv)}."
    else:
        text = "We stopped a suspicious caller."
    in_contacts = tx.execute(
        "select 1 from contacts where person_id = %s and phone = %s", [person_id, number]
    ).fetchone()
    about = {
        "number": number,
        "interaction_id": conv["interaction_id"],
        "inbound": inbound,
        "stranger": inbound and not her,  # the scan rings family less for these
        "known_number": in_contacts is not None,
    }
    actions.record_event(
        tx,
        person_id,
        kind,
        text,
        level="red",
        errand_id=conv["errand_id"],
        conversation_id=conv["id"],
        evidence=(evidence or {}) | about,
    )


def _not_checked(tx: Tx, conv: dict, her: bool) -> None:
    kind = "call_not_checked"
    if her:
        text = f"We couldn't check a call with {_name(tx, conv['person_id'])}. Please ring them."
    elif conv["purpose"] == "inbound":
        text = "We couldn't check a call from someone else."
    elif conv["purpose"] == "tell_family":
        text = "We couldn't check whether the family heard our message."
    else:
        text = f"We couldn't check this call with {_contact_name(tx, conv)}."
        if (
            conv["purpose"] == "ask_service"
        ):  # the outcome it leads to; the agent then adds no alert of its own
            kind = "stopped_unsure"
    actions.record_event(
        tx,
        conv["person_id"],
        kind,
        text,
        level="amber",
        errand_id=conv["errand_id"],
        conversation_id=conv["id"],
    )


# ---- what a service said -----------------------------------------------------------


def _service_said(tx: Tx, conv: dict, reading: Reading) -> None:
    if reading.safety.fraud != "no":
        return
    _contact_is_good(tx, conv)
    reply = reading.service
    if reply is None or not _is_open(tx, conv["errand_id"]):
        return
    if reply.result in ("answer", "refused") and reply.answer:
        tx.execute("update errands set answer = %s where id = %s", [reply.answer, conv["errand_id"]])


def _contact_is_good(tx: Tx, conv: dict) -> None:
    tx.execute(
        "update contacts set used_at = coalesce(used_at, %s) where id = %s", [clock.now(), conv["contact_id"]]
    )


def _is_open(tx: Tx, errand_id: int) -> bool:
    return (
        tx.execute("select 1 from errands where id = %s and status = 'open'", [errand_id]).fetchone()
        is not None
    )


def _commit_said(tx: Tx, conv: dict, reading: Reading) -> None:
    """Anything but a plain confirmed, or not placed, is `unknown`: it may have been placed."""
    reply = reading.commit
    said = reply.result if reply and reading.safety.fraud == "no" else "unclear"
    status = {"confirmed": "confirmed", "refused": "refused", "changed": "refused"}.get(said, "unknown")
    if reading.safety.fraud == "yes":  # whatever they said, nothing with them counts as ordered
        status = "not_placed"
    if reading.safety.fraud == "no":
        _contact_is_good(tx, conv)
    if not _settle(tx, conv, status, reading):
        return
    if status == "unknown":
        return
    _correct(tx, conv, status)
    if reply is None:
        return
    tx.execute(
        "update commitments set amount_paise = %s, when_text = %s where id = %s",
        [reply.amount_paise, reply.when_text, conv["commitment_id"]],
    )
    if reply.answer:
        tx.execute("update errands set answer = %s where id = %s", [reply.answer, conv["errand_id"]])


def _settle(tx: Tx, conv: dict, status: str, reading: Reading | None = None) -> bool:
    """False: it was settled before. `unknown` is not settled, so a late result can still explain it."""
    evidence = reading and reading.commit and reading.commit.evidence
    return (
        tx.execute(
            "update commitments set status = %s, evidence = %s, updated_at = %s"
            " where id = %s and status in ('placing', 'unknown')",
            [status, Jsonb(evidence.model_dump()) if evidence else None, clock.now(), conv["commitment_id"]],
        ).rowcount
        == 1
    )


def _correct(tx: Tx, conv: dict, status: str) -> None:
    """The outcome was already saved without knowing this, and she may have been told so. Clearing it lets
    the agent work it out and tell her again; left alone, she might order a second time."""
    errand = tx.execute(
        "select e.id, e.details, c.name as contact, exists (select 1 from errands o where o.id <> e.id"
        "   and o.person_id = e.person_id and o.contact_id = e.contact_id and o.status = 'open') as busy"
        " from errands e left join contacts c on c.id = e.contact_id"
        " where e.id = %s and e.outcome is not null",
        [conv["errand_id"]],
    ).fetchone()
    if errand is None:
        return
    # what an earlier call told her, or is telling her at this moment, was the old outcome
    tx.execute("delete from topics where errand_id = %s", [errand["id"]])
    # only one errand may be open per contact: if she has started another, this one keeps just the name
    name = {"contact_name": errand["contact"]} if errand["busy"] else {}
    tx.execute(
        "update errands set status = 'open', outcome = %s, closed_at = null, details = details || %s,"
        " contact_id = case when %s then null else contact_id end where id = %s",
        [
            "unreachable" if status == "not_placed" else None,  # or an old yes would start it all again
            Jsonb(name),
            errand["busy"],
            errand["id"],
        ],
    )
    result = {
        "confirmed": "it did go through",
        "refused": "they refused, so nothing was ordered, booked or sent",
        "not_placed": "nobody answered, so nothing was ordered, booked or sent",
    }[status]
    text = f"Now we know how our call to {_contact_name(tx, conv)} ended: {result}."
    if errand["busy"]:
        text += " Another errand with them is open. Please check that it is still wanted."
    actions.record_event(
        tx,
        conv["person_id"],
        "corrected",
        text,
        level="amber" if errand["busy"] else "info",
        errand_id=errand["id"],
        conversation_id=conv["id"],
    )


# ---- what she said -----------------------------------------------------------------


def _told(tx: Tx, conv: dict, heard: bool) -> None:
    """She heard everything this call was for, or none of it."""
    if heard:
        tx.execute("update topics set told = true where conversation_id = %s", [conv["id"]])
        tx.execute(
            "update reminders set pending_since = null, tries = 0, active = active and next_at is not null"
            " where id in (select reminder_id from topics where conversation_id = %s)",
            [conv["id"]],
        )
    else:
        tx.execute(
            "update reminders set tries = least(tries + 1, %s) where pending_since is not null"
            " and id in (select reminder_id from topics where conversation_id = %s)",
            [REMINDER_TRIES, conv["id"]],
        )


def _she_asked(tx: Tx, conv: dict, reading: Reading) -> None:
    if not reading.items:
        return
    request_id = tx.execute(  # not actions.submit_request: this call already brings its one wake-up
        "insert into requests (person_id, channel, from_role, text, conversation_id)"
        " values (%s, 'phone', 'person', %s, %s) returning id",
        [conv["person_id"], "\n".join(item.text for item in reading.items)[:2000], conv["id"]],
    ).fetchone()["id"]
    for item_id, item in zip(state.save_items(tx, request_id, reading.items), reading.items, strict=True):
        if item.type == "change" and item.change and _apply_change(tx, conv, item):
            tx.execute("update items set status = 'handled' where id = %s", [item_id])


def _apply_change(tx: Tx, conv: dict, item: Item) -> bool:
    """Stopping is always safe, so it does not wait for the agent. False: the agent deals with it."""
    change, person_id = item.change, conv["person_id"]
    if change.action == "cancel":
        errands = tx.execute(
            "select id from errands where person_id = %s and (id = %s or status = 'open') order by id",
            [person_id, change.errand_id],
        ).fetchall()
        ids = [row["id"] for row in errands]
        for errand_id in [change.errand_id] if change.errand_id in ids else ids:
            actions.cancel_errand(tx, person_id, errand_id)
    elif change.errand_id is not None:
        return False
    elif change.action == "pause":
        actions.pause(tx, person_id, _pause_end(tx, person_id, change.details.get("until")))
    elif change.action == "resume":
        actions.resume(tx, person_id)
    else:
        return False
    return True


def _pause_end(tx: Tx, person_id: int, until: str | None) -> datetime:
    try:
        moment = datetime.fromisoformat(until or "")
    except ValueError:
        return FOREVER
    if moment.tzinfo is None:
        zone = tx.execute("select timezone from people where id = %s", [person_id]).fetchone()["timezone"]
        moment = moment.replace(tzinfo=ZoneInfo(zone))
    return moment


def _details(tx: Tx, conv: dict, reading: Reading, kind: ErrandType | None) -> None:
    errand = tx.execute(
        "select * from errands where id = %s and status = 'open'", [conv["errand_id"]]
    ).fetchone()
    if errand is None or kind is None:
        return
    fields = {field.name for field in kind.fields} | {"contact_name", "condition"}
    details = errand["details"] | {k: v for k, v in reading.details.items() if k in fields and v}
    contact_id = errand["contact_id"]
    if reading.contact_phone:  # none when the number cannot be used: then it is asked for again
        contact_id = _new_contact(tx, errand, reading.contact_phone, details)
    yes = reading.details_confirmed and errand["confirmed_at"] is None
    tx.execute(
        "update errands set details = %s, contact_id = %s, confirmed_at = coalesce(confirmed_at, %s),"
        " asked_in = coalesce(asked_in, %s) where id = %s",
        [Jsonb(details), contact_id, clock.now() if yes else None, conv["id"] if yes else None, errand["id"]],
    )


def _new_contact(tx: Tx, errand: dict, phone: str, details: dict[str, str]) -> int | None:
    """None when it is no usable number, or another open errand is with it: only one may be."""
    name = details.get("contact_name") or "New contact"
    try:
        contact_id = actions.add_contact(tx, errand["person_id"], name[:100], phone, source="person")
    except BadNumber:
        return None
    if tx.execute(
        "select 1 from errands where person_id = %s and contact_id = %s and status = 'open' and id <> %s",
        [errand["person_id"], contact_id, errand["id"]],
    ).fetchone():
        return None
    return contact_id


# ---- a call that did not connect ---------------------------------------------------


def _not_connected(tx: Tx, conv: dict) -> None:
    if conv["person_id"] is None or not _wake(tx, conv):
        return
    if conv["state"] == "ended":  # a lost call may still turn up, so it stays unread
        tx.execute(
            "update conversations set read_at = %s, heard = false, reaction = %s where id = %s",
            [clock.now(), "ignored" if conv["unprompted"] else None, conv["id"]],
        )
    _told(tx, conv, heard=False)
    if conv["purpose"] != "commit":
        return
    calls = tx.execute(
        "select state, result from conversations where commitment_id = %s and state <> 'cancelled'",
        [conv["commitment_id"]],
    ).fetchall()
    if any(call["state"] == "lost" or call["result"] == "connected" for call in calls):
        _settle(tx, conv, "unknown")
        return
    before = tx.execute("select status from commitments where id = %s", [conv["commitment_id"]]).fetchone()[
        "status"
    ]
    if before == "placing" and _she_thought_again(tx, conv):
        return
    if before == "unknown" or len(calls) >= COMMIT_TRIES:
        if _settle(tx, conv, "not_placed"):
            _correct(tx, conv, "not_placed")


def _she_thought_again(tx: Tx, conv: dict) -> bool:
    """She asked to cancel or change it while the order call was ringing, when it could not be stopped. Now
    it is certain that nothing was placed, so do as she asked: her old yes must not be used for a retry."""
    person_id, errand_id = conv["person_id"], conv["errand_id"]
    errand = tx.execute(
        "select e.kind, m.created_at as placed_at from errands e join commitments m on m.errand_id = e.id"
        " where m.id = %s and e.status = 'open' and e.outcome is null",
        [conv["commitment_id"]],
    ).fetchone()
    if errand is None:
        return False
    asked = tx.execute(
        "select i.id, i.data->'change' as change from items i join requests r on r.id = i.request_id"
        " where i.person_id = %s and i.type = 'change' and r.understood_at >= %s"
        " and ((i.data->'change'->>'errand_id')::bigint = %s"
        "   or (i.data->'change'->>'errand_id' is null and i.data->'change'->>'action' = 'cancel'))"
        " order by i.id",
        [person_id, errand["placed_at"], errand_id],
    ).fetchall()
    updates = [row for row in asked if row["change"]["action"] == "update"]
    cancelled = any(row["change"]["action"] == "cancel" for row in asked) or (
        not updates
        and tx.execute(  # or somebody pressed cancel on the page
            "select 1 from events where errand_id = %s and kind = 'cancel_after_commit' and created_at >= %s",
            [errand_id, errand["placed_at"]],
        ).fetchone()
    )
    if cancelled:
        actions.cancel_errand(tx, person_id, errand_id)
        kind, text = "cancelled", "it is cancelled, as asked"
    elif updates:
        _start_again(tx, person_id, errand_id, errand["kind"], updates)
        kind, text = "changed", "it starts again with the change"
    else:
        return False
    tx.execute(  # the page may have been told that it was too late
        "update items set status = 'handled', data = data - 'answer' where id = any(%s)",
        [[row["id"] for row in asked]],
    )
    text = f"{_contact_name(tx, conv)} did not answer, so nothing was ordered, booked or sent, and {text}."
    actions.record_event(tx, person_id, kind, text, errand_id=errand_id, conversation_id=conv["id"])
    return True


def _start_again(tx: Tx, person_id: int, errand_id: int, kind_name: str, updates: list[dict]) -> None:
    kind = errand_types.load().get(kind_name)
    fields = {field.name for field in kind.fields} if kind else set()
    details = {k: v for row in updates for k, v in row["change"]["details"].items() if k in fields and v}
    actions.restart_errand(tx, person_id, errand_id, details, updates[-1]["id"])


# ---- did our own side say something private? ---------------------------------------


def _look_for_leaks(tx: Tx, conv: dict, turns: list[Turn]) -> None:
    """Known limit: a paraphrase, or a name spelled in another script, can be missed."""
    contact = _contact_name(tx, conv)
    ours = "\n".join(f"{turn.original or ''}\n{turn.english or ''}" for turn in turns if turn.role == "agent")
    allowed = "\n".join([contact, *(conv["variables"].get(name) or "" for name in ("brief", "may_share"))])
    found = [
        what
        for what, values in _private(tx, conv).items()
        if any(_says(ours, value) and not _may_say(allowed, value) for value in values)
    ]
    if found:
        name = _name(tx, conv["person_id"])
        actions.record_event(
            tx,
            conv["person_id"],
            "leak",
            f"Our assistant may have given {contact} private details of {name}: {', '.join(found)}.",
            level="red",
            errand_id=conv["errand_id"],
            conversation_id=conv["id"],
            evidence={"details": found},
        )


def _private(tx: Tx, conv: dict) -> dict[str, set[str]]:
    """What a service must not hear, unless the call was allowed to say it."""
    person = tx.execute("select * from people where id = %s", [conv["person_id"]]).fetchone()
    memory = tx.execute(
        "select kind, key, value, data from memory where person_id = %s and active", [person["id"]]
    ).fetchall()
    supplies = [m for m in memory if m["kind"] == "supply"]
    kinds = errand_types.load()
    others = []
    for errand in tx.execute(
        "select kind, goal, details from errands where person_id = %s and id <> %s",
        [person["id"], conv["errand_id"]],
    ):
        fields = kinds[errand["kind"]].fields if errand["kind"] in kinds else []
        # not the optional ones: those are days and times, which any call may mention
        others += [errand["goal"], *(errand["details"].get(field.name) for field in fields if field.required)]
    rules = re.split(r"[\n.!?]+", conv["variables"].get("rules") or "")
    return {
        "name": _names(person["name"]) | _names(person["called"]),
        "address": _parts([person["address"]]) - _parts([person["area"]]),
        "phone number": {person["phone"]},
        "family's name": _names(person["family_name"]),
        "family's phone number": {person["family_phone"] or ""},
        "something told to us": _parts(m["value"] for m in memory if m["kind"] != "supply"),
        "other medicines or supplies": _parts(
            [text for m in supplies for text in (m["key"], m["value"], *m["data"].values())],
            up_to_number=True,
        ),
        "another errand": _parts(others, up_to_number=True),
        "its own instructions": {line for line in rules if len(line) >= 20},
    }


def _names(name: str | None) -> set[str]:
    return {part for part in [name or "", *(name or "").split()] if len(part) >= 3}


def _parts(texts: Iterable[Any], up_to_number: bool = False) -> set[str]:
    """Each text and its comma-separated parts; up_to_number adds "Metformin" for "Metformin 500 mg".
    Very short ones say nothing by themselves: "yes", "5 mg"."""
    parts = set()
    for text in filter(None, texts):
        parts |= {str(text), *re.split(r"[,;\n]", str(text))}
    if up_to_number:
        parts |= {re.split(r"\d", part)[0] for part in parts}
    return {part.strip() for part in parts if len("".join(_words(part))) >= 5}


def _words(text: str) -> list[str]:
    """In one form: no case, punctuation or invisible joiners, and digits of any script as 0-9."""
    plain = []
    for char in unicodedata.normalize("NFKC", text).casefold():
        digit, category = unicodedata.decimal(char, None), unicodedata.category(char)
        if digit is not None:
            plain.append(str(digit))
        elif category != "Cf":  # joiners are common in Malayalam
            plain.append(" " if category[0] in "PSZC" else char)
    return "".join(plain).split()


def _may_say(allowed: str, value: str) -> bool:
    """The brief gives "Metformin" and "500 mg" apart, and saying them together tells nothing more."""
    return _says(allowed, value) or set(_words(value)) <= set(_words(allowed))


def _says(text: str, value: str) -> bool:
    """Ignoring case, spaces and punctuation; a phone number by its last ten digits.
    A match starts at a word. It may end inside one, because Malayalam adds endings to names, except for
    short words in Latin letters and numbers: "Ram" is not in "ramp"."""
    wanted, words = "".join(_words(value)), _words(text)
    if not wanted:
        return False
    joined = "".join(words)
    if wanted.isdigit() and len(wanted) >= 10:
        return wanted[-10:] in re.sub(r"\D", "", joined)
    ends = {0, *accumulate(map(len, words))}
    exact = (wanted.isascii() and len(wanted) < 5) or wanted[-1].isdigit()
    return any(
        joined.startswith(wanted, start) and (not exact or start + len(wanted) in ends) for start in ends
    )
