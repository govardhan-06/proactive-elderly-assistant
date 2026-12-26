"""The gate. allowed_tools builds what the model may choose from; attempt checks the choice again on
fresh facts, under the person's lock, before anything is written. Works without LangGraph or a model."""

from typing import Any, NamedTuple

from psycopg.errors import UniqueViolation

from app.agent.tools import calls, errands, items, plans
from app.agent.tools.base import Choice, Rule, Tool, Wait
from app.contracts import ToolOffer
from app.db import Tx, lock_person
from app.state import State, load_state

QUIET = Tool(
    name="do_nothing",
    description="Stop here, because nothing useful is left to do now.",
    risk="free",
    rule=lambda state: Rule([Choice({})]),
    extras=lambda state: {"reason": {"type": "string", "maxLength": 300}},
    run=lambda tx, state, arguments, prepared: None,
    progress=False,
)
TOOLS = {tool.name: tool for tool in [*errands.TOOLS, *calls.TOOLS, *items.TOOLS, *plans.TOOLS, QUIET]}
NOT_NOW = "not now: "
JSON_TYPES = {"string": str, "integer": int}


class Rules(NamedTuple):
    """Everything that is allowed for one state."""

    by_tool: dict[str, Rule]
    loose: list[str]  # open, with nothing coming and nothing to wait for
    movable: list[str]  # of those, the ones some tool would move forward now
    waits: list[Wait]  # open, with nothing coming, and right at another time


class Result(NamedTuple):
    allowed: bool
    reason: str | None = None


def rules(state: State) -> Rules:
    by_tool = {name: tool.rule(state) for name, tool in TOOLS.items()}
    helped = {
        thing
        for name, rule in by_tool.items()
        if TOOLS[name].progress
        for choice in rule.choices
        for thing in choice.helps
    }
    still = _nothing_coming(state)
    waits = [wait for rule in by_tool.values() for wait in rule.waits if wait.thing in still]
    waiting = {wait.thing for wait in waits}
    loose = [thing for thing in still if thing not in waiting]
    movable = [thing for thing in loose if thing in helped]
    if movable:
        by_tool["do_nothing"] = Rule()
    return Rules(by_tool, loose, movable, waits)


def _nothing_coming(state: State) -> list[str]:
    things = [f"errand:{errand.id}" for errand in state.errands if not errand.pending]
    things += [
        f"item:{item_id}"
        for item_id, _ in state.items
        if item_id not in state.waiting_items and not state.item_facts[item_id].talking
    ]
    things += [f"item:{answer.id}" for answer in state.untold if answer.kind == "item" and not answer.talking]
    return things + ([f"reminder:{state.due_reminder_id}"] if state.due_reminder_id else [])


def allowed_tools(state: State) -> list[ToolOffer]:
    """Only what is allowed right now, with only real ids to choose from."""
    offers = []
    for name, rule in rules(state).by_tool.items():
        if not rule.choices:
            continue
        tool = TOOLS[name]
        properties: dict[str, Any] = {}
        for choice in rule.choices:
            for key, value in choice.arguments.items():
                kind = "integer" if isinstance(value, int) else "string"
                values = properties.setdefault(key, {"type": kind, "enum": []})["enum"]
                if value not in values:
                    values.append(value)
        required = list(properties)
        for key, schema in tool.extras(state).items():
            properties[key] = {k: v for k, v in schema.items() if k != "optional"}
            if not schema.get("optional"):
                required.append(key)
        offers.append(
            ToolOffer(
                name=name,
                description=tool.description,
                risk=tool.risk,
                parameters={
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            )
        )
    return offers


def refusal(state: State, name: str, arguments: dict[str, Any]) -> str | None:
    """Why this may not be done in this state, or None."""
    tool, rule = TOOLS.get(name), rules(state).by_tool.get(name)
    if tool is None:
        return "there is no such tool"
    if not rule.choices:
        return "this tool is not allowed now"
    extras = tool.extras(state)
    chosen = {key: value for key, value in arguments.items() if key not in extras}
    if chosen not in [choice.arguments for choice in rule.choices]:
        return "these arguments are not allowed now"
    for key, schema in extras.items():
        if key not in arguments:
            if schema.get("optional"):
                continue
            return f"`{key}` is missing"
        value = arguments[key]
        if (
            not isinstance(value, JSON_TYPES[schema["type"]])
            or value not in schema.get("enum", [value])
            or (isinstance(value, str) and len(value) > schema.get("maxLength", 100))
        ):
            return f"`{key}` is not allowed"
    return tool.check(state, arguments)


def attempt(tx: Tx, wakeup_id: int, name: str, arguments: dict[str, Any], prepared: Any = None) -> Result:
    """Reloads the facts under the lock, checks again, and only then writes."""
    person = tx.execute("select person_id from wakeups where id = %s", [wakeup_id]).fetchone()
    lock_person(tx, person["person_id"])
    state = load_state(tx, wakeup_id)
    if reason := refusal(state, name, arguments):
        return Result(False, reason)
    try:
        with tx.transaction():
            TOOLS[name].run(tx, state, arguments, prepared)
    except UniqueViolation as error:
        if error.diag.constraint_name != "conversations_one_active_out":
            raise
        return Result(False, NOT_NOW + "somebody else's call to that number was a moment earlier")
    return Result(True)
