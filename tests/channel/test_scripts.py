import importlib.util
import json
from pathlib import Path

import pytest

from app import results
from app.config import settings
from app.contracts import ConversationResult

ROOT = Path(__file__).parents[2]
NUMBER = "+919000000001"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def call(sarvam_settings, monkeypatch, at):
    at("2027-01-10 10:00")
    monkeypatch.setattr(settings, "dial_mode", "test_phones")
    monkeypatch.setattr(settings, "test_phones", NUMBER)
    return load("call")


@pytest.mark.parametrize(
    "mode, phones, number, reason",
    [
        ("fake", NUMBER, NUMBER, "DIAL_MODE"),
        ("open", NUMBER, NUMBER, "DIAL_MODE"),
        ("test_phones", "", NUMBER, "TEST_PHONES"),
        ("test_phones", NUMBER, "9000000002", "TEST_PHONES"),
        ("test_phones", NUMBER, "112", "mobile"),
    ],
)
def test_no_call_to_anything_but_a_test_phone(
    call, provider, live_make, monkeypatch, capsys, mode, phones, number, reason
):
    live_make.person(phone=NUMBER)
    live_make.person(phone="+919000000002")
    monkeypatch.setattr(settings, "dial_mode", mode)
    monkeypatch.setattr(settings, "test_phones", phones)
    assert call.main([number]) == 2
    assert reason in capsys.readouterr().err
    assert provider.requests == []
    assert live_make.tx.execute("select count(*) as n from conversations").fetchone()["n"] == 0


def test_a_test_call_is_placed_and_its_result_saved_redacted(
    call, fake_channel, facts, live_make, capsys, tmp_path, monkeypatch, at
):
    live_make.person(phone=NUMBER, name="Somebody", language="Tamil")

    def answered():
        [row] = live_make.tx.execute("select ref::text from conversations").fetchall()
        fake_channel.results[row["ref"]] = ConversationResult(
            ref=row["ref"],
            other_number=NUMBER,
            result="connected",
            duration_s=30,
            turns=[{"role": "user", "original": "private words", "english": "private words"}],
        )
        at("2027-01-10 10:08")  # the longest call is over
        return "p-1"

    fake_channel.starts = [answered]
    monkeypatch.setattr(results, "handle_result", lambda *_: 1 / 0)  # so the payload is still there to save
    monkeypatch.setattr(call.time, "sleep", lambda _: None)
    saved = tmp_path / "result.json"
    assert call.main([NUMBER, "--say", "Hello there.", "--save", str(saved)]) == 0
    [out] = fake_channel.sent
    assert (out.to_number, out.language, out.variables["brief"]) == (NUMBER, "Tamil", "Hello there.")
    assert "ended: connected" in capsys.readouterr().out
    text = saved.read_text()
    assert "private" not in text and "900000" not in text
    assert json.loads(text)["turns"][0]["role"] == "user"


def test_a_paused_system_places_no_test_call(call, fake_channel, live_make, capsys):
    live_make.person(phone=NUMBER)
    live_make.tx.execute("update switches set is_on = true")
    assert call.main([NUMBER]) == 2
    assert "paused" in capsys.readouterr().err
    assert fake_channel.sent == []
    assert live_make.tx.execute("select state from conversations").fetchone()["state"] == "cancelled"
