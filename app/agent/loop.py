"""One wake of the agent: look at the facts, let the model choose one allowed tool, do it, look again.

LangGraph holds only this loop. Every step is saved in Postgres, so a wake that dies can start again.
"""

import logging
from datetime import timedelta
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from app import actions, clock, db, models
from app.agent import registry, tidy
from app.agent.tools.base import record_usage
from app.contracts import Decision, ModelUnavailable, ToolOffer
from app.db import Tx
from app.state import State, load_state, save_items

MAX_STEPS = 6
MAX_REFUSALS = 3  # in a row
MAX_ATTEMPTS = 3
CLAIM = timedelta(minutes=30)  # longer than the slowest AI replies with every retry
log = logging.getLogger(__name__)


class Lost(Exception):
    """Another worker took this wake-up over."""


class Wake(TypedDict, total=False):
    wakeup_id: int
    attempt: int
    state: State
    offers: list[ToolOffer]
    decision: Decision | None
    over: bool


def run_wakeup(wakeup_id: int) -> list[int]:
    """Returns the calls it queued, for whoever wants to place them before the next scan does."""
    attempt = _claim(wakeup_id)
    if attempt is None:
        return []
    if attempt > MAX_ATTEMPTS:  # the workers that had it died without a word
        _failed(wakeup_id, attempt)
        return []
    try:
        _understand(wakeup_id)
        GRAPH.invoke({"wakeup_id": wakeup_id, "attempt": attempt}, {"recursion_limit": 50})
    except Lost:
        return []
    except Exception:
        _failed(wakeup_id, attempt)
        raise
    with db.transaction() as tx:
        return [
            row["id"]
            for row in tx.execute(
                "select c.id from conversations c join wakeups w on w.person_id = c.person_id"
                " where w.id = %s and c.state = 'queued' order by c.id",
                [wakeup_id],
            )
        ]


def _claim(wakeup_id: int) -> int | None:
    """The attempt number, or None when it is not due, is taken, or she has another wake running."""
    now = clock.now()
    try:
        with db.transaction() as tx:
            row = tx.execute(
                "update wakeups set status = 'running', attempts = attempts + 1, claimed_until = %s"
                " where id = %s and due_at <= %s"
                " and (status = 'pending' or (status = 'running' and claimed_until < %s))"
                " returning attempts",
                [now + CLAIM, wakeup_id, now, now],
            ).fetchone()
    except UniqueViolation:
        return None
    return row and row["attempts"]


def _keep(tx: Tx, wake: Wake) -> int:
    """Locks the person and makes sure this wake is still ours. Returns her id."""
    person = tx.execute("select person_id from wakeups where id = %s", [wake["wakeup_id"]]).fetchone()
    db.lock_person(tx, person["person_id"])
    if not tx.execute(
        "update wakeups set claimed_until = %s where id = %s and status = 'running' and attempts = %s"
        " returning id",
        [clock.now() + CLAIM, wake["wakeup_id"], wake["attempt"]],
    ).fetchone():
        raise Lost
    return person["person_id"]


def _understand(wakeup_id: int) -> None:
    """Splits what was typed on the page into items. Phone requests arrive already split."""
    with db.transaction() as tx:
        requests = tx.execute(
            "select r.id, r.person_id, r.text from requests r join wakeups w on w.person_id = r.person_id"
            " where w.id = %s and r.understood_at is null and r.channel = 'web' order by r.id",
            [wakeup_id],
        ).fetchall()
    for request in requests:
        with db.transaction() as tx:
            state = load_state(tx, wakeup_id)
        try:
            items, used = models.get_models().understand(request["text"], state)
        except ModelUnavailable:
            items, used = [], []
        with db.transaction() as tx:
            db.lock_person(tx, request["person_id"])
            for usage in used:
                record_usage(tx, request["person_id"], usage)
            if not save_items(tx, request["id"], items):
                text = f"We could not work out this request: {request['text']}"
                actions.record_event(tx, request["person_id"], "needs_family", text, level="amber")


