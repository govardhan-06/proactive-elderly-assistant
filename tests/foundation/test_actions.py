from datetime import timedelta

import psycopg
import pytest

from app import actions, clock, db
from app.contracts import ErrandDraft, MemoryDraft, ReminderDraft


@pytest.fixture(autouse=True)
def now(at):
    return at("2027-01-10 11:00")


@pytest.fixture
def her(make):
    return make.person()


@pytest.fixture
def get(tx):
    return lambda table, id: tx.execute(f"select * from {table} where id = %s", [id]).fetchone()


@pytest.fixture
def rows(tx):
    return lambda table: tx.execute(f"select * from {table} order by id").fetchall()


# ---- requests, contacts, memory, reminders, events ----


def test_a_request_gets_one_wakeup(tx, her, rows, now):
    request = actions.submit_request(tx, her, "buy milk", channel="web", from_role="family")
    [wakeup] = rows("wakeups")
    assert (wakeup["reason"], wakeup["request_id"], wakeup["person_id"]) == ("request", request, her)
    assert (wakeup["status"], wakeup["due_at"]) == ("pending", now)


def test_a_contact_keeps_one_row_per_number_and_trust_only_goes_up(tx, her, get):
    found = actions.add_contact(tx, her, "Some shop", "098765 00001", source="found")
    assert get("contacts", found)["phone"] == "+919876500001"
    assert actions.add_contact(tx, her, "Ravi Stores", "9876500001", source="family", kind="shop") == found
    assert actions.add_contact(tx, her, "Scam shop", "9876500001", source="found") == found
    contact = get("contacts", found)
    assert (contact["name"], contact["kind"], contact["source"]) == ("Ravi Stores", "shop", "family")
    with pytest.raises(ValueError):
        actions.add_contact(tx, her, "Police", "112", source="family")


def test_memory_with_the_same_key_replaces_the_old_one(tx, make, her, get):
    other = actions.add_memory(
        tx, make.person(), MemoryDraft(kind="fact", key="tea", value="x"), source="family"
    )
    old = actions.add_memory(tx, her, MemoryDraft(kind="fact", key="Tea", value="no sugar"), source="family")
    new = actions.add_memory(
        tx,
        her,
        MemoryDraft(kind="supply", key="tea", value="green", data={"lasts_days": "30"}),
        source="family",
    )
    assert [get("memory", m)["active"] for m in (other, old, new)] == [True, False, True]
    assert get("memory", new)["data"] == {"lasts_days": "30"}


def test_forget_memory_only_for_its_owner(tx, make, her, get):
    memory = actions.add_memory(tx, her, MemoryDraft(kind="fact", key="k", value="v"), source="family")
    assert not actions.forget_memory(tx, make.person(), memory)
    assert get("memory", memory)["active"]
    assert actions.forget_memory(tx, her, memory)
    assert not get("memory", memory)["active"]


def test_reminder_added_and_cancelled(tx, make, her, get, now):
    draft = ReminderDraft(text="walk", at=now, repeat="daily", task=ErrandDraft(kind="general", goal="g"))
    reminder = actions.add_reminder(tx, her, draft, created_by="person")
    row = get("reminders", reminder)
    assert (row["next_at"], row["repeat"], row["task"]["kind"]) == (now, "daily", "general")
    wakeup = make.row(
        "wakeups", person_id=her, reminder_id=reminder, reason="reminder_due", dedupe_key="r", due_at=now
    )
    assert not actions.cancel_reminder(tx, make.person(), reminder)
    assert actions.cancel_reminder(tx, her, reminder)
    assert not get("reminders", reminder)["active"]
    assert get("wakeups", wakeup)["status"] == "cancelled"
    assert not actions.cancel_reminder(tx, her, reminder)


def test_a_reminder_needs_a_timezone(tx, her, now):
    with pytest.raises(ValueError):
        actions.add_reminder(
            tx, her, ReminderDraft(text="t", at=now.replace(tzinfo=None)), created_by="person"
        )


