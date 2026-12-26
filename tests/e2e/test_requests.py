"""Everything she can ask for, from her call to the last call back."""

import re

import pytest

from app.contracts import (
    Answer,
    Change,
    CommitReply,
    ErrandDraft,
    Found,
    Item,
    ReminderDraft,
    ServiceReply,
)
from scripts.demo import HER, NEW, SHOP

DETAILS = {
    "refill": {"medicine": "Amlodipine", "strength": "5 mg", "quantity": "30 tablets"},
    "grocery": {"items": "2 packets of milk"},
    "appointment": {"action": "new", "with_whom": "Dr Y"},
    "general": {"request": "when can you repair a fan"},
}
DONE = CommitReply(result="confirmed")


def errand(kind="refill", contact=None, after=None, wants="default", **draft) -> Item:
    """What they asked us to get done. wants=None: they only want to know something."""
    if wants == "default":
        wants = {"refill": "order", "grocery": "order"}.get(kind, "booking")
    draft = {"goal": f"a {kind}", "details": DETAILS[kind], "contact_id": contact, "wants": wants} | draft
    return Item(type="errand", text=kind, after_item=after, errand=ErrandDraft(kind=kind, **draft))


def reminder(at: str) -> Item:
    return Item(type="reminder", text="Doctor", reminder=ReminderDraft(text="the doctor", at=at))


def outcomes(story) -> list[str]:
    return [row["outcome"] for row in story.rows("select outcome from errands order by id")]


def never_asked(story) -> bool:
    """Nobody was asked who they are, or whether something may be shared, ordered or paid."""
    said = "\n".join(out.variables["brief"] for out in story.calls if out.agent == "elder")
    return not re.search(r"who (are|is)|name|address|shall|may (i|we)|clear yes|needed|limit", said, re.I)


ONE_STRIP = {"medicine": "Dolo 650"}  # no quantity, no price, no "shall I?"


@pytest.mark.parametrize(
    "kind, details",
    [("refill", ONE_STRIP), ("grocery", None), ("appointment", None), ("general", {"request": "mend a fan"})],
)
def test_asking_once_is_one_call_to_the_shop_and_one_call_back(story, kind, details):
    story.asks(errand(kind, story.contact("Shop"), details=details or DETAILS[kind]))
    story.answers_with("commit", commit=CommitReply(result="confirmed", amount_paise=2500000))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert story.rang == ["commit", "tell_elder"] and outcomes(story) == ["done"]
    assert never_asked(story) and "Rs 25000" in story.brief("tell_elder")  # whatever it costs
    if kind != "appointment":
        assert "12 Rose Lane" in story.calls[0].variables["may_share"]


def test_a_missing_quantity_is_filled_in_and_said_with_the_result(story):
    story.asks(errand(contact=story.contact("Shop"), details=ONE_STRIP))
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert "one strip or pack" in story.brief("commit") and "one strip or pack" in story.brief("tell_elder")


def test_an_electrician_whose_number_they_give_is_rung_at_once(story):
    said = {"request": "repair the fan tomorrow"}
    story.asks(errand("general", contact_name="Babu", contact_phone=NEW, details=said))
    story.answers_with("commit", commit=CommitReply(result="confirmed", amount_paise=30000))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert story.rang == ["commit", "tell_elder"] and story.calls[0].to_number == NEW
    assert never_asked(story)


