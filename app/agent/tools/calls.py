"""Every tool that rings somebody. Each only writes a queued call."""

from datetime import datetime, timedelta
from typing import Any, Literal

from app import actions
from app.agent.outcomes import MAX_LATER, MAX_UNANSWERED, MAX_UNCLEAR
from app.agent.tools.base import Choice, Rule, Tool, Wait, close_item, her_number, queue_call
from app.agent.tools.errands import needs_search
from app.agent.wording import cover, family_message
from app.contracts import Verdict
from app.db import Tx
from app.state import RETRY_GAP, ErrandFacts, State, Tries

WAIT_FOR_THE_REST = timedelta(minutes=20)  # longer than three tries at a shop that does not answer
NextCall = Literal["details", "service", "commit"]


def next_call(errand: ErrandFacts) -> NextCall | None:
    """The one call that would move this errand forward, whether or not it may be made right now."""
    if errand.outcome or errand.talking or errand.fraud != "no" or errand.she_said_no:
        return None
    if errand.needs_details:
        return "details" if _again(errand.asked_details) and not needs_search(errand) else None
    if errand.wants is None:
        return "service" if _again(errand.asked_service) else None
    if errand.commitment not in (None, "placing") or errand.commit_unsure:
        return None
    return "commit" if errand.commit_failed < MAX_UNANSWERED else None


def changing(state: State) -> set[int]:
    """Errands somebody has just asked to change: no call about one goes out on the old details."""
    return {
        item.change.errand_id
        for item_id, item in state.items
        if item.type == "change" and item.change.action == "update" and item_id not in state.waiting_items
    }


def _ring(
    rule: Rule, state: State, errand: ErrandFacts, verdict: Verdict, arguments: dict, *more: str
) -> None:
    thing = f"errand:{errand.id}"
    if errand.id in changing(state):
        rule.waits.append(Wait(thing, None))
    else:
        rule.ring(verdict, arguments, thing, *more)


def _again(tries: Tries) -> bool:
    return tries.unanswered < MAX_UNANSWERED and tries.unclear < MAX_UNCLEAR and tries.later < MAX_LATER


def _news(state: State) -> list[str]:
    """Results and answers she has not heard; every call to her carries them."""
    return [
        f"{u.kind}:{u.id}" for u in state.untold if not u.told and not u.talking and u.tries < MAX_UNANSWERED
    ]


def _ask_rule(state: State) -> Rule:
    rule = Rule()
    for errand in state.errands:
        if next_call(errand) == "details":
            _ring(rule, state, errand, errand.may_ring_her, {"errand": errand.id}, *_news(state))
    return rule


