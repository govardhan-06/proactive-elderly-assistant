"""What a call may say, built from facts by code. Not built yet."""

from app.contracts import Outgoing
from app.db import Tx


def build(tx: Tx, conversation_id: int) -> Outgoing:
    raise NotImplementedError
