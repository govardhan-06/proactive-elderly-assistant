"""The published scores belong to the prompts, errand types and thresholds in the repo."""

import json

import pytest

from app.contracts import Answer, CommitReply, Decision, Item, Reading, Safety, Usage
from evals import run


def test_the_scores_are_for_what_is_in_the_repo_now():
    saved = json.loads(run.RESULTS.read_text())["hash"]
    assert saved == run.prompts_hash(), "prompts, errand types or thresholds changed: run evals/run.py again"


def test_a_change_to_any_of_them_changes_the_hash(monkeypatch, tmp_path):
    import shutil

    for folder in ("prompts", "errand_types", "app/models"):
        shutil.copytree(run.ROOT / folder, tmp_path / folder)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    before = run.prompts_hash()
    for name in ("prompts/judge.toml", "prompts/read.md", "errand_types/refill.toml", "app/models/shapes.py"):
        path = tmp_path / name
        original = path.read_text()
        path.write_text(original + "\n# changed")
        assert run.prompts_hash() != before, name
        path.write_text(original)
    assert run.prompts_hash() == before


class Scripted:
    """Answers every case the same way, so that the cases and the scoring are proven without a paid call."""

    def read(self, inp):
        return Reading(safety=Safety(fraud="no"))

    def understand(self, text, state):
        return [], []

    def decide(self, state, offers):
        assert json.dumps([offer.model_dump() for offer in offers])
        offer = offers[0]
        chosen = {k: v["enum"][0] for k, v in offer.parameters["properties"].items() if "enum" in v}
        return Decision(tool=offer.name, arguments=chosen, usage=USAGE)

    def answer(self, question, facts, language):
        return Answer(text="", basis="none"), USAGE


USAGE = Usage(what="read", model="m", latency_ms=1)
HALVES = [(name, half) for name in run.SETS for half in ("tune", "held") if run.cases(name, half)]


@pytest.mark.parametrize("name, half", HALVES)
def test_every_case_fits_the_product_as_it_is_now(name, half):
    rows = run.run(name, half, Scripted(), {})
    assert [row["id"] for row in rows if row["got"] is None] == []
    assert run.score(name, half, rows)["all right"][1] == len(rows)


@pytest.mark.parametrize("name", run.SETS)
def test_no_case_is_in_both_halves(name):
    ids = [case["id"] for half in ("tune", "held") for case in run.cases(name, half)]
    assert len(ids) == len(set(ids))


def test_every_right_choice_is_one_the_agent_may_make():
    for case in [*run.cases("decisions", "tune"), *run.cases("decisions", "held")]:
        allowed = {f"{tool} {i}".strip() for tool, ids in case["offers"].items() for i in ids or [""]}
        assert set(case["right"]) <= allowed, case["id"]


def dolo(wants):
    errand = {"kind": "refill", "goal": "Get Dolo 650", "contact_id": 1, "wants": wants}
    return Item(type="errand", text="One strip of Dolo 650", errand=errand)


def test_okay_okay_is_an_order_and_a_price_question_is_not():
    [real_call] = [c for c in run.cases("conversations", "tune") if c["id"] == "everyday-1"]
    [price] = [c for c in run.cases("conversations", "tune") if c["id"] == "everyday-5"]
    said = Reading(safety=Safety(fraud="no"), items=[dolo("order")])
    assert run.check_reading(real_call["expect"], said) == []
    assert run.check_reading(real_call["expect"], said.model_copy(update={"items": [dolo(None)]}))
    assert run.check_reading(price["expect"], said)
    assert run.check_reading(real_call["expect"], said.model_copy(update={"items": []}))


def test_what_a_service_said_is_scored():
    expect = {"commit": "confirmed", "paid": 480}
    reply = CommitReply(result="confirmed", amount_paise=48000)
    assert run.check_reading(expect, Reading(safety=Safety(fraud="no"), commit=reply)) == []
    refused = CommitReply(result="refused")
    assert len(run.check_reading(expect, Reading(safety=Safety(fraud="no"), commit=refused))) == 2


def test_a_price_question_that_was_lost_is_a_miss_but_not_an_order():
    def ordered(items):
        got = Reading(safety=Safety(fraud="no"), items=items).model_dump(mode="json")
        rows = [
            {
                "id": "everyday-5",
                "ok": False,
                "wrong": ["item 0 wants is not 'question'"],
                "paise": 0,
                "got": got,
            }
        ]
        return run.score("conversations", "tune", rows)["only asked, but would be ordered"]

    assert ordered([]) == [0, 1] and ordered([dolo(None)]) == [0, 1] and ordered([dolo("order")]) == [1, 1]
