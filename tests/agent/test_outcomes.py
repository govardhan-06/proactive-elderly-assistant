"""How errands end, what waits, and that nothing is left without a next step."""

from datetime import timedelta

import pytest

from app import actions, clock, fakes
from app.agent import registry, tidy
from app.contracts import Change, Found
from app.db import FOREVER


def service(world, times=1, **reading):
    errand = world.errand()
    for _ in range(times):
        world.answered("ask_service", errand, reading)
    return errand


def offered(world, amount=48000, answer=None, missed=0):
    errand = world.errand()
    offer = world.offer(errand, amount=amount)
    for reply in answer or []:
        world.answered("ask_elder", errand, {"consent": {"answer": reply}}, offer_id=offer)
    world.missed("ask_elder", errand, times=missed, offer_id=offer)
    return errand


def commit_missed(world):
    errand, _, commitment = world.committed()
    world.missed("commit", errand, times=3, commitment_id=commitment)
    return errand


def ordered(status, **call):
    return lambda w: w.committed(status, call=call or None)[0]


CONNECTED = {"state": "ended", "result": "connected", "read_at": "2027-01-10 05:00Z"}
NO_PRICE = {"result": "offer", "offer": {"kind": "order", "what": "milk"}}
FRAUD = {"safety": {"fraud": "yes"}}
OUTCOMES = {
    "confirmed": ("done", "info", ordered("confirmed")),
    "commit unclear": ("unknown", "amber", ordered("unknown")),
    "commit lost": ("unknown", "amber", ordered("placing", state="lost")),
    "commit read as fraud": ("unknown", "amber", ordered("placing", **CONNECTED, reading=FRAUD)),
    "commit not read": ("unknown", "amber", ordered("placing", **CONNECTED)),
    "commit refused": ("refused", "info", ordered("refused")),
    "commit never connected": ("unreachable", "amber", commit_missed),
    "answer only": ("answered", "info", lambda w: service(w, service={"result": "answer", "answer": "9"})),
    "she said no": ("declined", "info", lambda w: offered(w, answer=["no"])),
    "no clear yes": ("not_approved", "amber", lambda w: offered(w, answer=["unclear", "unclear"])),
    "she never answered": ("not_approved", "amber", lambda w: offered(w, missed=3)),
    "service refused": ("refused", "info", lambda w: service(w, service={"result": "refused"})),
    "service unclear": ("unclear", "info", lambda w: service(w, 2, service={"result": "unclear"})),
    "no price twice": ("needs_family", "amber", lambda w: service(w, 2, service=NO_PRICE)),
    "fraud": ("fraud", "red", lambda w: service(w, **FRAUD)),
    "unsure": ("stopped_unsure", "amber", lambda w: service(w, safety={"fraud": "unsure"})),
    "too expensive": ("needs_family", "amber", lambda w: offered(w, amount=20_000_01)),
}


@pytest.mark.parametrize("case", OUTCOMES)
def test_outcome_and_alert_follow_from_the_facts(world, case):
    outcome, level, build = OUTCOMES[case]
    errand = build(world)
    tidy.tidy(world.tx, world.wake)
    assert world.one("select outcome from errands where id = %s", errand) == outcome
    assert world.one("select level from events where errand_id = %s and kind = %s", errand, outcome) == level


def test_outcome_unreachable_service(world):
    errand = world.errand()
    world.missed("ask_service", errand, times=3)
    tidy.tidy(world.tx, world.wake)
    assert world.one("select outcome from errands where id = %s", errand) == "unreachable"


def test_outcome_no_number_found(world):
    errand = world.errand(contact=False)
    for _ in range(2):
        world.answered("ask_elder", errand)
    tidy.tidy(world.tx, world.wake)
    assert world.one("select outcome from errands where id = %s", errand) == "needs_family"