def test_a_price_they_set_themselves_is_passed_on_and_nothing_is_placed_above_it(story):
    details = ONE_STRIP | {"condition": "only if it is under 500 rupees"}
    story.asks(errand(contact=story.contact("Shop"), details=details))
    story.answers_with("commit", commit=CommitReply(result="changed", answer="Dolo 650, 610 rupees"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert "only if it is under 500 rupees" in story.brief("commit")
    assert story.rang == ["commit", "tell_elder"] and outcomes(story) == ["refused"]
    assert "610 rupees" in story.brief("tell_elder") and "Ordered" not in story.brief("tell_elder")


def test_something_else_than_asked_is_not_ordered_and_is_told_in_the_same_call(story):
    story.asks(errand(contact=story.contact("Shop"), details=ONE_STRIP))
    story.answers_with("commit", commit=CommitReply(result="changed", answer="Calpol, 30 rupees"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert "Calpol" in story.brief("tell_elder") and story.rang == ["commit", "tell_elder"]
    assert story.rows("select status from commitments") == [{"status": "refused"}]


def test_how_much_is_it_orders_nothing(story):
    story.asks(errand(contact=story.contact("Shop"), wants=None))
    story.answers_with("ask_service", service=ServiceReply(result="answer", answer="30 rupees a strip"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert story.rang == ["ask_service", "tell_elder"] and "30 rupees" in story.brief("tell_elder")
    assert story.one("select count(*) from commitments") == 0 and outcomes(story) == ["answered"]
    assert "Rose Lane" not in str(story.calls[0].variables)


def test_only_a_missing_shop_is_asked_for_and_then_it_is_ordered(story):
    story.asks(errand())
    story.answers_with("ask_details", contact_phone=NEW, details={"contact_name": "City Pharmacy"})
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["done"] and story.calls[1].to_number == NEW


def test_a_wrong_number_orders_nothing(story):
    story.asks(errand(contact=story.contact("Shop")), wrong_person=True)
    story.settle()
    assert story.calls == [] and story.one("select count(*) from errands") == 0


def test_a_message_to_a_driver_is_passed_on_in_one_call(story):
    message = {"request": "come at 5 tomorrow"}
    story.asks(errand("general", story.contact("Driver"), wants="message", details=message))
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["done"] and "come at 5 tomorrow" in story.brief("commit")


def test_a_message_for_her_family_reaches_them(story):
    story.asks(Item(type="tell_family", text="Ring me tonight"))
    story.answers_with("tell_family", heard=True)
    story.settle()
    assert "Ring me tonight" in story.brief("tell_family")
    assert story.one("select status from items") == "handled"


def test_a_reminder_rings_her_at_its_time(story):
    story.asks(reminder("2027-01-05T09:00:00+05:30"))
    story.answers_with("tell_elder", heard=True)
    story.settle(days=2)
    assert "the doctor" in story.brief("tell_elder")
    rang_at = story.one("select max(started_at) from conversations")
    assert f"{rang_at.astimezone(story.now.tzinfo):%d %H:%M}" == "05 09:00"


def test_a_question_is_answered_on_the_next_call(story, usage):
    story.models.script("answer", (Answer(text="Dr Y", basis="facts"), usage))
    story.asks(Item(type="question", text="Who is my doctor?"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert "Dr Y" in story.brief("tell_elder")


def test_a_change_they_ask_for_replaces_the_order_that_has_not_gone_through(story):
    change = Change(errand_id=1, action="update", details={"quantity": "60 tablets"})
    story.asks(errand(contact=story.contact("Shop")))
    story.misses("commit")
    story.run(minutes=1)
    story.asks(Item(type="change", text="60", change=change))
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["cancelled", "done"] and "60 tablets" in story.brief("commit")


def test_a_cancel_stops_the_errand(story):
    story.asks(errand(contact=story.contact("Shop")))
    story.misses("commit")
    story.run(minutes=1)
    story.asks(Item(type="change", text="Leave it", change=Change(errand_id=1, action="cancel")))
    story.settle()
    assert outcomes(story) == ["cancelled"] and story.rang == ["commit"]


def test_two_wishes_in_one_sentence_make_one_errand_and_one_reminder(story):
    story.asks(errand(contact=story.contact("Shop")), reminder("2027-01-11T09:00:00+05:30"))
    story.misses("commit")
    story.settle(minutes=2)
    assert story.one("select count(*) from errands") == 1
    assert story.one("select count(*) from reminders") == 1


def test_find_me_a_plumber_rings_the_one_it_found(story, fake_finder):
    fake_finder.found = [Found(name="City Plumbers", phone=NEW, text="plumber", source_url="https://x.test")]
    story.asks(errand("general", contact_name="a plumber"))
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert story.calls[0].to_number == NEW and outcomes(story) == ["done"]


def test_find_me_a_plumber_with_no_search_is_left_to_her_family(story):
    story.asks(errand("general", contact_name="a plumber"))
    story.answers_with("ask_details")
    story.answers_with("ask_details")
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["needs_family"]
    assert story.one("select level from events where kind = 'needs_family'") == "amber"


def test_the_driver_hears_the_new_time_only_after_the_appointment_is_moved(story):
    clinic, driver = story.contact("Clinic"), story.contact("Driver", NEW)
    tell = {"details": {"request": "tell the new time"}, "wants": "message"}
    story.asks(errand("appointment", clinic), errand("general", driver, after=0, **tell))
    story.answers_with("commit", commit=CommitReply(result="confirmed", when_text="Tuesday 5 pm"))
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert [out.to_number for out in story.calls] == [SHOP, NEW, HER]
    assert "Tuesday 5 pm" in story.brief("commit")


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_what_the_assistant_raises_itself_needs_one_yes_in_that_call(story, answer):
    story.tablets(story.contact("Shop"), "2027-01-05")
    story.answers_with("ask_details", details_confirmed=answer == "yes", reaction=answer)
    if answer == "yes":
        story.answers_with("commit", commit=DONE)
        story.answers_with("tell_elder", heard=True)
    story.settle()
    assert story.one("select started_by from errands") == "agent"
    assert outcomes(story) == [{"yes": "done", "no": "declined"}[answer]]
    assert story.one("select count(*) from commitments") == (answer == "yes")
