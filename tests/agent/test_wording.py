"""What each call may say, and what no service, search or stranger ever hears."""

import json
from datetime import timedelta

import pytest

from app import clock
from app.agent import wording
from app.contracts import VOICE_VARIABLES

MARKS = ["Testa", "Person", "Rose", "Sample", "Child", "Zinctab"]


@pytest.fixture
def full(world):
    """A person with something private in every place."""
    w = world
    w.tx.execute("update people set family_relation = 'son' where id = %s", [w.her])
    w.make.row("memory", person_id=w.her, kind="supply", key="other tablets", value="Zinctab", source="setup")
    return w


def private(w):
    return [*MARKS, w.phone[3:], w.family_phone[3:]]


def said(w, call):
    variables = wording.build(w.tx, call).variables
    assert tuple(sorted(variables)) == tuple(sorted(VOICE_VARIABLES))
    return variables


def leaks(w, variables, allowed=()):
    text = json.dumps(variables, ensure_ascii=False)
    return [value for value in private(w) if value in text and value not in allowed]


@pytest.mark.parametrize("kind", ["refill", "grocery", "general"])
def test_before_a_yes_a_service_hears_only_the_request(full, kind):
    details = {"request": f"Can you visit Testa at 12 Rose Street? Ring {full.phone[3:8]} {full.phone[8:]}"}
    errand = full.errand(kind, goal="for Testa Person", **({"details": details} if kind == "general" else {}))
    variables = said(full, full.call("ask_service", errand))
    assert leaks(full, variables) == []
    assert variables["known_facts"] == ""


def test_a_new_number_is_not_told_what_a_personal_message_says(full):
    new = full.contact(used_at=None, source="found")
    errand = full.errand(
        "general", contact_id=new, has_personal=True, yes_first=True, details={"request": "she fell ill"}
    )
    variables = said(full, full.call("ask_service", errand))
    assert "fell ill" not in json.dumps(variables)


def test_after_a_yes_a_service_hears_only_the_fields_she_agreed_to_share(full):
    errand, offer, _ = full.approved()
    ids = {"offer_id": offer, "errand_id": errand, "contact_id": full.contact_of(errand)}
    consent = full.one("select id from consents")
    commitment = full.make.row("commitments", **ids, consent_id=consent)
    variables = said(full, full.call("commit", errand, commitment_id=commitment))
    assert leaks(full, variables, allowed=("Testa", "Person", "Rose")) == []
    assert "12 Rose Street" in variables["may_share"] and "Rs 480" in variables["brief"]


def test_a_yes_that_left_the_address_out_keeps_it_out(full):
    errand = full.errand()
    offer = full.offer(errand)
    consent = full.yes(errand, offer, shared=("person_name",))
    ids = {"offer_id": offer, "errand_id": errand, "contact_id": full.contact_of(errand)}
    commitment = full.make.row("commitments", **ids, consent_id=consent)
    variables = said(full, full.call("commit", errand, commitment_id=commitment))
    assert "Rose" not in json.dumps(variables) and "Testa Person" in variables["may_share"]


def test_an_offer_is_read_to_her_with_the_price_and_what_will_be_shared(full):
    errand = full.errand()
    variables = said(full, full.call("ask_elder", errand, offer_id=full.offer(errand)))
    assert "Rs 480" in variables["brief"] and "12 Rose Street" in variables["brief"]


def test_a_number_her_family_gave_us_is_not_called_new(full):
    errand = full.errand(
        confirmed=False, contact_id=full.contact(name="Fixer", source="family", used_at=None)
    )
    assert "is new" not in said(full, full.call("ask_elder", errand))["brief"]


def test_a_new_number_is_called_new(full):
    errand = full.errand(
        confirmed=False, contact_id=full.contact(name="Fixer", source="person", used_at=None)
    )
    assert "The number for Fixer is new" in said(full, full.call("ask_elder", errand))["brief"]


