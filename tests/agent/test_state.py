from datetime import timedelta

import pytest

from app import clock, state
from app.contracts import AgentState, ErrandDraft, Item

OFFER = {"service": {"result": "offer", "offer": {"kind": "order", "what": "x", "amount_paise": 48000}}}


@pytest.fixture(autouse=True)
def daytime(at):
    return at("2027-01-10 11:00")


def wake(make, person, reason="daily_review", **columns):
    key = f"k{next(make._n)}"
    return make.row("wakeups", person_id=person, reason=reason, dedupe_key=key, due_at=clock.now(), **columns)


def test_state_holds_only_her_own_facts_and_dumps_as_the_shared_shape(tx, make):
    her, other = make.person(name="A"), make.person(name="B")
    shop = make.contact(her)
    mine = make.errand(her, contact_id=shop, kind="refill", details={"medicine": "M"})
    theirs = make.errand(other, goal="secret", contact_id=make.contact(other, name="secret shop"))
    make.item(other, data={"type": "question", "text": "secret"})
    make.row("memory", person_id=other, kind="fact", key="secret", value="secret", source="setup")
    loaded = state.load_state(tx, wake(make, her))
    dump = loaded.model_dump(mode="json")
    assert [e.id for e in loaded.errands] == [mine] and theirs != mine
    assert loaded.errands[0].missing == ["strength", "quantity"]
    assert "secret" not in str(dump)
    assert AgentState.model_validate(dump).model_dump(mode="json") == dump


def test_finished_calls_are_counted_by_what_came_of_them(tx, make):
    her = make.person()
    shop = make.contact(her)
    errand = make.errand(her, contact_id=shop)
    ids = {"errand_id": errand, "contact_id": shop}
    no_price = {"service": {"result": "offer", "offer": {"kind": "order", "what": "x"}}}
    done = {"state": "ended", "result": "connected", "read_at": clock.now()}
    for number, columns in enumerate(
        [
            {"state": "ended", "result": "busy"},
            {"state": "lost"},
            {"state": "cancelled"},
            done | {"reading": no_price},
            done | {"reading": {"service": {"result": "call_later"}}},
            done | {"reading": OFFER},
        ],
        1,
    ):
        make.conversation(her, "ask_service", **ids, **columns, **{"try": number})
    view = state.errand_view(tx, errand)
    tries = view.asked_service
    assert (tries.unanswered, tries.unclear, tries.later, tries.no_price) == (2, 1, 1, True)
    assert view.tries == {"ask_service": 5} and not view.pending
    make.conversation(her, "ask_service", **ids, **{"try": 7})
    assert state.errand_view(tx, errand).pending


def approve(make, her, ids, hours_ago, number=1):
    offer = make.row("offers", person_id=her, **ids, kind="order", what="x", amount_paise=1)
    call = make.conversation(
        her,
        "ask_elder",
        errand_id=ids["errand_id"],
        offer_id=offer,
        state="ended",
        result="connected",
        **{"try": number},
    )
    said_at = clock.now() - timedelta(hours=hours_ago)
    row = {"offer_id": offer, "conversation_id": call, "created_at": said_at, "evidence": {}, "scores": {}}
    return offer, make.row("consents", **ids, **row)


def test_an_old_yes_takes_its_offer_with_it(tx, make, at):
    her = make.person()
    shop = make.contact(her)
    errand = make.errand(her, contact_id=shop)
    ids = {"errand_id": errand, "contact_id": shop}
    approve(make, her, ids, hours_ago=11)
    assert state.errand_view(tx, errand).consent
    at(clock.now() + timedelta(hours=1))
    view = state.errand_view(tx, errand)
    assert (view.consent, view.offer_id) == (False, None)


