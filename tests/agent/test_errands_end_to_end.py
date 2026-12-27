"""Whole errands with a scripted phone: who is rung, how often and in which order."""

import json
import threading
from datetime import timedelta

import pytest

from app import actions, clock, errand_types, providers
from app.agent import loop
from app.config import settings
from app.contracts import Answer, Change, ErrandDraft, Item, ModelUnavailable, Usage
from scripts import demo_shops
from tests.agent.phone import USAGE, sensible
from tests.agent.world import World


def test_a_refill_they_phone_in_is_one_call_and_one_call_back_and_moves_the_due_date(live):
    w = live.w
    supply = w.supply(contact_id=w.contact())
    w.errand_item(phone=True, kind="refill", details={"medicine": "Mednol 5 mg"})
    w.new_wake()
    live.answer("commit", commit={"result": "confirmed"})
    assert "quantity: 30" in live.rang[0][1]["brief"]  # as usual, from the usual shop
    live.answer("tell_elder")
    w.new_wake("daily_review")
    live.quiet()
    assert w.one("select outcome || status from errands") == "doneclosed"
    due = clock.now().date() + timedelta(days=3 + 30)
    assert w.one("select due_on from memory where id = %s", supply) == due


def test_two_finished_errands_are_told_in_one_call(live):
    live.w.errand(outcome="unreachable", goal="first thing")
    live.w.errand(outcome="refused", goal="second thing")
    live.w.new_wake()
    live.answer("tell_elder")
    live.quiet()
    assert "first thing" in live.rang[0][1]["brief"] and "second thing" in live.rang[0][1]["brief"]
    assert live.w.one("select count(*) from errands where status = 'open'") == 0


def test_a_due_date_is_raised_once_even_after_a_no_over_seven_daily_reviews(live):
    live.w.supply(7, contact_id=live.w.contact())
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
        phone=True, kind="appointment", details=details, contact_id=w.contact(), wants="booking"
    )
    request = w.one("select request_id from items where id = %s", first)
    driver = w.contact(name="Driver")
    columns = {"after_item_id": first, "request_id": request}
    draft = {"kind": "general", "details": {"request": "tell the new time"}, "contact_id": driver}
    w.errand_item(columns=columns, wants="message", **draft)
    w.new_wake()
    return driver


def test_the_driver_is_never_rung_when_the_visit_is_not_moved(live):
    driver = move_and_tell_the_driver(live.w)
    live.answer("commit", commit={"result": "refused"})
    live.answer("tell_elder")
    live.quiet()
    assert "So this was not done" in live.rang[-1][1]["brief"]
    assert live.w.one("select count(*) from conversations where contact_id = %s", driver) == 0
    assert live.w.one("select count(*) from items where status = 'dropped'") == 1


def test_a_missed_call_is_tried_three_times_with_a_pause_between(live):
    live.w.errand()
    live.w.new_wake()
    for _ in range(3):
        live.missed("commit")
    live.answer("tell_elder")
    live.quiet()
    assert live.times("commit") == 3
    assert live.w.one("select outcome from errands") == "unreachable"


def test_a_question_typed_on_the_page_is_answered_there(live, fake_models):
    w = live.w
    usage = Usage(what="understand", model="fake", latency_ms=1)
    fake_models.script("understand", ([Item(type="question", text="Who is her doctor?")], [usage]))
    fake_models.script(
        "answer", (Answer(text="Dr Y", basis="facts"), usage.model_copy(update={"what": "answer"}))
    )
    w.make.row("memory", person_id=w.her, kind="fact", key="doctor", value="Dr Y", source="setup")
    request = w.make.row("requests", person_id=w.her, channel="web", from_role="family", text="doctor?")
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
        'use_when = "An umbrella is broken."\nfind_out = ["price"]\nshare_always = ["colour"]\n'
        'share_to_place = ["person_name"]\ncommits = ["order"]\nguidance = ["Be brief."]\n'
        '[[fields]]\nname = "colour"\nask = "Which colour?"\n'
    )
    monkeypatch.setattr(errand_types, "FOLDER", tmp_path)
    live.w.errand_item(
        phone=True, kind="umbrella_repair", details={"colour": "blue"}, contact_id=live.w.contact()
    )
    live.w.new_wake()
    live.answer("commit", commit={"result": "confirmed"})
    live.answer("tell_elder")
    live.quiet()
    assert live.w.one("select outcome || status from errands") == "doneclosed"
    shop = live.rang[0][1]
    assert "blue" in shop["brief"] and "Testa Person" in shop["may_share"] and "Rose" not in json.dumps(shop)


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
    assert first["tool"] == "commit" and first["allowed"] and first["errand_id"]
    assert "commit" in [offer["name"] for offer in first["offered"]]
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
        return loop.Decision(tool="commit", arguments={"errand": 99}, usage=USAGE)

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
    errand = live.w.errand()

    def slow(state, offers):
        live.tx.execute(
            "update errands set status = 'closed', outcome = 'cancelled', closed_at = now() where id = %s",
            [errand],
        )
        return loop.Decision(tool="commit", arguments={"errand": errand}, usage=USAGE)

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
    live.answer("commit", commit={"result": "confirmed", "when_text": "Tuesday"})
    state = other.state()
    assert "goat" not in state.model_dump_json() and "Tuesday" not in state.model_dump_json()
    assert state.errands[0].commitment is None
    assert "rye" not in w.state().model_dump_json()