def test_record_event(tx, her, get):
    event = actions.record_event(tx, her, "note", "hello", level="amber", evidence={"original": "o"})
    row = get("events", event)
    assert (row["kind"], row["level"], row["text"], row["evidence"]) == (
        "note",
        "amber",
        "hello",
        {"original": "o"},
    )


# ---- pause, resume, defer ----


def test_defer_keeps_one_wakeup_at_the_earliest_time(tx, make, her, rows, now):
    for hours in (5, 2, 9):
        actions.defer(tx, her, now + timedelta(hours=hours))
    actions.defer(tx, make.person(), now)
    mine = [w for w in rows("wakeups") if w["person_id"] == her]
    assert [(w["reason"], w["due_at"]) for w in mine] == [("deferred", now + timedelta(hours=2))]
    tx.execute("update wakeups set status = 'done'")
    actions.defer(tx, her, now + timedelta(hours=1))  # a finished one is not reused
    assert len(rows("wakeups")) == 3


def test_pause_and_resume(tx, her, get, rows, now):
    actions.pause(tx, her)
    assert get("people", her)["paused_until"] == db.FOREVER
    actions.pause(tx, her, now + timedelta(hours=2))  # an emergency pause must not end a longer one
    assert get("people", her)["paused_until"] == db.FOREVER
    actions.defer(tx, her, db.FOREVER)
    actions.resume(tx, her)
    assert get("people", her)["paused_until"] is None
    assert rows("wakeups")[0]["due_at"] == now  # work put off by the pause carries on
    actions.pause(tx, her, now + timedelta(hours=2))
    assert get("people", her)["paused_until"] == now + timedelta(hours=2)


# ---- cancel and restart ----


@pytest.fixture
def errand(make, her):
    """A confirmed errand with a queued call, a schedule and an item waiting for it."""

    class E:
        contact = make.contact(her, name="Ravi Stores")
        id = make.errand(
            her,
            contact_id=contact,
            goal="buy tablets",
            details={"medicine": "m", "quantity": "10"},
            wants="order",
            confirmed_at=clock.now(),
            schedules_used=2,
        )
        call = make.conversation(her, "ask_service", errand_id=id, contact_id=contact, cost_paise=1170)
        schedule = make.row(
            "wakeups", person_id=her, errand_id=id, reason="scheduled", dedupe_key="s", due_at=clock.now()
        )
        waiting = make.item(her, after_errand_id=id)

    return E


def test_cancel_closes_at_once_when_nothing_was_committed(tx, her, errand, get, rows, now):
    assert actions.cancel_errand(tx, her, errand.id)
    row = get("errands", errand.id)
    assert (row["status"], row["outcome"], row["closed_at"]) == ("closed", "cancelled", now)
    call = get("conversations", errand.call)
    assert (call["state"], call["cost_paise"]) == ("cancelled", 0)
    assert get("wakeups", errand.schedule)["status"] == "cancelled"
    assert rows("events") == []


@pytest.mark.parametrize("act", ["cancel", "restart"])
def test_what_else_a_cancelled_call_was_carrying_is_not_lost(tx, make, her, errand, rows, now, act):
    call = make.conversation(her, "ask_elder", errand_id=errand.id)
    make.row("topics", conversation_id=call, person_id=her, errand_id=errand.id)  # its own: nothing is lost
    another = make.errand(her)
    if act == "cancel":
        make.row("topics", conversation_id=call, person_id=her, errand_id=another)
        assert actions.cancel_errand(tx, her, errand.id)
    else:
        make.row("topics", conversation_id=call, person_id=her, item_id=make.item(her, "question"))
        assert actions.restart_errand(tx, her, errand.id, {}, None)
    assert [w["due_at"] for w in rows("wakeups") if w["reason"] == "deferred"] == [now]


