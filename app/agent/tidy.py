"""What code does without asking the model: outcomes, closing, plain changes, and an exit for everything.

After tidy() nothing of hers is open without a next step: a tool the model may use now, a call or
wake-up that is coming, or a deferred wake-up for the first moment it can go on.
"""

from datetime import datetime, timedelta

from psycopg.types.json import Jsonb

from app import actions
from app.agent import outcomes
from app.agent.registry import Rules, rules
from app.agent.tools import calls, errands
from app.agent.tools.base import close_item, number_of
from app.contracts import ErrandDraft
from app.db import FOREVER, Tx
from app.state import State, load_state

RESULT_IS_THERE = ("done", "answered")
LONGEST_UNPROVEN_PAUSE = timedelta(hours=24)  # anyone can fake her number and silence her reminders
CANCELLED = "Cancelled."
MAYBE_PLACED = "This may already have been placed, so it could not be stopped. Please check with them."


def tidy(tx: Tx, wakeup_id: int) -> tuple[State, Rules]:
    """Call with the person locked."""
    while True:  # each round closes or settles something, so it ends
        state = load_state(tx, wakeup_id)
        if _settle(tx, state):
            continue
        allowed = rules(state)
        stuck = [thing for thing in allowed.loose if thing not in allowed.movable]
        if not stuck:
            break
        for thing in stuck:
            leave_to_family(tx, state, thing)
    for wait in allowed.waits:
        if wait.until:
            actions.defer(tx, state.person_id, wait.until)
    return state, allowed


def give_up(tx: Tx, wakeup_id: int) -> None:
    """The model is down or keeps asking for what is not allowed. The family is told, and so is she."""
    state, allowed = tidy(tx, wakeup_id)
    results = [f"{answer.kind}:{answer.id}" for answer in state.untold]
    for thing in allowed.movable:
        if thing not in results:
            leave_to_family(tx, state, thing)
    state, _ = tidy(tx, wakeup_id)
    tell = next(tool for tool in calls.TOOLS if tool.name == "tell_elder")
    if tell.rule(state).choices:
        tell.run(tx, state, {}, None)


def leave_to_family(tx: Tx, state: State, thing: str) -> None:
    id_ = number_of(thing)
    if thing.startswith("errand"):
        errand = state.errand(id_)
        if errand.outcome is None:
            return outcomes.save(tx, state.person_id, errand, "needs_family")
        result = errand.outcome.replace("_", " ")
        text = f"We could not tell {state.person_name} about: {errand.goal}. Result: {result}"
        actions.record_event(tx, state.person_id, "not_told", text, level="amber", errand_id=id_)
        return outcomes.close(tx, id_)
    if thing.startswith("reminder"):
        errands.end_reminder(tx, id_)
        text = f"A planned task could not be started: {state.due_task.get('goal')}"
    else:
        row = tx.execute(
            "select data->>'text' as text, data ? 'answer' as told from items where id = %s", [id_]
        )
        item = row.fetchone()
        close_item(tx, id_, "handled" if item["told"] else "dropped")
        what = (
            f"We could not tell {state.person_name} the answer to" if item["told"] else "We could not do this"
        )
        text = f"{what}: {item['text'] or 'something that was not understood'}"
    actions.record_event(tx, state.person_id, "needs_family", text, level="amber")


def _settle(tx: Tx, state: State) -> bool:
    """One round. True when something changed and the facts must be read again."""
    return any(
        [
            _settle_errands(tx, state),
            _settle_items(tx, state),
            _settle_reminder(tx, state),
        ]
    )


def _settle_errands(tx: Tx, state: State) -> bool:
    changed = False
    for errand in state.errands:
        if errand.lapsed_commitment_id:  # makes room for a new yes; the facts already leave it out
            tx.execute(
                "update commitments set status = 'not_placed', updated_at = %s"
                " where id = %s and status = 'placing'",
                [state.now, errand.lapsed_commitment_id],
            )
        if errand.outcome is None:
            if outcome := outcomes.work_out(errand):
                outcomes.save(tx, state.person_id, errand, outcome)
                changed = True
        elif errand.told and not errand.talking:
            outcomes.close(tx, errand.id)
            changed = True
        elif not errand.talking and errand.tell_tries >= outcomes.MAX_UNANSWERED:
            leave_to_family(tx, state, f"errand:{errand.id}")
            changed = True
    return changed


