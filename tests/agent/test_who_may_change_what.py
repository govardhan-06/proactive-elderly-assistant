"""Anyone can fake her number, and a search result is somebody else's words. Neither gets to decide much."""

from datetime import timedelta

import pytest

from app import clock, fakes, tasks
from app.agent import loop, registry, tidy
from app.contracts import Answer, Change, Found
from app.db import FOREVER
from tests.agent.phone import USAGE

ANSWERED = USAGE.model_copy(update={"what": "answer"})


def events(world, kind):
    return world.one("select string_agg(text, ' | ') from events where kind = %s", kind) or ""


# ---- her message, when family's phone can never be rung
@pytest.mark.parametrize("phone, trust, warned", [(True, "unverified", True), (True, "verified", False)])
def test_a_message_on_the_page_carries_the_same_warning_as_the_call(world, phone, trust, warned):
    world.tx.execute("update people set family_phone = null where id = %s", [world.her])
    item = world.item("tell_family", phone, text="Send money to this account", trust=trust)
    assert registry.attempt(world.tx, world.wake, "tell_family", {"item": item}).allowed
    text = events(world, "message_for_family")
    assert "Send money" in text
    assert ("Please ring them before acting on it" in text) is warned


# ---- forget
@pytest.mark.parametrize(
    "source, trust, allowed",
    [("family", "unverified", False), ("setup", "unverified", False), ("setup", "verified", True)],
)
def test_an_unproven_caller_cannot_make_it_forget_what_family_stored(world, source, trust, allowed):
    memory = world.supply(source=source)
    item = world.item("forget", True, trust=trust, memory_id=memory)
    assert (world.refusal("forget", item=item) is None) is allowed


@pytest.mark.parametrize("created_by, allowed", [("family", False), ("person", True)])
def test_an_unproven_caller_cannot_cancel_a_reminder_family_made(world, created_by, allowed):
    reminder = world.make.row(
        "reminders", person_id=world.her, text="pill", next_at=clock.now(), created_by=created_by
    )
    item = world.item("forget", True, reminder_id=reminder)
    assert (world.refusal("forget", item=item) is None) is allowed


def test_one_protected_thing_protects_the_whole_request(world):
    reminder = world.make.row(
        "reminders", person_id=world.her, text="pill", next_at=clock.now(), created_by="family"
    )
    noted = world.make.row("memory", person_id=world.her, kind="fact", key="k", value="v", source="setup")
    world.tx.execute(
        "update memory set source = 'conversation', source_conversation_id = %s where id = %s",
        [world.call("inbound", state="ended", result="connected", read_at=clock.now()), noted],
    )
    assert world.refusal("forget", item=world.item("forget", True, memory_id=noted, reminder_id=reminder))


# ---- remember
@pytest.mark.parametrize(
    "key, value, allowed",
    [
        ("doctor", "Dr Fake", False),  # family stored a doctor
        ("Doctor ", "Dr Fake", False),
        ("where to bring things", "5 Other Road", False),
        ("new place", "she lives at Hill View", False),
        ("new place", "flat 4, second floor", False),
        ("new place", "682 001", False),
        ("tailor", "98765-43210", False),
        ("tailor", "likes blue cloth", True),
        ("passport", "runs out 2027-06-30", True),
    ],
)
def test_a_call_cannot_replace_what_family_stored_or_slip_in_an_address(world, key, value, allowed):
    world.make.row("memory", person_id=world.her, kind="fact", key="doctor", value="Dr Y", source="family")
    item = world.memory_item(key, value, phone=True)
    assert (world.refusal("remember", item=item) is None) is allowed


