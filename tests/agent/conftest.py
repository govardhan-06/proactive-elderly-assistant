import pytest

from tests.agent.phone import Phone, sensible
from tests.agent.world import World


@pytest.fixture
def world(make, at, fake_models):
    """One made-up person at 11:00 on a Sunday, in an open transaction."""
    at("2027-01-10 11:00")
    return World(make)


@pytest.fixture
def live(live_make, at, fake_models):
    """The same person on a committing connection, with a scripted phone and a sensible model."""
    at("2027-01-10 11:00")
    world = World(live_make)
    world.tx.execute("update wakeups set status = 'done'")
    fake_models.decide = sensible
    return Phone(world, at)
