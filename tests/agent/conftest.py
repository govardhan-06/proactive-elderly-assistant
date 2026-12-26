import pytest

from tests.agent.world import World


@pytest.fixture
def world(make, at, fake_models):
    """One made-up person at 11:00 on a Sunday, in an open transaction."""
    at("2027-01-10 11:00")
    return World(make)
