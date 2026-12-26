"""She asks once and is rung back once. Real results and agent code; the phone and the models are fake."""

from datetime import timedelta

import pytest

from app import clock, results, state
from app.agent import loop, wording
from app.contracts import CommitReply, ConversationResult, ErrandDraft, Item, YesUpTo
from tests.agent.phone import sensible
from tests.results.conftest import SAID, order, reading, yes

DETAILS = {"medicine": "Amlodipine", "strength": "5 mg", "quantity": "30"}


class Story:
    def __init__(self, desk):
        self.desk, self.tx = desk, desk.tx
        self.tx.execute("delete from errands")
        self.supply = desk.make.row(
            "memory",
            person_id=desk.her,
            kind="supply",
            key="blood pressure tablets",
            value="Amlodipine",
            data=DETAILS | {"lasts_days": "30", "last_price_rs": "480"},
            contact_id=desk.shop,
            due_on=clock.now().date() + timedelta(days=20),
            source="setup",
        )
        self.placed = []  # (purpose, variables) of every call we made

    def she_rings(self, limit=530, sure=True, kind="refill", contact=None, details=DETAILS, **terms):
        yes = None
        if limit or terms:
            amount, act = limit and limit * 100, "booking" if kind == "appointment" else "order"
            yes = YesUpTo(kind=act, amount_paise=amount, evidence=SAID, **terms)
        draft = ErrandDraft(
            kind=kind,
            goal="Get more tablets",
            details=details,
            contact_id=contact or self.desk.shop,
            confirmed=True,
            has_personal=True,  # what 105B says of nearly every medicine
            yes_up_to=yes,
        )
        item = Item(type="errand", text="She wants more tablets", errand=draft)
        call = self.desk.call("inbound")
        self.desk.finish(call, reading(items=[item], identity_confirmed=sure))

    def next_call(self):
        """Runs the agent; returns the one call it queued, or None."""
        while wake := self.desk.one(
            "select id from wakeups where status = 'pending' and due_at <= %s order by id limit 1",
            clock.now(),
        ):
            loop.run_wakeup(wake["id"])
        calls = self.tx.execute("select * from conversations where state = 'queued'").fetchall()
        assert len(calls) <= 1
        return calls[0] if calls else None

    def answer(self, purpose, **said):
        call = self.next_call()
        assert call and call["purpose"] == purpose
        variables = wording.build(self.tx, call["id"]).variables
        self.placed.append((purpose, variables))
        self.tx.execute(
            "update conversations set state = 'ended', result = 'connected', started_at = %s, ended_at = %s"
            " where id = %s",
            [clock.now(), clock.now(), call["id"]],
        )
        self.desk.models.script("read", reading(**said))
        results.handle_result(
            call["id"], ConversationResult(other_number=call["other_number"], result="connected")
        )
        return variables

    def errand(self):
        row = self.desk.one("select id from errands order by id desc limit 1")
        return state.errand_view(self.tx, row["id"])


@pytest.fixture
def story(desk, fake_models):
    fake_models.decide = sensible
    return Story(desk)


def test_a_normal_refill_is_one_call_to_the_shop_and_one_to_her(story):
    story.she_rings()
    shop = story.answer(
        "commit", commit=CommitReply(result="confirmed", amount_paise=49000, when_text="this evening")
    )
    assert "530" in shop["rules"] and "530" not in shop["brief"]  # the shop is not told how high she would go
    assert "Amlodipine" in shop["brief"] and "12 Rose Lane" in shop["may_share"]
    her = story.answer("tell_elder", heard=True)
    assert story.next_call() is None
    assert [purpose for purpose, _ in story.placed] == ["commit", "tell_elder"]
    assert "Rs 490" in her["brief"] and "this evening" in her["brief"] and "530" not in her["brief"]
    assert story.errand().outcome == "done"
    memory = story.desk.one("select data, due_on from memory where id = %s", story.supply)
    assert memory["data"]["last_price_rs"] == "490"
    assert (memory["due_on"] - clock.now().date()).days == 20 + 30