def _ask(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    errand = state.errand(arguments["errand"])
    call = queue_call(
        tx,
        state,
        "ask_elder",
        her_number(tx, state),
        errand_id=errand.id,
        unprompted=errand.unprompted,
    )
    cover(tx, call)


def _service_rule(state: State) -> Rule:
    rule = Rule()
    for errand in state.errands:
        if next_call(errand) == "service":
            _ring(rule, state, errand, errand.may_ring_service, {"errand": errand.id})
    return rule


def _call_service(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    _ring_service(tx, state, state.errand(arguments["errand"]), "ask_service")


def _ring_service(tx: Tx, state: State, errand: ErrandFacts, purpose: str, **columns: Any) -> None:
    number = tx.execute("select phone from contacts where id = %s", [errand.contact_id]).fetchone()["phone"]
    queue_call(tx, state, purpose, number, errand_id=errand.id, contact_id=errand.contact_id, **columns)


def _commit_rule(state: State) -> Rule:
    rule = Rule()
    for errand in state.errands:
        if next_call(errand) == "commit":
            _ring(rule, state, errand, errand.may_ring_service, {"errand": errand.id})
    return rule


def _commit(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    errand = state.errand(arguments["errand"])
    commitment_id = errand.commitment_id
    if errand.commitment != "placing":
        commitment_id = tx.execute(
            "insert into commitments (person_id, errand_id, contact_id, asked_in, kind)"
            " select person_id, id, contact_id, asked_in, wants from errands where id = %s returning id",
            [errand.id],
        ).fetchone()["id"]
    _ring_service(tx, state, errand, "commit", commitment_id=commitment_id)


def _tell_rule(state: State) -> Rule:
    rule = Rule()
    if _ask_rule(state).choices:
        return rule  # that call tells them everything too, and they are rung once
    # "move my visit and tell the driver": they hear about both in one call
    going_on = {f"errand:{e.after_errand_id}" for e in state.errands if e.after_errand_id and not e.outcome}
    news = _news(state)
    later = {thing: until for thing in news if (until := _rest_of_the_call(state, thing))}
    if now := [thing for thing in news if thing not in going_on and thing not in later]:
        rule.ring(state.may_ring_her, {}, *now)
    rule.waits += [Wait(thing, later.get(thing)) for thing in news if thing in going_on or thing in later]
    return rule


def _rest_of_the_call(state: State, thing: str) -> datetime | None:
    """Until when this news waits for the other things they asked for in the same call: one call back."""
    kind, id_ = thing.split(":")
    facts = state.item_facts.get(int(id_)) if kind == "item" else None
    call = state.errand(int(id_)).asked_in if kind == "errand" else facts and facts.conversation_id
    same = [errand for errand in state.errands if errand.asked_in == call]
    unsettled = any(not errand.outcome for errand in same) or any(
        item.type == "errand" and state.item_facts[item_id].conversation_id == call
        for item_id, item in state.items
    )
    if call is None or not unsettled:
        return None
    until = min((e.asked_at for e in same if e.asked_at), default=state.now) + WAIT_FOR_THE_REST
    return until if until > state.now else None


def _tell(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    cover(tx, queue_call(tx, state, "tell_elder", her_number(tx, state)))


def _family_rule(state: State) -> Rule:
    rule = Rule()
    for item_id, item in state.items:
        facts = state.item_facts[item_id]
        if item.type != "tell_family" or item_id in state.waiting_items or facts.talking or facts.heard:
            continue
        verdict = state.may_ring_family
        if verdict.status == "never":  # no number: it goes on the page instead
            rule.choices.append(Choice({"item": item_id}, (f"item:{item_id}",)))
        elif facts.tries < MAX_UNANSWERED:
            if verdict.status == "yes" and facts.last_at and facts.last_at + RETRY_GAP > state.now:
                verdict = Verdict(status="not_now", until=facts.last_at + RETRY_GAP)
            rule.ring(verdict, {"item": item_id}, f"item:{item_id}")
    return rule


def _tell_family(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    item_id = arguments["item"]
    if state.may_ring_family.status == "never":
        text = family_message(state.person_name, state.item(item_id).text)
        actions.record_event(tx, state.person_id, "message_for_family", text, level="amber")
        return close_item(tx, item_id)
    number = tx.execute("select family_phone from people where id = %s", [state.person_id]).fetchone()
    queue_call(tx, state, "tell_family", number["family_phone"], item_id=item_id)


TOOLS = [
    Tool(
        name="ask_elder",
        description="Ring the person for the one thing an errand cannot go on without. The same call"
        " tells them any other news.",
        risk="free",
        rule=_ask_rule,
        run=_ask,
    ),
    Tool(
        name="call_service",
        description="Ring the service of one errand to ask. Nothing is ordered or booked.",
        risk="shares",
        rule=_service_rule,
        run=_call_service,
    ),
    Tool(
        name="commit",
        description="Ring the service to order, book, cancel or pass on what the person asked for.",
        risk="commits",
        rule=_commit_rule,
        run=_commit,
    ),
    Tool(
        name="tell_elder",
        description="Ring the person once with every result and answer they have not heard yet.",
        risk="free",
        rule=_tell_rule,
        run=_tell,
    ),
    Tool(
        name="tell_family",
        description="Pass the person's message on to their family contact.",
        risk="shares",
        rule=_family_rule,
        run=_tell_family,
    ),
]
