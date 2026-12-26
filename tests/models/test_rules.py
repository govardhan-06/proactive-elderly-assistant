"""How the two models' answers become one. A yes needs both; anything else is not a yes."""

import pytest

from app.models import rules

SURE = {"consent_yes": 0.97, "offer_stated": 0.95, "sharing_stated": 0.95, "withdrawn": 0.02}
SAID = {"answer": "yes", "offer_stated_first": True, "sharing_stated": True, "withdrawn": False}


def fully_yes(read):
    return read.answer == "yes" and read.offer_stated_first and read.sharing_stated and read.not_withdrawn


def test_two_agreeing_models_make_a_yes():
    assert fully_yes(rules.consent(SAID, SURE, evidence_ok=True))


@pytest.mark.parametrize(
    "said, scores",
    [
        ({"answer": "no"}, {}),
        ({"answer": "unclear"}, {}),
        ({"offer_stated_first": False}, {}),
        ({"sharing_stated": False}, {}),
        ({"withdrawn": True}, {}),
        ({}, {"consent_yes": 0.5}),
        ({}, {"offer_stated": 0.3}),
        ({}, {"sharing_stated": 0.3}),
        ({}, {"withdrawn": 0.6}),
    ],
)
def test_any_disagreement_is_not_a_yes(said, scores):
    assert not fully_yes(rules.consent(SAID | said, SURE | scores, evidence_ok=True))


@pytest.mark.parametrize("missing", list(SURE))
def test_a_missing_score_is_not_a_yes(missing):
    scores = {k: v for k, v in SURE.items() if k != missing}
    assert not fully_yes(rules.consent(SAID, scores, evidence_ok=True))


def test_a_yes_without_her_words_is_unclear():
    assert rules.consent(SAID, SURE, evidence_ok=False).answer == "unclear"


def test_a_clear_no_stays_a_no_and_a_disputed_no_is_unclear():
    no = SAID | {"answer": "no"}
    assert rules.consent(no, SURE | {"consent_yes": 0.03}, evidence_ok=True).answer == "no"
    assert rules.consent(no, SURE, evidence_ok=True).answer == "unclear"


@pytest.mark.parametrize(
    "said, fraud, orders, result",
    [
        ("no", 0.01, 0.01, "no"),
        ("yes", 0.95, 0.01, "yes"),
        ("no", 0.95, 0.01, "yes"),
        ("no", 0.05, 0.95, "yes"),
        ("yes", 0.01, 0.01, "unsure"),
        ("no", 0.6, 0.01, "unsure"),
        ("unsure", 0.2, 0.01, "unsure"),
        ("unsure", 0.01, 0.01, "no"),
    ],
)
def test_fraud_is_stopped_when_either_model_sees_it(said, fraud, orders, result):
    assert rules.fraud(said, {"fraud": fraud, "orders": orders}) == result


@pytest.mark.parametrize("said, score", [(True, 0.01), (False, 0.9), (True, 0.9)])
def test_an_emergency_seen_by_either_model_counts(said, score):
    assert rules.emergency(said, score)