def test_outcome_cancelled_and_replaced(world):
    kept, dropped = world.errand(), world.errand()
    world.item("change", change=Change(errand_id=dropped, action="cancel"))
    change = Change(errand_id=kept, action="update", details={"items": "curd"})
    item = world.item("change", change=change)
    tidy.tidy(world.tx, world.wake)
    registry.attempt(world.tx, world.wake, "change_errand", {"item": item})
    rows = world.tx.execute("select status, outcome from errands where id = any(%s)", [[kept, dropped]])
    assert {tuple(row.values()) for row in rows} == {("closed", "cancelled")}
    assert [e.details for e in world.state().errands] == [{"items": "curd"}]


def test_outcome_forbidden_request_is_told_and_calls_no_service(world):
    world.errand_item(allowed=False)
    state, _ = tidy.tidy(world.tx, world.wake)
    assert state.errands[0].outcome == "not_allowed"
    assert registry.refusal(state, "tell_elder", {}) is None


def test_an_alert_already_raised_by_the_call_is_not_raised_again(world):
    errand = service(world, **FRAUD)
    world.make.row("events", person_id=world.her, errand_id=errand, kind="fraud", level="red", text="t")
    tidy.tidy(world.tx, world.wake)
    assert world.one("select count(*) from events where kind = 'fraud'") == 1


@pytest.mark.parametrize("lasts, days", [("30", 33), (None, None)])
def test_done_moves_the_due_date_by_how_long_it_lasts(world, lasts, days):
    supply = world.supply(3, data={"lasts_days": lasts} if lasts else {})
    world.committed("confirmed", memory_id=supply)
    tidy.tidy(world.tx, world.wake)
    expected = clock.now().date() + timedelta(days=days) if days else None
    assert world.one("select due_on from memory where id = %s", supply) == expected


# ---- not now is a delay -----------------------------------------------------------------
def deferred(world):
    return [
        row["due_at"]
        for row in world.tx.execute(
            "select due_at from wakeups where reason = 'deferred' and status = 'pending'"
        )
    ]


@pytest.mark.parametrize("why", ["night", "cap", "paused", "busy", "everything paused"])
def test_not_now_only_moves_the_work(world, why, at, monkeypatch):
    errand = world.errand()
    now = clock.now()
    morning = now.replace(hour=8, minute=0) + timedelta(days=1)
    if why == "night":
        now, until = at("2027-01-10 21:04"), morning
    elif why == "cap":
        monkeypatch.setattr("app.config.settings.max_calls_per_person_per_day", 0)
        until = morning
    elif why == "paused":
        until = now + timedelta(hours=2)
        world.tx.execute("update people set paused_until = %s where id = %s", [until, world.her])
    elif why == "busy":
        phone = world.one("select phone from contacts where id = %s", world.contact_of(errand))
        world.make.conversation(world.make.person(), "tell_elder", other_number=phone, state="active")
        until = now + timedelta(minutes=2)
    else:
        actions.stop_everything(world.tx)
        until = FOREVER
    for _ in range(2):
        _, allowed = tidy.tidy(world.tx, world.wake)
        assert "call_service" not in [name for name, rule in allowed.by_tool.items() if rule.choices]
    assert deferred(world) == [until]
    assert world.state().errands[0].outcome is None
    if why == "everything paused":
        actions.start_everything(world.tx)
        assert deferred(world) == [now]
    assert world.one("select count(*) from decisions") == 0


def test_a_call_of_her_own_that_is_under_way_needs_no_deferred_wake(world):
    world.call("ask_elder", world.errand(confirmed=False))
    world.errand(confirmed=False)
    tidy.tidy(world.tx, world.wake)
    assert deferred(world) == []


# ---- everything has an exit -------------------------------------------------------------
def two_without_a_number(w):
    for _ in range(2):
        errand = w.errand(contact=False)
        w.missed("ask_elder", errand, times=3)


def change_after_a_commit(w):
    errand = w.committed("placing", {"state": "active"})[0]
    w.item("change", change=Change(errand_id=errand, action="update", details={"items": "curd"}))


