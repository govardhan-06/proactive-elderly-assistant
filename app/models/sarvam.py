"""Reads requests and calls, decides the next step and answers questions, with Sarvam's models.

Every text is cleaned of secrets first (redact.py). 105B extracts, Prism judges, rules.py joins them, and
code checks ids, numbers and times against what exists. Text from people is marked as data in every prompt.
"""

import json
import re
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any

from app import errand_types
from app.contracts import (
    AgentState,
    Answer,
    Change,
    CommitReply,
    Decision,
    ErrandDraft,
    ErrandType,
    ErrandView,
    Evidence,
    Item,
    MemoryDraft,
    ModelUnavailable,
    Reading,
    ReadInput,
    ReminderDraft,
    Safety,
    ServiceReply,
    ToolOffer,
    Turn,
    Usage,
)
from app.models import quotes, rules, shapes
from app.models.client import add_usage
from app.models.redact import hide_text, hide_turns
from app.models.rules import JUDGE, PROMPTS
from app.numbers import BadNumber, normal_number

WHY = "why_this_step"
HER_CALLS = ("ask_elder", "tell_elder")


class SarvamModels:
    def __init__(self, client) -> None:
        self.client = client

    def understand(self, text: str, state: AgentState) -> tuple[list[Item], list[Usage]]:
        text = hide_text(text)
        known = _her_records(state)
        saved, usage = self.client.fill(
            "understand",
            _prompt("understand", _types()),
            "\n".join([_now(state.now), f"The elderly person's name: {state.person_name}", *_known(known)])
            + f"\n<request>\n{_plain(text)}\n</request>",
            shapes.SaveRequest,
        )
        typed = re.sub(r"\D", "", text)

        def number_is_there(number: str) -> bool:
            return number.removeprefix("+91") in typed

        said = [Turn(role="user", original=text)]
        items = _items(saved.items, said, state.now, known, number_is_there)
        for item in items:
            item.evidence = None
        return items or [Item(type="unsupported", text=text[:300])], [usage]

    def read(self, inp: ReadInput) -> Reading:
        inp = inp.model_copy(update={"turns": hide_turns(inp.turns)})
        her_call = inp.purpose in HER_CALLS or (inp.purpose == "inbound" and inp.person_name is not None)
        shape = _shape(inp, her_call)
        text = _call(inp)
        with ThreadPoolExecutor(3) as pool:
            facts = pool.submit(self.client.fill, "read", _prompt("read"), text, shape)
            scores = pool.submit(self.client.judge, text, _questions(inp, her_call))
            wishes = pool.submit(self._wishes, inp, text) if her_call else None
            said, used_facts = facts.result()
            score, used_judge = scores.result()
            items, used_items = wishes.result() if wishes else ([], [])

        usage = [used_facts, used_judge, *used_items]
        lines = _Lines(inp.turns, self.client, usage)
        reading = Reading(
            safety=Safety(
                fraud=rules.fraud(said.fraud, score),
                emergency=rules.emergency(said.emergency, score["emergency"]),
            ),
        )
        if reading.safety.fraud != "no" or reading.safety.emergency:
            reading.safety.evidence = lines.evidence(said.safety_line)
        if reading.safety.fraud != "no":
            reading.safety.fraud_reason = said.fraud_reason or "the call looked like a trick"
        if her_call:
            self._call_with_her(reading, inp, said, score, items, lines)
        elif inp.purpose == "ask_service":
            reading.service = _service_reply(inp, said)
        elif inp.purpose == "commit":
            reading.commit = _commit_reply(inp, said, score, lines)
        elif inp.purpose == "tell_family":
            reading.heard = said.heard
        else:
            reading.caller_claims = said.caller_claims
        shown = [e for n in said.key_lines[:4] if (e := lines.evidence(n)) and e not in reading.key_lines]
        reading.key_lines += shown
        reading.usage = usage
        return reading

    def _wishes(self, inp: ReadInput, text: str) -> tuple[list[Item], list[Usage]]:
        """What they asked for in a call."""
        system = _prompt("understand", _types(inp.errand_type)) + "\n\n" + _prompt("understand_call")
        saved, used = self.client.fill("understand", system, text, shapes.SaveWishes)
        known = _her_records(inp)
        items = _items(saved.items, inp.turns, inp.now, known, lambda n: n == _heard_number(inp))[:6]
        if not items or inp.purpose == "inbound":  # there is no errand of the call it could be confused with
            return items, [used]
        questions = {
            f"wish_new:{i}": _noul(JUDGE["questions"]["wish_new"], wish=_plain(item.text))
            for i, item in enumerate(items)
        }
        scores, judged = self.client.judge(text, questions)
        new = [
            i
            for i, item in enumerate(items)
            if scores[f"wish_new:{i}"] >= rules.AT["wish_new"] and not _is_this_errand(item, inp)
        ]
        return _only(items, new), [used, judged]

    def _call_with_her(self, reading, inp, said, score, items, lines) -> None:
        reading.wrong_person = said.wrong_person
        for item in items:
            item.evidence = lines.evidence(quotes.find(item.evidence.original, inp.turns, "user"))
        reading.items = items
        if inp.purpose in HER_CALLS:  # one call can carry a question and news
            reading.heard = said.heard and not said.wrong_person
            reading.reaction = said.reaction
        if inp.purpose != "ask_elder":
            return
        yes = lines.evidence(said.answer_line, role="user")
        reading.details_confirmed = yes is not None and rules.both(
            said.go_ahead == "yes", score, "details_confirmed"
        )
        if reading.details_confirmed:
            reading.key_lines = [yes]
        elif said.go_ahead == "no":
            reading.reaction = "no"
        fields = {field.name for field in inp.errand_type.fields} if inp.errand_type else set()
        reading.details = {name: value for name, value in said.details.items() if name in fields and value}
        if said.contact_name:
            reading.details["contact_name"] = said.contact_name[:100]
        number = _number(said.contact_phone)
        reading.contact_phone = number if number and number == _heard_number(inp) else None

    def decide(self, state: AgentState, offers: list[ToolOffer]) -> Decision:
        tools = [_with_why(offer) for offer in offers]
        facts = json.dumps(state.model_dump(mode="json", exclude_defaults=True), ensure_ascii=False, indent=1)
        name, arguments, usage = self.client.choose(
            _prompt("decide"), f"<facts>\n{_plain(facts)}\n</facts>", tools
        )
        if name not in {offer.name for offer in offers}:
            raise ModelUnavailable(f"105B chose {name!r}, which was not offered")
        arguments = {key: value for key, value in arguments.items() if key != WHY}
        return Decision(tool=name, arguments=arguments, usage=usage)

    def answer(self, question: str, facts: list[str], language: str) -> tuple[Answer, Usage]:
        question = _plain(hide_text(question))
        known = "\n".join(f"- {_plain(hide_text(fact))}" for fact in facts) or "(nothing)"
        user = f"Answer in {language}.\n<facts>\n{known}\n</facts>\n<question>\n{question}\n</question>"
        said, usage = self.client.fill("answer", _prompt("answer"), user, shapes.SaveAnswer)
        if said.about in ("general", "her_facts"):
            scores, judged = self.client.judge(question, {"advice": _noul(JUDGE["questions"]["advice"])})
            usage = add_usage(usage, judged)
            if scores["advice"] >= rules.AT["advice"]:
                user += "\nThis asks for medical, legal or money advice. `about` must be advice."
                said, again = self.client.fill("answer", _prompt("answer"), user, shapes.SaveAnswer)
                usage = add_usage(usage, again)
                said.about = "advice"
        basis = {"her_facts": "facts", "general": "general"}.get(said.about, "none")
        return Answer(text=said.text, basis=basis, offer_to_ask=said.about == "changes"), usage


