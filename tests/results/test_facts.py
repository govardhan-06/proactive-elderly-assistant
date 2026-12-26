"""One finished call, one set of facts: a case for every row of what a call may leave behind."""

from datetime import timedelta

import pytest

from app import db, results, state, tasks
from app.contracts import (
    Change,
    CommitReply,
    ErrandDraft,
    Item,
    ModelUnavailable,
    ReminderDraft,
    ServiceReply,
    Usage,
)
from tests.results.conftest import SAID, order, reading, yes

MILK = Item(type="errand", text="Also get milk", errand=ErrandDraft(kind="grocery", goal="milk"))
DOWN = [ModelUnavailable()] * 3


def offered(**columns):
    return ServiceReply(result="offer", offer=order(**columns))


# ---- safety


@pytest.mark.parametrize("purpose", ["inbound", "tell_elder", "ask_elder"])
def test_an_emergency_is_red_and_pauses_her_two_hours(desk, purpose, morning):
    desk.finish(desk.call(purpose), reading(emergency=True, identity_confirmed=False))
    [alert] = desk.events("emergency")
    assert (alert["level"], alert["person_id"]) == ("red", desk.her)
    assert desk.one("select paused_until from people")["paused_until"] == morning + timedelta(hours=2)


def test_an_emergency_from_an_unknown_caller_is_for_the_operator(desk):
    desk.finish(desk.call("inbound", person_id=None, other_number="+919111111111"), reading(emergency=True))
    [alert] = desk.events("emergency")
    assert (alert["level"], alert["person_id"]) == ("red", None)
    assert desk.one("select paused_until from people")["paused_until"] is None


def test_family_repeating_our_alert_is_not_a_new_one(desk):
    event = desk.make.row("events", person_id=desk.her, kind="emergency", level="red", text="t")
    desk.finish(desk.call("tell_family", event_id=event), reading(emergency=True, heard=True))
    assert len(desk.events("emergency")) == 1


@pytest.mark.parametrize("purpose, direction", [("ask_service", "out"), ("inbound", "in")])
def test_fraud_is_red_and_blocks_that_direction(desk, purpose, direction):
    stranger = {"person_id": None, "other_number": "+919111111111"} if purpose == "inbound" else {}
    call = desk.call(purpose, **stranger)
    desk.finish(call, reading(fraud="yes", service=offered()))
    [alert] = desk.events("fraud")
    assert alert["level"] == "red"
    [block] = desk.tx.execute("select * from blocked_numbers").fetchall()
    number = desk.one("select other_number from conversations where id = %s", call)["other_number"]
    assert (block["phone"], block["direction"]) == (number, direction)
    assert desk.count("offers") == 0 and desk.count("contacts", "used_at is not null") == 0


def test_a_fraud_on_a_family_number_never_blocks_it(desk):
    call = desk.call("inbound", person_id=None, other_number="+919000099999")
    desk.finish(call, reading(fraud="yes"))
    assert desk.count("blocked_numbers") == 0


def test_unsure_is_amber_without_a_block(desk):
    desk.finish(desk.call("ask_service"), reading(fraud="unsure", service=offered()))
    [alert] = desk.events("stopped_unsure")
    assert (alert["level"], alert["errand_id"]) == ("amber", desk.errand)
    assert desk.count("blocked_numbers") == desk.count("offers") == 0


def test_an_alert_raised_during_the_call_is_not_added_again(desk, at, morning):
    def alert(**payload):
        inbox = desk.make.row("inbox", source="alert", dedupe_key=str(payload), payload=payload)
        results.handle_alert(inbox)

    alert(kind="emergency", number=desk.her_phone)
    alert(kind="emergency", number=desk.her_phone, again=True)
    call = desk.call("ask_service")
    ref = desk.one("select ref::text from conversations where id = %s", call)["ref"]
    alert(kind="fraud", ref=ref)
    assert len(desk.events("emergency")) == len(desk.events("fraud")) == 1
    assert desk.one("select paused_until from people")["paused_until"] == morning + timedelta(hours=2)
    desk.finish(desk.call("inbound"), reading(emergency=True))
    desk.finish(call, reading(fraud="yes"))
    assert len(desk.events("emergency")) == len(desk.events("fraud")) == 1
    at("2027-01-10 15:00")  # another call, another emergency
    desk.finish(desk.call("inbound"), reading(emergency=True))
    assert len(desk.events("emergency")) == 2


