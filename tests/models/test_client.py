"""What happens when the API is busy, slow or broken."""

import httpx
import pytest
from langchain_sarvam.chat_models import ChatSarvamError
from sarvamai.core.api_error import ApiError

from app.contracts import ModelUnavailable
from app.models import client, shapes


@pytest.fixture
def waited(monkeypatch):
    waits = []
    monkeypatch.setattr(client.time, "sleep", waits.append)
    return waits


def failing(*errors):
    errors = list(errors)

    def call():
        if errors:
            raise errors.pop(0)
        return "ok"

    return call


def test_a_busy_api_is_given_the_time_it_asks_for(waited):
    busy = ApiError(status_code=429, headers={"Retry-After": "3"}, body=None)
    wrapped = ChatSarvamError("busy")
    wrapped.__cause__ = busy
    assert client._patiently("105B", failing(busy, wrapped)) == "ok"
    assert len(waited) == 2 and all(3 <= wait <= 4 for wait in waited)


@pytest.mark.parametrize(
    "error",
    [
        ApiError(status_code=402, headers={}, body=None),
        ApiError(status_code=429, headers={"retry-after": "500"}, body=None),
        httpx.ReadTimeout("slow"),
        ChatSarvamError("timeout"),
    ],
)
def test_other_failures_are_unavailable_at_once(waited, error):
    with pytest.raises(ModelUnavailable):
        client._patiently("Prism", failing(error))
    assert waited == []


def test_the_judge_and_the_translator_are_asked_with_their_model(monkeypatch):
    class Api:
        def __getattr__(self, _):
            return self

        def __call__(self, **sent):
            asked.append(sent["model"])
            return self

    asked, sarvam = [], client.Sarvam.__new__(client.Sarvam)
    sarvam.api = Api()
    monkeypatch.setattr(client, "_usage", lambda *_: client.Usage(what="judge", model="m", latency_ms=1))
    monkeypatch.setattr(Api, "answers", {}, raising=False)
    sarvam.judge("state", {})
    sarvam.translate("text")
    assert asked == ["sarvam-prism", "mayura:v1"]


def test_a_reply_that_drops_a_wish_or_is_only_spaces_is_asked_again():
    from langchain_core.messages import AIMessage

    def reply(**args):
        return AIMessage("", tool_calls=[{"name": "SaveWishes", "args": args, "id": "1"}])

    class Chat:
        def __init__(self, *replies):
            self.replies, self.temperatures = list(replies), []

        def bind_tools(self, tools, temperature, **_):
            self.temperatures.append(temperature)
            return self

        def invoke(self, _):
            return self.replies.pop(0)

    sarvam = client.Sarvam.__new__(client.Sarvam)
    wish = {"type": "question", "text": "When?"}
    sarvam.chat = Chat(AIMessage("  "), reply(how_many=2, items=[wish]), reply(how_many=1, items=[wish]))
    found, _ = sarvam.fill("read", "", "", shapes.SaveWishes)
    assert len(found.items) == 1 and sarvam.chat.temperatures == [0.1, 0.5, 0.8]
    sarvam.chat = Chat(*[AIMessage("  ")] * 3)
    with pytest.raises(ModelUnavailable):
        sarvam.fill("read", "", "", shapes.SaveWishes)


def test_a_form_starts_with_thinking_and_asks_for_every_field():
    form = client._form(shapes.SaveCommitReply)["function"]["parameters"]
    assert list(form["properties"])[:2] == ["think", "result"]
    assert sorted(form["required"]) == sorted(form["properties"])
    wish = client._form(shapes.SaveWishes)["function"]["parameters"]["properties"]["items"]["items"]
    assert set(wish["required"]) == set(wish["properties"])