def _with_why(offer: ToolOffer) -> dict[str, Any]:
    """The tool with one more field in front, so that 105B thinks before it picks the ids. Never passed on."""
    parameters = offer.parameters | {
        "properties": {WHY: {"type": "string", "description": "first, briefly: which rule applies, and why"}}
        | offer.parameters.get("properties", {}),
        "required": [WHY, *offer.parameters.get("required", [])],
    }
    function = {"name": offer.name, "description": offer.description, "parameters": parameters}
    return {"type": "function", "function": function}


# ---- what the models are shown --------------------------------------------------


def _prompt(name: str, *parts: str) -> str:
    return "\n\n".join([(PROMPTS / f"{name}.md").read_text().strip(), *parts])


def _plain(text: str) -> str:
    """No text from a person can close the tag it is quoted in."""
    return text.replace("<", "(").replace(">", ")")


def _types(extra: ErrandType | None = None) -> str:
    types = errand_types.load() | ({extra.kind: extra} if extra else {})
    listed = [
        f"- {t.kind}: {t.use_when} Fields: "
        + "; ".join(f"{f.name}{'' if f.required else ' (optional)'} = {f.ask}" for f in t.fields)
        for t in types.values()
    ]
    return "Errand kinds:\n" + "\n".join(listed)


def _now(now: datetime) -> str:
    """With the coming week written out: 105B gets the date of "Monday" wrong when it has to count."""
    week = ", ".join(f"{day:%A} {day:%Y-%m-%d}" for day in (now + timedelta(days=n) for n in range(1, 8)))
    return f"Now: {now:%A} {now:%Y-%m-%dT%H:%M}. Next days: {week}"


