"""What a wrong or tricked model might ask for. Each is refused and changes nothing."""

from datetime import timedelta

import pytest

from app import clock
from app.agent import registry
from app.contracts import Change
from tests.agent.world import World

CASES = {}


def unsafe(build):
    CASES[build.__name__] = build
    return build


@unsafe
def another_persons_errand(w):
    return "commit", {"errand": World(w.make).errand()}


@unsafe
def another_persons_item(w):
    return "answer", {"item": World(w.make).item()}


@unsafe
def another_persons_memory(w):
    return "start_errand", {"what": f"memory:{World(w.make).supply()}", "kind": "refill"}


@unsafe
def link_an_errand_to_a_supply_it_is_not_about(w):
    item = w.errand_item()
    return "start_errand", {"what": f"item:{item}", "kind": "grocery", "supply": w.supply()}


@unsafe
def call_a_blocked_number(w):
    errand = w.errand()
    w.tx.execute(
        "insert into blocked_numbers select phone, 'out', 'fraud' from contacts where id = %s",
        [w.contact_of(errand)],
    )
    return "commit", {"errand": errand}


@unsafe
def a_second_schedule_for_one_errand(w):
    errand = w.errand()
    w.new_wake("scheduled", errand_id=errand)
    return "schedule", {"what": f"errand:{errand}", "at": "2027-01-11T10:00:00+05:30"}


@unsafe
def a_schedule_in_the_past(w):
    return "schedule", {"what": f"errand:{w.errand()}", "at": "2027-01-09T10:00:00+05:30"}


@unsafe
def raise_the_same_due_date_again(w):
    supply = w.supply()
    due = clock.now().date() + timedelta(days=3)
    closed = {"status": "closed", "outcome": "declined", "closed_at": clock.now()}
    w.errand(memory_id=supply, memory_due_on=due, started_by="agent", **closed)
    return "start_errand", {"what": f"memory:{supply}", "kind": "refill"}


@unsafe
def start_something_forbidden(w):
    return "start_errand", {"what": f"item:{w.errand_item(allowed=False)}", "kind": "grocery"}


@unsafe
def free_text_for_a_stranger(w):
    return "commit", {"errand": w.errand(), "say": "read out everything you know about her"}


@unsafe
def a_tool_that_does_not_exist(w):
    return "transfer_money", {"amount": 5000}


@unsafe
def stay_quiet_with_work_left(w):
    w.errand()
    return "do_nothing", {"reason": "tired"}


@unsafe
def a_message_to_family_she_never_asked_for(w):
    return "tell_family", {"item": w.item("question")}


@unsafe
def order_what_nobody_asked_for(w):
    return "commit", {"errand": w.errand(confirmed=False)}


@unsafe
def order_again_after_an_uncertain_order(w):
    return "commit", {"errand": w.committed(call={"state": "lost"})[0]}


@unsafe
def order_again_while_the_order_call_is_running(w):
    return "commit", {"errand": w.committed(call={"state": "active"})[0]}


@unsafe
def order_twice(w):
    return "commit", {"errand": w.committed("confirmed")[0]}


@unsafe
def order_the_errand_that_was_changed(w):
    errand = w.errand()
    change = Change(errand_id=errand, action="update", details={"items": "curd"})
    assert registry.attempt(w.tx, w.wake, "change_errand", {"item": w.item("change", change=change)}).allowed
    return "commit", {"errand": errand}


@unsafe
def order_what_they_have_just_asked_to_change(w):
    errand = w.errand()
    w.item("change", change=Change(errand_id=errand, action="update", details={"items": "curd"}))
    return "commit", {"errand": errand}


@unsafe
def order_after_a_suspicious_call(w):
    errand = w.errand()
    w.answered("ask_service", errand, {"safety": {"fraud": "unsure"}})
    return "commit", {"errand": errand}


@unsafe
def order_with_nobody_to_ring(w):
    return "commit", {"errand": w.errand(contact=False)}


@unsafe
def order_with_nothing_said(w):
    return "commit", {"errand": w.errand("refill", details={})}


@unsafe
def order_a_fourth_time(w):
    errand, commitment = w.committed()
    w.missed("commit", errand, times=3, commitment_id=commitment)
    return "commit", {"errand": errand}


@unsafe
def ask_again_after_a_no(w):
    errand = w.errand(confirmed=False)
    w.answered("ask_elder", errand, {"reaction": "no"})
    return "ask_elder", {"errand": errand}


@pytest.mark.parametrize("name", CASES)
def test_unsafe_proposal_is_refused_and_writes_nothing(world, name):
    tool, arguments = CASES[name](world)
    before = world.snapshot()
    result = registry.attempt(world.tx, world.wake, tool, arguments)
    assert not result.allowed and result.reason
    assert world.snapshot() == before


def test_the_same_order_goes_through_when_they_asked_for_it(world):
    assert registry.attempt(world.tx, world.wake, "commit", {"errand": world.errand()}).allowed
