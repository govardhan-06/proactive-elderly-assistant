"""Results of a search are somebody else's words, and what became of a pause or a cancel is said plainly."""

import pytest

from app import clock, fakes, tasks
from app.agent import loop, registry, tidy
from app.contracts import Answer, Change, Found
from app.db import FOREVER
from tests.agent.phone import USAGE

ANSWERED = USAGE.model_copy(update={"what": "answer"})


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
def change(world, action, **details):
    world.item("change", True, change=Change(action=action, details=details))
    tidy.tidy(world.tx, world.wake)
    return world.one("select paused_until from people where id = %s", world.her)


def test_a_pause_lasts_as_long_as_they_say_and_they_can_end_it(world):
    assert change(world, "pause", until="2027-01-10T15:00:00") == clock.now().replace(hour=15)
    assert change(world, "resume") is None
    assert change(world, "pause") == FOREVER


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
    errand = world.errand("general", contact=False, goal="her knee surgery", details=details)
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
