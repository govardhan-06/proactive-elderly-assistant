from functools import cache

from app.channels.sarvam import SarvamChannel
from app.config import settings
from app.contracts import Channel
from app.fakes import FakeChannel


@cache
def get_channel() -> Channel:
    """Call as `channels.get_channel()`, so tests can replace it."""
    return FakeChannel() if settings.dial_mode == "fake" else SarvamChannel()