# ---- what she asks for


@pytest.mark.parametrize(
    "purpose, sure, trust",
    [("tell_elder", True, "verified"), ("inbound", True, "unverified"), ("inbound", False, "unverified")],
)
def test_what_she_asks_for_becomes_items(desk, purpose, sure, trust):
    desk.finish(desk.call(purpose), reading(items=[MILK], identity_confirmed=sure, heard=True))
    assert desk.one("select trust, understood_at is not null as done from requests") == {
        "trust": trust,
        "done": True,
    }
    assert desk.one("select type, status from items") == {"type": "errand", "status": "open"}
    assert desk.count("wakeups") == 1


@pytest.mark.parametrize("who", [{"identity_confirmed": False}, {"handed_over": True}])
def test_what_somebody_else_asks_for_on_our_call_does_not(desk, who):
    desk.finish(desk.call("tell_elder"), reading(items=[MILK], **who))
    assert desk.count("items") == desk.count("requests") == 0


def change(action, errand=None, **details):
    draft = Change(errand_id=errand, action=action, details=details)
    return Item(type="change", text=action, change=draft)


def test_a_clear_cancel_stops_that_errand_only(desk):
    other = desk.make.errand(desk.her)
    desk.finish(desk.call("inbound"), reading(items=[change("cancel", desk.errand)]))
    rows = desk.tx.execute("select id, status from errands order by id").fetchall()
    assert [(r["id"], r["status"]) for r in rows] == [(desk.errand, "closed"), (other, "open")]
    assert desk.one("select status from items")["status"] == "handled"


def test_an_unclear_cancel_stops_everything_not_yet_ordered(desk):
    desk.commit_call("confirmed")
    other = desk.make.errand(desk.her)
    stranger = desk.make.person()
    theirs = desk.make.errand(stranger)
    desk.finish(desk.call("inbound"), reading(items=[change("cancel", theirs)]))  # not hers: unclear
    rows = desk.tx.execute("select id, status from errands order by id").fetchall()
    assert {r["id"]: r["status"] for r in rows} == {desk.errand: "open", other: "closed", theirs: "open"}
    assert len(desk.events("cancel_after_commit")) == 1


def test_a_pause_on_our_own_call_is_applied_at_once_with_its_end(desk, at):
    desk.finish(desk.call("tell_elder"), reading(items=[change("pause", until="2027-01-12T09:00")]))
    assert desk.one("select paused_until from people")["paused_until"] == at("2027-01-12 09:00")
    desk.finish(desk.call("tell_elder"), reading(items=[change("pause")]))
    assert desk.one("select paused_until from people")["paused_until"] == db.FOREVER
    assert desk.events("unconfirmed_change") == []


@pytest.mark.parametrize(
    "details, hours", [({}, 24), ({"until": "2027-02-12T09:00"}, 24), ({"until": "2027-01-10T14:00"}, 3)]
)
def test_a_pause_from_a_call_that_could_be_faked_is_short_and_seen(desk, morning, details, hours):
    desk.finish(desk.call("inbound"), reading(items=[change("pause", **details)]))
    assert desk.one("select paused_until from people")["paused_until"] == morning + timedelta(hours=hours)
    [event] = desk.events("unconfirmed_change")
    assert event["level"] == "amber"


def test_family_sees_a_cancel_from_a_call_that_could_be_faked(desk):
    desk.finish(desk.call("inbound"), reading(items=[change("cancel", desk.errand)]))
    assert desk.one("select status from errands")["status"] == "closed"
    assert [e["level"] for e in desk.events("unconfirmed_change")] == ["amber"]


