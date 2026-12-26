import hashlib
import hmac
import json
import logging
import time

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import tasks
from app.config import settings
from app.main import app
from tests.channel import payloads

NUMBER = "+919000000001"


@pytest.fixture
def queued(monkeypatch, sarvam_settings):
    ids = []
    monkeypatch.setattr(tasks.process_inbox, "delay", ids.append)
    return ids


@pytest.fixture
def client(queued):
    return TestClient(app)


def signed(body: bytes, secret="whsec_inbound", age=0):
    stamp = str(int(time.time()) - age)
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return {"Sarvam-Signature": f"sha256={digest}", "Sarvam-Timestamp": stamp}


def rows(make):
    return make.tx.execute("select * from inbox order by id").fetchall()


def test_a_signed_inbound_delivery_is_saved_once(client, live_make, queued):
    body = json.dumps(payloads.inbound(NUMBER)).encode()
    for _ in range(3):
        assert client.post("/hooks/sarvam/inbound", content=body, headers=signed(body)).status_code == 200
    [row] = rows(live_make)
    assert (row["source"], row["payload"]["user_phone_number"]) == ("webhook", NUMBER)
    assert queued == [row["id"]]


@pytest.mark.parametrize(
    "change",
    [
        lambda h: {},
        lambda h: h | {"Sarvam-Signature": "sha256=" + "0" * 64},
        lambda h: h | {"Sarvam-Signature": "é".encode()},
        lambda h: h | {"Sarvam-Timestamp": "soon"},
        lambda h: h | {"Sarvam-Timestamp": str(int(h["Sarvam-Timestamp"]) + 1)},
    ],
    ids=["none", "wrong", "not ascii", "no time", "other time"],
)
def test_a_bad_signature_is_refused(client, live_make, queued, change):
    body = json.dumps(payloads.inbound(NUMBER)).encode()
    response = client.post("/hooks/sarvam/inbound", content=body, headers=change(signed(body)))
    assert response.status_code == 401
    assert rows(live_make) == queued == []


@pytest.mark.parametrize("age", [360, -360])
def test_an_old_or_future_delivery_is_refused(client, live_make, age):
    body = json.dumps(payloads.inbound(NUMBER)).encode()
    response = client.post("/hooks/sarvam/inbound", content=body, headers=signed(body, age=age))
    assert response.status_code == 401
    assert rows(live_make) == []


def test_nothing_is_accepted_while_the_secrets_are_empty(client, live_make, monkeypatch):
    monkeypatch.setattr(settings, "inbound_webhook_secret", SecretStr(""))
    monkeypatch.setattr(settings, "voice_tool_secret", SecretStr(""))
    body = json.dumps(payloads.inbound(NUMBER)).encode()
    assert client.post("/hooks/sarvam/inbound", content=body, headers=signed(body, "")).status_code == 401
    alert = client.post("/voice/alert", json={"kind": "fraud"}, headers={"Authorization": "Bearer "})
    assert alert.status_code == 401
    assert rows(live_make) == []


@pytest.mark.parametrize("body", [b"nope", b"[]", b"{}", b'{"user_phone_number": 5}'])
def test_a_signed_body_we_cannot_read_is_refused(client, live_make, body):
    response = client.post("/hooks/sarvam/inbound", content=body, headers=signed(body))
    assert response.status_code == 422
    assert rows(live_make) == []


def test_a_huge_body_is_refused(client, live_make):
    assert client.post("/hooks/sarvam/inbound", content=b"x" * 3_000_000).status_code == 413


@pytest.fixture
def call(live_make):
    """A call to her that is running, with the token its callback must carry."""
    person = live_make.person(phone=NUMBER)
    token_hash = hashlib.sha256(b"tok").hexdigest()
    cid = live_make.conversation(person, other_number=NUMBER, state="active", token_hash=token_hash)
    return live_make.tx.execute("select id, ref::text from conversations where id = %s", [cid]).fetchone()