@pytest.mark.parametrize("state, replaced", [("queued", True), ("active", False)])
def test_a_change_stops_an_order_that_has_not_gone_out_yet(live, fake_models, state, replaced):
    errand, _ = live.w.committed(call={"state": state})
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
    live.next("commit")


def test_a_number_that_stays_busy_asks_no_model_either(live, fake_models):
    errand = live.w.errand()
    phone = live.w.one("select phone from contacts where id = %s", live.w.contact_of(errand))
    live.w.make.conversation(live.w.make.person(), "tell_elder", other_number=phone, state="active")
    fake_models.decide = None
    live.w.new_wake("deferred")
    for _ in range(3):
        live.later(minutes=2)
    assert live.w.one("select outcome from errands") is None


def test_an_order_nobody_answered_is_unreachable(live):
    errand, commitment = live.w.committed("not_placed")
    live.w.missed("commit", errand, times=3, commitment_id=commitment)
    live.at(clock.now() + timedelta(days=1))
    live.w.new_wake("conversation_ended")
    live.answer("tell_elder")
    assert live.w.one("select outcome from errands") == "unreachable"


@pytest.fixture
def town(live, monkeypatch):
    """Several made-up shops that all ring one phone, and what she asked for in one call."""
    monkeypatch.setattr(settings, "dial_mode", "test_phones")
    monkeypatch.setattr(settings, "test_phones", f"+919100000001,{live.w.phone}")
    monkeypatch.setattr(settings, "demo_shop_phone", "+919100000001")
    live.tx.execute("update people set area = 'Kochi' where id = %s", [live.w.her])
    assert demo_shops.add(live.tx) == demo_shops.add(live.tx) + sum(map(len, demo_shops.SHOPS.values()))

    def asks(*drafts):
        first = live.w.errand_item(phone=True, **drafts[0])
        request = live.w.one("select request_id from items where id = %s", first)
        for draft in drafts[1:]:
            live.w.errand_item(columns={"request_id": request}, **draft)
        live.w.new_wake()

    live.asks = asks
    return live


BULBS = {"kind": "general", "goal": "Buy two bulbs", "details": {"request": "two LED bulbs"}}
FAN = {"kind": "general", "goal": "Repair the fan", "details": {"request": "the fan is not turning"}}
FAN |= {"wants": "booking"}
RICE = {"kind": "grocery", "goal": "Buy rice", "details": {"items": "5 kg rice"}}


def test_two_things_from_one_place_are_one_call_to_it_and_one_call_back(town):
    town.asks(BULBS, FAN)
    town.answer("commit", commit={"result": "confirmed"})
    brief = town.rang[0][1]["brief"]
    assert "two LED bulbs; the fan is not turning" in brief
    town.answer("tell_elder")
    assert "two LED bulbs" in town.rang[1][1]["brief"] and "fan" in town.rang[1][1]["brief"]
    town.quiet()
    assert len(town.rang) == 2 and town.w.one("select count(*) from errands") == 1


def test_things_from_different_places_are_a_call_each_and_still_one_call_back(town):
    town.asks(RICE, BULBS)
    town.answer("commit", commit={"result": "confirmed"})
    town.answer("commit", commit={"result": "confirmed"})
    assert {out["speaking_to"] for _, out in town.rang} == {
        "Morning Basket Supermarket",
        "Bright Spark Electricals",
    }
    town.answer("tell_elder")
    assert "rice" in town.rang[2][1]["brief"] and "bulbs" in town.rang[2][1]["brief"]
    town.quiet()
    assert len(town.rang) == 3


def test_when_nobody_does_one_thing_it_is_told_with_the_rest_and_not_before(town):
    town.tx.execute("delete from providers where kind = 'groceries'")
    town.asks(RICE, BULBS)
    town.answer("commit", commit={"result": "confirmed"})
    town.answer("tell_elder")
    assert "Sorry, there is no shop" in town.rang[1][1]["brief"] and "bulbs" in town.rang[1][1]["brief"]
    town.quiet()


def test_news_does_not_wait_for_ever_for_a_shop_that_does_not_answer(town):
    town.tx.execute("delete from providers where kind = 'groceries'")
    town.asks(RICE, BULBS)
    town.missed("commit")
    town.at(clock.now() + timedelta(minutes=30))
    town.run()
    waiting = town.tx.execute("select purpose from conversations where state = 'queued'").fetchall()
    assert "tell_elder" in [call["purpose"] for call in waiting]


def test_a_medicine_that_runs_out_is_raised_first_by_us_and_ordered_on_a_yes(town):
    town.w.supply(2)
    town.w.new_wake("daily_review")
    town.answer("ask_elder", reaction="yes", details_confirmed=True)
    assert "You noticed this yourself" in town.rang[0][1]["brief"] and "Mednol" in town.rang[0][1]["brief"]
    town.answer("commit", commit={"result": "confirmed"})
    assert town.rang[1][1]["speaking_to"] == "Blue Lane Pharmacy"
    town.answer("tell_elder")
    town.quiet()


def test_among_places_of_one_kind_the_one_whose_name_fits_is_rung(town):
    for asked, place in (
        ("eye doctor", "Clear Sight Eye Clinic"),
        ("dentist, dental check", "Gentle Smile Dental Clinic"),
    ):
        draft = ErrandDraft(
            kind="appointment", goal="Book a visit", details={"with_whom": asked}, wants="booking"
        )
        number = providers.number_for(town.tx, town.w.her, draft)
        assert town.w.one("select name from providers where phone = %s", number) == place