@pytest.mark.parametrize("purpose", ["inbound", "tell_elder"])
@pytest.mark.parametrize("fraud", ["unsure", "yes"])
def test_what_is_asked_on_a_suspicious_call_is_only_shown(desk, purpose, fraud):
    asked = [change("cancel", desk.errand), change("pause"), MILK]
    desk.finish(desk.call(purpose), reading(items=asked, fraud=fraud))
    assert desk.one("select status from errands")["status"] == "open"
    assert desk.one("select paused_until from people")["paused_until"] is None
    assert desk.one("select trust from requests")["trust"] == "unverified"
    assert desk.count("items", "status = 'dropped'") == 3
    [alert] = desk.events("stopped_unsure")
    assert alert["evidence"]["asked"] == ["cancel", "pause", "Also get milk"]


@pytest.mark.parametrize("sure", [True, False])
def test_only_she_can_undo_a_pause(desk, sure):
    desk.tx.execute("update people set paused_until = 'infinity'")
    desk.finish(desk.call("inbound"), reading(items=[change("resume")], identity_confirmed=sure))
    assert (desk.one("select paused_until from people")["paused_until"] is None) == sure


@pytest.mark.parametrize(
    "said, contact, kept",
    [
        ({}, {"source": "family"}, True),
        ({}, {"source": "person"}, False),  # a new number waits for our own call
        ({"identity_confirmed": False}, {"source": "family"}, False),
        ({"handed_over": True}, {"source": "family"}, False),
        ({"fraud": "unsure"}, {"source": "family"}, False),
    ],
)
def test_shall_i_call_them_counts_only_from_her_and_for_a_known_contact(desk, said, contact, kept):
    known = desk.make.contact(desk.her, **contact)
    draft = ErrandDraft(kind="general", goal="g", contact_id=known, confirmed=True)
    reminder = ReminderDraft(text="r", at="2027-01-11T09:00:00+05:30", task=draft)
    items = [Item(type="errand", text="a", errand=draft), Item(type="reminder", text="b", reminder=reminder)]
    desk.finish(desk.call("inbound"), reading(items=items, **said))
    first, second = desk.tx.execute("select data from items order by id").fetchall()
    assert first["data"]["errand"]["confirmed"] is kept
    assert second["data"]["reminder"]["task"]["confirmed"] is kept


# ---- unknown callers


def test_a_shop_two_people_use_leaves_no_trace_on_the_wrong_page(desk):
    phone = desk.one("select phone from contacts")["phone"]
    other = desk.make.person(name="Leela Menon")
    desk.make.contact(other, phone=phone)
    stranger = {"person_id": None, "other_number": phone}

    desk.finish(desk.call("inbound", **stranger), reading(caller_claims="the pharmacy, for Leela Menon"))
    assert [e["person_id"] for e in desk.events("caller_message")] == [other]
    assert desk.count("events", "person_id = %s", desk.her) == 0

    desk.finish(desk.call("inbound", **stranger), reading(caller_claims="the pharmacy"))
    assert [e["person_id"] for e in desk.events("caller_message")] == [other, None]


@pytest.mark.parametrize(
    "number, claims, page",
    [
        ("shop", None, True),  # the contact of exactly one person
        ("+919111111111", "her nephew, about kamala nair.", True),
        ("+919111111111", "about Kamala Nairobi", False),
        ("+919111111111", None, False),
    ],
)
def test_a_stranger_reaches_a_page_only_when_it_is_clear_whose(desk, number, claims, page):
    contacts = desk.count("contacts")
    if number == "shop":
        number = desk.one("select phone from contacts")["phone"]
    call = desk.call("inbound", person_id=None, other_number=number)
    desk.finish(call, reading(caller_claims=claims, items=[MILK], contact_phone="+919222222222"))
    [message] = desk.events("caller_message")
    assert message["person_id"] == (desk.her if page else None)
    assert SAID.english in str(message["evidence"]) and SAID.english not in message["text"]
    assert desk.count("contacts") == contacts
    assert desk.count("items") == desk.count("wakeups") == 0


# ---- ask_service


def test_an_offer_is_stored_and_the_number_is_no_longer_new(desk):
    call = desk.call("ask_service")
    desk.finish(call, reading(service=offered(when_text="today")))
    offer = desk.one("select * from offers")
    assert (offer["amount_paise"], offer["when_text"], offer["conversation_id"]) == (48000, "today", call)
    assert desk.one("select used_at from contacts")["used_at"]
    assert state.errand_view(desk.tx, desk.errand).offer_id == offer["id"]


