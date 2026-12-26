"""Whole errands with a scripted phone: who is rung, how often and in which order."""

import json
import threading
from datetime import timedelta

import pytest

from app import actions, clock, errand_types
from app.agent import loop
from app.contracts import Answer, Change, Item, ModelUnavailable, Usage
from tests.agent.phone import USAGE, sensible
from tests.agent.world import World

OFFER = {"result": "offer", "offer": {"kind": "order", "what": "milk", "amount_paise": 48000}}
BOOKING = {"kind": "booking", "what": "visit moved", "when_text": "Tuesday 5 pm"}
YES = {"answer": "yes"}


def test_a_refill_she_phones_in_for_a_known_pharmacy_rings_her_twice(live):
    w = live.w
    supply = w.supply()
    details = {"medicine": "Mednol", "strength": "5 mg", "quantity": "30"}
    w.errand_item(phone=True, kind="refill", details=details, contact_id=w.contact(), confirmed=True)
    w.new_wake()
    live.answer("ask_service", service=OFFER)
    live.answer("ask_elder", consent=YES)
    live.answer("commit", commit={"result": "confirmed"})
    live.answer("tell_elder")
    live.quiet()
    assert live.times("ask_elder", "tell_elder") == 2
    assert w.one("select outcome from errands") == "done"
    assert w.one("select status from errands") == "closed"
    due = clock.now().date() + timedelta(days=3 + 30)
    assert w.one("select due_on from memory where id = %s", supply) == due


def test_no_to_an_offer_rings_her_no_more(live):
    live.w.errand()
    live.w.new_wake()
    live.answer("ask_service", service=OFFER)
    live.answer("ask_elder", consent={"answer": "no"})
    live.quiet()
    live.later(days=1)
    live.quiet()
    assert live.times("ask_elder", "tell_elder") == 1
    assert live.w.one("select outcome || status from errands") == "declinedclosed"


def test_two_finished_errands_are_told_in_one_call(live):
    live.w.errand(outcome="unreachable", goal="first thing")
    live.w.errand(outcome="refused", goal="second thing")
    live.w.new_wake()
    live.answer("tell_elder")
    live.quiet()
    assert "first thing" in live.rang[0][1]["brief"] and "second thing" in live.rang[0][1]["brief"]
    assert live.w.one("select count(*) from errands where status = 'open'") == 0


def test_a_due_date_is_raised_once_even_after_a_no_over_seven_daily_reviews(live):
    live.w.supply(7)
    live.w.new_wake("daily_review")
    live.answer("ask_elder", reaction="no")
    for _ in range(7):
        live.w.new_wake("daily_review")
        live.quiet()
        live.later(days=1)
    assert len(live.rang) == 1
    assert live.w.one("select count(*) from errands") == 1


def move_and_tell_the_driver(w):
    details = {"action": "change", "with_whom": "Dr Y"}
    first = w.errand_item(
        phone=True, kind="appointment", details=details, contact_id=w.contact(), confirmed=True
    )
    request = w.one("select request_id from items where id = %s", first)
    driver = w.contact(name="Driver")
    columns = {"after_item_id": first, "request_id": request}
    draft = {"kind": "general", "details": {"request": "tell the new time"}, "contact_id": driver}
    w.errand_item(columns=columns, confirmed=True, **draft)
    w.new_wake()
    return driver


def test_the_driver_hears_the_new_time_only_after_the_visit_is_moved(live):
    driver = move_and_tell_the_driver(live.w)
    rung = "select count(*) from conversations where contact_id = %s"
    live.answer("ask_service", service={"result": "offer", "offer": BOOKING})
    live.answer("ask_elder", consent=YES)
    live.answer("commit", commit={"result": "confirmed"})
    assert live.w.one(rung, driver) == 0
    live.answer("ask_elder", details_confirmed=True)  # the new time is news to her
    assert "Tuesday 5 pm" in live.rang[-1][1]["brief"] and "Booked" in live.rang[-1][1]["brief"]
    live.answer("ask_service", service={"result": "answer", "answer": "fine"})
    assert "Tuesday 5 pm" in live.rang[-1][1]["brief"]
    assert live.w.one(rung, driver) == 1


def test_the_driver_is_never_rung_when_the_visit_is_not_moved(live):
    driver = move_and_tell_the_driver(live.w)
    live.answer("ask_service", service={"result": "refused"})
    live.answer("tell_elder")
    live.quiet()
    assert "So this was not done" in live.rang[-1][1]["brief"]
    assert live.w.one("select count(*) from conversations where contact_id = %s", driver) == 0
    assert live.w.one("select count(*) from items where status = 'dropped'") == 1


