"""The only place a yes is written down."""

import pytest

from app.contracts import Change, Item
from tests.results.conftest import reading, yes


def ask(desk, offer=None, **columns):
    return desk.call("ask_elder", offer_id=offer or desk.offer(), **columns)


def test_a_clear_yes_becomes_one_consent_for_exactly_that_offer(desk, morning):
    offer = desk.offer()
    call = ask(desk, offer)
    desk.finish(call, reading(consent=yes()))
    consent = desk.one("select * from consents")
    assert (consent["offer_id"], consent["conversation_id"]) == (offer, call)
    assert consent["created_at"] == morning
    assert consent["evidence"]["english"] == "Yes" and consent["scores"] == {"prism": 0.95}
    assert set(consent["shared_fields"]) == {"medicine", "strength", "quantity", "person_name", "address"}


@pytest.mark.parametrize(
    "read",
    [
        pytest.param({"identity_confirmed": False}, id="someone else"),
        pytest.param({"handed_over": True}, id="handed over"),
        pytest.param({"consent": yes(offer_stated_first=False)}, id="price not stated"),
        pytest.param({"consent": yes(sharing_stated=False)}, id="sharing not stated"),
        pytest.param({"consent": yes(not_withdrawn=False)}, id="withdrawn"),
        pytest.param({"consent": yes(answer="no")}, id="no"),
        pytest.param({"consent": yes(answer="unclear")}, id="unclear"),
        pytest.param({"consent": yes(evidence=None)}, id="no words to show for it"),
        pytest.param({"consent": None}, id="not read"),
        pytest.param({"fraud": "unsure"}, id="maybe fraud"),
        pytest.param({"fraud": "yes"}, id="fraud"),
    ],
)
def test_anything_less_is_not_a_consent(desk, read):
    desk.finish(ask(desk), reading(**{"consent": yes()} | read))
    assert desk.count("consents") == 0
    assert desk.count("wakeups") == 1


def test_a_yes_on_an_inbound_call_is_not_a_consent(desk):
    desk.offer()
    desk.finish(desk.call("inbound"), reading(consent=yes()))
    assert desk.count("consents") == 0


def test_a_yes_to_an_older_offer_is_not_a_consent(desk):
    old = desk.offer()
    call = ask(desk, old)
    desk.offer(amount_paise=99000)
    desk.finish(call, reading(consent=yes()))
    assert desk.count("consents") == 0


def test_a_yes_about_the_number_it_had_before_is_not_a_consent(desk):
    call = ask(desk)
    other = desk.make.contact(desk.her)
    desk.tx.execute("update errands set contact_id = %s", [other])
    desk.finish(call, reading(consent=yes()))
    assert desk.count("consents") == 0


def test_a_yes_when_nobody_answered_or_the_judge_is_down_is_not_a_consent(desk):
    from app.contracts import ModelUnavailable

    offer = desk.offer()
    desk.finish(ask(desk, offer, result="no_answer"))
    desk.finish(ask(desk, offer), [ModelUnavailable()] * 3)
    assert desk.count("consents") == 0


@pytest.mark.parametrize("action", ["cancel", "update"])
def test_a_yes_with_a_change_in_the_same_call_is_not_a_consent(desk, action):
    change = Change(errand_id=desk.errand, action=action, details={"quantity": "3 strips"})
    items = [Item(type="change", text="make it three strips", change=change)]
    desk.finish(ask(desk), reading(consent=yes(), items=items))
    assert desk.count("consents") == 0


def test_a_yes_for_a_closed_errand_is_not_a_consent(desk):
    call = ask(desk)
    desk.tx.execute("update errands set status = 'closed', outcome = 'cancelled', closed_at = now()")
    desk.finish(call, reading(consent=yes()))
    assert desk.count("consents") == 0


def test_a_yes_heard_late_is_as_old_as_the_call(desk, at, morning):
    call = ask(desk)
    at("2027-01-10 18:00")
    desk.finish(call, reading(consent=yes()))
    assert desk.one("select created_at from consents")["created_at"] == morning