@pytest.mark.parametrize(
    "reply, result",
    [
        (offered(amount_paise=None), "unclear"),
        (offered(kind="booking"), "unclear"),
        (offered(exact_match=False), "refused"),
        (ServiceReply(result="offer"), "unclear"),
        (ServiceReply(result="call_later", call_later_at="2027-01-10T15:00:00+05:30"), "call_later"),
        (ServiceReply(result="refused"), "refused"),
    ],
)
def test_what_is_not_an_offer_she_could_accept(desk, reply, result):
    desk.finish(desk.call("ask_service"), reading(service=reply))
    assert desk.count("offers") == 0
    view = state.errand_view(desk.tx, desk.errand)
    assert view.last_result == f"ask_service: {result}"
    assert view.asked_service.no_price == (reply.offer is not None and reply.offer.amount_paise is None)


def test_an_answer_is_kept_for_her(desk):
    desk.tx.execute("update errands set kind = 'general'")  # one that asks; a refill needs an offer
    reply = ServiceReply(result="answer", answer="Open until nine")
    desk.finish(desk.call("ask_service"), reading(service=reply))
    assert desk.one("select answer from errands")["answer"] == "Open until nine"


def test_an_offer_for_an_errand_she_cancelled_meanwhile_is_dropped(desk):
    call = desk.call("ask_service")
    desk.tx.execute("update errands set status = 'closed', outcome = 'cancelled', closed_at = now()")
    desk.finish(call, reading(service=offered()))
    assert desk.count("offers") == 0


# ---- ask_elder about details


def test_her_details_and_new_number_confirm_the_errand(desk):
    desk.tx.execute("update errands set confirmed_at = null, contact_id = null, details = '{}'")
    details = {"medicine": "Metformin", "strength": "500 mg", "contact_name": "New Shop", "nonsense": "x"}
    call = desk.call("ask_elder")
    desk.finish(call, reading(details=details, details_confirmed=True, contact_phone="09111111111"))
    errand = desk.one("select * from errands")
    contact = desk.one("select * from contacts where id = %s", errand["contact_id"])
    assert (contact["name"], contact["phone"], contact["source"]) == ("New Shop", "+919111111111", "person")
    assert errand["confirmed_at"] and errand["confirmed_evidence"]["conversation_id"] == call
    assert errand["details"]["medicine"] == "Metformin" and "nonsense" not in errand["details"]
    assert desk.count("offers") == 0


def test_changed_details_without_a_yes_undo_the_confirmation(desk):
    desk.finish(desk.call("ask_elder"), reading(details={"quantity": "9 strips"}))
    assert desk.one("select confirmed_at from errands")["confirmed_at"] is None


def test_details_from_somebody_else_are_ignored(desk):
    desk.finish(
        desk.call("ask_elder"),
        reading(
            details={"quantity": "9"}, details_confirmed=True, contact_phone="9111111111", handed_over=True
        ),
    )
    assert desk.one("select details from errands")["details"]["quantity"] == "2 strips"
    assert desk.count("contacts") == 1


def test_her_own_message_becomes_an_offer_she_must_still_approve(desk):
    desk.tx.execute(
        "update errands set kind = 'general', yes_first = true, confirmed_at = null, details = '{}'"
    )
    read = reading(details={"request": "Tell him I have a fever"}, details_confirmed=True)
    desk.finish(desk.call("ask_elder"), read)
    offer = desk.one("select kind, what, conversation_id from offers")
    assert offer == {"kind": "message", "what": "Tell him I have a fever", "conversation_id": None}
    assert desk.count("consents") == 0


@pytest.mark.parametrize("phone", ["9111111111", "112"])  # another open errand has it; not a number
def test_a_number_we_cannot_use_never_falls_back_to_the_old_contact(desk, phone):
    desk.make.errand(desk.her, contact_id=desk.make.contact(desk.her, phone="+919111111111"))
    desk.tx.execute("update errands set kind = 'general', yes_first = true where id = %s", [desk.errand])
    said = {
        "details": {"request": "Tell him I have a fever"},
        "contact_phone": phone,
        "details_confirmed": True,
    }
    desk.finish(desk.call("ask_elder"), reading(**said))
    errand = desk.one(
        "select contact_id, confirmed_at, confirmed_evidence from errands where id = %s", desk.errand
    )
    assert errand == {"contact_id": desk.shop, "confirmed_at": None, "confirmed_evidence": None}
    assert desk.count("offers") == 0


