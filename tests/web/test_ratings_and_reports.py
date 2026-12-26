"""Stars after a visit, and a problem that goes to our team."""

import pytest
from pydantic import SecretStr

from app import clock, guard, providers, results
from app.config import settings
from app.state import errand_view
from tests.results.conftest import reading
from tests.web.conftest import PASSWORD


class Town:
    """Two families, and electricians who signed up."""

    def __init__(self, home):
        self.anna = home("Anna", area="Kochi")
        self.betty = home("Betty", area="Kochi")
        self.make, self.tx = self.anna.make, self.anna.tx

    def electrician(self, name):
        where = {"kind": "electrician", "areas": "Kochi", "password_hash": "x"}
        return self.make.row("providers", name=name, phone=self.make.phone(), **where)

    def next_for(self, who, **details):
        """Who would be rung for a new errand, and the contact."""
        details = {"request": "the fan is not turning"} | details
        errand = who.errand(contact=None, details=details, wants="booking")
        contact = providers.contact_for(self.tx, who.her, errand_view(self.tx, errand))
        self.tx.execute("delete from errands where id = %s", [errand])
        return contact and who.one("select name from contacts where id = %s", contact), contact

    def visit(self, who, contact, stars=None):
        """A visit that was made. The electrician then counts as used."""
        errand = who.errand(contact_id=contact)
        self.tx.execute("update contacts set used_at = %s where id = %s", [clock.now(), contact])
        who.committed(errand, "confirmed", "booking")
        who.close(errand, "done", stars=stars)
        return errand


@pytest.fixture
def town(home):
    return Town(home)


@pytest.fixture
def operator(browser, monkeypatch, at):
    at("2027-01-11 11:00")
    monkeypatch.setattr(settings, "operator_password", SecretStr(PASSWORD))
    one = browser()
    one.post("/operator/login", data={"csrf": one.token("/operator/login"), "password": PASSWORD})
    return one


# ---- stars
def test_the_family_gives_stars_and_everybody_sees_the_average(town, page, browser):
    town.electrician("Biju")
    errand = town.visit(town.anna, town.next_for(town.anna)[1])
    town.visit(town.betty, town.next_for(town.betty)[1], stars=5)
    page.log_in(town.anna.login)
    assert "How was Biju?" in page.get("/").text and "How was Biju?" in page.get("/history").text
    for stars in (1, 2):  # it can be changed
        assert "Thank you" in page.submit(f"/errands/{errand}/stars", stars=stars, back="/history").text
    assert "★ 3.5 from 2 ratings" in page.get("/places").text
    for wrong in ("0", "6", "x", ""):
        assert "already finished" in page.submit(f"/errands/{errand}/stars", stars=wrong).text
    other = browser()
    other.log_in(town.betty.login)
    other.submit(f"/errands/{errand}/stars", stars=5)
    assert town.anna.one("select stars from errands where id = %s", errand) == 2


def test_used_before_comes_first_then_the_best_rated_and_never_one_they_gave_a_star(town):
    for name in ("Poor", "New", "Great"):
        town.electrician(name)
    poor = town.next_for(town.betty)[1]
    town.visit(town.betty, poor, stars=1)
    assert town.next_for(town.betty)[0] == "New"
    town.visit(town.betty, town.next_for(town.betty, contact_name="Great")[1], stars=5)
    assert town.next_for(town.anna)[0] == "Great"  # new ones count as average
    assert town.next_for(town.betty)[0] == "Great"
    assert town.next_for(town.betty, contact_name="Poor electrician")[0] == "Poor"  # asked for by name
    names = {c["name"] for c in providers.contacts_to_use(town.tx, town.betty.her)}
    assert "Poor" not in names and "Great" in names


def test_a_supply_bought_from_a_place_with_one_star_goes_elsewhere(town):
    town.electrician("Biju")
    contact = town.next_for(town.anna)[1]
    errand = town.visit(town.anna, contact)
    supply = {"kind": "supply", "key": "bulbs", "value": "x", "source": "family", "contact_id": contact}
    town.make.row("memory", person_id=town.anna.her, **supply)
    assert providers.rate(town.tx, town.anna.her, errand, 1)
    assert town.anna.one("select contact_id from memory") is None


# ---- reports
def may_ring(town, who, contact):
    number = who.one("select phone from contacts where id = %s", contact)
    return guard.may_contact(town.tx, who.her, number, "commit").status


