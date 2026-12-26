import json

import httpx
import pytest
from pydantic import SecretStr

from app import channels, results
from app.agent import wording
from app.channels.sarvam import SarvamChannel
from app.config import settings
from app.contracts import Outgoing
from tests.channel.payloads import CONNECTOR, ELDER, US


@pytest.fixture
def sarvam_settings(monkeypatch):
    values = {
        "sarvam_voice_api_key": SecretStr("voice-key"),
        "sarvam_org_id": "org",
        "sarvam_workspace_id": "ws",
        "sarvam_connection_id": "conn",
        "sarvam_phone_number": US,
        "elder_app_id": ELDER,
        "elder_app_version": "4",
        "connector_app_id": CONNECTOR,
        "connector_app_version": "7",
        "public_url": "https://assistant.test",
        "inbound_webhook_secret": SecretStr("whsec_inbound"),
        "voice_tool_secret": SecretStr("tool-secret"),
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)


class Provider:
    """Sarvam's side. `answers` maps the end of a path to a response, an exception or a function."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answers: dict = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for ending, answer in self.answers.items():
            if request.url.path.endswith(ending):
                answer = answer(request) if callable(answer) else answer
                if isinstance(answer, Exception):
                    raise answer
                return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
        return httpx.Response(200, json={"items": []})

    def bodies(self, ending: str) -> list[dict]:
        return [json.loads(r.content) for r in self.requests if r.url.path.endswith(ending)]


@pytest.fixture
def provider(sarvam_settings, monkeypatch):
    provider = Provider()
    channel = SarvamChannel(transport=httpx.MockTransport(provider.handle))
    monkeypatch.setattr(channels, "get_channel", lambda: channel)
    provider.channel = channel
    return provider


@pytest.fixture
def words(monkeypatch):
    """What agent.wording.build returns; it is tested with the agent."""

    def build(tx, conversation_id):
        row = tx.execute(
            "select c.*, p.language from conversations c join people p on p.id = c.person_id where c.id = %s",
            [conversation_id],
        ).fetchone()
        service = row["purpose"] in ("ask_service", "commit")
        return Outgoing(
            ref=str(row["ref"]),
            agent="connector" if service else "elder",
            to_number=row["other_number"],
            language=row["language"],
            variables={"brief": "the brief", "known_facts": "her facts"},
            webhook_token="",
        )

    monkeypatch.setattr(wording, "build", build)


@pytest.fixture
def facts(monkeypatch):
    """What result handling was given: [(conversation id, result)] and [inbox id]."""

    class Facts:
        results: list = []
        alerts: list = []

    got = Facts()
    got.results, got.alerts = [], []
    monkeypatch.setattr(results, "handle_result", lambda *args: got.results.append(args))
    monkeypatch.setattr(results, "handle_alert", got.alerts.append)
    return got
