"""Starting, changing, looking up and giving up errands."""

import re
from datetime import timedelta
from typing import Any

from psycopg.types.json import Jsonb

from app import actions, clock, errand_types, fakes
from app.agent import outcomes
from app.agent.tools.base import Choice, Rule, Tool, Wait, close_item, number_of
from app.agent.wording import mentions, request_text, without
from app.contracts import ErrandDraft, FinderUnavailable, Found
from app.db import Tx
from app.numbers import BadNumber, normal_number
from app.state import ErrandFacts, State, errand_view

LOOK_AHEAD = timedelta(days=7)


def can_find() -> bool:
    return not isinstance(fakes.get_finder(), fakes.NoFinder)


# ---- start_errand -----------------------------------------------------------------------
def _start_rule(state: State) -> Rule:
    rule = Rule()
    for item_id, item in state.items:
        if item.type == "errand" and item_id not in state.waiting_items:
            _offer_start(rule, state, f"item:{item_id}", item.errand)
    if state.due_reminder_id:
        draft = ErrandDraft.model_validate(state.due_task)
        _offer_start(rule, state, f"reminder:{state.due_reminder_id}", draft)
    if rule.choices:
        return rule  # what she asked for comes first: it may be about the same supply
    last_day = (state.now.date() + LOOK_AHEAD).isoformat()
    for memory in state.memory:
        if (
            memory["kind"] == "supply"
            and memory["due_on"]
            and memory["due_on"] <= last_day
            and not memory["raised"]
            and not memory["in_progress"]
            and not _busy(state, memory["contact_id"])
            and state.unprompted_left > 0
        ):
            orders = [t for t in errand_types.load().values() if "order" in t.commits]
            fitting = [t for t in orders if memory["data"].get(t.fields[0].name)]  # what is stored names it
            for errand_type in fitting or orders:
                what = f"memory:{memory['id']}"
                rule.choices.append(Choice({"what": what, "kind": errand_type.kind}))
    return rule


def _offer_start(rule: Rule, state: State, thing: str, draft: ErrandDraft) -> None:
    if not draft.allowed or draft.kind not in errand_types.load():
        return  # settled by code
    if _busy(state, _known_contact(state, draft)):
        rule.waits.append(Wait(thing, None))  # that errand closing wakes the agent
    else:
        rule.choices.append(Choice({"what": thing, "kind": draft.kind}, (thing,)))


def _busy(state: State, contact_id: int | None) -> bool:
    return contact_id is not None and any(e.contact_id == contact_id for e in state.errands)


def _known_contact(state: State, draft: ErrandDraft) -> int | None:
    if draft.contact_id in [contact["id"] for contact in state.contacts]:
        return draft.contact_id
    try:
        return state.phones.get(normal_number(draft.contact_phone or ""))
    except BadNumber:
        return None


