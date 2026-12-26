from datetime import UTC, datetime

import pytest

from app import channels, db, fakes, models
from app.contracts import (
    ConversationResult,
    Decision,
    FinderUnavailable,
    ModelUnavailable,
    Outgoing,
    SendUncertain,
    Usage,
)


def test_fake_channel(fake_channel):
    out = Outgoing(
        ref="r", agent="elder", to_number="+919000000001", language="Hindi", variables={}, webhook_token="t"
    )
    channel = channels.get_channel()
    fake_channel.starts = [SendUncertain()]
    with pytest.raises(SendUncertain):
        channel.start(out)
    assert channel.start(out) == "fake-r"
    assert fake_channel.sent == [out, out]
    result = ConversationResult(ref="r", other_number=out.to_number, result="connected")
    assert channel.lookup("r", datetime.now(UTC)) is None
    fake_channel.results["r"] = result
    assert channel.lookup("r", datetime.now(UTC)) == result


def test_fake_models(fake_models):
    decision = Decision(tool="t", arguments={}, usage=Usage(what="decide", model="m", latency_ms=1))
    fake_models.script("decide", decision, ModelUnavailable(), lambda state, offers: (state, offers))
    model = models.get_models()
    assert model.decide("state", []) == decision
    with pytest.raises(ModelUnavailable):
        model.decide("state", [])
    assert model.decide("state", ["offer"]) == ("state", ["offer"])
    with pytest.raises(AssertionError, match="decide"):
        model.decide("state", [])
    assert fake_models.calls[0] == ("decide", ("state", []))


def test_there_is_no_search_by_default():
    with pytest.raises(FinderUnavailable):
        fakes.get_finder().find("plumber", None)


def test_live_make_is_seen_by_code_that_opens_its_own_transaction(live_make):
    person = live_make.person()
    with db.transaction() as tx:
        db.lock_person(tx, person)
        tx.execute("update switches set is_on = true")


def test_and_leaves_nothing_behind(tx):
    assert tx.execute("select count(*) as n from people").fetchone()["n"] == 0
    assert not tx.execute("select is_on from switches").fetchone()["is_on"]