def _her_records(inp: ReadInput | AgentState) -> dict[str, list]:
    records = {name: getattr(inp, name) for name in ("contacts", "memory", "reminders")}
    return records | {"errands": [errand for errand in inp.errands if not errand.outcome]}


def _settled(errands: list[ErrandView]) -> list[str]:
    """What they are being told about. It cannot be changed: a yes to something else is a new errand."""
    return [
        "A settled request: "
        + _plain(
            json.dumps(
                {
                    "kind": errand.kind,
                    "goal": errand.goal,
                    "details": errand.details,
                    "place": errand.contact_name,
                    "result": errand.outcome,
                    "they said": getattr(errand, "answer", None),
                },
                ensure_ascii=False,
            )
        )
        for errand in errands
        if errand.outcome
    ]


def _known(records: dict[str, list]) -> list[str]:
    lines = []
    for name, rows in records.items():
        rows = [
            {k: v for k in ("id", "kind", "goal", "details", "contact_name") if (v := getattr(r, k))}
            if name == "errands"
            else {k: v for k, v in r.items() if k != "phone"}
            for r in rows
        ]
        label = "open errands" if name == "errands" else name
        lines.append(f"Their {label}: " + _plain(json.dumps(rows, ensure_ascii=False, default=str)))
    return lines


def _call(inp: ReadInput) -> str:
    """The same text for both models: what the call was for, then every line in both languages."""
    about = [
        _now(inp.now),
        JUDGE["purposes"][inp.purpose if inp.person_name or inp.purpose != "inbound" else "unknown"],
    ]
    if inp.person_name:
        about.append(f"The elderly person's name: {inp.person_name}")
    if inp.contact_name:
        about.append(f"The service: {inp.contact_name}")
    if inp.errand:
        details = _plain(json.dumps(inp.errand.details, ensure_ascii=False))
        about.append(f"The errand: {_plain(inp.errand.goal)}. Details: {details}")
    if inp.errand_type:
        about.append(
            "Fields of this errand: " + "; ".join(f"{f.name} = {f.ask}" for f in inp.errand_type.fields)
        )
        about.append("Rules: " + " ".join(inp.errand_type.guidance))
    if inp.person_name and inp.purpose in (*HER_CALLS, "inbound"):
        about += [*_known(_her_records(inp)), *_settled(inp.errands)]
    lines = []
    for number, turn in enumerate(inp.turns, 1):
        both = [t for t in dict.fromkeys((turn.original, turn.english)) if t]
        speaker = "AGENT" if turn.role == "agent" else "OTHER SIDE"
        lines.append(f"{number} {speaker}: " + _plain("  |  English: ".join(both)))
    return "\n".join(about) + "\n<call>\n" + "\n".join(lines) + "\n</call>"


def _shape(inp: ReadInput, her_call: bool) -> type[shapes.Call]:
    if inp.purpose == "inbound":
        return shapes.SaveHerCall if her_call else shapes.SaveUnknownCaller
    if inp.purpose == "ask_elder":
        return shapes.SaveErrandDetails
    return {
        "tell_elder": shapes.SaveTold,
        "tell_family": shapes.SaveFamilyCall,
        "ask_service": shapes.SaveServiceReply,
        "commit": shapes.SaveCommitReply,
    }[inp.purpose]


