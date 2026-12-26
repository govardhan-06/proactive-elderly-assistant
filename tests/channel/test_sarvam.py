import json
from datetime import UTC, datetime

import httpx
import pytest

from app.channels import sarvam
from app.config import settings
from app.contracts import VOICE_VARIABLES, Outgoing, SendRefused, SendUncertain
from tests.channel import payloads

NUMBER = "+919000000001"
SINCE = datetime(2026, 3, 29, tzinfo=UTC)
OUT = Outgoing(
    ref="r-1",
    agent="connector",
    to_number=NUMBER,
    language="Malayalam",
    variables={"brief": "b"},
    webhook_token="tok",
)


def test_a_call_is_sent_as_documented(provider):
    provider.answers["/outbounds"] = {"attempt_id": "a-1"}
    assert provider.channel.start(OUT) == "a-1"
    [request] = provider.requests
    assert str(request.url) == "https://apps.sarvam.ai/api/outbounds/v1/orgs/org/workspaces/ws/outbounds"
    assert request.headers["X-API-Key"] == "voice-key"
    assert json.loads(request.content) == {
        "app_config": {
            "app_id": payloads.CONNECTOR,
            "app_version": 7,
            "connection_config": {"connection_id": "conn", "agent_phone_number": payloads.US},
            "agent_variables": dict.fromkeys(VOICE_VARIABLES, "") | {"brief": "b", "ref": "r-1"},
            "app_overrides": {"initial_language_name": "Malayalam"},
        },
        "user_config": {"user_phone_number": NUMBER},
        "webhook_config": {
            "url": "https://assistant.test/hooks/sarvam/outbound/tok",
            "metadata": {"ref": "r-1"},
        },
    }


@pytest.mark.parametrize(
    "answer, raised",
    [
        (httpx.ReadTimeout("t"), SendUncertain),
        (httpx.RemoteProtocolError("t"), SendUncertain),
        (httpx.Response(500), SendUncertain),
        (httpx.Response(408), SendUncertain),
        (httpx.Response(302), SendUncertain),
        (httpx.Response(200, text="not json"), SendUncertain),
        (httpx.Response(200, json={}), SendUncertain),
        (httpx.ConnectError("t"), SendRefused),
        (httpx.Response(401), SendRefused),
        (httpx.Response(422), SendRefused),
        (httpx.Response(429), SendRefused),
    ],
)
def test_only_a_clear_no_counts_as_not_placed(provider, answer, raised):
    provider.answers["/outbounds"] = answer
    with pytest.raises(raised):
        provider.channel.start(OUT)
    assert len(provider.requests) == 1


def test_missing_settings_are_named(sarvam_settings, monkeypatch):
    monkeypatch.setattr(settings, "public_url", "")
    with pytest.raises(RuntimeError, match="PUBLIC_URL"):
        sarvam.SarvamChannel()


def test_the_documented_connected_payload():
    payload = payloads.outbound("r-1", NUMBER, something_new={"x": 1})
    result = sarvam.read_webhook(payload, inbound=False)
    assert (result.ref, result.provider_id, result.result) == ("r-1", "attempt-r-1", "connected")
    assert (result.other_number, result.duration_s, result.inbound) == (NUMBER, 42.5, False)
    assert [(t.role, t.original, t.english) for t in result.turns] == [
        ("agent", None, "Hello, I am an AI assistant."),
        ("user", None, "Yes, tell me."),
    ]
    assert result.output_variables == {"heard": "yes"}
    assert result.started_at == datetime(2026, 3, 29, 5, 0, 32, tzinfo=UTC)


@pytest.mark.parametrize("status", ["busy", "no_answer", "failed"])
def test_the_documented_payload_of_a_call_that_did_not_connect(status):
    result = sarvam.read_webhook(payloads.not_connected("r-1", NUMBER, status), inbound=False)
    assert (result.result, result.turns, result.duration_s) == (status, [], 0)


def test_the_documented_inbound_payload():
    result = sarvam.read_webhook(payloads.inbound(NUMBER, new_field=1), inbound=True)
    assert (result.inbound, result.result, result.other_number) == (True, "connected", NUMBER)
    assert result.interaction_id == "20260828/8448d531-12:47:17-0f1a2cb7"
    assert result.turns[1].original == "എന്റെ ഓർഡർ വേണ്ട."


def test_an_inbound_call_nobody_spoke_on_parses():
    payload = payloads.inbound(NUMBER, interaction_transcript=None, output_agent_variables=None)
    assert sarvam.read_webhook(payload, inbound=True).turns == []


@pytest.mark.parametrize("status", [None, "ringing"])
def test_an_unclear_outcome_is_never_read_as_not_connected(status):
    with pytest.raises(ValueError):
        sarvam.read_webhook(payloads.not_connected("r-1", NUMBER, status), inbound=False)