def test_a_call_to_her_carries_every_result_answer_and_due_reminder(full):
    full.errand(outcome="unknown", goal="get milk")
    item = full.item(text="When is Onam?")
    full.tx.execute(
        """update items set data = data || '{"answer": {"text": "In August"}}' where id = %s""", [item]
    )
    reminder = {"person_id": full.her, "created_by": "person", "pending_since": clock.now()}
    full.make.row("reminders", text="drink water", **reminder)
    call = full.call("ask_elder", full.errand(confirmed=False))
    brief = said(full, call)["brief"]
    for text in ("We do not know if this went through", "In August", "drink water"):
        assert text in brief
    assert full.one("select count(*) from topics where conversation_id = %s", call) == 3


def test_a_withdrawn_reminder_leaves_nothing_to_say(full):
    reminder = full.make.row(
        "reminders", person_id=full.her, text="walk", created_by="person", pending_since=clock.now()
    )
    call = full.call("tell_elder")
    full.told(call, told=False, reminder_id=reminder)
    full.tx.execute("update reminders set active = false, pending_since = null")
    with pytest.raises(wording.NothingToSay):
        wording.build(full.tx, call)


@pytest.mark.parametrize("kind, words", [("emergency", "may need help"), ("fraud", "suspicious call")])
def test_a_red_alert_to_family_is_one_fixed_line(full, kind, words):
    event = full.make.row("events", person_id=full.her, kind=kind, level="red", text="long story")
    out = wording.build(full.tx, full.call("tell_family", event_id=event))
    assert words in out.variables["brief"] and "story" not in out.variables["brief"]
    assert (out.to_number, out.language) == (full.family_phone, "English")
    assert out.variables["known_facts"] == ""


@pytest.mark.parametrize("phone", [True, False])
def test_a_message_to_family_from_an_unproven_caller_says_so(full, phone):
    item = full.item("tell_family", phone, text="Please ring me tonight")
    brief = said(full, full.call("tell_family", item_id=item))["brief"]
    assert "Please ring me tonight" in brief
    assert ("came from a call using Testa Person's number" in brief) is phone


# ---- known facts ------------------------------------------------------------------------
def test_known_facts_hold_everyday_facts_and_nothing_private(full, make):
    w = full
    memory = {"person_id": w.her, "kind": "fact", "source": "setup"}
    w.make.row("memory", **memory, key="doctor", value="Dr Y")
    w.make.row("memory", **memory, key="home", value="12 Rose Street")
    w.make.row("memory", **memory, key="plumber", value="ring 98765 43210")
    w.make.row("memory", **memory, key="visits", value="my son comes on Sunday")
    w.make.row("memory", **memory, key="secret", value="hidden thing", data={"private": "yes"})
    w.make.row(
        "memory", **memory, key="old", value="expired thing", expires_on=clock.now().date() - timedelta(1)
    )
    w.contact(name="Corner Pharmacy")
    w.contact(name="Close Relative", phone=w.family_phone)
    w.make.row(
        "reminders",
        person_id=w.her,
        text="eye check",
        next_at=clock.now() + timedelta(days=2),
        created_by="person",
    )
    errand = w.committed("confirmed", goal="Get milk", outcome="done")[0]
    w.tx.execute("update errands set status = 'closed', closed_at = %s where id = %s", [clock.now(), errand])
    w.errand("general", has_personal=True, goal="private errand")
    stranger = make.person()
    make.row("memory", person_id=stranger, kind="fact", key="x", value="stranger thing", source="setup")
    facts = wording.known_facts(w.tx, w.her)
    for text in ("eye check", "Ordered", "Dr Y", "Zinctab", "Corner Pharmacy", "10 Jan 2027"):
        assert text in facts, text
    hidden = ["Rose", "98765", "son", "hidden", "expired", "Close Relative", "480", "private", "stranger"]
    for text in [*hidden, w.phone[3:], w.family_phone[3:], "Sample"]:
        assert text not in facts, text


def test_known_facts_stay_short_and_whole(world):
    for number in range(80):
        value = f"value {number} " + "x" * 60
        world.make.row(
            "memory", person_id=world.her, kind="fact", key=f"k{number}", value=value, source="setup"
        )
    facts = wording.known_facts(world.tx, world.her)
    assert 1800 < len(facts) <= wording.KNOWN_FACTS_LENGTH
    assert all(line.endswith("x" * 60) for line in facts.splitlines())
    assert wording.known_facts(world.tx, world.make.person()) == ""
