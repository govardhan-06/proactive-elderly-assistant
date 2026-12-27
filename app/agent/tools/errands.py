"""Starting, changing, looking up and giving up errands."""

import re
from datetime import timedelta
from typing import Any

from psycopg.types.json import Jsonb

from app import actions, clock, errand_types, fakes, providers
from app.agent import outcomes
from app.agent.tools.base import Choice, Rule, Tool, Wait, close_item, number_of
from app.agent.wording import without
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
    return contact_id is not None and any(e.contact_id == contact_id and not e.outcome for e in state.errands)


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
        draft = ErrandDraft(kind=arguments["kind"], goal=goal, wants="order")
        open_errand(tx, state, draft, "agent", memory=memory)
    elif source == "item":
        open_item(tx, state, int(id_))
    else:
        open_reminder(tx, state)


def open_item(tx: Tx, state: State, item_id: int, **options: Any) -> None:
    facts = state.item_facts[item_id]
    draft = state.item(item_id).errand
    options |= {"after": facts.after_errand_id, "asked_in": facts.conversation_id}
    together = [] if options.get("outcome") else _for_the_same_place(tx, state, item_id)
    if together:
        draft = _as_one(tx, state, [state.item(one).errand for one in [item_id, *together]])
    errand_id = open_errand(tx, state, draft, facts.from_role, item_id=item_id, **options)
    for one in [item_id, *together]:
        tx.execute(
            "update items set after_errand_id = %s where after_item_id = %s and status = 'open'",
            [errand_id, one],
        )
        close_item(tx, one)


def _for_the_same_place(tx: Tx, state: State, item_id: int) -> list[int]:
    """What else they asked for in the same call from the same place: it is one call to that place."""
    call = state.item_facts[item_id].conversation_id
    place = _place(tx, state, item_id)
    if call is None or place is None:
        return []
    return [
        other
        for other, item in state.items
        if other != item_id
        and item.type == "errand"
        and state.item_facts[other].conversation_id == call
        and _place(tx, state, other) == place
    ]


def _place(tx: Tx, state: State, item_id: int) -> str | None:
    """The number to ring for it. None: nobody, or it has to be a call of its own."""
    draft, errand_type = state.item(item_id).errand, errand_types.load().get(state.item(item_id).errand.kind)
    if (
        not draft.allowed
        or errand_type is None
        or draft.wants not in ("order", "booking")
        or "cancellation" in errand_type.commits
        and draft.kind != "general"  # a visit has a day and a doctor of its own
        or draft.details.get("condition")
        or item_id in state.waiting_items
        or state.item_facts[item_id].after_errand_id
        or any(f.required and not f.default and not draft.details.get(f.name) for f in errand_type.fields)
        # shortcut: an errand moves the due date of one supply; join these too once it can hold several
        or _same_supply(state, [f.name for f in errand_type.fields], draft.details)
    ):
        return None
    contact_id = _known_contact(state, draft)
    if contact_id is None:
        return draft.contact_phone or providers.number_for(tx, state.person_id, draft)
    return next(number for number, id_ in state.phones.items() if id_ == contact_id)


def _as_one(tx: Tx, state: State, drafts: list[ErrandDraft]) -> ErrandDraft:
    first = drafts[0]
    contact_id = _known_contact(state, first)
    if contact_id is None and not first.contact_phone:
        contact_id = providers.contact_for(tx, state.person_id, first)
        state.contacts.append({"id": contact_id})
    field = errand_types.load()[first.kind].fields[0].name
    kind = first.kind
    if any(d.kind != kind or set(d.details) - {field} for d in drafts):
        kind, field = "general", "request"
    asked = []
    for draft in drafts:
        fields = errand_types.load()[draft.kind].fields
        asked.append(", ".join(v for f in fields if (v := draft.details.get(f.name) or f.default)))
    return first.model_copy(
        update={
            "kind": kind,
            "goal": " and ".join(draft.goal for draft in drafts)[:300],
            "details": {field: "; ".join(asked)},
            "contact_id": contact_id,
            "wants": "booking" if any(draft.wants == "booking" for draft in drafts) else "order",
        }
    )