def test_saved_items_keep_their_order_and_are_saved_once(tx, make):
    her, other = make.person(), make.person()
    request = make.row("requests", person_id=her, channel="web", from_role="family", trust="family", text="t")
    draft = ErrandDraft(kind="general", goal="g")
    items = [
        Item(type="errand", text="first", errand=draft),
        Item(type="errand", text="then", errand=draft, after_item=0, after_errand_id=make.errand(other)),
    ]
    first, then = state.save_items(tx, request, items)
    assert state.save_items(tx, request, items) == []
    loaded = state.load_state(tx, wake(make, her))
    assert [i for i, _ in loaded.items] == [first, then]
    assert loaded.waiting_items == [then]
    assert loaded.item_facts[then].after_errand_id is None  # that errand was somebody else's


def test_stored_nonsense_does_not_stop_a_wake(tx, make):
    her = make.person()
    bad = make.item(her)
    loaded = state.load_state(tx, wake(make, her))
    assert (loaded.items, loaded.bad_items) == ([], [bad])


def test_no_calls_at_night_and_none_while_paused_for_ever(tx, make, at):
    her = make.person()
    now = at("2027-01-10 21:04")
    assert state.load_state(tx, wake(make, her)).calls_allowed_from == now.replace(
        hour=8, minute=0
    ) + timedelta(days=1)
    tx.execute("update people set paused_until = 'infinity'")
    loaded = state.load_state(tx, wake(make, her))
    assert loaded.calls_allowed_from.year == 9999 and loaded.model_dump_json()


def test_an_old_yes_to_a_new_price_runs_out_although_the_old_price_was_committed(tx, make):
    her = make.person()
    shop = make.contact(her)
    ids = {"errand_id": make.errand(her, contact_id=shop), "contact_id": shop}
    offer, consent = approve(make, her, ids, hours_ago=20)
    make.row("commitments", **ids, offer_id=offer, consent_id=consent, status="superseded")
    approve(make, her, ids, hours_ago=12, number=2)
    view = state.errand_view(tx, ids["errand_id"])
    assert (view.consent, view.offer_id) == (False, None)


def test_pausing_everything_or_a_number_we_may_not_ring_is_never_read_as_calls_allowed(tx, make, monkeypatch):
    her = make.person()
    make.errand(her, contact_id=make.contact(her))
    assert state.load_state(tx, wake(make, her)).calls_allowed_from is None
    make.conversation(her, "tell_elder", other_number=her_phone(tx, her))  # ours, and still going
    tx.execute("update switches set is_on = true where name = 'pause_everything'")
    loaded = state.load_state(tx, wake(make, her))
    assert loaded.calls_allowed_from == clock.now() + timedelta(minutes=2)
    assert loaded.errands[0].may_ring_service.status == "not_now"
    tx.execute("update switches set is_on = false where name = 'pause_everything'")
    monkeypatch.setattr(state.settings, "dial_mode", "test_phones")
    loaded = state.load_state(tx, wake(make, her))
    assert loaded.calls_allowed_from.year == 9999
    assert loaded.errands[0].may_ring_service.status == "never"


def her_phone(tx, her):
    return tx.execute("select phone from people where id = %s", [her]).fetchone()["phone"]


def test_times_without_a_timezone_are_hers(tx, make):
    her = make.person()
    shop = make.contact(her)
    errand = make.errand(her, contact_id=shop)
    later = {"service": {"result": "call_later", "call_later_at": "2027-01-10T15:00:00"}}
    done = {"state": "ended", "result": "connected", "read_at": clock.now(), "reading": later}
    done |= {"created_at": clock.now() - timedelta(hours=1)}
    make.conversation(her, "ask_service", errand_id=errand, contact_id=shop, **done)
    reminder = {"text": "walk", "at": "2027-01-10T18:00:00"}
    make.item(her, "reminder", data={"type": "reminder", "text": "walk", "reminder": reminder})
    loaded = state.load_state(tx, wake(make, her))
    assert loaded.errands[0].may_ring_service.until == clock.now().replace(hour=15)
    assert loaded.items[0][1].reminder.at == clock.now().replace(hour=18)
