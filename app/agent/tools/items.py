"""Things she asked for that need no errand: answers, reminders and memory."""

import re
from typing import Any

from psycopg.types.json import Jsonb

from app import actions, models
from app.agent.tools.base import Choice, Rule, Tool, close_item, record_usage
from app.agent.wording import phone_numbers
from app.contracts import Answer, Item, Usage
from app.db import Tx
from app.state import State

NOT_SURE = "I could not find that out for certain. Please ask your family."
FROM_SEARCH = "From a web search, not checked: "


def _open(state: State, *types: str) -> list[tuple[int, Item]]:
    return [(i, item) for i, item in state.items if item.type in types and i not in state.waiting_items]


def _rule(item_ids: list[int]) -> Rule:
    return Rule([Choice({"item": item_id}, (f"item:{item_id}",)) for item_id in item_ids])


# ---- answer -----------------------------------------------------------------------------
def _answer_rule(state: State) -> Rule:
    return _rule([item_id for item_id, _ in _open(state, "question", "unsupported")])


def facts(state: State) -> list[str]:
    """Only what is stored about her, one fact a line."""
    lines = [f"Today is {state.now:%A %d %B %Y, %H:%M (%I:%M %p)}"]
    lines += [
        f"{m['key']}: {m['value']}" + (f", runs out about {m['due_on']}" if m["due_on"] else "")
        for m in state.memory
    ]
    lines += [f"reminder: {r['text']}, {r['repeat']}, next at {r['next_at']}" for r in state.reminders]
    lines += [f"open errand: {e.goal}, {e.last_result or 'just started'}" for e in state.errands]
    lines += [f"contact: {contact['name']}" for contact in state.contacts]
    return lines + [f"earlier: {line}" for line in state.history]


def _ask_model(state: State, arguments: dict[str, Any]) -> tuple[Answer, Usage]:
    item_id = arguments["item"]
    stored, found = facts(state), state.item_facts[item_id].found or []
    known = stored + [f"from a web search, not checked: {text}" for text in found]
    answer, usage = models.get_models().answer(state.item(item_id).text, known, state.language)
    text = answer.text
    if found:  # a number to ring must never come from a stranger's page
        hers = [_digits(number) for number in phone_numbers(" ".join(stored))]
        for number in phone_numbers(text):
            if _digits(number) not in hers:
                text = text.replace(number, "a number I have not checked")
    if answer.basis == "facts" and _numbers(text) - _numbers(" ".join(known)):
        return Answer(text=NOT_SURE, basis="none"), usage
    if found and answer.basis != "none":  # nobody can tell which part came from where
        text = FROM_SEARCH + text
    return answer.model_copy(update={"text": text}), usage


def _digits(number: str) -> str:
    return re.sub(r"\D", "", number)[-10:]


def _numbers(text: str) -> set[int]:
    return {int(number) for number in re.findall(r"\d+", re.sub(r"(?<=\d),(?=\d)", "", text))}


def _answer(tx: Tx, state: State, arguments: dict[str, Any], prepared: tuple[Answer, Usage]) -> None:
    item_id, (answer, usage) = arguments["item"], prepared
    text = answer.text
    if answer.basis == "general" and not text.startswith(FROM_SEARCH):
        text = f"This is general knowledge: {text}"
    if answer.offer_to_ask:
        text += " This can change. Shall I ring and ask?"
    record_usage(tx, state.person_id, usage)
    saved = Jsonb({"answer": answer.model_dump() | {"text": text}})
    tx.execute("update items set data = data || %s where id = %s", [saved, item_id])
    question = state.item(item_id).text
    actions.record_event(tx, state.person_id, "answer", f"Asked: {question} Answer: {text}")
    if state.item_facts[item_id].channel == "web":
        close_item(tx, item_id)  # they read it on the page; on the phone it waits for the next call


# ---- set_reminder, remember, forget -----------------------------------------------------
def _reminder_rule(state: State) -> Rule:
    return _rule([i for i, item in _open(state, "reminder") if item.reminder.at > state.now])


def _set_reminder(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    item_id = arguments["item"]
    reminder = state.item(item_id).reminder
    asked = state.item_facts[item_id]
    reminder_id = actions.add_reminder(tx, state.person_id, reminder, created_by=asked.from_role)
    tx.execute("update reminders set asked_in = %s where id = %s", [asked.conversation_id, reminder_id])
    actions.record_event(tx, state.person_id, "reminder", f"Reminder set: {reminder.text}")
    close_item(tx, item_id)


def _remember_rule(state: State) -> Rule:
    return _rule([item_id for item_id, _ in _open(state, "remember")])


def _remember_extras(state: State) -> dict[str, dict[str, Any]]:
    if not state.contacts:
        return {}
    ids = [contact["id"] for contact in state.contacts]
    text = "The contact this is about, such as where they buy it"
    return {"contact": {"type": "integer", "enum": ids, "description": text, "optional": True}}


def _remember(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    item_id = arguments["item"]
    memory, asked = state.item(item_id).memory, state.item_facts[item_id]
    actions.add_memory(
        tx,
        state.person_id,
        memory,
        source="family" if asked.channel == "web" else "conversation",
        contact_id=arguments.get("contact"),
        source_conversation_id=asked.conversation_id,
    )
    actions.record_event(tx, state.person_id, "remembered", f"Remembered: {memory.key}: {memory.value}")
    close_item(tx, item_id)


def _forget_rule(state: State) -> Rule:
    memories, reminders = [m["id"] for m in state.memory], [r["id"] for r in state.reminders]
    items = _open(state, "forget")
    return _rule([i for i, item in items if item.memory_id in memories or item.reminder_id in reminders])


def _forget(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    item = state.item(arguments["item"])
    if item.memory_id:
        actions.forget_memory(tx, state.person_id, item.memory_id)
    if item.reminder_id:
        actions.cancel_reminder(tx, state.person_id, item.reminder_id)
    actions.record_event(tx, state.person_id, "forgotten", f"Forgotten: {item.text}")
    close_item(tx, arguments["item"])


TOOLS = [
    Tool(
        name="answer",
        description="Answer a question from what is stored about the person, or from harmless general"
        " knowledge.",
        risk="free",
        rule=_answer_rule,
        prepare=_ask_model,
        run=_answer,
    ),
    Tool(
        name="set_reminder",
        description="Set the reminder that was asked for.",
        risk="free",
        rule=_reminder_rule,
        run=_set_reminder,
    ),
    Tool(
        name="remember",
        description="Store the fact, supply or preference that was asked for.",
        risk="free",
        rule=_remember_rule,
        extras=_remember_extras,
        run=_remember,
    ),
    Tool(
        name="forget",
        description="Forget the stored fact or cancel the reminder that was asked for.",
        risk="free",
        rule=_forget_rule,
        run=_forget,
    ),
]
