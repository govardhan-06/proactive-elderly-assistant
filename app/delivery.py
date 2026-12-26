"""Places calls and takes in what comes back. Not built yet."""


def deliver(conversation_id: int) -> None:
    raise NotImplementedError


def process_inbox(inbox_id: int) -> None:
    raise NotImplementedError


def look_up(conversation_id: int) -> None:
    raise NotImplementedError


def poll_inbound() -> None:
    """Runs every 3 minutes; does nothing until it is built."""