# ---- answers from a search
@pytest.mark.parametrize(
    "text, basis, expected, missing",
    [
        ("It opens at 9", "facts", "From a web search, not checked: It opens at 9", "general"),
        ("Ring 98000 11111, it opens at 9", "facts", "it opens at 9", "98000"),
        ("It opens at 7", "facts", "could not find that out", "7"),
        ("Usually early", "general", "From a web search, not checked", "general knowledge"),
    ],
)
def test_what_comes_from_a_search_is_never_passed_on_as_a_fact(
    world, fake_models, text, basis, expected, missing
):
    item = world.item(text="When does the library open?")
    found = ["Library: opens at 9, ring 98000 11111 (http://x)"]
    world.tx.execute(
        "update items set data = data || jsonb_build_object('found', %s::text[]) where id = %s", [found, item]
    )
    fake_models.script("answer", (Answer(text=text, basis=basis), ANSWERED))
    prepared = registry.TOOLS["answer"].prepare(world.state(), {"item": item})
    assert expected in prepared[0].text and missing not in prepared[0].text


# ---- pause and resume
def change(world, action, trust, **details):
    parts = {"change": Change(action=action, details=details)}
    if trust == "family":
        world.item("change", **parts)
    else:
        world.item("change", True, trust=trust, **parts)
    tidy.tidy(world.tx, world.wake)
    return world.one("select paused_until from people where id = %s", world.her)


@pytest.mark.parametrize(
    "trust, still_paused", [("unverified", True), ("verified", False), ("family", False)]
)
def test_only_she_or_family_can_start_the_calls_again(world, trust, still_paused):
    until = clock.now() + timedelta(hours=5)
    world.tx.execute("update people set paused_until = %s where id = %s", [until, world.her])
    assert (change(world, "resume", trust) == until) is still_paused


@pytest.mark.parametrize("trust", ["unverified", "verified", "family"])
def test_a_pause_by_an_unproven_caller_ends_within_a_day_and_family_is_told(world, trust):
    until = change(world, "pause", trust)
    assert until == (clock.now() + timedelta(hours=24) if trust == "unverified" else FOREVER)
    assert bool(events(world, "unconfirmed_change")) is (trust == "unverified")


def test_a_pause_ends_when_they_asked(world):
    assert change(world, "pause", "family", until="2027-01-10T15:00:00") == clock.now().replace(hour=15)


# ---- what a cancel really did
@pytest.mark.parametrize("active, words", [(False, "Cancelled."), (True, "may already have been placed")])
def test_a_cancel_says_what_really_happened(world, active, words):
    errand = world.committed(call={"state": "active"})[0] if active else world.errand()
    item = world.item("change", change=Change(errand_id=errand, action="cancel"))
    tidy.tidy(world.tx, world.wake)
    assert words in world.one("select data->'answer'->>'text' from items where id = %s", item)
    assert world.one("select status from items where id = %s", item) == "handled"


# ---- what a search hears
@pytest.mark.parametrize(
    "contact_name, expected", [("plumber", "plumber"), (None, "general"), ("Sample Child", "general")]
)
def test_a_search_never_hears_the_goal_of_an_errand(world, monkeypatch, contact_name, expected):
    finder = fakes.FakeFinder(Found(name="F", phone="98000 00001", text="", source_url="u"))
    monkeypatch.setattr(fakes, "get_finder", lambda: finder)
    details = {"request": "x"} | ({"contact_name": contact_name} if contact_name else {})
    errand = world.errand(
        "general", contact=False, goal="her knee surgery", has_personal=True, details=details
    )
    registry.TOOLS["find"].prepare(world.state(), {"what": f"errand:{errand}"})
    assert finder.searches == [(expected, "Hilltown")]


def test_a_search_for_a_question_leaves_out_her_medicine(world, monkeypatch):
    finder = fakes.FakeFinder()
    monkeypatch.setattr(fakes, "get_finder", lambda: finder)
    world.supply(value="Mednol 5 mg")
    item = world.item(text="When does the shop that sells Mednol open?")
    registry.TOOLS["find"].prepare(world.state(), {"what": f"item:{item}"})
    assert "Mednol" not in finder.searches[0][0] and "shop" in finder.searches[0][0]


# ---- no waiting for the scan
def test_calls_a_wake_queued_are_placed_at_once(monkeypatch):
    placed = []
    monkeypatch.setattr(loop, "run_wakeup", lambda wakeup_id: [4, 5])
    monkeypatch.setattr(tasks.deliver, "delay", placed.append)
    tasks.run_wakeup.apply(args=[7], throw=True)
    assert placed == [4, 5]
