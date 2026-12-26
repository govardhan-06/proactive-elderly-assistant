from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import db, guard
from app.channels import get_channel
from app.config import Settings, settings
from app.fakes import FakeChannel
from app.guard import may_contact

SHOP = "+919100000001"


def ist(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture(autouse=True)
def eleven_in_the_morning(at):
    at("2027-01-10 11:00")


@pytest.fixture
def her(make):
    return make.person()


def ended(make, person, cost_paise=0, at="2027-01-10 09:00", **columns):
    defaults = {"state": "ended", "result": "no_answer", "started_at": ist(at), "cost_paise": cost_paise}
    return make.conversation(person, **defaults | columns)


def calls_for(make, person, errand, contact, count, first=1):
    for n in range(first, first + count):
        ended(make, person, purpose="ask_service", errand_id=errand, contact_id=contact, **{"try": n})


# ---- yes ----


def test_yes_by_default(tx, her):
    assert may_contact(tx, her, SHOP, "ask_service").status == "yes"


# ---- never ----


def test_never_when_blocked_for_outgoing(tx, her):
    assert guard.block_number(tx, SHOP, "in", "scam")
    assert may_contact(tx, her, SHOP, "ask_service").status == "yes"  # incoming only
    assert guard.block_number(tx, SHOP, "out", "scam")
    assert may_contact(tx, her, SHOP, "ask_service").status == "never"


def test_a_registered_person_cannot_be_blocked(tx, make):
    make.person(phone="+919100000002")
    assert not guard.block_number(tx, "91000 00002", "in", "scam")
    assert tx.execute("select count(*) as n from blocked_numbers").fetchone()["n"] == 0


@pytest.mark.parametrize("purpose", ["ask_service", "commit"])
def test_never_a_service_that_is_a_registered_person(tx, make, her, purpose):
    make.person(phone="+919100000002")
    assert may_contact(tx, her, "+919100000002", purpose).status == "never"
    assert may_contact(tx, her, "+919100000002", "tell_elder").status == "yes"


def test_never_outside_test_phones(tx, her, monkeypatch):
    monkeypatch.setattr(settings, "dial_mode", "test_phones")
    assert may_contact(tx, her, SHOP, "ask_service").status == "never"  # empty list: nobody
    monkeypatch.setattr(settings, "test_phones", "91000 00001, +919100000003")
    assert may_contact(tx, her, SHOP, "ask_service").status == "yes"
    assert may_contact(tx, her, "+919100000002", "ask_service").status == "never"


def test_never_when_the_errand_has_used_its_calls(tx, make, her):
    contact = make.contact(her)
    errand = make.errand(her, contact_id=contact)
    calls_for(make, her, errand, contact, 8)
    assert may_contact(tx, her, SHOP, "ask_service", errand).status == "yes"
    calls_for(make, her, errand, contact, 1, first=9)
    for purpose in ("ask_service", "commit", "ask_elder"):  # the tenth is kept for telling her
        assert may_contact(tx, her, SHOP, purpose, errand).status == "never"
    assert may_contact(tx, her, SHOP, "tell_elder", errand).status == "yes"
    calls_for(make, her, errand, contact, 1, first=10)
    assert may_contact(tx, her, SHOP, "tell_elder", errand).status == "never"


# ---- not now, with a time ----


@pytest.mark.parametrize(
    "now, until",
    [
        ("2027-01-10 21:04", "2027-01-11 08:00"),
        ("2027-01-10 21:00", "2027-01-11 08:00"),
        ("2027-01-10 07:59", "2027-01-10 08:00"),
        ("2027-01-11 00:00", "2027-01-11 08:00"),
    ],
)
def test_not_now_outside_call_hours(tx, her, at, now, until):
    at(now)
    verdict = may_contact(tx, her, SHOP, "ask_service")
    assert (verdict.status, verdict.until) == ("not_now", ist(until))


@pytest.mark.parametrize("now", ["2027-01-10 08:00", "2027-01-10 20:59"])
def test_yes_at_the_edges_of_call_hours(tx, her, at, now):
    at(now)
    assert may_contact(tx, her, SHOP, "ask_service").status == "yes"


def test_call_hours_are_in_her_own_timezone(tx, make):
    in_london = make.person(timezone="Europe/London")  # 11:00 in India is 05:30 there
    verdict = may_contact(tx, in_london, SHOP, "ask_service")
    assert verdict.status == "not_now"
    assert verdict.until.isoformat() == "2027-01-10T08:00:00+00:00"


@pytest.mark.parametrize(
    "paused, until",
    [("2027-01-10 13:00", "2027-01-10 13:00"), ("2027-01-10 22:00", "2027-01-11 08:00")],
)
def test_not_now_while_paused(tx, make, paused, until):
    her = make.person(paused_until=ist(paused))
    verdict = may_contact(tx, her, SHOP, "tell_elder")
    assert (verdict.status, verdict.until) == ("not_now", ist(until))


def test_a_pause_with_no_end_and_a_pause_that_is_over(tx, make):
    assert may_contact(tx, make.person(paused_until=db.FOREVER), SHOP, "tell_elder").until == db.FOREVER
    assert (
        may_contact(tx, make.person(paused_until=ist("2027-01-10 10:59")), SHOP, "tell_elder").status == "yes"
    )


def test_not_now_at_her_daily_calls_and_another_person_is_unaffected(tx, make, her, monkeypatch):
    monkeypatch.setattr(settings, "max_calls_per_person_per_day", 3)
    ended(make, her)
    ended(make, her)
    ended(make, her, at="2027-01-09 23:59")  # yesterday
    make.conversation(her, state="cancelled")
    ended(make, her, purpose="inbound")
    assert may_contact(tx, her, SHOP, "ask_service").status == "yes"
    make.conversation(her)  # queued counts
    verdict = may_contact(tx, her, SHOP, "ask_service")
    assert (verdict.status, verdict.until) == ("not_now", ist("2027-01-11 08:00"))
    assert may_contact(tx, make.person(), SHOP, "ask_service").status == "yes"


def test_not_now_at_her_daily_spend_and_another_person_is_unaffected(tx, make, her, monkeypatch):
    monkeypatch.setattr(settings, "max_spend_rs_per_day", 1000)
    ended(make, her, cost_paise=30000 - guard.worst_cost_paise("ask_service"))
    assert may_contact(tx, her, SHOP, "ask_service").status == "yes"  # exactly fits
    verdict = may_contact(tx, her, SHOP, "tell_elder")  # a longer call does not
    assert (verdict.status, verdict.until) == ("not_now", ist("2027-01-11 08:00"))
    assert may_contact(tx, make.person(), SHOP, "tell_elder").status == "yes"


def test_not_now_at_everybodys_daily_spend(tx, make, her):
    ended(make, make.person(), cost_paise=15000)
    ended(make, None, purpose="inbound", cost_paise=15000)  # an unknown caller costs money too
    verdict = may_contact(tx, her, SHOP, "ask_service")
    assert (verdict.status, verdict.until) == ("not_now", ist("2027-01-11 08:00"))


def test_worst_costs():
    assert guard.worst_cost_paise("ask_service") == guard.worst_cost_paise("commit") == 1170
    assert {guard.worst_cost_paise(p) for p in ("ask_elder", "tell_elder", "tell_family", "inbound")} == {
        1950
    }


# ---- not now, no time ----


@pytest.mark.parametrize("state", ["queued", "starting", "active"])
def test_not_now_while_that_number_is_busy(tx, make, her, state):
    other = make.person()
    busy = make.conversation(
        other, other_number=SHOP, state=state, contact_id=make.contact(other), errand_id=make.errand(other)
    )
    verdict = may_contact(tx, her, SHOP, "ask_service")
    assert (verdict.status, verdict.until) == ("not_now", None)
    # the call being delivered does not block itself
    assert may_contact(tx, her, SHOP, "ask_service", conversation_id=busy).status == "yes"


def test_not_now_while_everything_is_paused(tx, make, her):
    tx.execute("update switches set is_on = true where name = 'pause_everything'")
    alert = make.row("events", person_id=her, kind="emergency", level="red", text="t")
    for verdict in (
        may_contact(tx, her, SHOP, "ask_service"),
        may_contact(tx, her, SHOP, "tell_family", event_id=alert),
    ):
        assert (verdict.status, verdict.until) == ("not_now", None)


# ---- reminders and red alerts ----


def test_her_own_early_reminder_may_ring_but_an_errand_may_not(tx, make, her, at):
    now = at("2027-01-10 06:00")
    hers = make.row("reminders", person_id=her, text="t", next_at=now, created_by="person")
    familys = make.row("reminders", person_id=her, text="t", next_at=now, created_by="family")
    other_persons = make.row("reminders", person_id=make.person(), text="t", next_at=now, created_by="person")
    assert may_contact(tx, her, SHOP, "tell_elder", reminder_id=hers).status == "yes"
    assert may_contact(tx, her, SHOP, "tell_elder", reminder_id=familys).status == "not_now"
    assert may_contact(tx, her, SHOP, "tell_elder", reminder_id=other_persons).status == "not_now"
    assert may_contact(tx, her, SHOP, "ask_service", reminder_id=hers).status == "not_now"
    assert may_contact(tx, her, SHOP, "ask_service").status == "not_now"


def test_her_own_reminder_still_waits_for_a_pause_and_the_caps(tx, make, at):
    now = at("2027-01-10 06:00")
    paused = make.person(paused_until=ist("2027-01-10 06:30"))
    reminder = make.row("reminders", person_id=paused, text="t", next_at=now, created_by="person")
    assert may_contact(tx, paused, SHOP, "tell_elder", reminder_id=reminder).until == ist("2027-01-10 06:30")
    capped = make.person()
    ended(make, capped, cost_paise=30000, at="2027-01-10 05:00")
    reminder = make.row("reminders", person_id=capped, text="t", next_at=now, created_by="person")
    assert may_contact(tx, capped, SHOP, "tell_elder", reminder_id=reminder).until == ist("2027-01-11 00:00")


def test_a_red_alert_rings_family_at_night_paused_and_over_the_caps(tx, make, at, monkeypatch):
    at("2027-01-10 23:00")
    her = make.person(paused_until=db.FOREVER)
    ended(make, her, cost_paise=99999)
    red = make.row("events", person_id=her, kind="emergency", level="red", text="t")
    amber = make.row("events", person_id=her, kind="k", level="amber", text="t")
    others = make.row("events", person_id=make.person(), kind="emergency", level="red", text="t")
    assert may_contact(tx, her, SHOP, "tell_family", event_id=red).status == "yes"
    assert may_contact(tx, her, SHOP, "tell_family", event_id=amber).status == "not_now"
    assert may_contact(tx, her, SHOP, "tell_family", event_id=others).status == "not_now"
    assert may_contact(tx, her, SHOP, "tell_family").status == "not_now"
    assert may_contact(tx, her, SHOP, "ask_service", event_id=red).status == "not_now"
    # but never past the block list or the test phones
    monkeypatch.setattr(settings, "dial_mode", "test_phones")
    assert may_contact(tx, her, SHOP, "tell_family", event_id=red).status == "never"
    monkeypatch.setattr(settings, "test_phones", SHOP)
    guard.block_number(tx, SHOP, "out", "scam")
    assert may_contact(tx, her, SHOP, "tell_family", event_id=red).status == "never"


FAMILY = "+919100000004"


@pytest.mark.parametrize("direction", ["in", "out"])
def test_a_family_number_cannot_be_blocked(tx, make, direction):
    make.person(family_phone=FAMILY)
    assert not guard.block_number(tx, FAMILY, direction, "scam")
    assert tx.execute("select count(*) as n from blocked_numbers").fetchone()["n"] == 0


def test_a_number_blocked_before_it_was_registered_still_gets_its_own_calls(tx, make, at):
    guard.block_number(tx, FAMILY, "out", "scam")
    guard.block_number(tx, SHOP, "out", "scam")
    her = make.person(phone=SHOP, family_phone=FAMILY)
    assert may_contact(tx, her, SHOP, "tell_elder").status == "yes"
    at("2027-01-10 23:00")
    red = make.row("events", person_id=her, kind="emergency", level="red", text="t")
    assert may_contact(tx, her, FAMILY, "tell_family", event_id=red).status == "yes"
    # the block still holds for a service, and for everybody else
    at("2027-01-10 11:00")
    assert may_contact(tx, her, FAMILY, "ask_service").status == "never"
    assert may_contact(tx, make.person(), FAMILY, "tell_family").status == "never"


# ---- settings ----


def test_with_no_settings_nothing_real_is_dialled():
    assert Settings().dial_mode == "fake"
    assert isinstance(get_channel(), FakeChannel)


def test_real_calls_need_the_real_clock(monkeypatch):
    monkeypatch.setenv("CLOCK_OFFSET_HOURS", "24")
    assert Settings().clock_offset_hours == 24
    monkeypatch.setenv("DIAL_MODE", "open")
    with pytest.raises(ValueError, match="CLOCK_OFFSET_HOURS"):
        Settings()


@pytest.mark.parametrize("hours", ["21:00-08:00", "8-21", "all day"])
def test_bad_call_hours_stop_startup(monkeypatch, hours):
    monkeypatch.setenv("CALL_HOURS", hours)
    with pytest.raises(ValueError):
        Settings()