def test_a_cancelled_call_with_nothing_else_wakes_nobody(tx, make, her, errand, rows):
    call = make.conversation(her, "ask_elder", errand_id=errand.id)
    make.row("topics", conversation_id=call, person_id=her, errand_id=errand.id)
    assert actions.cancel_errand(tx, her, errand.id)
    assert not [w for w in rows("wakeups") if w["reason"] == "deferred"]


def test_restart_opens_an_unconfirmed_copy(tx, make, her, errand, get, rows):
    change = make.item(her, "change")
    new = actions.restart_errand(tx, her, errand.id, {"quantity": "20"}, change)
    old, copy = get("errands", errand.id), get("errands", new)
    assert (old["status"], old["outcome"]) == ("closed", "cancelled")
    assert (copy["status"], copy["confirmed_at"], copy["asked_in"]) == ("open", None, None)
    assert copy["details"] == {"medicine": "m", "quantity": "20"}
    assert (copy["replaces_errand_id"], copy["item_id"], copy["schedules_used"]) == (errand.id, change, 0)
    for same in ("person_id", "kind", "goal", "contact_id", "started_by", "wants"):
        assert copy[same] == old[same]
    assert get("items", errand.waiting)["after_errand_id"] == new
    assert get("conversations", errand.call)["state"] == "cancelled"
    assert rows("events") == []


def test_a_change_they_ask_for_on_a_call_is_their_word_for_the_new_one(tx, make, her, errand, get):
    call = make.conversation(her, "inbound", state="ended", result="connected")
    about = {"channel": "phone", "from_role": "person", "text": "t", "conversation_id": call}
    change = make.item(her, "change", request_id=make.row("requests", person_id=her, **about))
    new = get("errands", actions.restart_errand(tx, her, errand.id, {"quantity": "20"}, change))
    assert new["confirmed_at"] and new["asked_in"] == call


def test_restart_stops_the_old_order(tx, make, her, errand):
    commitment = make.commitment(errand.id, errand.contact)
    new = actions.restart_errand(tx, her, errand.id, {}, None)
    assert tx.execute("select 1 from commitments where errand_id = %s", [new]).fetchone() is None
    status = tx.execute("select status from commitments where id = %s", [commitment]).fetchone()["status"]
    assert status == "not_placed"


def test_an_agent_errand_from_memory_can_be_restarted(tx, make, her, now):
    memory = make.row("memory", person_id=her, kind="supply", key="k", value="v", source="setup")
    raised = make.errand(her, started_by="agent", memory_id=memory, memory_due_on=now.date())
    assert actions.restart_errand(tx, her, raised, {"quantity": "5"}, None)


MAY_HAVE_HAPPENED = {
    "being dialled": ("placing", {"state": "starting"}),
    "in the call": ("placing", {"state": "active"}),
    "result lost": ("placing", {"state": "lost"}),
    "connected": ("placing", {"state": "ended", "result": "connected"}),
    "confirmed": ("confirmed", {"state": "ended", "result": "connected"}),
    "unknown": ("unknown", {"state": "lost"}),
}


@pytest.mark.parametrize("status, call", MAY_HAVE_HAPPENED.values(), ids=MAY_HAVE_HAPPENED)
@pytest.mark.parametrize("act", ["cancel", "restart"])
def test_after_a_commit_that_may_have_happened_only_an_alert_is_added(
    tx, make, her, errand, rows, status, call, act
):
    tx.execute("update conversations set state = 'ended', result = 'connected' where id = %s", [errand.call])
    make.commit_call(make.commitment(errand.id, errand.contact, status), **call)
    before = {table: rows(table) for table in ("errands", "commitments", "conversations", "items", "wakeups")}
    for _ in range(2):  # asking twice adds one alert
        if act == "cancel":
            assert actions.cancel_errand(tx, her, errand.id) is False
        else:
            assert actions.restart_errand(tx, her, errand.id, {"quantity": "20"}, None) is None
    assert {table: rows(table) for table in before} == before
    [alert] = rows("events")
    assert (alert["level"], alert["errand_id"]) == ("amber", errand.id)
    assert alert["text"] == "Someone asked to cancel. Please check with Ravi Stores."


