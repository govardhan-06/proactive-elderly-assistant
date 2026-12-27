"""Tools for later: schedules, and a line on the family's page."""

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from app import actions
from app.agent.tools import calls
from app.agent.tools.base import Choice, Rule, Tool, number_of
from app.db import Tx
from app.state import State

FURTHEST = {"errand": timedelta(days=60), "memory": timedelta(days=366)}
REASONS = {
    "needs_decision": "needs a decision from you",
    "cannot_reach": "somebody cannot be reached",
    "looks_wrong": "something does not look right",
    "needs_help": "needs your help",
}
AT = {
    "type": "string",
    "description": "Date and time in the person's timezone, like 2027-01-31T10:00:00+05:30",
}


# ---- schedule, cancel_schedule ----------------------------------------------------------
def _schedule_rule(state: State) -> Rule:
    rule = Rule()
    now = {c.helps[0] for tool in calls.TOOLS[:3] for c in tool.rule(state).choices}
    due = state.wake_reason in ("scheduled", "reminder_due", "daily_review")
    for errand in state.errands:
        thing = f"errand:{errand.id}"
        if errand.pending or errand.schedules_left <= 0 or calls.next_call(errand) is None:
            continue
        never_asked = not errand.confirmed and "ask_elder" not in errand.tries
        if due and thing in now and (errand.id == state.woken_errand_id or never_asked):
            continue  # its time has come: act, do not put it off again
        rule.choices.append(Choice({"what": thing}))
    if state.wake_reason != "daily_review":
        for memory in state.memory:  # a date that is set and not raised yet is a plan already
            settled = memory["due_on"] is None or (memory["raised"] and not memory["in_progress"])
            if memory["kind"] == "supply" and settled:
                rule.choices.append(Choice({"what": f"memory:{memory['id']}"}))
    return rule


def _check_time(state: State, arguments: dict[str, Any]) -> str | None:
    try:
        at = _when(state, arguments)
    except ValueError:
        return "`at` is not a date and time"
    if at <= state.now:
        return "that time has passed"
    if at > state.now + FURTHEST[arguments["what"].split(":")[0]]:
        return "that is too far away"
    return None


def _when(state: State, arguments: dict[str, Any]) -> datetime:
    at = datetime.fromisoformat(arguments["at"])
    return at if at.tzinfo else at.replace(tzinfo=state.now.tzinfo)


def _schedule(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    at, id_ = _when(state, arguments), number_of(arguments["what"])
    if arguments["what"].startswith("memory"):
        day = at.astimezone(state.now.tzinfo).date()
        tx.execute("update memory set due_on = %s where id = %s", [day, id_])
        return
    tx.execute(
        "insert into wakeups (person_id, errand_id, reason, dedupe_key, due_at)"
        " values (%s, %s, 'scheduled', %s, %s)",
        [state.person_id, id_, f"scheduled:{uuid4()}", at],
    )
    tx.execute("update errands set schedules_used = schedules_used + 1 where id = %s", [id_])


def _cancel_rule(state: State) -> Rule:
    if any(step.startswith("schedule ") and step.endswith(": done") for step in state.steps):
        return Rule()  # or it plans and cancels in turn until its steps run out
    return Rule([Choice({"wakeup": wakeup["id"]}) for wakeup in state.schedules])


def _cancel_schedule(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    tx.execute("update wakeups set status = 'cancelled' where id = %s", [arguments["wakeup"]])


# ---- notify_family ----------------------------------------------------------------------
def _notify_rule(state: State) -> Rule:
    retrying = {wait.thing for tool in calls.TOOLS[:3] for wait in tool.rule(state).waits}
    things = [f"errand:{e.id}" for e in state.errands if not e.outcome and not e.pending]
    things += [f"item:{item_id}" for item_id, _ in state.items if item_id not in state.waiting_items]
    return Rule(
        [
            Choice({"what": thing, "reason": reason})
            for thing in things
            if thing not in state.notified and thing not in retrying
            for reason in REASONS
        ]
    )


def _notify(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    kind, id_ = arguments["what"].split(":")
    about = state.errand(int(id_)).goal if kind == "errand" else state.item(int(id_)).text
    actions.record_event(
        tx,
        state.person_id,
        "notify_family",
        f"{about}: {REASONS[arguments['reason']]}",
        level="amber",
        errand_id=int(id_) if kind == "errand" else None,
        evidence=arguments,
    )


TOOLS = [
    Tool(
        name="schedule",
        description="Wake up again for an errand at a better time, or set when a supply runs out.",
        risk="free",
        rule=_schedule_rule,
        extras=lambda state: {"at": AT},
        check=_check_time,
        run=_schedule,
        progress=False,
    ),
    Tool(
        name="cancel_schedule",
        description="Cancel a wake-up you scheduled. To move one, cancel it and schedule again.",
        risk="free",
        rule=_cancel_rule,
        run=_cancel_schedule,
        progress=False,
    ),
    Tool(
        name="notify_family",
        description="Put a line on the family's page. It rings nobody and does not settle the matter.",
        risk="shares",
        rule=_notify_rule,
        run=_notify,
        progress=False,
    ),
]