def _look(wake: Wake) -> Wake:
    with db.transaction() as tx:
        person_id = _keep(tx, wake)
        state, allowed = tidy.tidy(tx, wake["wakeup_id"])
        offers = registry.allowed_tools(state)
        steps = _steps(tx, wake["wakeup_id"])
        counted = [step for step in steps if not (step["gate_reason"] or "").startswith(registry.NOT_NOW)]
        refusals = counted[-MAX_REFUSALS:]
        if len(refusals) == MAX_REFUSALS and not any(step["allowed"] for step in refusals):
            tidy.give_up(tx, wake["wakeup_id"])
            return _finish(tx, wake)
        quiet = steps and steps[-1]["tool"] == "do_nothing" and steps[-1]["allowed"]
        if state.wake_reason == "deferred":  # it woke only to go on; still blocked, it has nothing to choose
            quiet = quiet or not any(registry.TOOLS[offer.name].progress for offer in offers)
        if quiet or len(steps) >= MAX_STEPS or [offer.name for offer in offers] == ["do_nothing"]:
            if allowed.movable:
                actions.defer(tx, person_id, state.now + timedelta(minutes=1))  # out of steps, not of work
            return _finish(tx, wake)
    return {"state": state, "offers": offers}


def _decide(wake: Wake) -> Wake:
    try:
        return {"decision": models.get_models().decide(wake["state"], wake["offers"])}
    except ModelUnavailable:
        return _stop(wake)


def _act(wake: Wake) -> Wake:
    state, decision = wake["state"], wake["decision"]
    prepared, reason = None, registry.refusal(state, decision.tool, decision.arguments)
    if reason is None:
        try:
            prepared = registry.TOOLS[decision.tool].prepare(state, decision.arguments)
        except ModelUnavailable:
            return _stop(wake)
    with db.transaction() as tx:
        _keep(tx, wake)
        errand_id = _errand_of(state, decision)
        result = registry.Result(False, reason)
        if reason is None:
            result = registry.attempt(tx, wake["wakeup_id"], decision.tool, decision.arguments, prepared)
        tx.execute(
            "insert into decisions (wakeup_id, person_id, errand_id, step, input_summary, offered, tool,"
            " arguments, allowed, gate_reason, usage_id) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                wake["wakeup_id"],
                state.person_id,
                errand_id,
                len(_steps(tx, wake["wakeup_id"])) + 1,
                Jsonb(state.model_dump(mode="json")),
                Jsonb([offer.model_dump(mode="json") for offer in wake["offers"]]),
                decision.tool,
                Jsonb(decision.arguments),
                result.allowed,
                result.reason,
                record_usage(tx, state.person_id, decision.usage, errand_id),
            ],
        )
    return {"decision": None}


def _stop(wake: Wake) -> Wake:
    with db.transaction() as tx:
        _keep(tx, wake)
        tidy.give_up(tx, wake["wakeup_id"])
        return _finish(tx, wake)


def _finish(tx: Tx, wake: Wake) -> Wake:
    tx.execute("update wakeups set status = 'done', claimed_until = null where id = %s", [wake["wakeup_id"]])
    return {"over": True}


def _failed(wakeup_id: int, attempt: int) -> None:
    """A bug or a lost database, not a wrong choice. Try again soon, then leave it to the family."""
    log.error("wake-up %s failed, attempt %s", wakeup_id, attempt)
    last = attempt >= MAX_ATTEMPTS
    with db.transaction() as tx:
        row = tx.execute(
            "update wakeups set status = %s, claimed_until = null, due_at = %s"
            " where id = %s and status = 'running' and attempts = %s returning person_id",
            [
                "failed" if last else "pending",
                clock.now() + timedelta(minutes=1),
                wakeup_id,
                attempt,
            ],
        ).fetchone()
        if row and last:
            text = "The assistant could not go on with its work. Please check what is still open."
            actions.record_event(tx, row["person_id"], "needs_family", text, level="amber")


def _steps(tx: Tx, wakeup_id: int) -> list[dict[str, Any]]:
    return tx.execute(
        "select tool, allowed, gate_reason from decisions where wakeup_id = %s order by step", [wakeup_id]
    ).fetchall()


def _errand_of(state: State, decision: Decision) -> int | None:
    """For the history: which errand a choice was about, if it was one of hers."""
    arguments = decision.arguments
    wanted = {str(arguments.get("errand")), str(arguments.get("what")).removeprefix("errand:")}
    offer = arguments.get("offer")
    return next((e.id for e in state.errands if str(e.id) in wanted or (offer and e.offer_id == offer)), None)


def _next(step: str):
    return lambda wake: END if wake.get("over") else step


_graph = StateGraph(Wake)
_graph.add_node("look", _look)
_graph.add_node("decide", _decide)
_graph.add_node("act", _act)
_graph.add_edge(START, "look")
_graph.add_conditional_edges("look", _next("decide"))
_graph.add_conditional_edges("decide", _next("act"))
_graph.add_conditional_edges("act", _next("look"))
GRAPH = _graph.compile()