def _start(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    source, id_ = arguments["what"].split(":")
    if source == "memory":
        memory = next(m for m in state.memory if m["id"] == int(id_))
        goal = f"Get more: {memory['key']}, {memory['value']}"[:300]
        draft = ErrandDraft(kind=arguments["kind"], goal=goal)
        open_errand(tx, state, draft, "agent", memory=memory)
    elif source == "item":
        open_item(tx, state, int(id_))
    else:
        open_reminder(tx, state)


def open_item(tx: Tx, state: State, item_id: int, **options: Any) -> None:
    facts = state.item_facts[item_id]
    draft = state.item(item_id).errand
    errand_id = open_errand(
        tx, state, draft, facts.from_role, item_id=item_id, after=facts.after_errand_id, **options
    )
    tx.execute(
        "update items set after_errand_id = %s where after_item_id = %s and status = 'open'",
        [errand_id, item_id],
    )
    close_item(tx, item_id)


def open_reminder(tx: Tx, state: State, **options: Any) -> None:
    draft = ErrandDraft.model_validate(state.due_task)
    reminder = tx.execute(
        "select created_by from reminders where id = %s", [state.due_reminder_id]
    ).fetchone()
    open_errand(tx, state, draft, reminder["created_by"], reminder_id=state.due_reminder_id, **options)
    end_reminder(tx, state.due_reminder_id)


def end_reminder(tx: Tx, reminder_id: int) -> None:
    """This firing is dealt with; a repeating one stays for the next."""
    tx.execute(
        "update reminders set pending_since = null, active = next_at is not null where id = %s", [reminder_id]
    )


def open_errand(
    tx: Tx,
    state: State,
    draft: ErrandDraft,
    started_by: str,
    *,
    memory: dict[str, Any] | None = None,
    item_id: int | None = None,
    reminder_id: int | None = None,
    after: int | None = None,
    outcome: str | None = None,
) -> int:
    errand_type = errand_types.load().get(draft.kind)
    fields = [field.name for field in errand_type.fields] if errand_type else []
    given = {k: v for k, v in draft.details.items() if k in fields and v}
    if outcome:  # only so that she can be told: it takes up no contact and no supply
        draft = draft.model_copy(update={"contact_id": None, "contact_phone": None})
    else:
        memory = memory or _same_supply(state, fields, given)
    usual = {k: str(v) for k, v in (memory["data"] if memory else {}).items() if k in fields and v}
    if given:  # "Mednol 10 mg" is not her usual 5 mg: then she is asked
        stored = _words(" ".join(usual.values()))
        usual = usual if _words(given.get(fields[0])) <= stored else {}
    details = usual | given
    contact_id = _known_contact(state, draft)
    if contact_id is None and draft.contact_phone:
        contact_id = _add_contact(tx, state, draft, started_by)
    she_named_it = contact_id is not None
    if contact_id is None and memory and not _busy(state, memory["contact_id"]):
        contact_id = memory["contact_id"]
    if contact_id is None and draft.contact_name:
        details["contact_name"] = draft.contact_name
    if after:
        details["earlier_result"] = _result(errand_view(tx, after))
    contact = tx.execute("select used_at, source from contacts where id = %s", [contact_id]).fetchone()
    trusted = contact and (contact["used_at"] or contact["source"] in ("setup", "family"))
    message = bool(errand_type) and "message" in errand_type.commits
    # only a free message can carry something private; other kinds say their fixed fields and nothing else.
    # Her yes to "shall I call X and ask Y" is a yes to saying Y, private or not
    personal = message and (draft.has_personal or mentions(request_text(errand_type, details), state.private))
    confirmed = (
        draft.confirmed
        and started_by == "person"
        and she_named_it
        and trusted
        and not (draft.message or after)
    )
    personal = personal and not confirmed
    evidence = item_id and state.item(item_id).evidence
    columns = {
        "person_id": state.person_id,
        "kind": draft.kind,
        "goal": draft.goal,
        "details": Jsonb(details),
        "contact_id": contact_id,
        "memory_id": memory and memory["id"],
        "memory_due_on": memory and memory["due_on"],
        "item_id": item_id,
        "reminder_id": reminder_id,
        "after_errand_id": after,
        "has_personal": personal,
        "yes_first": message and (personal or draft.message),
        "started_by": started_by,
        "confirmed_at": clock.now() if confirmed else None,
        "confirmed_evidence": Jsonb(evidence.model_dump()) if confirmed and evidence else None,
    }
    query = f"insert into errands ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})"
    errand_id = tx.execute(query + " returning id", list(columns.values())).fetchone()["id"]
    if confirmed and draft.yes_up_to and item_id:
        actions.agree_up_to(tx, errand_id, state.item_facts[item_id].conversation_id, draft.yes_up_to)
    if outcome:
        outcomes.save(tx, state.person_id, errand_view(tx, errand_id), outcome)
    else:
        actions.record_event(tx, state.person_id, "started", f"Started: {draft.goal}", errand_id=errand_id)
    return errand_id


def _same_supply(state: State, fields: list[str], given: dict[str, str]) -> dict[str, Any] | None:
    """So that the agent does not raise by itself what she has just asked for. A type's first field names
    the thing itself."""
    wanted = _things(given.get(fields[0])) if fields else set()
    for memory in state.memory:
        names = [memory["data"].get(fields[0]), memory["key"], memory["value"]] if fields else []
        if (
            memory["kind"] == "supply"
            and not memory["in_progress"]
            and any(wanted & _things(n) for n in names)
        ):
            return memory
    return None


def _things(text: str | None) -> set[str]:
    """ "bread and 2 litres of milk" is {"bread", "milk"}: the names, without how much. "Telma H" is one."""
    parts = re.split(r"[,;\n]|\band\b", (text or "").casefold())
    names = (re.sub(r"\b\d[\d.]*\s*[^\W\d]*|\bof\b", " ", part) for part in parts)
    return {" ".join(re.findall(r"\w+", name)) for name in names} - {""}


def _words(text: str | None) -> set[str]:
    return set(re.findall(r"\d+|[^\W\d]+", (text or "").casefold()))


def _add_contact(tx: Tx, state: State, draft: ErrandDraft, started_by: str) -> int | None:
    name = (draft.contact_name or draft.kind)[:100]
    source = "family" if started_by == "family" else "person"
    try:
        return actions.add_contact(tx, state.person_id, name, draft.contact_phone, source=source)
    except BadNumber:
        return None  # then she is asked for it


def _result(errand: ErrandFacts) -> str:
    if errand.outcome == "answered":
        return errand.answer or ""
    return ", ".join(filter(None, [errand.offer_text, errand.offer_when]))


# ---- change_errand ----------------------------------------------------------------------
def _change_rule(state: State) -> Rule:
    rule = Rule()
    for item_id, item in state.items:
        if item.type != "change" or item.change.action != "update" or item_id in state.waiting_items:
            continue
        errand = next((e for e in state.errands if e.id == item.change.errand_id), None)
        # an order that is being placed is stopped by code, before the model is asked: see tidy
        nothing_committed = errand and errand.commitment in (None, "superseded")
        if nothing_committed and not errand.outcome and new_details(errand, item.change.details):
            rule.choices.append(Choice({"item": item_id}, (f"item:{item_id}",)))
    return rule


def new_details(errand: ErrandFacts, details: dict[str, str]) -> dict[str, str]:
    return {f.name: details[f.name] for f in errand_types.load()[errand.kind].fields if details.get(f.name)}


def _change(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    change_errand(tx, state, arguments["item"])


def change_errand(tx: Tx, state: State, item_id: int) -> bool:
    """False: the order call is under way or may have gone through. Nothing changed; family has an alert."""
    change = state.item(item_id).change
    old = state.errand(change.errand_id)
    details = new_details(old, change.details)
    new_id = actions.restart_errand(tx, state.person_id, old.id, details, item_id)
    if new_id is None:  # an order call had started after all; the family has an alert
        close_item(tx, item_id, "dropped")
        return False
    errand_type = errand_types.load()[old.kind]
    if "message" in errand_type.commits and mentions(request_text(errand_type, details), state.private):
        tx.execute("update errands set has_personal = true, yes_first = true where id = %s", [new_id])
    close_item(tx, item_id)
    return True


# ---- find -------------------------------------------------------------------------------
def needs_search(errand: ErrandFacts) -> bool:
    return errand.contact_id is None and not errand.searched and can_find()


def _find_rule(state: State) -> Rule:
    rule = Rule()
    if not can_find():
        return rule
    for errand in state.errands:
        if needs_search(errand) and not errand.outcome and not errand.talking:
            rule.choices.append(Choice({"what": f"errand:{errand.id}"}, (f"errand:{errand.id}",)))
    for item_id, item in state.items:
        if (
            item.type == "question"
            and item_id not in state.waiting_items
            and state.item_facts[item_id].found is None
        ):
            rule.choices.append(Choice({"what": f"item:{item_id}"}, (f"item:{item_id}",)))
    return rule


def _search(state: State, arguments: dict[str, Any]) -> list[Found]:
    """The search hears the kind of service and her area, never who she is, what is stored about her or
    what an errand is for."""
    medicines = {word for m in state.memory if m["kind"] == "supply" for word in m["value"].split()}
    secret = state.private + [m["value"] for m in state.memory] + [w for w in medicines if len(w) > 3]
    id_ = number_of(arguments["what"])
    if arguments["what"].startswith("errand"):
        errand = state.errand(id_)
        query = without(errand.contact_name or "", secret) or errand.kind.replace("_", " ")
    else:
        query = without(state.item(id_).text, secret)
    try:
        return fakes.get_finder().find(query, state.area)
    except FinderUnavailable:
        return []


def _find(tx: Tx, state: State, arguments: dict[str, Any], found: list[Found]) -> None:
    id_ = number_of(arguments["what"])
    if arguments["what"].startswith("item"):
        texts = [f"{f.name}: {f.text} ({f.source_url})" for f in found[:3]]
        tx.execute("update items set data = data || %s where id = %s", [Jsonb({"found": texts}), id_])
        return
    contact_id = next(filter(None, (_usable(tx, state, f) for f in found)), None)
    tx.execute(
        "update errands set searched_at = %s, contact_id = %s where id = %s", [clock.now(), contact_id, id_]
    )


def _usable(tx: Tx, state: State, found: Found) -> int | None:
    """Saves the first number we could ring. It counts as new, whatever the source says about it."""
    try:
        number = normal_number(found.phone or "")
    except BadNumber:
        return None
    if tx.execute(
        "select 1 from people where %s in (phone, family_phone)"
        " union all select 1 from blocked_numbers where phone = %s and direction = 'out'",
        [number, number],
    ).fetchone() or _busy(state, state.phones.get(number)):
        return None
    return actions.add_contact(tx, state.person_id, found.name[:100], number, source="found")


# ---- close_errand -----------------------------------------------------------------------
def _close_rule(state: State) -> Rule:
    return Rule(
        [
            Choice({"errand": errand.id})
            for errand in state.errands
            if not errand.outcome and not errand.pending and outcomes.work_out(errand, giving_up=True)
        ]
    )


def _close(tx: Tx, state: State, arguments: dict[str, Any], _: Any) -> None:
    errand = state.errand(arguments["errand"])
    outcomes.save(tx, state.person_id, errand, outcomes.work_out(errand, giving_up=True))


TOOLS = [
    Tool(
        name="start_errand",
        description="Start one errand: from something the person or their family asked for, from a stored"
        " supply that is running out, or from a reminder that is due.",
        risk="free",
        rule=_start_rule,
        run=_start,
    ),
    Tool(
        name="change_errand",
        description="Change an errand that is under way. It starts again with the new details and any"
        " earlier yes no longer counts.",
        risk="free",
        rule=_change_rule,
        run=_change,
    ),
    Tool(
        name="find",
        description="Search for a phone number for an errand, or for facts to answer a question.",
        risk="shares",
        rule=_find_rule,
        prepare=_search,
        run=_find,
    ),
    Tool(
        name="close_errand",
        description="Give up an errand early, when trying again would not help.",
        risk="free",
        rule=_close_rule,
        run=_close,
        progress=False,
    ),
]
