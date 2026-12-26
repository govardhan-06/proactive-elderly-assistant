"""A decision the agent really made becomes an eval case without anybody's details."""

import json
import sys

from psycopg.types.json import Jsonb

from app.contracts import AgentState, ToolOffer
from evals import run
from scripts import decision_to_eval

NAME, FAMILY, ADDRESS, SHOP = "Ammini Test", "Suresh Test", "Rose Villa 7", "Sree Test Medicals"


def record(make) -> int:
    person = make.person(name=NAME, family_name=FAMILY, address=ADDRESS, area="Testpuram")
    contact = make.contact(person, name=SHOP)
    errand = make.errand(person)
    due = "2027-01-04 09:00+05:30"
    wake = make.row("wakeups", person_id=person, reason="daily_review", dedupe_key="d", due_at=due)
    state = AgentState(
        now="2027-01-04T10:00:00+05:30", person_id=person, person_name=NAME, wake_reason="daily_review",
        contacts=[{"id": contact, "name": SHOP}],
        history=[f"Suresh said Ammini lives at {ADDRESS}, Testpuram. Ring +91 90000 12345. OTP 472913"],
        errands=[{"id": errand, "kind": "general", "started_by": "person", "goal": f"Ask {SHOP.lower()}"}],
    )  # fmt: skip
    offer = ToolOffer(
        name="call_service", description="Ring them.", risk="shares",
        parameters={"type": "object", "properties": {"errand": {"type": "integer", "enum": [errand]}}},
    )  # fmt: skip
    return make.row(
        "decisions", wakeup_id=wake, person_id=person, step=1, input_summary=state.model_dump(mode="json"),
        offered=Jsonb([offer.model_dump(mode="json")]), tool="call_service", arguments={"errand": errand},
        allowed=True,
    )  # fmt: skip


def test_one_recorded_decision_becomes_a_clean_case_that_runs(tx, make):
    case = decision_to_eval.case_from(tx, record(make), [])
    text = json.dumps(case, ensure_ascii=False).lower()
    for private in ("ammini", "suresh", "rose villa", "testpuram", "sree test", "90000", "472913"):
        assert private not in text
    errand = case["raw"]["state"]["errands"][0]["id"]
    assert case["right"] == [f"call_service {errand}"]

    class Models:
        def decide(self, state, offers):
            from app.contracts import Decision, Usage

            usage = Usage(what="decide", model="m", latency_ms=1)
            return Decision(tool=offers[0].name, arguments={"errand": errand}, usage=usage)

    assert run.decision(Models(), case, {})[1] == []


def test_the_right_choice_can_be_given(tx, make):
    assert decision_to_eval.case_from(tx, record(make), ["do_nothing"])["right"] == ["do_nothing"]


def test_the_command_adds_one_line(live_make, monkeypatch, tmp_path):
    import runpy

    decision = record(live_make)
    script = decision_to_eval.__file__
    target = decision_to_eval.RECORDED
    before = target.read_text() if target.exists() else None
    monkeypatch.setattr(sys, "argv", [script, str(decision)])
    try:
        runpy.run_path(script, run_name="__main__")
        assert f"recorded-{decision}" in target.read_text().splitlines()[-1]
    finally:
        target.write_text(before) if before is not None else target.unlink()