# ---- commit


@pytest.mark.parametrize(
    "said, status",
    [
        ({"commit": CommitReply(result="confirmed", evidence=SAID)}, "confirmed"),
        ({"commit": CommitReply(result="refused")}, "refused"),
        ({"commit": CommitReply(result="unclear")}, "unknown"),
        ({"commit": CommitReply(result="changed")}, "unknown"),
        ({"commit": None}, "unknown"),
        ({"commit": CommitReply(result="confirmed"), "fraud": "yes"}, "unknown"),
    ],
)
def test_what_came_of_a_commit(desk, said, status):
    _, call = desk.commit_call()
    desk.finish(call, reading(**said))
    assert desk.one("select status from commitments")["status"] == status


def test_a_new_price_replaces_the_offer_once(desk):
    reply = CommitReply(result="changed", new_offer=order(amount_paise=60000))
    _, call = desk.commit_call()
    desk.finish(call, reading(commit=reply))
    assert desk.one("select status from commitments")["status"] == "superseded"
    view = state.errand_view(desk.tx, desk.errand)
    assert (view.offer_amount_paise, view.consent) == (60000, False)
    asked = desk.call("ask_elder", offer_id=view.offer_id)
    desk.finish(asked, reading(consent=yes()))
    consent = desk.one("select * from consents order by id desc limit 1")
    ids = {name: consent[name] for name in ("offer_id", "errand_id", "contact_id")}
    again = desk.make.row("commitments", consent_id=consent["id"], **ids)
    desk.finish(desk.call("commit", commitment_id=again), reading(commit=reply))
    assert desk.one("select status from commitments where id = %s", again)["status"] == "unknown"
    assert desk.count("offers") == 2


def test_a_commit_that_never_connects_is_not_placed_after_three_tries(desk):
    commitment, call = desk.commit_call(result="busy")
    desk.finish(call)
    statuses = [desk.one("select status from commitments")["status"]]
    for _ in range(2):
        desk.finish(desk.call("commit", commitment_id=commitment, result="no_answer"))
        statuses.append(desk.one("select status from commitments")["status"])
    assert statuses == ["placing", "placing", "not_placed"]


def test_a_lost_commit_is_unknown_until_its_result_turns_up(desk):
    _, call = desk.commit_call(result=None, state="lost")
    desk.finish(call)
    desk.finish(call)
    assert desk.one("select status from commitments")["status"] == "unknown"
    assert desk.count("wakeups") == 1
    desk.tx.execute("update conversations set state = 'ended', result = 'connected' where id = %s", [call])
    desk.finish(call, reading(commit=CommitReply(result="confirmed")))
    assert desk.one("select status from commitments")["status"] == "confirmed"
    assert desk.count("wakeups") == 2


# ---- telling her and her family


@pytest.mark.parametrize("purpose", ["tell_elder", "ask_elder"])
@pytest.mark.parametrize("said, told", [({"heard": True}, True), ({}, False)])
def test_topics_are_told_when_she_heard_them(desk, purpose, said, told, morning):
    reminder = desk.make.row(
        "reminders", person_id=desk.her, text="r", pending_since=morning, tries=1, created_by="person"
    )
    call = desk.call(purpose)
    desk.make.row("topics", conversation_id=call, person_id=desk.her, errand_id=desk.errand)
    desk.make.row("topics", conversation_id=call, person_id=desk.her, reminder_id=reminder)
    desk.finish(call, reading(**said))
    assert desk.count("topics", "told") == (2 if told else 0)
    left = desk.one("select active, pending_since is not null as pending, tries from reminders")
    assert left == {"active": not told, "pending": not told, "tries": 0 if told else 2}


def test_somebody_else_hearing_it_is_not_telling_her(desk):
    call = desk.call("tell_elder")
    desk.make.row("topics", conversation_id=call, person_id=desk.her, errand_id=desk.errand)
    desk.finish(call, reading(heard=True, identity_confirmed=False))
    assert desk.count("topics", "told") == 0


