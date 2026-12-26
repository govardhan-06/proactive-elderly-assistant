"""How the two models' answers become one."""

import pytest

from app.models import rules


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