def open_reminder(tx: Tx, state: State, **options: Any) -> None:
    draft = ErrandDraft.model_validate(state.due_task)
    reminder = tx.execute(
        "select created_by, asked_in from reminders where id = %s", [state.due_reminder_id]
    ).fetchone()
    options |= {"reminder_id": state.due_reminder_id, "asked_in": reminder["asked_in"]}
    open_errand(tx, state, draft, reminder["created_by"], **options)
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
    asked_in: int | None = None,
    outcome: str | None = None,
) -> int:
    """asked_in: the call where the person asked for it. Without one they are asked once."""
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
    defaults = {f.name: f.default for f in errand_type.fields if f.default} if errand_type else {}
    details = defaults | usual | given
    if draft.details.get("condition"):
        details["condition"] = draft.details["condition"]
    contact_id = _known_contact(state, draft)
    if contact_id is None and draft.contact_phone:
        contact_id = _add_contact(tx, state, draft, started_by)
    place = memory and memory["contact_id"]
    if contact_id is None and place in [c["id"] for c in state.contacts] and not _busy(state, place):
        contact_id = place
    if contact_id is None and draft.contact_name:
        details["contact_name"] = draft.contact_name
    if after:
        details["earlier_result"] = _result(errand_view(tx, after))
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
        "wants": draft.wants if errand_type and draft.wants in errand_type.commits else None,
        "started_by": started_by,
        "confirmed_at": clock.now() if asked_in else None,
        "asked_in": asked_in,
    }
    query = f"insert into errands ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})"
    errand_id = tx.execute(query + " returning id", list(columns.values())).fetchone()["id"]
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
    return errand.when_text or ""


# ---- change_errand ----------------------------------------------------------------------
def _change_rule(state: State) -> Rule:
    rule = Rule()
    for item_id, item in state.items:
        if item.type != "change" or item.change.action != "update" or item_id in state.waiting_items:
            continue
        errand = next((e for e in state.errands if e.id == item.change.errand_id), None)
        # an order that is being placed is stopped by code, before the model is asked: see tidy
        nothing_committed = errand and errand.commitment is None
        if nothing_committed and not errand.outcome and new_details(errand, item.change.details):
            rule.choices.append(Choice({"item": item_id}, (f"item:{item_id}",)))
    return rule


def new_details(errand: ErrandFacts, details: dict[str, str]) -> dict[str, str]:
    names = [f.name for f in errand_types.load()[errand.kind].fields] + ["condition"]
    return {name: details[name] for name in names if details.get(name)}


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
    close_item(tx, item_id)
    return True


# ---- find -------------------------------------------------------------------------------
def needs_search(errand: ErrandFacts) -> bool:
    return errand.contact_id is None and not errand.searched


def _find_rule(state: State) -> Rule:
    rule = Rule()
    for errand in state.errands:
        if needs_search(errand) and not errand.outcome and not errand.talking:
            rule.choices.append(Choice({"what": f"errand:{errand.id}"}, (f"errand:{errand.id}",)))
    for item_id, item in state.items:
        if (
            can_find()
            and item.type == "question"
            and item_id not in state.waiting_items
            and state.item_facts[item_id].found is None
        ):
            rule.choices.append(Choice({"what": f"item:{item_id}"}, (f"item:{item_id}",)))
    return rule


def _search(state: State, arguments: dict[str, Any]) -> list[Found]:
    """Only a question is looked up outside. The search hears it and the area, never who asks or what is
    stored about them."""
    if arguments["what"].startswith("errand"):
        return []
    medicines = {word for m in state.memory if m["kind"] == "supply" for word in m["value"].split()}
    secret = state.private + [m["value"] for m in state.memory] + [w for w in medicines if len(w) > 3]
    try:
        query = without(state.item(number_of(arguments["what"])).text, secret)
        return fakes.get_finder().find(query, state.area)
    except FinderUnavailable:
        return []


def _find(tx: Tx, state: State, arguments: dict[str, Any], found: list[Found]) -> None:
    id_ = number_of(arguments["what"])
    if arguments["what"].startswith("item"):
        texts = [f"{f.name}: {f.text} ({f.source_url})" for f in found[:3]]
        tx.execute("update items set data = data || %s where id = %s", [Jsonb({"found": texts}), id_])
        return
    errand = state.errand(id_)
    contact_id = providers.contact_for(tx, state.person_id, errand)
    tx.execute(
        "update errands set searched_at = %s, contact_id = %s where id = %s", [clock.now(), contact_id, id_]
    )
    if contact_id is None:  # nobody to ring: that is the result, and it is told in the one call back
        outcomes.save(tx, state.person_id, errand, "needs_family")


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
        description="Find somebody near them for an errand that has nobody to ring yet, or facts to answer a"
        " question.",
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
