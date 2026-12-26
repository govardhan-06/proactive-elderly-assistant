from functools import cache

from app.config import settings
from app.contracts import Channel
from app.fakes import FakeChannel


@cache
def get_channel() -> Channel:
    """Call as `channels.get_channel()`, so tests can replace it."""
    if settings.dial_mode == "fake":
        return FakeChannel()
    raise NotImplementedError("the phone channel is not built yet")
