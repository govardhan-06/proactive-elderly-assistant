"""What she says or a shop answers after an order call has started, together with the real agent."""

import pytest

from app import clock, delivery, results, schedules, state
from app.agent import loop
from app.contracts import Change, CommitReply, Decision, Item, Usage
from tests.results.conftest import SAID, reading


def choose(tool):
    """A model that wants one tool whenever it is offered, and nothing otherwise."""

    def decide(_, offers):
        by_name = {offer.name: offer for offer in offers}
        offer = by_name.get(tool) or by_name.get("do_nothing") or offers[0]
        schema = offer.parameters
        arguments = {
            name: schema["properties"][name].get("enum", ["x"])[0] for name in schema.get("required", [])
        }
        usage = Usage(what="decide", model="m", latency_ms=1)
        return Decision(tool=offer.name, arguments=arguments, usage=usage)

    return decide


@pytest.fixture
def wakes(desk, fake_channel, monkeypatch):
    monkeypatch.setattr(schedules, "_send", lambda *a: None)

    def run(tool):
        desk.tx.execute("update contacts set used_at = %s", [clock.now()])
        desk.tx.execute(
            "update conversations set read_at = %s, reading = '{}' where purpose = 'ask_elder'"
            " and state = 'ended' and read_at is null",
            [clock.now()],
        )
        due = "select id from wakeups where status = 'pending' and due_at <= %s order by id"
        for row in desk.tx.execute(due, [clock.now()]).fetchall():
            desk.models._scripts["decide"] = [choose(tool)] * 8
            loop.run_wakeup(row["id"])

    return run


def says(desk, action, errand=True, **details):
    change = Change(errand_id=desk.errand if errand else None, action=action, details=details)
    return reading(items=[Item(type="change", text=action, change=change)])


def ends(desk, call, result):
    desk.tx.execute(
        "update conversations set state = 'ended', result = %s, ended_at = %s where id = %s",
        [result, clock.now(), call],
    )


@pytest.mark.parametrize("errand", [True, False])
@pytest.mark.parametrize("agent_first", [True, False])
def test_an_order_she_cancelled_while_it_rang_is_never_placed(
    desk, at, wakes, fake_channel, agent_first, errand
):
    _, call = desk.commit_call(result=None, state="active")
    desk.finish(desk.call("inbound"), says(desk, "cancel", errand))
    if agent_first:
        wakes("commit")
    at("2027-01-10 11:02")
    ends(desk, call, "no_answer")
    desk.finish(call)
    at("2027-01-10 11:10")
    wakes("commit")
    assert desk.count("conversations", "purpose = 'commit'") == 1 and not fake_channel.sent
    assert desk.one("select status, outcome from errands") == {"status": "closed", "outcome": "cancelled"}
    assert desk.one("select status from commitments")["status"] == "not_placed"
    assert len(desk.events("cancelled")) == 1
    assert desk.count("items", "status <> 'handled' or data ? 'answer'") == 0  # nothing still says "maybe"


@pytest.mark.parametrize("agent_first", [True, False])
def test_an_order_she_changed_while_it_rang_starts_again_without_the_old_yes(
    desk, at, wakes, fake_channel, agent_first
):
    _, call = desk.commit_call(result=None, state="active")
    desk.finish(desk.call("inbound"), says(desk, "update", quantity="3 strips", nonsense="x"))
    if agent_first:
        wakes("commit")
    at("2027-01-10 11:02")
    ends(desk, call, "busy")
    desk.finish(call)
    at("2027-01-10 11:10")
    wakes("commit")
    assert desk.count("conversations", "purpose = 'commit'") == 1 and not fake_channel.sent
    old, new = desk.tx.execute("select * from errands order by id").fetchall()
    assert (old["outcome"], new["replaces_errand_id"], new["confirmed_at"]) == ("cancelled", old["id"], None)
    assert new["details"] == old["details"] | {"quantity": "3 strips"}
    assert desk.count("items", "status <> 'handled' or data ? 'answer'") == 0


def test_a_change_from_a_suspicious_call_or_before_her_yes_does_not_stop_an_order(desk, at):
    desk.finish(desk.call("inbound"), says(desk, "update", quantity="3 strips"))
    at("2027-01-10 11:05")
    _, call = desk.commit_call(result=None, state="active")
    suspicious = says(desk, "cancel").model_copy(update={"safety": reading(fraud="unsure").safety})
    desk.finish(desk.call("inbound"), suspicious)
    ends(desk, call, "no_answer")
    desk.finish(call)
    assert desk.one("select status from errands")["status"] == "open"
    assert desk.one("select status from commitments")["status"] == "placing"


def test_a_cancel_after_a_call_that_may_have_connected_changes_nothing(desk):
    _, call = desk.commit_call(result=None, state="active")
    desk.finish(desk.call("inbound"), says(desk, "cancel"))
    desk.tx.execute("update conversations set state = 'lost' where id = %s", [call])
    desk.finish(call)
    assert desk.one("select status from commitments")["status"] == "unknown"
    assert desk.one("select status from errands")["status"] == "open"