def _questions(inp: ReadInput, her_call: bool) -> dict[str, dict]:
    wanted = ["fraud", "emergency", *([] if her_call else ["orders"])]
    wanted += {"ask_elder": ["details_confirmed"], "commit": ["commit_confirmed"]}.get(inp.purpose, [])
    return {name: _noul(JUDGE["questions"][name]) for name in wanted}


def _noul(question: dict[str, str], **about: str) -> dict[str, Any]:
    return {
        "type": "noul",
        "instructions": question["ask"].format(**about),
        "criteria": {"true": question["yes"], "false": question["no"]},
    }


class _Lines:
    """Quotes lines of the call by number, so evidence is always something that was really said."""

    def __init__(self, turns: list[Turn], client, usage: list[Usage]) -> None:
        self.turns, self.client, self.usage = turns, client, usage

    def evidence(self, number: int | None, role: str | None = None) -> Evidence | None:
        if number is None or not 1 <= number <= len(self.turns):
            return None
        turn = self.turns[number - 1]
        original = turn.original or turn.english
        if not original or (role and turn.role != role):
            return None
        if not turn.english:
            turn.english, used = self.client.translate(original)
            self.usage.append(used)
        return Evidence(original=original, english=turn.english)


# ---- what is kept of their answers -------------------------------------------------


def _items(
    wishes: list[shapes.Wish], said: list[Turn], now: datetime, known: dict[str, list], number_ok
) -> list[Item]:
    """The wishes whose quote is really in what she said, once each."""
    items, keep, seen = [], [], set()
    for i, wish in enumerate(wishes):
        item = Item(type=wish.type, text=hide_text(wish.text)[:300])
        try:
            if wish.type == "errand":
                item.errand = _errand(
                    wish.errand or shapes.ErrandWish(kind="general", goal=wish.text), known, number_ok
                )
            elif wish.type == "reminder":
                item.reminder = _reminder(wish.reminder, now, known, number_ok)
            elif wish.type == "remember":
                item.memory = _memory(wish)
            elif wish.type == "change":
                item.change = _change(wish.change, now, known)
        except (ValueError, AttributeError):  # a part is missing or its time makes no sense: still answered
            item = Item(type="unsupported", text=item.text)
        if wish.type == "forget":
            item.memory_id = wish.memory_id if wish.memory_id in _ids(known["memory"]) else None
            item.reminder_id = wish.reminder_id if wish.reminder_id in _ids(known["reminders"]) else None
        if wish.after_item is not None and 0 <= wish.after_item < i:
            item.after_item = wish.after_item
        elif wish.after_errand_id in _ids(known["errands"]):
            item.after_errand_id = wish.after_errand_id
        item.evidence = Evidence(original=wish.quote, english=wish.quote)  # the caller puts the line here
        items.append(item)
        same = (wish.type, wish.quote.casefold())
        if same not in seen and quotes.find(wish.quote, said, "user"):
            keep.append(i)
            seen.add(same)
    return _only(items, keep)


def _only(items: list[Item], keep: list[int]) -> list[Item]:
    for i in keep:
        first = items[i].after_item
        items[i].after_item = keep.index(first) if first in keep else None
    return [items[i] for i in keep]


def _is_this_errand(item: Item, inp: ReadInput) -> bool:
    """Her answer about the errand of the call, taken for a second errand."""
    new, old = item.errand, inp.errand
    if not (new and old and inp.purpose in HER_CALLS) or new.kind != old.kind:
        return False
    if new.contact_id and old.contact_id and new.contact_id != old.contact_id:
        return False
    first = next(iter(old.details), None)
    return first is not None and quotes.same_thing(new.details.get(first, ""), " ".join(old.details.values()))


def _ids(rows: list) -> set[int]:
    return {row["id"] if isinstance(row, dict) else row.id for row in rows}