def test_a_missed_call_is_tried_three_times_with_a_pause_between(live):
    live.w.errand()
    live.w.new_wake()
    for _ in range(3):
        live.missed("ask_service")
    live.answer("tell_elder")
    live.quiet()
    assert live.times("ask_service") == 3
    assert live.w.one("select outcome from errands") == "unreachable"


def test_a_question_typed_on_the_page_is_answered_there(live, fake_models):
    w = live.w
    usage = Usage(what="understand", model="fake", latency_ms=1)
    fake_models.script("understand", ([Item(type="question", text="Who is her doctor?")], [usage]))
    fake_models.script(
        "answer", (Answer(text="Dr Y", basis="facts"), usage.model_copy(update={"what": "answer"}))
    )
    w.make.row("memory", person_id=w.her, kind="fact", key="doctor", value="Dr Y", source="setup")
    request = w.make.row(
        "requests", person_id=w.her, channel="web", from_role="family", trust="family", text="doctor?"
    )
    w.new_wake(request_id=request)
    live.quiet()
    assert w.one("select data->'answer'->>'text' from items") == "Dr Y"
    assert w.one("select status from items") == "handled"
    assert w.one("select count(*) from usage where what in ('understand', 'answer')") == 2


@pytest.mark.parametrize(
    "answer, expected",
    [
        (Answer(text="It is due on the 25th", basis="facts"), "could not find that out"),
        (Answer(text="Boil the dal first", basis="general"), "general knowledge"),
        (Answer(text="Usually until 9", basis="general", offer_to_ask=True), "Shall I ring and ask?"),
    ],
)
def test_an_answer_says_where_it_comes_from_and_invents_no_number(live, fake_models, answer, expected):
    fake_models.script("answer", (answer, USAGE.model_copy(update={"what": "answer"})))
    live.w.item(phone=True)
    live.w.new_wake()
    live.answer("tell_elder")
    live.quiet()
    assert expected in live.rang[0][1]["brief"]
    assert live.w.one("select status from items") == "handled"


def test_a_new_errand_type_needs_only_its_file(live, tmp_path, monkeypatch):
    (tmp_path / "umbrella_repair.toml").write_text(
        'use_when = "An umbrella is broken."\nfind_out = ["price"]\nshare_before_yes = ["colour"]\n'
        'share_after_yes = ["person_name"]\ncommits = ["order"]\nguidance = ["Be brief."]\n'
        '[[fields]]\nname = "colour"\nask = "Which colour?"\n'
    )
    monkeypatch.setattr(errand_types, "FOLDER", tmp_path)
    live.w.errand_item(kind="umbrella_repair", details={"colour": "blue"}, contact_id=live.w.contact())
    live.w.new_wake()
    live.answer("ask_elder", details_confirmed=True)
    live.answer("ask_service", service=OFFER)
    live.answer("ask_elder", consent=YES)
    live.answer("commit", commit={"result": "confirmed"})
    live.answer("tell_elder")
    live.quiet()
    assert live.w.one("select outcome || status from errands") == "doneclosed"
    before, after = (v for purpose, v in live.rang if purpose in ("ask_service", "commit"))
    assert "blue" in before["brief"] and "Testa" not in json.dumps(before)
    assert "Testa Person" in after["may_share"] and "Rose" not in json.dumps(after)


# ---- the loop ---------------------------------------------------------------------------
def test_every_decision_is_saved_with_what_the_model_saw_and_what_it_cost(live):
    live.w.errand()
    live.w.new_wake()
    live.run()
    rows = live.tx.execute(
        "select d.*, u.latency_ms, u.tokens_in, u.tokens_out, u.cost_paise from decisions d"
        " join usage u on u.id = d.usage_id"
    ).fetchall()
    assert rows and len(rows) == live.w.one("select count(*) from decisions")
    first = rows[0]
    assert first["tool"] == "call_service" and first["allowed"] and first["errand_id"]
    assert "call_service" in [offer["name"] for offer in first["offered"]]
    assert first["input_summary"]["person_name"] == "Testa Person"
    assert (first["latency_ms"], first["tokens_in"], first["tokens_out"], first["cost_paise"]) == (
        700,
        900,
        40,
        3,
    )


