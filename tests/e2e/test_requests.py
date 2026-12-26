"""Everything she can ask for, from her call to the last call back."""

import pytest

from app.contracts import (
    Answer,
    Change,
    CommitReply,
    ErrandDraft,
    Found,
    Item,
    OfferSeen,
    ReminderDraft,
    ServiceReply,
)
from scripts.demo import NEW
from tests.results.conftest import yes

DETAILS = {
    "refill": {"medicine": "Amlodipine", "strength": "5 mg", "quantity": "30 tablets"},
    "grocery": {"items": "2 packets of milk"},
    "appointment": {"action": "new", "with_whom": "Dr Y"},
    "general": {"request": "when can you repair a fan"},
}
DONE = CommitReply(result="confirmed")


def errand(kind="refill", contact=None, after=None, **draft) -> Item:
    draft = {"goal": f"a {kind}", "details": DETAILS[kind], "contact_id": contact, "confirmed": True} | draft
    return Item(type="errand", text=kind, after_item=after, errand=ErrandDraft(kind=kind, **draft))


def reminder(at: str) -> Item:
    return Item(type="reminder", text="Doctor", reminder=ReminderDraft(text="the doctor", at=at))


def offer(kind="order", what="30 tablets", amount=48000, **more) -> ServiceReply:
    return ServiceReply(result="offer", offer=OfferSeen(kind=kind, what=what, amount_paise=amount, **more))


def outcomes(story) -> list[str]:
    return [row["outcome"] for row in story.rows("select outcome from errands order by id")]


@pytest.mark.parametrize(
    "kind, offered",
    [("refill", "order"), ("grocery", "order"), ("appointment", "booking"), ("general", "booking")],
)
def test_an_errand_of_each_kind_is_asked_agreed_placed_and_told(story, kind, offered):
    story.asks(errand(kind, story.contact("Shop")))
    story.answers_with("ask_service", service=offer(offered))
    story.answers_with("ask_offer", consent=yes())
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["done"] and story.one("select status from errands") == "closed"
    assert "Rs 480" in story.brief("tell_elder")


def test_a_shop_that_says_it_would_have_to_look_is_asked_again(story):
    story.asks(errand(contact=story.contact("Shop")))
    story.answers_with("ask_service", service=ServiceReply(result="answer", answer="Maybe, I must look"))
    story.answers_with("ask_service", service=offer())
    story.answers_with("ask_offer", consent=yes())
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["done"]


def test_a_message_to_a_driver_is_passed_on_after_her_yes_to_its_words(story):
    message = {"request": "come at 5 tomorrow"}
    story.asks(errand("general", story.contact("Driver"), message=True, details=message))
    story.answers_with("ask_details", details_confirmed=True)
    story.answers_with("ask_service", service=ServiceReply(result="answer", answer="It is the driver"))
    story.answers_with("ask_offer", consent=yes())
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
    assert "Remind her: the doctor" in story.brief("tell_elder")
    rang_at = story.one("select max(started_at) from conversations")
    assert f"{rang_at.astimezone(story.now.tzinfo):%d %H:%M}" == "05 09:00"


def test_a_question_is_answered_on_the_next_call(story, usage):
    story.models.script("answer", (Answer(text="Dr Y", basis="facts"), usage))
    story.asks(Item(type="question", text="Who is my doctor?"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert "Dr Y" in story.brief("tell_elder")


def test_a_change_starts_the_errand_again_and_the_old_offer_is_never_ordered(story):
    change = Change(errand_id=1, action="update", details={"quantity": "60 tablets"})
    story.asks(errand(contact=story.contact("Shop")))
    story.answers_with("ask_service", service=offer())
    story.answers_with("ask_offer", consent=yes(), items=[Item(type="change", text="60", change=change)])
    story.answers_with("ask_details", details_confirmed=True)
    story.answers_with("ask_service", service=offer(what="60 tablets", amount=90000))
    story.answers_with("ask_offer", consent=yes())
    story.answers_with("commit", commit=DONE)
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert outcomes(story) == ["cancelled", "done"]
    assert story.rows("select o.amount_paise from commitments c join offers o on o.id = c.offer_id") == [
        {"amount_paise": 90000}
    ]


def test_a_cancel_stops_the_errand(story):
    cancel = Item(type="change", text="Leave it", change=Change(errand_id=1, action="cancel"))
    story.asks(errand(contact=story.contact("Shop")))
    story.answers_with("ask_service", service=offer())
    story.answers_with("ask_offer", items=[cancel])
    story.settle()
    assert outcomes(story) == ["cancelled"] and "commit" not in story.rang


def test_two_wishes_in_one_sentence_make_one_errand_and_one_reminder(story):
    story.asks(errand(contact=story.contact("Shop")), reminder("2027-01-11T09:00:00+05:30"))
    story.misses("ask_service")
    story.settle(minutes=2)
    assert story.one("select count(*) from errands") == 1
    assert story.one("select count(*) from reminders") == 1


def test_find_me_a_plumber_asks_her_about_the_number_before_ringing_it(story, fake_finder):
    fake_finder.found = [Found(name="City Plumbers", phone=NEW, text="plumber", source_url="https://x.test")]
    story.asks(errand("general", contact_name="a plumber"))
    story.answers_with("ask_details", details_confirmed=True)
    story.answers_with("ask_service", service=ServiceReply(result="answer", answer="Tomorrow at 10"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert "is new" in story.brief("ask_elder")
    assert story.calls[1].to_number == NEW and outcomes(story) == ["answered"]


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
    story.asks(
        errand("appointment", clinic),
        errand("general", driver, details={"request": "tell the new time"}, after=0),
    )
    story.answers_with("ask_service", service=offer("booking", "visit moved", None, when_text="Tuesday 5 pm"))
    story.answers_with("ask_offer", consent=yes())
    story.answers_with("commit", commit=DONE)
    story.answers_with("ask_details", details_confirmed=True, heard=True)
    story.answers_with("ask_service", service=ServiceReply(result="answer", answer="Fine"))
    story.answers_with("tell_elder", heard=True)
    story.settle()
    assert [out.to_number for out in story.calls].index(NEW) > story.rang.index("commit")
    assert "Tuesday 5 pm" in story.brief("ask_service")


def test_tablets_running_out_are_raised_by_the_assistant_and_nothing_is_ordered_without_her_yes(story):
    story.tablets(story.contact("Shop"), "2027-01-05")
    story.answers_with("ask_details", details_confirmed=True, reaction="yes")
    story.answers_with("ask_service", service=offer())
    story.answers_with("ask_offer", consent=yes(answer="no"))
    story.settle()
    assert story.one("select started_by from errands") == "agent"
    assert outcomes(story) == ["declined"] and story.one("select count(*) from commitments") == 0