NOTHING_HAPPENED = {
    "still queued": ("placing", {"state": "queued"}, "not_placed"),
    "no answer": ("placing", {"state": "ended", "result": "no_answer"}, "not_placed"),
    "refused by the provider": ("placing", {"state": "ended", "result": "failed"}, "not_placed"),
    "the shop refused": ("refused", {"state": "ended", "result": "connected"}, "refused"),
}


@pytest.mark.parametrize("status, call, after", NOTHING_HAPPENED.values(), ids=NOTHING_HAPPENED)
def test_a_commit_that_certainly_did_not_happen_can_be_cancelled(
    tx, make, her, errand, get, rows, status, call, after
):
    commitment = make.commitment(errand.id, errand.contact, status)
    tx.execute("update conversations set state = 'cancelled' where id = %s", [errand.call])
    make.commit_call(commitment, **call)
    assert actions.cancel_errand(tx, her, errand.id)
    assert get("errands", errand.id)["outcome"] == "cancelled"
    assert get("commitments", commitment)["status"] == after
    assert rows("events") == []


def test_another_persons_errand_cannot_be_touched(tx, make, errand, get):
    stranger = make.person()
    with pytest.raises(LookupError):
        actions.cancel_errand(tx, stranger, errand.id)
    with pytest.raises(LookupError):
        actions.restart_errand(tx, stranger, errand.id, {}, None)
    assert get("errands", errand.id)["status"] == "open"


def test_a_closed_errand_is_left_alone(tx, her, errand, get):
    tx.execute("update errands set status = 'closed', outcome = 'declined', closed_at = now()")
    assert actions.cancel_errand(tx, her, errand.id)
    assert get("errands", errand.id)["outcome"] == "declined"
    with pytest.raises(ValueError):
        actions.restart_errand(tx, her, errand.id, {}, None)


def test_the_old_commitment_cannot_be_used_for_the_restarted_errand(tx, make, her, errand):
    commitment = make.commitment(errand.id, errand.contact)
    new = actions.restart_errand(tx, her, errand.id, {}, None)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        make.commit_call(commitment, errand_id=new)


OTHERS = {
    "event about their errand": lambda tx, her, x: actions.record_event(
        tx, her, "k", "t", errand_id=x["errand"]
    ),
    "event about their call": lambda tx, her, x: actions.record_event(
        tx, her, "k", "t", conversation_id=x["call"]
    ),
    "request from their call": lambda tx, her, x: actions.submit_request(
        tx, her, "t", channel="phone", from_role="person", conversation_id=x["call"]
    ),
    "memory from their call": lambda tx, her, x: actions.add_memory(
        tx,
        her,
        MemoryDraft(kind="fact", key="k", value="v"),
        source="conversation",
        source_conversation_id=x["call"],
    ),
    "memory about their contact": lambda tx, her, x: actions.add_memory(
        tx, her, MemoryDraft(kind="fact", key="k", value="v"), source="family", contact_id=x["contact"]
    ),
}


@pytest.mark.parametrize("act", OTHERS.values(), ids=OTHERS)
def test_another_persons_rows_cannot_be_referred_to(tx, make, her, act):
    other = make.person()
    call = make.conversation(other, "inbound", state="ended", result="connected")
    theirs = {"errand": make.errand(other), "call": call, "contact": make.contact(other)}
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        act(tx, her, theirs)


def test_the_item_of_another_person_cannot_restart_an_errand(tx, make, her, errand):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        actions.restart_errand(tx, her, errand.id, {}, make.item(make.person(), "change"))


def test_history_has_the_business_time(tx, make, at):
    moment = at("2027-03-01 23:00")
    event = actions.record_event(tx, make.person(), "k", "t")
    assert (
        tx.execute("select created_at from events where id = %s", [event]).fetchone()["created_at"] == moment
    )
