"""Every tool that rings somebody. Each only writes a queued call."""

from typing import Any, Literal

from app import actions
from app.agent import outcomes
from app.agent.outcomes import MAX_LATER, MAX_UNANSWERED, MAX_UNCLEAR
from app.agent.tools.base import Choice, Rule, Tool, Wait, close_item, her_number, queue_call
from app.agent.tools.errands import needs_search
from app.agent.wording import cover, family_message
from app.contracts import Verdict
from app.db import Tx
from app.state import RETRY_GAP, ErrandFacts, State, Tries

NextCall = Literal["details", "offer", "service", "commit"]


def next_call(errand: ErrandFacts) -> NextCall | None:
    """The one call that would move this errand forward, whether or not it may be made right now."""
    if errand.outcome or errand.talking or errand.fraud != "no" or errand.she_said_no:
        return None
    if errand.commitment and not (
        (errand.commitment == "superseded" and errand.offer_id != errand.commitment_offer_id)
        or (errand.commitment == "placing" and errand.offer_id == errand.commitment_offer_id)
    ):
        return None
    if errand.needs_details:
        return "details" if _again(errand.asked_details) and not needs_search(errand) else None
    if errand.yes_first and errand.contact_is_new:  # find out who they are before the message
        return "service" if _again(errand.asked_service) else None
    if errand.offer_id is None:
        return "service" if _again(errand.asked_service) and not errand.yes_first else None
    first_time = errand.contact_is_new and not (errand.offer_is_limit and errand.contact_trusted)
    if first_time or not outcomes.acceptable(errand):
        return None
    if not errand.consent:
        return "offer" if _again(errand.asked_offer) else None
    return "commit" if not errand.commit_unsure and errand.commit_failed < MAX_UNANSWERED else None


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
        about = next_call(errand)
        if about in ("details", "offer"):
            arguments = {"errand": errand.id, "about": about}
            _ring(rule, state, errand, errand.may_ring_her, arguments, *_news(state))
    return rule


def _ask(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    errand = state.errand(arguments["errand"])
    call = queue_call(
        tx,
        state,
        "ask_elder",
        her_number(tx, state),
        errand_id=errand.id,
        offer_id=errand.offer_id if arguments["about"] == "offer" else None,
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
            _ring(rule, state, errand, errand.may_ring_service, {"offer": errand.offer_id})
    return rule


def _commit(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    errand = next(e for e in state.errands if e.offer_id == arguments["offer"])
    commitment_id = errand.commitment_id
    if errand.commitment != "placing":
        commitment_id = tx.execute(
            "insert into commitments (consent_id, offer_id, errand_id, contact_id)"
            " select id, offer_id, errand_id, contact_id from consents where offer_id = %s returning id",
            [errand.offer_id],
        ).fetchone()["id"]
    _ring_service(tx, state, errand, "commit", commitment_id=commitment_id)


def _tell_rule(state: State) -> Rule:
    rule = Rule()
    if _ask_rule(state).choices:
        return rule  # that call tells her everything too, and she is rung once
    news = [
        f"{u.kind}:{u.id}" for u in state.untold if not u.told and not u.talking and u.tries < MAX_UNANSWERED
    ]
    if news:
        rule.ring(state.may_ring_her, {}, *news)
    return rule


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
        trust = state.item_facts[item_id].trust
        text = family_message(state.person_name, state.item(item_id).text, trust)
        actions.record_event(tx, state.person_id, "message_for_family", text, level="amber")
        return close_item(tx, item_id)
    number = tx.execute("select family_phone from people where id = %s", [state.person_id]).fetchone()
    queue_call(tx, state, "tell_family", number["family_phone"], item_id=item_id)


TOOLS = [
    Tool(
        name="ask_elder",
        description="Ring the person about one errand. details: check or complete what they want. offer: tell"
        " them what the service offers and ask for their yes or no. The same call tells them any other news.",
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
        description="Ring the service to order, book, cancel or pass on exactly what the person said yes to.",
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