def test_a_report_stops_the_provider_for_that_family_until_the_team_blocks_it_for_all(town, page, operator):
    town.electrician("Biju")
    hers, other = town.next_for(town.anna)[1], town.next_for(town.betty)[1]
    town.visit(town.anna, hers)
    waiting = town.betty.errand(contact_id=other)
    page.log_in(town.anna.login)
    assert "Report a problem" in page.get("/places").text
    assert page.submit(f"/places/{hers}/report", text=" ").status_code == 400
    answer = page.submit(f"/places/{hers}/report", text="Asked for <b>twice</b> the price")
    assert "Not used any more" in answer.text and "Used first" not in answer.text

    assert town.next_for(town.anna)[0] is None and may_ring(town, town.anna, hers) == "never"
    assert town.next_for(town.anna, contact_name="Biju")[0] is None  # not even by name
    assert providers.contacts_to_use(town.tx, town.anna.her) == []
    assert may_ring(town, town.betty, other) == "yes"

    text = operator.get("/operator").text
    assert "Asked for &lt;b&gt;twice&lt;/b&gt; the price" in text and "Written by the family of Anna" in text
    assert "Read the calls" in text
    report = town.anna.one("select id from reports")
    data = {"csrf": operator.token("/operator"), "what": "block"}
    assert "Blocked for everybody" in operator.post(f"/operator/reports/{report}", data=data).text
    assert may_ring(town, town.betty, other) == "never" and town.next_for(town.betty)[0] is None
    due = town.tx.execute("select person_id from wakeups where reason = 'deferred'").fetchall()
    assert {row["person_id"] for row in due} >= {town.betty.her}  # her open request is looked at again
    assert town.betty.one("select status from errands where id = %s", waiting) == "open"


def test_closed_as_no_problem_the_family_may_get_them_again(town, operator):
    town.electrician("Biju")
    contact = town.next_for(town.anna)[1]
    assert providers.report(town.tx, town.anna.her, contact, "x")
    report = town.anna.one("select id from reports")
    data = {"csrf": operator.token("/operator"), "what": "clear"}
    assert "may get them again" in operator.post(f"/operator/reports/{report}", data=data).text
    assert town.next_for(town.anna)[0] == "Biju"


def test_a_scam_on_a_call_is_blocked_at_once_and_waits_for_the_team(town, operator):
    provider = town.electrician("Biju")
    contact = town.next_for(town.anna)[1]
    number = town.anna.one("select phone from contacts where id = %s", contact)
    call = town.anna.heard("commit", None, **_placing(town, contact), other_number=number)
    conv = town.tx.execute("select * from conversations where id = %s", [call]).fetchone()
    results._safety(town.tx, conv, reading(fraud="yes"), her=False)
    assert "We stopped a call for Anna" in operator.get("/operator").text
    town.tx.execute("update providers set phone = '+919000099999' where id = %s", [provider])
    assert town.next_for(town.betty)[0] is None  # a new number does not get around it
    report = town.anna.one("select id from reports")
    data = {"csrf": operator.token("/operator"), "what": "clear"}
    operator.post(f"/operator/reports/{report}", data=data)
    assert town.next_for(town.betty)[0] == "Biju"


def _placing(town, contact):
    errand = town.anna.errand(contact_id=contact)
    commitment = town.anna.committed(errand, "placing", call=False)
    return {"errand_id": errand, "contact_id": contact, "commitment_id": commitment, "try": 9}


def test_only_the_team_settles_and_only_the_own_family_reports(town, page, browser):
    town.electrician("Biju")
    contact = town.next_for(town.anna)[1]
    own = town.make.contact(town.anna.her, name="Own number")
    page.log_in(town.betty.login)
    assert page.get(f"/places/{contact}/report").status_code == 404
    assert page.submit(f"/places/{contact}/report", text="x").status_code == 404
    one = browser()
    one.log_in(town.anna.login)
    assert one.submit(f"/places/{own}/report", text="x").status_code == 404
    assert "out of date" in one.post(f"/places/{contact}/report", data={"text": "x"}).text
    assert town.anna.one("select count(*) from reports") == 0
    providers.report(town.tx, town.anna.her, contact, "x")
    one.post("/operator/reports/1", data={"csrf": one.token(), "what": "clear"})
    assert town.anna.one("select closed_at from reports") is None
