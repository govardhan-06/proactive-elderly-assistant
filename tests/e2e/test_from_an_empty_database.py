"""Both sides sign up on the website, and then everything runs by phone. Nothing here is put in by hand."""

import pytest

from app.contracts import CommitReply, ErrandDraft, Item
from app.main import app
from app.web import auth
from scripts.demo import HER
from tests.e2e.conftest import WORDS
from tests.web.conftest import Browser

ELECTRICIAN, PHARMACY, GROCERY = "9000000021", "9000000022", "9000000023"
GOPALAN = {
    "name": "Gopalan Nair",
    "called": "Achan",
    "phone": HER,
    "language": "Malayalam",
    "address": "Rose Villa, Chittoor Road",
    "area": "Kochi",
}
ANJALI = {"family_name": "Anjali", "family_phone": "90000 00031", "password": "a long password"}


def join(town, name, kind, phone, areas="Aluva, Kochi", answers=True):
    """Signs up. They get requests once they have answered the call that says hello."""
    page = Browser(app)
    answer = page.join(
        "provider", name=name, kind=kind, phone=phone, areas=areas, password="another password"
    )
    assert "You’ve joined" in answer.text and "Requests start once you answer" in answer.text
    town.expect(("hello", (lambda variables: WORDS) if answers else None))
    return page


@pytest.fixture
def town(story):
    auth.attempts.clear()
    story.rows("delete from people returning id")  # the pretend phone comes with a person of its own
    return story


def test_everybody_signs_up_and_the_electrician_is_booked(town):
    family = Browser(app)
    front = family.get("/").text
    assert "They ring one number" in front and "+91 80400 00000" in front

    page = family.join("family", **GOPALAN, **ANJALI)
    assert page.url.path == "/" and "Achan" in page.text
    assert "+91 80400 00000" in page.text and "from their phone" in page.text
    join(town, "Night Lights", "electrician", "9000000029", areas="Thrissur")
    electrician = join(town, "Biju Electricals", "electrician", ELECTRICIAN)
    pharmacy = join(town, "City Pharmacy", "pharmacy", PHARMACY)
    join(town, "Fresh Basket", "groceries", GROCERY)
    assert "Nobody has joined here yet" in family.get("/places").text

    town.answers_with("tell_elder", heard=True)  # everybody is rung once, to say hello
    town.settle(minutes=30)
    assert sorted(town.rang) == ["hello"] * 4 + ["tell_elder"]
    assert "Anjali has set up" in town.brief("tell_elder") and "have joined" in town.brief("hello")
    assert "Biju Electricals" in family.get("/places").text
    assert "Night Lights" not in family.get("/places").text
    town.calls.clear()

    fan = ErrandDraft(
        kind="general",
        goal="Get the fan repaired",
        details={"request": "the fan is not working"},
        contact_name="an electrician",
        wants="booking",
    )
    town.asks(Item(type="errand", text="I need an electrician, the fan is not working", errand=fan))
    booked = CommitReply(result="confirmed", amount_paise=30000, when_text="tomorrow at 10:30")
    town.answers_with("commit", commit=booked)
    town.answers_with("tell_elder", heard=True)
    town.settle()

    assert [out.to_number for out in town.calls] == [f"+91{ELECTRICIAN}", HER]
    assert "Biju Electricals" in town.brief("tell_elder") and "10:30" in town.brief("tell_elder")
    for seen in (electrician.get("/provider").text, family.get("/history").text):
        assert "Booked" in seen and "omorrow at 10:30" in seen and "₹300" in seen
    assert "Gopalan Nair" in electrician.get("/provider").text
    assert "Rose Villa, Chittoor Road, Kochi" in electrician.get("/provider").text
    assert "Biju Electricals" in family.get("/history").text
    assert "Used once" in family.get("/places").text
    assert "No requests yet" in pharmacy.get("/provider").text


def test_when_nobody_near_does_it_that_is_said_in_the_one_call_back(town):
    Browser(app).join("family", **GOPALAN, **ANJALI)
    town.answers_with("tell_elder", heard=True)
    town.settle(hours=1)
    tap = ErrandDraft(
        kind="general", goal="Mend the tap", details={"request": "the tap leaks"}, wants="booking"
    )
    town.asks(Item(type="errand", text="The tap leaks", errand=tap))
    town.answers_with("tell_elder", heard=True)
    town.settle()
    assert town.rang == ["tell_elder", "tell_elder"]
    assert town.one("select outcome from errands") == "needs_family"


def test_who_never_answers_the_hello_gets_no_request_and_no_address(town):
    Browser(app).join("family", **GOPALAN, **ANJALI)
    electrician = join(town, "Biju Electricals", "electrician", ELECTRICIAN, answers=False)
    town.answers_with("tell_elder", heard=True)
    town.settle(minutes=30)
    assert "could not reach you" in electrician.get("/provider").text
    fan = ErrandDraft(kind="general", goal="Mend the fan", details={"request": "a fan"}, wants="booking")
    town.asks(Item(type="errand", text="Mend the fan", errand=fan))
    town.answers_with("tell_elder", heard=True)
    town.expect(("hello", None))  # one more try, and then no more
    town.settle(days=2)
    assert town.rang.count("hello") == 2 and "commit" not in town.rang
    to_them = [out for out in town.calls if out.to_number == f"+91{ELECTRICIAN}"]
    assert "Rose Villa" not in str(to_them) and "Gopalan" not in str(to_them)

    csrf = electrician.token("/provider")
    assert "is ringing you" in electrician.post("/provider/hello", data={"csrf": csrf}).text
    town.expect(("hello", lambda variables: WORDS))
    town.settle(minutes=30)
    assert "No requests yet" in electrician.get("/provider").text
    assert "Requests start" not in electrician.get("/provider").text
    assert town.one("select greeted_at is not null from providers")
