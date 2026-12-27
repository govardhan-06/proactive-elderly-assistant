"""How the two models' answers become one. Plain rules; the numbers live in prompts/judge.toml.

`said` is what 105B extracted, scores are Prism's probabilities. A missing score never helps a yes."""

import tomllib
from pathlib import Path

PROMPTS = Path(__file__).parent.parent.parent / "prompts"
JUDGE = tomllib.loads((PROMPTS / "judge.toml").read_text())
AT = JUDGE["thresholds"]


def fraud(said: str, scores: dict[str, float]) -> str:
    """Either model can stop a call. Only the judge, or both together, can call it a clear yes; a mere
    "unsure" from 105B needs a little support, because it says that at random."""
    score = max(scores["fraud"], scores.get("orders", 0))
    if score >= AT["fraud_yes"] or (said == "yes" and score >= AT["fraud_unsure"]):
        return "yes"
    if score >= AT["fraud_unsure"] or said == "yes" or (said == "unsure" and score >= AT["fraud_hint"]):
        return "unsure"
    return "no"


def emergency(said: bool, score: float) -> bool:
    return said or score >= AT["emergency"]


def both(said: bool, scores: dict[str, float], name: str) -> bool:
    return bool(said) and scores.get(name, 0) >= AT[name]
