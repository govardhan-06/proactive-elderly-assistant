"""Turns a finished call into facts. Not built yet."""

from app.contracts import ConversationResult


def handle_result(conversation_id: int, result: ConversationResult) -> None:
    raise NotImplementedError


def handle_alert(inbox_id: int) -> None:
    raise NotImplementedError
