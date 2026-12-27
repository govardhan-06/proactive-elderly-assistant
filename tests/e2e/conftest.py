"""Whole errands through the real webhooks, queue tasks and rules, on the pretend phone of scripts/demo.py.

The models are fake: every call gets the reading that the test writes for it, and `sensible` takes the first
useful tool it is offered. So these tests prove the rules and the plumbing, not how well a model reads."""

import pytest

from app.contracts import Item
from scripts.demo import NOTHING, US, World
from tests.agent.phone import USAGE, sensible
from tests.results.conftest import reading

WORDS = [(US, "നമസ്കാരം", "Hello"), NOTHING]


class Story(World):
    def __init__(self, models):
        super().__init__("2027-01-04 10:00")
        self.models = models
        models.decide = self._decide

    def _decide(self, state, offers):
        decision = sensible(state, offers)
        if "memory:" in str(decision.arguments.get("what")):  # the only supply here is a medicine
            decision.arguments["kind"] = "refill"
        return decision

    def answers_with(self, about: str, **said) -> None:
        """The next call of that kind is picked up, and this is what a model would read in it."""
        self.expect((about, lambda variables: WORDS))
        self.models.script("read", reading(**said))

    def misses(self, about: str) -> None:
        self.expect((about, None))

    def asks(self, *items: Item, **said) -> None:
        """She rings us and asks for these. Call it before answers_with: readings are used in order."""
        self.models.script("read", reading(items=list(items), **said))
        self.rings_us(lambda variables: WORDS)

    def brief(self, purpose: str) -> str:
        """What the voice agent was last given to say on such a call."""
        return [out.variables["brief"] for out in self.calls if out.variables["purpose"] == purpose][-1]

    def settle(self, **how_long) -> None:
        self.run(**how_long or {"hours": 8})
        assert self.surprises == [] and self.answers == []


@pytest.fixture
def story(live_make, fake_models):
    world = Story(fake_models)
    with world.running():
        yield world


@pytest.fixture
def usage():
    return USAGE