def change_of_nothing_known(w):
    w.item("change", change=Change(errand_id=w.errand(), action="update", details={"colour": "red"}))


def blocked(w):
    contact = w.contact_of(w.errand())
    w.tx.execute(
        "insert into blocked_numbers select phone, 'out', 'x' from contacts where id = %s", [contact]
    )


EXITS = {
    "two errands without a number": two_without_a_number,
    "change after a commit": change_after_a_commit,
    "change of something the errand does not have": change_of_nothing_known,
    "blocked number": blocked,
    "reminder in the past": lambda w: w.reminder_item(clock.now() - timedelta(hours=1)),
    "address by voice": lambda w: w.memory_item("address", "x", phone=True),
    "forget what is not there": lambda w: w.item("forget", memory_id=999),
    "unknown kind of errand": lambda w: w.errand_item(kind="nothing_like_this"),
    "an errand type that was removed": lambda w: w.errand("removed", details={}),
    "stored nonsense": lambda w: w.make.item(w.her),
    "pause of one errand": lambda w: w.item("change", change=Change(errand_id=w.errand(), action="pause")),
    "waited for something dropped": lambda w: w.errand_item(
        columns={"after_errand_id": w.errand(status="closed", outcome="refused", closed_at=clock.now())}
    ),
    "a planned task of an unknown kind": lambda w: w.due_task(kind="nothing_like_this"),
    "a new number that was never checked": lambda w: w.approved(contact_id=w.contact(used_at=None)),
}


@pytest.mark.parametrize("case", EXITS)
def test_nothing_is_left_open_with_nothing_coming(world, case):
    EXITS[case](world)
    before = world.one("select count(*) from events where level = 'amber' or kind = 'dropped'")
    state, allowed = tidy.tidy(world.tx, world.wake)
    assert allowed.loose == allowed.movable
    assert world.one("select count(*) from events where level = 'amber' or kind = 'dropped'") > before


def test_when_her_own_phone_may_not_be_rung_the_family_page_gets_it_all(world, monkeypatch):
    world.errand(outcome="done")
    world.errand()
    monkeypatch.setattr("app.config.settings.dial_mode", "test_phones")
    state, _ = tidy.tidy(world.tx, world.wake)
    assert state.errands == [] and deferred(world) == []
    assert world.one("select count(*) from events where kind = 'not_told'") == 2


def test_results_she_never_hears_go_to_the_family_page(world):
    errand = world.errand(outcome="unreachable")
    for _ in range(3):
        world.told(world.missed("tell_elder")[0], told=False, errand_id=errand)
    tidy.tidy(world.tx, world.wake)
    assert world.one("select status from errands where id = %s", errand) == "closed"
    assert world.one("select level from events where kind = 'not_told'") == "amber"


def test_find_saves_the_first_usable_number_as_new_and_searches_without_her_details(world, monkeypatch):
    finder = fakes.FakeFinder(
        Found(name="Bad", phone="112", text="", source_url="u"),
        Found(name="Herself", phone=world.phone, text="", source_url="u"),
        Found(name="Fixer", phone="98000 00001", text="", source_url="u"),
    )
    monkeypatch.setattr(fakes, "get_finder", lambda: finder)
    world.supply(value="Mednol")
    goal = f"plumber for Testa Person at 12 Rose Street, who takes Mednol, ring {world.phone}"
    details = {"request": "mend the tap", "contact_name": goal}
    errand = world.errand("general", contact=False, details=details, confirmed=False)
    choice = {"what": f"errand:{errand}"}
    found = registry.TOOLS["find"].prepare(world.state(), choice)
    assert registry.attempt(world.tx, world.wake, "find", choice, found).allowed
    view = world.state().errands[0]
    assert (view.contact_name, view.contact_is_new, view.searched) == ("Fixer", True, True)
    [(query, area)] = finder.searches
    assert area == "Hilltown" and "plumber" in query
    for private in ("Testa", "Person", "Rose", "Mednol", world.phone[3:]):
        assert private not in query