def test_the_model_is_not_asked_when_there_is_nothing_to_choose(live, fake_models):
    fake_models.decide = None  # calling it would fail
    live.w.new_wake("daily_review")
    live.quiet()
    assert live.w.one("select status from wakeups order by id desc limit 1") == "done"


@pytest.mark.parametrize("how", ["refusals", "down"])
def test_a_model_that_cannot_choose_leaves_it_to_the_family_and_she_is_told(live, fake_models, how):
    def wrong(state, offers):
        if how == "down":
            raise ModelUnavailable
        return loop.Decision(tool="commit", arguments={"offer": 1}, usage=USAGE)

    fake_models.decide = wrong
    live.w.errand()
    live.w.item()
    live.w.new_wake()
    live.next("tell_elder")
    assert live.w.one("select outcome from errands") == "needs_family"
    assert live.w.one("select status from items") == "dropped"
    assert live.w.one("select count(*) from decisions") == (3 if how == "refusals" else 0)
    assert live.w.one("select count(*) from events where level = 'amber'") == 2


def test_what_she_cancels_while_the_model_thinks_is_not_done(live, fake_models):
    errand, offer, _ = live.w.approved()

    def slow(state, offers):
        live.tx.execute(
            "update errands set status = 'closed', outcome = 'cancelled', closed_at = now() where id = %s",
            [errand],
        )
        return loop.Decision(tool="commit", arguments={"offer": offer}, usage=USAGE)

    fake_models.decide = slow
    live.w.new_wake()
    live.quiet()
    assert live.w.one("select count(*) from commitments") == 0
    assert live.w.one("select allowed from decisions") is False


def test_a_wake_that_runs_out_of_steps_comes_back_for_the_rest(live, fake_models):
    for number in range(8):
        live.w.reminder_item(clock.now() + timedelta(hours=number + 1))
    live.w.new_wake()
    live.run()
    assert live.w.one("select count(*) from reminders") == 6
    live.later(minutes=1)
    assert live.w.one("select count(*) from reminders") == 8