def test_an_outbound_result_with_its_token_is_saved_once(client, live_make, queued, call):
    for _ in range(3):
        response = client.post("/hooks/sarvam/outbound/tok", json=payloads.outbound(call["ref"]))
        assert response.status_code == 200
    [row] = rows(live_make)
    assert row["conversation_id"] == call["id"]
    assert queued == [row["id"]]


OTHER_LINE = {"channel_type": "v2v", "channel_provider": "exotel", "agent_phone_number": "+918040000009"}


@pytest.mark.parametrize(
    "token, change",
    [
        ("wrong", {}),
        ("tok", {"app_id": payloads.CONNECTOR}),
        ("tok", {"app_id": None}),
        ("tok", {"channel_info": OTHER_LINE}),
        ("tok", {"channel_info": None}),
        ("tok", {"attempt_id": "another-attempt"}),
    ],
)
def test_an_outbound_result_that_does_not_belong_is_refused(client, live_make, queued, call, token, change):
    live_make.tx.execute("update conversations set provider_id = %s", [f"attempt-{call['ref']}"])
    payload = payloads.outbound(call["ref"], **change)
    assert client.post(f"/hooks/sarvam/outbound/{token}", json=payload).status_code == 401
    assert rows(live_make) == queued == []


def test_a_result_of_a_send_we_never_got_an_answer_to_is_taken(client, live_make, call):
    live_make.tx.execute("update conversations set state = 'starting', provider_id = null")
    payload = payloads.outbound(call["ref"], attempt_id="first-seen-here")
    assert client.post("/hooks/sarvam/outbound/tok", json=payload).status_code == 200
    assert len(rows(live_make)) == 1


def test_an_unknown_outcome_is_left_to_the_lookup(client, live_make, call):
    payload = payloads.not_connected(call["ref"], "ringing")
    assert client.post("/hooks/sarvam/outbound/tok", json=payload).status_code == 422
    assert rows(live_make) == []


def test_a_broken_queue_does_not_lose_a_delivery(client, live_make, monkeypatch, call):
    def down(_):
        raise ConnectionError

    monkeypatch.setattr(tasks.process_inbox, "delay", down)
    response = client.post("/hooks/sarvam/outbound/tok", json=payloads.outbound(call["ref"]))
    assert response.status_code == 200
    assert len(rows(live_make)) == 1


BEARER = {"Authorization": "Bearer tool-secret"}


def test_a_live_alert_on_our_call_and_on_hers(client, live_make, queued, call):
    ours = {"kind": "emergency", "ref": call["ref"], "caller_number": "", "interaction_id": "x"}
    hers = {"kind": "fraud", "ref": "", "caller_number": "9000000001", "interaction_id": "y"}
    for body in (ours, ours, hers):
        assert client.post("/voice/alert", json=body, headers=BEARER).status_code == 200
    first, second = rows(live_make)
    assert (first["source"], first["conversation_id"]) == ("alert", call["id"])
    assert (second["conversation_id"], second["payload"]["number"]) == (None, NUMBER)
    assert queued == [first["id"], second["id"]]


@pytest.mark.parametrize(
    "headers, body, status",
    [
        ({}, {"kind": "fraud"}, 401),
        ({"Authorization": "Bearer nope"}, {"kind": "fraud"}, 401),
        (BEARER, {"kind": "party"}, 422),
    ],
)
def test_a_bad_alert_is_refused(client, live_make, headers, body, status):
    assert client.post("/voice/alert", json=body, headers=headers).status_code == status
    assert rows(live_make) == []


def test_logs_hold_no_token_and_no_number(client, live_make, call, caplog):
    caplog.set_level(logging.DEBUG)
    client.post("/hooks/sarvam/outbound/tok-wrong", json=payloads.outbound(call["ref"]))
    client.post("/hooks/sarvam/outbound/tok", json=payloads.not_connected(call["ref"], "ringing"))
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', None, None)
    record.args = ("1.2.3.4:5", "POST", "/hooks/sarvam/outbound/tok-secret", "1.1", 200)
    access = logging.getLogger("uvicorn.access")
    assert access.filter(record)
    assert "tok-secret" not in record.getMessage()
    ours = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("httpx"))
    assert "tok-wrong" not in ours and "9000000001" not in ours and "could not read" in ours