def test_what_she_just_ordered_is_not_raised_again(story):
    story.tx.execute("update memory set due_on = %s", [clock.now().date() + timedelta(days=3)])
    story.she_rings(details=DETAILS | {"medicine": "Amlodipine 5 mg"})  # 105B often puts the strength in
    story.answer("commit", commit=CommitReply(result="confirmed", amount_paise=48000))
    story.answer("tell_elder", heard=True)
    story.desk.make.row(
        "wakeups", person_id=story.desk.her, reason="daily_review", dedupe_key="d", due_at=clock.now()
    )
    assert story.next_call() is None


def test_over_the_limit_nothing_is_placed_and_she_is_asked(story):
    story.she_rings()
    story.answer("commit", commit=CommitReply(result="changed", new_offer=order(amount_paise=61000)))
    asked = story.next_call()
    assert asked["purpose"] == "ask_elder" and asked["offer_id"]
    assert "Rs 610" in wording.build(story.tx, asked["id"]).variables["brief"]
    assert story.desk.count("commitments", "status = 'superseded'") == 1
    assert story.errand().outcome is None


def test_a_yes_to_the_higher_price_places_the_order(story, at):
    story.she_rings()
    story.answer("commit", commit=CommitReply(result="changed", new_offer=order(amount_paise=61000)))
    story.answer("ask_elder", consent=yes())
    assert story.next_call() is None  # the shop was rung a moment ago
    at(clock.now() + timedelta(minutes=6))
    call = story.next_call()
    assert call and call["purpose"] == "commit"
    assert "Rs 610" in str(wording.build(story.tx, call["id"]).variables)


def test_a_different_product_places_nothing_and_she_is_told(story):
    story.she_rings()
    story.answer("commit", commit=CommitReply(result="refused", answer="They only have another brand"))
    story.answer("tell_elder", heard=True)
    assert story.next_call() is None
    assert story.errand().outcome == "refused"


def test_a_confirmed_price_above_her_limit_is_never_called_done(story):
    story.she_rings()
    story.answer("commit", commit=CommitReply(result="confirmed", amount_paise=61000))
    story.next_call()
    assert story.errand().outcome == "unknown"


@pytest.mark.parametrize("why", ["no limit", "did not say her name", "new number", "over what is allowed"])
def test_without_a_good_yes_the_price_is_asked_first(story, why):
    if why == "no limit":
        story.she_rings(limit=None)
    elif why == "did not say her name":
        story.she_rings(sure=False)
    elif why == "new number":
        story.she_rings(contact=story.desk.make.contact(story.desk.her, source="person"))
    else:
        story.she_rings(limit=20_001)
    assert story.next_call()["purpose"] in ("ask_service", "ask_elder")
    assert story.desk.count("consents") == 0


def test_a_visit_at_any_time_that_suits_her_is_booked_in_one_call(story):
    clinic = story.desk.make.contact(story.desk.her, name="Clinic", source="family")
    details = {"action": "a new visit", "with_whom": "Dr Y"}
    terms = {"when_text": "any time Tuesday morning"}
    story.she_rings(limit=None, kind="appointment", contact=clinic, details=details, **terms)
    clinic_hears = story.answer("commit", commit=CommitReply(result="confirmed", when_text="Tuesday 10 am"))
    assert "any time Tuesday morning" in clinic_hears["rules"]
    assert "Tuesday 10 am" in story.answer("tell_elder", heard=True)["brief"]
    assert story.next_call() is None


def test_when_the_agent_raises_a_refill_her_yes_with_a_limit_needs_no_second_question(story):
    story.tx.execute("update memory set due_on = %s", [clock.now().date()])
    story.desk.make.row(
        "wakeups", person_id=story.desk.her, reason="daily_review", dedupe_key="d", due_at=clock.now()
    )
    asked = story.next_call()
    brief = wording.build(story.tx, asked["id"]).variables["brief"]
    assert "Rs 530" in brief and "City Pharmacy" in brief  # about 10% above the last price
    yes = YesUpTo(kind="order", amount_paise=53000, evidence=SAID)
    story.answer("ask_elder", heard=True, details_confirmed=True, yes_up_to=yes)
    story.answer("commit", commit=CommitReply(result="confirmed", amount_paise=48000))
    story.answer("tell_elder", heard=True)
    assert story.next_call() is None


def test_what_she_usually_orders_is_known_while_she_asks(story):
    facts = wording.known_facts(story.tx, story.desk.her)
    for text in ("5 mg", "30", "City Pharmacy", "Rs 530"):
        assert text in facts
