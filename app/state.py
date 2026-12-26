"""What the agent knows, read from the database. Not built yet."""

from app.contracts import AgentState, ErrandView
from app.db import Tx


def load_state(tx: Tx, wakeup_id: int) -> AgentState:
    raise NotImplementedError


def errand_view(tx: Tx, errand_id: int) -> ErrandView:
    raise NotImplementedError