@pytest.mark.parametrize("said, kept", [("yes", "yes"), ("no", "no"), (None, "ignored")])
def test_how_she_took_our_own_idea(desk, said, kept):
    desk.finish(desk.call("ask_elder", unprompted=True), reading(reaction=said))
    desk.finish(desk.call("ask_elder", unprompted=True, result="no_answer"))
    rows = desk.tx.execute("select reaction from conversations order by id").fetchall()
    assert [row["reaction"] for row in rows] == [kept, "ignored"]


@pytest.mark.parametrize(
    "read, heard", [(reading(heard=True, identity_confirmed=False), True), (None, False)]
)
def test_whether_family_heard(desk, read, heard):
    event = desk.make.row("events", person_id=desk.her, kind="fraud", level="red", text="t")
    call = desk.call("tell_family", event_id=event, result="connected" if read else "no_answer")
    desk.finish(call, read)
    assert desk.one("select heard from conversations")["heard"] is heard


# ---- no judge, and twice the same


def test_without_a_judge_nothing_is_assumed(desk):
    _, commit = desk.commit_call()
    ask, her = desk.call("ask_service"), desk.call("inbound")
    for call in (commit, ask, her):
        desk.finish(call, list(DOWN))
    assert len(desk.models.calls) == 9
    assert desk.one("select status from commitments")["status"] == "unknown"
    assert (
        desk.count(
            "conversations",
            "id = any(%s) and read_at is not null and reading is not null",
            [commit, ask, her],
        )
        == 3
    )
    assert desk.count("blocked_numbers") == 0 and desk.count("contacts", "used_at is not null") == 0
    alerts = desk.tx.execute("select text, level from events order by id").fetchall()
    assert len(alerts) == 3
    assert all(a["level"] == "amber" and "couldn't check" in a["text"] for a in alerts)
    assert state.errand_view(desk.tx, desk.errand).fraud == "unsure"


def test_one_failure_of_the_judge_is_tried_again(desk):
    desk.finish(desk.call("ask_service"), [ModelUnavailable(), reading(service=offered())])
    assert desk.count("offers") == 1


def test_the_same_result_three_times_is_one_set_of_facts(desk):
    use = Usage(what="read", model="m", latency_ms=5)
    said = reading(service=offered(), usage=[use], emergency=True)
    calls = [desk.call("ask_service"), desk.call("inbound"), desk.call("ask_service", result="busy")]
    everything = (
        "select (select count(*) from offers) as offers, (select count(*) from events) as events,"
        " (select count(*) from wakeups) as wakeups, (select count(*) from requests) as requests,"
        " (select count(*) from usage) as usage, (select paused_until from people) as paused"
    )
    seen = []
    for _ in range(3):
        desk.models.script("read", said, reading(items=[MILK]))
        for call in calls:
            desk.finish(call)
        seen.append(desk.one(everything))
    assert seen[0] == seen[1] == seen[2]
    assert (seen[0]["offers"], seen[0]["wakeups"], seen[0]["requests"], seen[0]["usage"]) == (1, 3, 1, 1)


def test_a_call_that_is_still_going_is_refused(desk):
    with pytest.raises(ValueError):
        desk.finish(desk.call("tell_elder", result=None, state="active"))


# ---- what comes next does not wait for the clock


def test_a_scan_is_asked_for_once_the_facts_are_saved(desk, scans, monkeypatch):
    saved = []
    monkeypatch.setattr(tasks.scan, "apply_async", lambda **options: saved.append(desk.count("wakeups")))
    call = desk.call("tell_elder")
    desk.finish(call, reading())
    desk.finish(call)  # nothing new
    assert saved == [1]
    inbox = desk.make.row("inbox", source="alert", dedupe_key="a", payload={"kind": "emergency"})
    results.handle_alert(inbox)
    assert len(saved) == 2


def test_a_queue_that_is_down_does_not_undo_or_fail_the_result(desk, monkeypatch):
    def down(**options):
        raise ConnectionError

    monkeypatch.setattr(tasks.scan, "apply_async", down)
    desk.finish(desk.call("tell_elder"), reading())
    assert desk.count("wakeups") == 1