def test_two_wakes_of_one_person_never_overlap_and_two_people_run_together(live, fake_models):
    other = World(live.w.make)
    live.tx.execute("update wakeups set status = 'done'")
    mine = [live.w.new_wake(), live.w.new_wake()]
    theirs = other.new_wake()
    live.w.errand()
    other.errand()
    both_inside, inside, seen = threading.Barrier(2, timeout=10), [], []
    real = fake_models.decide

    def decide(state, offers):
        if state.person_id not in inside:
            inside.append(state.person_id)
            both_inside.wait()  # passes only when both people are being decided for at once
            seen.append(loop.run_wakeup(mine[1]))  # her second wake, while the first is running
        return real(state, offers)

    fake_models.decide = decide
    threads = [threading.Thread(target=loop.run_wakeup, args=[wake]) for wake in (mine[0], theirs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert sorted(inside) == sorted([live.w.her, other.her])
    assert seen == [[], []]
    assert live.w.one("select status from wakeups where id = %s", mine[1]) == "pending"
    loop.run_wakeup(mine[1])
    assert live.w.one("select status from wakeups where id = %s", mine[1]) == "done"


def test_a_wake_that_crashes_is_tried_again_and_then_left_to_the_family(live, fake_models):
    def broken(state, offers):
        raise RuntimeError("a bug")

    fake_models.decide = broken
    live.w.errand()
    wake = live.w.new_wake()
    for _ in range(3):
        with pytest.raises(RuntimeError):
            loop.run_wakeup(wake)
        live.at(clock.now() + timedelta(minutes=2))
    assert live.w.one("select status from wakeups where id = %s", wake) == "failed"
    assert live.w.one("select level from events where kind = 'needs_family'") == "amber"


def test_two_people_with_the_same_pharmacy_share_nothing(live):
    w, other = live.w, World(live.w.make)
    phone = w.make.phone()
    w.errand(contact_id=w.contact(phone=phone), details={"items": "goat cheese"})
    other.errand(contact_id=other.contact(phone=phone), details={"items": "rye bread"})
    live.tx.execute("update wakeups set status = 'done'")
    w.new_wake()
    live.answer("ask_service", service=OFFER)
    state = other.state()
    assert "goat" not in state.model_dump_json() and "milk" not in state.model_dump_json()
    assert state.errands[0].offer_id is None
    assert "rye" not in w.state().model_dump_json()


@pytest.mark.parametrize("missed", [0, 2])
def test_an_order_stopped_because_her_yes_grew_old_starts_again_with_a_new_offer(live, missed):
    """Delivery cancels such a call at the moment of sending; nobody was rung, so nobody was unreachable."""
    errand, offer, commitment = live.w.committed("not_placed")
    live.w.missed("commit", errand, times=missed, commitment_id=commitment)
    old = {"state": "cancelled", "cancel_reason": "her yes is too old"}
    live.w.call("commit", errand, commitment_id=commitment, **old)
    live.at(clock.now() + timedelta(hours=12))
    live.at(clock.now().replace(hour=10) + timedelta(days=1))
    live.w.new_wake("conversation_ended")
    live.answer("ask_service", service=OFFER)
    live.answer("ask_elder", consent=YES)
    live.answer("commit", commit={"result": "confirmed"})
    assert live.w.one("select count(*) from commitments where offer_id = %s", offer) == 1
    live.answer("tell_elder")
    live.quiet()
    assert live.w.one("select outcome from errands") == "done"


def test_a_yes_from_last_evening_is_not_used_to_try_the_order_again(live):
    live.at("2027-01-10 19:00")
    errand, offer, commitment = live.w.committed()
    live.w.missed("commit", errand, commitment_id=commitment)
    live.at("2027-01-11 10:00")
    assert live.w.refusal("commit", offer=offer)
    live.w.new_wake("deferred")
    live.answer("ask_service", service=OFFER)
    assert live.w.one("select status from commitments") == "not_placed"
    live.answer("ask_elder", consent=YES)
    live.answer("commit", commit={"result": "confirmed"})
    live.answer("tell_elder")
    live.quiet()
    assert live.w.one("select outcome from errands") == "done"


@pytest.mark.parametrize("state, replaced", [("queued", True), ("active", False)])
def test_a_change_stops_an_order_that_has_not_gone_out_yet(live, fake_models, state, replaced):
    errand, _, _ = live.w.committed(call={"state": state})
    change = Change(errand_id=errand, action="update", details={"items": "3 litres of milk"})
    item = live.w.item("change", change=change)
    seen = []

    def decide(now, offers):  # the old order must be stopped before the model is even asked
        seen.append(live.w.one("select state from conversations where purpose = 'commit'"))
        return sensible(now, offers)

    fake_models.decide = decide
    live.w.new_wake()
    live.run()
    if replaced:
        assert seen[0] == "cancelled"
        newest = live.w.one("select details from errands order by id desc limit 1")
        assert newest == {"items": "3 litres of milk"}
        assert live.w.one("select status from items where id = %s", item) == "handled"
    else:
        assert live.w.one("select count(*) from errands") == 1
        assert live.w.one("select level from events where kind = 'cancel_after_commit'") == "amber"
        text = live.w.one("select data->'answer'->>'text' from items where id = %s", item)
        assert "may already have been placed" in text


def test_a_forbidden_request_about_a_contact_in_use_does_not_break_her_wakes(live):
    shop = live.w.contact()
    live.w.errand(contact_id=shop)
    live.w.errand_item(contact_id=shop, allowed=False)
    live.w.due_task(contact_id=shop, allowed=False)
    live.w.new_wake()
    live.run()
    assert live.w.one("select count(*) from errands where outcome = 'not_allowed'") == 2


def test_a_full_stop_asks_no_model_every_two_minutes(live, fake_models):
    live.w.errand()
    actions.stop_everything(live.tx)
    model, fake_models.decide = fake_models.decide, None  # calling it would fail
    live.w.new_wake("deferred")
    live.later(days=1)
    assert live.w.one("select count(*) from wakeups where due_at = 'infinity'") == 1
    fake_models.decide = model
    actions.start_everything(live.tx)
    live.next("ask_service")


def test_a_number_that_stays_busy_asks_no_model_either(live, fake_models):
    errand = live.w.errand()
    phone = live.w.one("select phone from contacts where id = %s", live.w.contact_of(errand))
    live.w.make.conversation(live.w.make.person(), "tell_elder", other_number=phone, state="active")
    fake_models.decide = None
    live.w.new_wake("deferred")
    for _ in range(3):
        live.later(minutes=2)
    assert live.w.one("select outcome from errands") is None


def test_an_order_nobody_answered_is_still_unreachable_however_old_her_yes_is(live):
    errand, _, commitment = live.w.committed("not_placed")
    live.w.missed("commit", errand, times=3, commitment_id=commitment)
    live.at(clock.now() + timedelta(days=1))
    live.w.new_wake("conversation_ended")
    live.answer("tell_elder")
    assert live.w.one("select outcome from errands") == "unreachable"