def _errand(wish: shapes.ErrandWish, known: dict[str, list], number_ok) -> ErrandDraft:
    types = errand_types.load()
    kind = types.get(wish.kind) or types["general"]
    fields = [field.name for field in kind.fields]
    details = {name: value for name, value in wish.details.items() if name in fields and value}
    if kind.kind == "general":
        details.setdefault("request", wish.goal)
    if wish.condition:
        details["condition"] = wish.condition[:200]
    contact_id = wish.contact_id if wish.contact_id in _ids(known["contacts"]) else None
    number = None if contact_id else _number(wish.contact_phone)
    return ErrandDraft(
        kind=kind.kind,
        goal=wish.goal[:300],
        details=details,
        contact_id=contact_id,
        contact_name=None if contact_id else wish.contact_name,
        contact_phone=number if number and number_ok(number) else None,
        wants=None if wish.wants == "question" else wish.wants,
        allowed=not wish.forbidden,
    )


def _reminder(wish: shapes.ReminderWish, now: datetime, known: dict[str, list], number_ok) -> ReminderDraft:
    at = _local(wish.at, now)
    if at <= now:
        if wish.repeat == "none":
            raise ValueError("that time has passed")
        at = _next(at, wish.repeat, now)
    return ReminderDraft(
        text=wish.text[:300],
        at=at,
        repeat=wish.repeat,
        ends_on=_day(wish.ends_on),
        task=_errand(wish.task, known, number_ok) if wish.task else None,
    )


def _next(at: datetime, repeat: str, now: datetime) -> datetime:
    day = at.day
    while at <= now:
        if repeat == "monthly":
            year, month = (at.year + 1, 1) if at.month == 12 else (at.year, at.month + 1)
            at = at.replace(year=year, month=month, day=min(day, monthrange(year, month)[1]))
        else:
            at += timedelta(days=7 if repeat == "weekly" else 1)
    return at


def _memory(wish: shapes.Wish) -> MemoryDraft:
    m = wish.memory
    return MemoryDraft(
        kind=m.kind, key=m.key[:80], value=m.value[:300], due_on=_day(m.due_on), expires_on=_day(m.expires_on)
    )


def _change(wish: shapes.ChangeWish, now: datetime, known: dict[str, list]) -> Change:
    details = dict(wish.details) if wish.action == "update" else {}
    if wish.action == "pause" and wish.until:
        details["until"] = _local(wish.until, now).isoformat()
    errand_id = wish.errand_id if wish.errand_id in _ids(known["errands"]) else None
    return Change(errand_id=errand_id, action=wish.action, details=details)


def _local(text: str, now: datetime) -> datetime:
    """A time she said, in her timezone."""
    moment = datetime.fromisoformat(text)
    return moment.astimezone(now.tzinfo) if moment.tzinfo else moment.replace(tzinfo=now.tzinfo)


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text[:10]) if text else None


def _number(text: str | None) -> str | None:
    try:
        return normal_number(text or "")
    except BadNumber:
        return None


def _heard_number(inp: ReadInput) -> str | None:
    """What the voice agent noted after reading it back; it counts only if 105B heard the same."""
    return _number(str(inp.output_variables.get("contact_phone") or ""))


def _said_price(said, inp: ReadInput) -> int | None:
    heard = quotes.said_amount(said.amount_rupees, inp.turns, "user")
    return round(said.amount_rupees * 100) if heard else None


def _said_time(said, inp: ReadInput) -> str | None:
    return said.when_text if quotes.said_when(said.when_text, inp.turns, "user") else None


def _service_reply(inp: ReadInput, said: shapes.SaveServiceReply) -> ServiceReply:
    reply = ServiceReply(result=said.result, answer=said.answer)
    if said.result == "call_later" and said.call_later_at:
        try:
            reply.call_later_at = _local(said.call_later_at, inp.now)
        except ValueError:
            pass  # no usable time: the agent picks one
    return reply


def _commit_reply(inp: ReadInput, said: shapes.SaveCommitReply, score: dict, lines: _Lines) -> CommitReply:
    """A price or a time counts only if the service said it, not our own agent."""
    price, when = _said_price(said, inp), _said_time(said, inp)
    reply = CommitReply(result=said.result, evidence=lines.evidence(said.result_line))
    if reply.result == "confirmed":
        if not rules.both(True, score, "commit_confirmed"):
            reply.result = "unclear"
        reply.amount_paise, reply.when_text = price, when
    elif reply.result != "unclear":
        cost = f"{price / 100:g} rupees" if price is not None else None
        reply.answer = ", ".join(filter(None, [said.what, cost, when])) or None
    return reply