def _settle_items(tx: Tx, state: State) -> bool:
    before = _open_items(tx, state)
    for item_id in state.bad_items:
        leave_to_family(tx, state, f"item:{item_id}")
    for answer in state.untold:
        if answer.kind == "item" and answer.told:
            close_item(tx, answer.id)
        elif answer.kind == "item" and not answer.talking and answer.tries >= outcomes.MAX_UNANSWERED:
            leave_to_family(tx, state, f"item:{answer.id}")
    _drop_what_waited_in_vain(tx, state)
    left = _open_items(tx, state)
    for item_id, item in state.items:
        if item_id not in left or item_id in state.waiting_items:
            continue
        if item.type == "errand" and not item.errand.allowed:
            errands.open_item(tx, state, item_id, outcome="not_allowed")
        elif item.type == "change" and item.change.action == "update":
            _stop_old_order(tx, state, item_id)
        elif item.type == "change":
            _apply_change(tx, state, item_id)
        elif item.type == "tell_family" and state.item_facts[item_id].heard:
            close_item(tx, item_id)
    return _open_items(tx, state) != before


def _settle_reminder(tx: Tx, state: State) -> bool:
    if not state.due_reminder_id or ErrandDraft.model_validate(state.due_task).allowed:
        return False
    errands.open_reminder(tx, state, outcome="not_allowed")
    return True


def _open_items(tx: Tx, state: State) -> set[int]:
    rows = tx.execute("select id from items where person_id = %s and status = 'open'", [state.person_id])
    return {row["id"] for row in rows}


def _drop_what_waited_in_vain(tx: Tx, state: State) -> None:
    """She is told why together with the result it waited for: see wording.build."""
    for row in tx.execute(
        "update items i set status = 'dropped' where i.person_id = %s and i.status = 'open' and ("
        " exists (select 1 from errands e where e.id = i.after_errand_id and e.outcome <> all(%s))"
        " or i.after_errand_id is null and exists"
        "   (select 1 from items f where f.id = i.after_item_id and f.status = 'dropped'))"
        " returning data->>'text' as text",
        [state.person_id, list(RESULT_IS_THERE)],
    ).fetchall():
        text = f"Not done, because what it waited for did not work out: {row['text']}"
        actions.record_event(tx, state.person_id, "dropped", text)


def _stop_old_order(tx: Tx, state: State, item_id: int) -> None:
    """A change to an errand whose order may go out any moment does not wait for the model."""
    change = state.item(item_id).change
    errand = next((e for e in state.errands if e.id == change.errand_id), None)
    if not errand or errand.outcome or errand.commitment != "placing" or errand.commit_unsure:
        return
    if errands.new_details(errand, change.details) and not errands.change_errand(tx, state, item_id):
        _show_result(tx, item_id, MAYBE_PLACED)


def _show_result(tx: Tx, item_id: int, text: str) -> None:
    """The page shows it in place of "Done."."""
    saved = Jsonb({"answer": {"text": text}})
    tx.execute("update items set data = data || %s where id = %s", [saved, item_id])


def _apply_change(tx: Tx, state: State, item_id: int) -> None:
    """Stopping is always safe, so it needs no model. An unclear cancel stops all that can be stopped."""
    change = state.item(item_id).change
    unproven = state.item_facts[item_id].trust == "unverified"
    result = None
    open_errands = [errand.id for errand in state.errands if not errand.outcome]
    if change.action == "cancel" and change.errand_id in [*open_errands, None]:
        ids = open_errands if change.errand_id is None else [change.errand_id]
        cancelled = [actions.cancel_errand(tx, state.person_id, errand_id) for errand_id in ids]
        result = CANCELLED if all(cancelled) else MAYBE_PLACED
    elif change.action == "pause" and change.errand_id is None:
        until = _pause_end(state, change.details.get("until"))
        actions.pause(
            tx, state.person_id, min(until, state.now + LONGEST_UNPROVEN_PAUSE) if unproven else until
        )
    elif change.action == "resume" and change.errand_id is None and not unproven:
        actions.resume(tx, state.person_id)
    else:
        return leave_to_family(tx, state, f"item:{item_id}")
    text = state.item(item_id).text
    actions.record_event(tx, state.person_id, change.action, f"{result or 'Done.'} Asked: {text}")
    if unproven:
        text = (
            f"A call from {state.person_name}'s number asked for this. We cannot be sure who it was: {text}"
        )
        actions.record_event(tx, state.person_id, "unconfirmed_change", text, level="amber")
    if result:
        _show_result(tx, item_id, result)
    close_item(tx, item_id)


def _pause_end(state: State, until: str | None) -> datetime:
    try:
        moment = datetime.fromisoformat(until or "")
    except ValueError:
        return FOREVER
    return moment if moment.tzinfo else moment.replace(tzinfo=state.now.tzinfo)
