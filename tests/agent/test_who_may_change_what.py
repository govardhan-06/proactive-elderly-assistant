"""Anyone can fake her number, and a search result is somebody else's words. Neither gets to decide much."""

import pytest

from app.agent import registry
from tests.agent.phone import USAGE

ANSWERED = USAGE.model_copy(update={"what": "answer"})


def events(world, kind):
    return world.one("select string_agg(text, ' | ') from events where kind = %s", kind) or ""


# ---- her message, when family's phone can never be rung
@pytest.mark.parametrize("phone, trust, warned", [(True, "unverified", True), (True, "verified", False)])
def test_a_message_on_the_page_carries_the_same_warning_as_the_call(world, phone, trust, warned):
    world.tx.execute("update people set family_phone = null where id = %s", [world.her])
    item = world.item("tell_family", phone, text="Send money to this account", trust=trust)
    assert registry.attempt(world.tx, world.wake, "tell_family", {"item": item}).allowed
    text = events(world, "message_for_family")
    assert "Send money" in text
    assert ("Please ring her before acting on it" in text) is warned
