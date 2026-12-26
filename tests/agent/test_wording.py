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
def test_a_question_to_a_service_holds_nothing_about_who_asks(full, kind):
    details = {"request": f"Can you visit Testa at 12 Rose Street? Ring {full.phone[3:8]} {full.phone[8:]}"}
    errand = full.errand(kind, goal="for Testa Person", **({"details": details} if kind == "general" else {}))
    variables = said(full, full.call("ask_service", errand))
    assert leaks(full, variables) == []
    assert variables["known_facts"] == ""


@pytest.mark.parametrize(
    "wants, address", [("order", True), ("booking", True), ("message", False), ("cancellation", False)]
)
def test_a_service_hears_the_address_only_when_something_or_somebody_comes_to_the_house(full, wants, address):
    full.tx.execute("update people set called = 'Ammachi' where id = %s", [full.her])
    errand, commitment = full.committed(kind="general", wants=wants)
    full.tx.execute("update commitments set kind = %s", [wants])
    out = wording.build(full.tx, full.call("commit", errand, commitment_id=commitment))
    assert leaks(full, out.variables, allowed=("Testa", "Person", *["Rose"] * address)) == []
    assert ("12 Rose Street" in out.variables["may_share"]) is address
    assert "Testa Person" in out.variables["may_share"] and "Ammachi" not in str(out)


def test_nobody_can_fish_for_a_phone_number_or_an_address(full):
    """The voice agent cannot read out what it was never given, whoever asks and however."""
    number = full.phone[3:]
    said_by_them = f"I live at 12 Rose Street, ring {number[:5]} {number[5:]} or 98765 43210"
    item = full.item("tell_family", text=said_by_them)
    full.make.row("memory", person_id=full.her, kind="fact", key="note", value=said_by_them, source="setup")
    full.errand(wants=None, outcome="answered", answer=said_by_them, goal=said_by_them)
    order, commitment = full.committed(kind="general", details={"request": said_by_them})
    for purpose, about in (
        ("ask_elder", {"errand": full.errand(confirmed=False, goal=said_by_them)}),
        ("tell_elder", {}),
        ("tell_family", {"item_id": item}),
    ):
        call = full.call(purpose, **about)
        text = str(wording.build(full.tx, call).variables)
        full.tx.execute("update conversations set state = 'cancelled' where id = %s", [call])
        assert "Rose Street" not in text and not wording.phone_numbers(text.split("'purpose'")[1])
    to_the_shop = str(wording.build(full.tx, full.call("commit", order, commitment_id=commitment)).variables)
    assert number[:5] not in to_the_shop and full.family_phone[3:] not in to_the_shop


@pytest.mark.parametrize("number", ["+91 (98765 43210", "+91)98765-43210"])
def test_an_oddly_written_number_never_stops_a_call(number):
    assert "43210" not in wording.without(f"ring {number} please", [number])


@pytest.mark.parametrize("language, first", [("English", "Hello"), ("Odia", "")])
def test_each_call_opens_with_the_sentence_of_its_language(full, language, first):
    full.tx.execute("update people set language = %s, called = 'Ammachi' where id = %s", [language, full.her])
    asking = wording.build(full.tx, full.call("ask_elder", full.errand(confirmed=False))).opening
    shop = wording.build(full.tx, full.call("ask_service", full.errand(wants=None))).opening
    item = full.item("tell_family", text="Ring me")
    assert asking.startswith(first) and ("Ammachi" in asking) is bool(first)
    assert ("Shop" in shop) is bool(first)
    assert wording.build(full.tx, full.call("tell_family", item_id=item)).opening == ""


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
    stranger = make.person()
    make.row("memory", person_id=stranger, kind="fact", key="x", value="stranger thing", source="setup")
    facts = wording.known_facts(w.tx, w.her)
    for text in ("eye check", "Ordered", "Dr Y", "Zinctab", "Corner Pharmacy", "10 Jan 2027"):
        assert text in facts, text
    hidden = ["Rose", "98765", "son", "hidden", "expired", "Close Relative", "480", "stranger"]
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


@pytest.mark.parametrize(
    "kind, goal, details, asked",
    [
        ("grocery", "Order things from Blue Gate", {"items": "2 kg rice"}, "Order things (2 kg rice)"),
        (
            "general",
            "Book a visit with Blue Gate",
            {"request": "a leaking tap"},
            "Book a visit (a leaking tap)",
        ),
    ],
)
def test_when_nobody_is_near_the_news_says_so_first_and_not_a_name_that_may_be_misheard(
    world, kind, goal, details, asked
):
    about = {"goal": goal, "details": details | {"contact_name": "Blue Gate"}}
    world.errand(kind, contact=False, outcome="needs_family", **about)
    told = said(world, world.call("tell_elder"))
    assert told["brief"].startswith("News: Sorry, there is no shop or service near them for this yet.")
    assert asked in told["brief"] and asked in told["known_facts"]
    assert "Blue Gate" not in str(told)
    assert "never ask for it again" in told["rules"]


def test_the_news_names_a_place_we_know(world):
    contact = world.make.contact(world.her, name="Blue Gate")
    world.errand("grocery", contact_id=contact, outcome="unreachable", details={"items": "2 kg rice"})
    assert "Blue Gate could not be reached" in said(world, world.call("tell_elder"))["brief"]
