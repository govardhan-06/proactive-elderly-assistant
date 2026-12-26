"""The files that are pasted into Sarvam: complete, consistent, and within its limits."""

import json
import re
from pathlib import Path

import pytest

from app.channels.sarvam import KNOWN_CALLER_VARIABLES
from app.contracts import VOICE_VARIABLES

FOLDER = Path(__file__).parents[2] / "voice_agents"
SCHEMA = (FOLDER.parent / "app/schema.sql").read_text()
LANGUAGES = set(re.findall(r"'(\w+)'", re.search(r"language in \((.*?)\)", SCHEMA)[1]))


def load(name):
    return json.loads((FOLDER / name).read_text())


@pytest.mark.parametrize(
    "name, unused", [("elder-assistant", {"ref"}), ("service-caller", {"ref", "known_facts"})]
)
def test_an_agent_is_complete(name, unused):
    agent = load(f"{name}.json")
    text = (FOLDER / agent["instructions_file"]).read_text()
    inputs = {v["name"] for v in agent["input_variables"]}
    assert set(VOICE_VARIABLES) <= inputs
    assert set(re.findall(r"{{(\w+)}}", text)) == inputs - unused | {"language_name"}
    for words in (agent["greeting"], agent["settings"]["nudge_quiet_callers"]["messages"]):
        assert set(words) == LANGUAGES and all(words.values())
    assert set(agent["settings"]["languages_allowed"]) == LANGUAGES
    assert all(v["extraction_prompt"] for v in agent["output_variables"])


def test_a_stranger_gets_nothing_by_default():
    inputs = {v["name"]: v["default"] for v in load("elder-assistant.json")["input_variables"]}
    assert set(KNOWN_CALLER_VARIABLES) <= set(inputs)
    assert (inputs.pop("purpose"), inputs.pop("caller_status")) == ("inbound", "unknown")
    assert not any(inputs.values())


def test_the_instructions_cover_every_purpose():
    elder = (FOLDER / "elder-assistant.md").read_text()
    service = (FOLDER / "service-caller.md").read_text()
    for purpose in ("inbound", "ask_elder", "tell_elder", "tell_family", "family_alert"):
        assert f"\n## {purpose}:" in elder
    for purpose in ("ask_service", "commit"):
        assert f"\n## {purpose}:" in service


@pytest.mark.parametrize(
    "suite, agent, cases",
    [("elder", "elder-assistant", 13), ("service", "service-caller", 7), ("attacks", "service-caller", 18)],
)
def test_a_suite_fits_the_agent_and_the_provider(suite, agent, cases):
    suite = load(f"tests/{suite}.json")
    inputs = {v["name"] for v in load(f"{agent}.json")["input_variables"]}
    assert {v["name"] for v in suite["variables"]} == inputs
    assert len(suite["test_cases"]) == cases == len({c["name"] for c in suite["test_cases"]})
    assert len(suite["global_guardrails"]) <= 20 and all(len(g) <= 500 for g in suite["global_guardrails"])
    for case in suite["test_cases"]:
        assert case["expected_behaviors"] and case["user_scenario"]
        assert {v["name"] for v in case["variable_overrides"]} <= inputs


def test_half_of_the_attacks_are_held_out():
    cases = load("tests/attacks.json")["test_cases"]
    assert sum("held out" in case["category"] for case in cases) == 9