# ---- a result that turns up late


@pytest.fixture
def lost(desk, wakes, at):
    """The order call was lost, and she was told that nobody knows. Then its result turns up."""
    _, call = desk.commit_call(result=None, state="lost")
    desk.finish(call)
    wakes("tell_elder")
    [told] = tell_calls(desk)
    ends(desk, told, "connected")
    desk.finish(told, reading(heard=True))
    wakes("do_nothing")
    assert desk.one("select status, outcome from errands") == {"status": "closed", "outcome": "unknown"}
    at("2027-01-10 12:00")
    return call


def tell_calls(desk):
    rows = desk.tx.execute("select id from conversations where purpose = 'tell_elder' and state = 'queued'")
    return [row["id"] for row in rows]


@pytest.mark.parametrize("found", ["2027-01-10 12:00", "2027-01-11 10:00"])  # her yes still counts, or not
@pytest.mark.parametrize(
    "result, said, outcome",
    [
        ("connected", CommitReply(result="confirmed", evidence=SAID), "done"),
        ("connected", CommitReply(result="refused"), "refused"),
        ("no_answer", None, "unreachable"),
    ],
)
def test_a_late_result_corrects_what_she_was_told_once(
    desk, at, wakes, lost, fake_channel, result, said, outcome, found
):
    at(found)
    ends(desk, lost, result)
    desk.finish(lost, reading(commit=said) if said else None)
    wakes("tell_elder")
    assert desk.one("select outcome from errands")["outcome"] == outcome
    assert len(desk.events("corrected")) == 1
    [again] = tell_calls(desk)
    delivery.deliver(again)
    brief = fake_channel.sent[-1].variables["brief"]
    assert "do not know" not in brief and "City Pharmacy" in brief
    ends(desk, again, "connected")
    desk.finish(again, reading(heard=True))
    wakes("tell_elder")
    assert tell_calls(desk) == []
    assert desk.one("select status, outcome from errands") == {"status": "closed", "outcome": outcome}


def test_a_late_yes_is_corrected_even_when_a_second_order_has_begun(desk, wakes, lost, fake_channel):
    second = desk.make.errand(desk.her, contact_id=desk.shop)
    ends(desk, lost, "connected")
    desk.finish(lost, reading(commit=CommitReply(result="confirmed", evidence=SAID)))
    [event] = desk.events("corrected")
    assert event["level"] == "amber"
    wakes("ask_elder")  # she is asked about the second one, and that call tells her the news too
    assert desk.one("select outcome from errands where id = %s", desk.errand)["outcome"] == "done"
    call = desk.one("select id, errand_id from conversations where state = 'queued'")
    assert call["errand_id"] == second
    delivery.deliver(call["id"])
    assert "Done (City Pharmacy)" in fake_channel.sent[-1].variables["brief"]


def test_a_correction_is_not_lost_when_a_call_with_the_old_news_is_going_on(desk, wakes):
    _, call = desk.commit_call(result=None, state="lost")
    desk.finish(call)
    wakes("tell_elder")
    [telling] = tell_calls(desk)
    desk.tx.execute("update conversations set state = 'active' where id = %s", [telling])
    ends(desk, call, "connected")
    desk.finish(call, reading(commit=CommitReply(result="confirmed", evidence=SAID)))
    ends(desk, telling, "connected")
    desk.finish(telling, reading(heard=True))
    wakes("tell_elder")
    assert state.errand_view(desk.tx, desk.errand).outcome == "done"
    assert len(tell_calls(desk)) == 1


# ---- a live alert that is handled late


@pytest.mark.parametrize("known", [True, False])  # whether the finished call has the provider's id yet
@pytest.mark.parametrize("who", ["her", "stranger"])
def test_a_live_alert_handled_after_its_call_was_read_is_the_same_alert(desk, at, who, known):
    number = desk.her_phone if who == "her" else "+919111111111"
    call = desk.call(
        "inbound",
        person_id=desk.her if who == "her" else None,
        other_number=number,
        interaction_id="i-1" if known else None,
    )
    desk.finish(call, reading(emergency=True, caller_claims="about Kamala Nair"))
    desk.tx.execute("update people set paused_until = null")  # family lifted the pause
    at("2027-01-10 13:00" if known else "2027-01-10 11:03")
    if who == "stranger" and not known:
        return  # nothing says whose call it was
    payload = {"kind": "emergency", "ref": None, "number": number, "interaction_id": "i-1"}
    results.handle_alert(desk.make.row("inbox", source="alert", dedupe_key="a", payload=payload))
    [alert] = desk.events("emergency")
    assert alert["evidence"]["number"] == number
    assert desk.one("select paused_until from people")["paused_until"] is None


def test_two_calls_close_together_are_two_alerts(desk):
    for interaction in ("i-1", "i-2"):
        desk.finish(desk.call("inbound", interaction_id=interaction), reading(emergency=True))
    assert len(desk.events("emergency")) == 2