def test_a_lost_call_is_found_by_ref_with_both_languages(provider):
    def attempts(request):
        assert json.loads(request.url.params["filter_conditions"]) == [
            {"field": "initial_agent_variables.ref", "operator": "equals", "value": "r-1"}
        ]
        assert request.url.params["start_datetime"] == SINCE.isoformat()
        return {"items": [payloads.attempt("r-1", NUMBER)] if "connector-app" in request.url.path else []}

    provider.answers = {
        "/attempts": attempts,
        "/interactions": {"items": [payloads.interaction("r-1", NUMBER)]},
    }
    result = provider.channel.lookup("r-1", SINCE)
    assert (result.ref, result.provider_id, result.result) == ("r-1", "attempt-r-1", "connected")
    assert [(t.role, t.original, t.english) for t in result.turns] == [
        ("agent", "നമസ്കാരം", "Hello"),
        ("user", "പറയൂ", "Tell me"),
    ]
    assert result.output_variables == {"heard": "yes"}  # what we sent is left out
    assert result.ended_at == datetime(2026, 3, 29, 5, 1, 15, tzinfo=UTC)


def test_the_transcript_endpoint_fills_in_when_the_list_has_none(provider):
    bare = payloads.interaction("r-1", NUMBER, original_transcript=[], translate_transcript=[])
    provider.answers = {
        "/attempts": {"items": [payloads.attempt("r-1", NUMBER)]},
        "/interactions": {"items": [bare]},
        "/transcripts/20260329/r-1": {
            "messages": [
                {"turn_id": 1, "role": "assistant", "content": "നമസ്കാരം", "language_name": "Malayalam"}
            ]
        },
    }
    [turn] = provider.channel.lookup("r-1", SINCE).turns
    assert (turn.role, turn.original, turn.english) == ("agent", "നമസ്കാരം", None)


YES, WAIT = {"role": "user", "text": "വേണം"}, {"role": "user", "text": "വേണ്ട, നിൽക്കൂ"}
YES_EN, WAIT_EN = {"role": "user", "text": "yes"}, {"role": "user", "text": "no, wait"}


@pytest.mark.parametrize(
    "original, english, kept",
    [
        ([YES, WAIT], [YES_EN], [("വേണം", None), ("വേണ്ട, നിൽക്കൂ", None)]),
        ([YES], [YES_EN, WAIT_EN], [(None, "yes"), (None, "no, wait")]),
        ([YES, WAIT], [], [("വേണം", None), ("വേണ്ട, നിൽക്കൂ", None)]),
        ([], [YES_EN, WAIT_EN], [(None, "yes"), (None, "no, wait")]),
    ],
)
def test_a_withdrawn_yes_survives_transcripts_of_different_lengths(provider, original, english, kept):
    talk = payloads.interaction("r-1", NUMBER, original_transcript=original, translate_transcript=english)
    provider.answers = {
        "/attempts": {"items": [payloads.attempt("r-1", NUMBER)]},
        "/interactions": {"items": [talk]},
        "/transcripts/20260329/r-1": {"messages": [{"role": "user", "content": "വേണം"}]},  # shorter
    }
    turns = provider.channel.lookup("r-1", SINCE).turns
    assert [(turn.original, turn.english) for turn in turns] == kept


@pytest.mark.parametrize(
    "item",
    [
        None,
        payloads.attempt("someone-else", NUMBER),
        payloads.attempt("r-1", NUMBER, connectivity_status=None),
        payloads.attempt("r-1", NUMBER, end_datetime=None),
        payloads.attempt("r-1", NUMBER, connectivity_status="no_answer", next_action_status="retry"),
    ],
    ids=["nothing", "another call", "no status", "still talking", "the platform will ring again"],
)
def test_a_lookup_says_nothing_until_the_outcome_is_certain(provider, item):
    provider.answers["/attempts"] = {"items": [item] if item else []}
    assert provider.channel.lookup("r-1", SINCE) is None


def test_a_connected_attempt_wins_over_a_failed_one(provider):
    missed = payloads.attempt("r-1", NUMBER, connectivity_status="busy", interaction_id=None)
    provider.answers = {
        "/attempts": {"items": [payloads.attempt("r-1", NUMBER), missed]},
        "/interactions": {"items": [payloads.interaction("r-1", NUMBER)]},
    }
    assert provider.channel.lookup("r-1", SINCE).result == "connected"


def test_recent_inbound_skips_dashboard_tests_and_calls_still_running(provider):
    provider.answers["/elder-app/interactions"] = {
        "items": [
            payloads.interaction("in-1", NUMBER, channel_direction="inbound"),
            payloads.interaction("in-2", NUMBER, is_debug_call=1),
            payloads.interaction("in-3", NUMBER, end_datetime=None),
        ]
    }
    [result] = provider.channel.recent_inbound(SINCE)
    assert (result.inbound, result.ref, result.interaction_id) == (True, None, "20260329/in-1")
    assert provider.requests[0].url.params["include_transcript"] == "true"
