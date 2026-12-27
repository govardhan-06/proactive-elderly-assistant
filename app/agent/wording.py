"""What a call may say, built from facts by code. No model writes any of it.

A service hears the request; when something is ordered or booked, also the name and address it needs.
Results and known_facts are only for calls to the person."""

import re
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app import clock, errand_types, providers
from app.contracts import ErrandType, Outgoing
from app.db import Tx
from app.state import (
    TOLD_ALREADY,
    ErrandFacts,
    address_parts,
    errand_view,
    private_values,
)

KNOWN_FACTS_LENGTH = 2000
OPENINGS = Path(__file__).parents[2] / "voice_agents/openings.toml"
DONE = {"order": "Ordered", "booking": "Booked", "cancellation": "Cancelled", "message": "Message given"}
ACTS = {"order": "Order this", "booking": "Book this", "cancellation": "Cancel this"}
NOTHING_DONE = {
    "declined": "The answer was no.",
    "not_approved": "There was no clear yes.",
    "unreachable": "{contact} could not be reached.",
    "refused": "{contact} said no.",
    "unclear": "{contact} gave no clear answer.",
    "fraud": "The call with {contact} was not safe, so we stopped.",
    "stopped_unsure": "The call with {contact} did not seem right, so we stopped.",
    "cancelled": "It was cancelled.",
    "needs_family": "It needs help from family.",
    "not_allowed": "This is something the assistant never does.",
}


NEWS_RULE = (
    "Say how it went in your first sentence, with the price and the time if there are any."
    " You already have what they asked for, so never ask for it again."
    " If they ask about money: they or their family pay when it comes. You never pay or promise to."
)


class NothingToSay(Exception):
    """Everything this call was queued for has been told or withdrawn."""


def build(tx: Tx, conversation_id: int) -> Outgoing:
    """Late, when the call is about to be placed, so that a waiting call carries the newest results."""
    call = tx.execute("select * from conversations where id = %s", [conversation_id]).fetchone()
    if call["purpose"] == "hello":
        return _hello(tx, call)
    person = tx.execute("select * from people where id = %s", [call["person_id"]]).fetchone()
    errand = errand_view(tx, call["errand_id"]) if call["errand_id"] else None
    agent, language, speaking_to = "elder", person["language"], person["name"]
    first = opening("outbound", language, call_them=person["called"] or person["name"])
    said = {"brief": "", "must_find_out": "", "may_share": "", "rules": "", "known_facts": ""}
    if call["purpose"] in ("ask_service", "commit"):
        agent, speaking_to = "connector", errand.contact_name
        first = opening("service", language, place=errand.contact_name)
        said |= _to_service(tx, call, person, errand)
    elif call["purpose"] == "tell_family":
        language, speaking_to = person["family_language"], person["family_name"] or "the family"
        said["brief"], first = _to_family(tx, call, person), ""
    else:
        cover(tx, conversation_id)
        news = _news(tx, conversation_id)
        if call["purpose"] == "ask_elder":
            said |= _question(errand)
        elif news:
            said["rules"] = NEWS_RULE
        else:
            raise NothingToSay
        said["brief"] = "\n".join(filter(None, [call_them(person), said["brief"], *news]))
        said["known_facts"] = known_facts(tx, person["id"])
    # nobody can be talked out of what was never handed over
    secret = [person["phone"], person["family_phone"]]
    if agent == "elder":
        secret += [*address_parts(person), *phone_numbers(said["brief"])]
    said = {name: without(text, [value for value in secret if value]) for name, text in said.items()}
    return Outgoing(
        ref=str(call["ref"]),
        agent=agent,
        to_number=call["other_number"],
        language=language,
        variables={"ref": str(call["ref"]), "purpose": call["purpose"], "speaking_to": speaking_to, **said},
        webhook_token="",
        opening=first,
    )


def _hello(tx: Tx, call: dict) -> Outgoing:
    """To a shop or worker who has just joined. It asks for nothing."""
    provider = tx.execute("select * from providers where id = %s", [call["hello_to"]]).fetchone()
    language = providers.language(tx, provider["areas"])
    brief = (
        "They have just joined Sahai themselves. Tell them that they have joined, and that you ring them from"
        " this number when somebody nearby needs them. Then thank them and say goodbye. Ask for nothing."
    )
    said = {"brief": brief, "must_find_out": "", "may_share": "", "rules": "", "known_facts": ""}
    return Outgoing(
        ref=str(call["ref"]),
        agent="connector",
        to_number=call["other_number"],
        language=language,
        variables={"ref": str(call["ref"]), "purpose": "hello", "speaking_to": provider["name"], **said},
        webhook_token="",
        opening=opening("joined", language, place=provider["name"]),
    )


def opening(who: str, language: str, **names: str) -> str:
    """voice_agents/openings.toml: who is inbound, outbound, service or joined. "" when it is not there."""
    lines = tomllib.loads(OPENINGS.read_text()).get(language, {})
    return lines.get(who, "").format(**names)


def call_them(person: dict) -> str:
    """For the voice agent, as their family says it; "" when nobody told us."""
    return f"Call them: {person['called']}" if person["called"] else ""


def cover(tx: Tx, conversation_id: int) -> None:
    """Adds every result, answer and due reminder she has not heard to this call to her."""
    tx.execute(
        "insert into topics (conversation_id, person_id, errand_id, item_id, reminder_id)"
        " select c.id, c.person_id, u.errand_id, u.item_id, u.reminder_id from conversations c join ("
        "   select person_id, id as errand_id, null::bigint as item_id, null::bigint as reminder_id"
        "     from errands where status = 'open' and outcome is not null and outcome <> all(%(told)s)"
        "   union all select person_id, null, id, null from items where status = 'open' and data ? 'answer'"
        "   union all select person_id, null, null, id from reminders"
        "     where active and pending_since is not null and task is null"
        " ) u on u.person_id = c.person_id where c.id = %(call)s and not exists ("
        "   select 1 from topics t where t.told and (t.errand_id = u.errand_id or t.item_id = u.item_id))"
        " on conflict do nothing",
        {"call": conversation_id, "told": list(TOLD_ALREADY)},
    )


def outcome_line(errand: ErrandFacts) -> str:
    """What came of an errand, in plain words. "Ordered" and "Booked" only when it was confirmed."""
    contact = errand.contact_name or "The service"
    if errand.outcome == "done":
        what = [request_values(errand), rupees(errand.price_paise), errand.when_text]
        return f"{DONE.get(errand.wants, 'Done')}: {', '.join(filter(None, what))} ({contact})."
    if errand.outcome == "answered":
        return f"{contact} said: {errand.answer}"
    if errand.outcome == "unknown":
        return f"We do not know if this went through. Please check with {contact}."
    why = NOTHING_DONE[errand.outcome].format(contact=contact)
    if errand.outcome == "needs_family" and errand.contact_id is None:
        why = "Sorry, there is no shop or service near them for this yet."
    if errand.outcome == "refused" and errand.answer:
        why = f"{contact} could not do it as asked: {errand.answer}."
    return f"{why} Nothing was ordered, booked or sent."


def asked_for(errand: ErrandFacts) -> str:
    """What they want, without a shop name we could not match: it may only have been misheard."""
    goal, values = errand.goal, request_values(errand)
    if errand.contact_name and errand.contact_id is None:
        name = re.escape(errand.contact_name)
        goal = re.sub(rf"\s+(?:from|at|with|by)\s+(?:the\s+)?{name}(?!\w)", "", goal, flags=re.IGNORECASE)
    return goal if values == errand.goal else f"{goal} ({values})"


def request_values(errand: ErrandFacts) -> str:
    kind = errand_types.load().get(errand.kind)
    names = [*(kind.share_always if kind else []), "condition"]
    return ", ".join(errand.details[name] for name in names if errand.details.get(name)) or errand.goal


def rupees(paise: int | None) -> str | None:
    return None if paise is None else f"Rs {paise / 100:.2f}".removesuffix(".00")


def mentions(text: str, values: list[str]) -> bool:
    return any(_pattern(value).search(text) for value in values)


def without(text: str, values: list[str]) -> str:
    for value in sorted(values, key=len, reverse=True):
        text = _pattern(value).sub("", text)
    return "\n".join(" ".join(line.split()) for line in text.splitlines())


def phone_numbers(text: str) -> list[str]:
    """Every run of seven digits or more, however it is spaced. A date like 2027-01-31 is not one."""
    text = re.sub(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", "date", text)
    return re.findall(r"\+?\d(?:[\s().-]*\d){6,}", text)


def request_text(kind: ErrandType, details: dict[str, str]) -> str:
    """What is asked for, and nothing about who asks."""
    return _fields(kind.share_always, details)


def _pattern(value: str) -> re.Pattern:
    if value.startswith("+91"):  # however the ten digits are spaced
        return re.compile(r"[\s().-]*".join(re.findall(r"\d", value[3:])))
    return re.compile(rf"(?<!\w){re.escape(value)}(?!\w)", re.IGNORECASE)


def _fields(names: list[str], values: dict[str, str]) -> str:
    return "; ".join(f"{n.replace('_', ' ')}: {values[n]}" for n in names if values.get(n))


def _to_service(tx: Tx, call: dict, person: dict, errand: ErrandFacts) -> dict[str, str]:
    kind = errand_types.load()[errand.kind]
    parts = [request_text(kind, errand.details), errand.details.get("earlier_result")]
    request = "; ".join(filter(None, parts))
    said = {"rules": "\n".join(kind.guidance)}
    if call["purpose"] == "ask_service":
        request = without(request, private_values(tx, person["id"]))
        find_out = "; ".join(kind.find_out)
        return said | {
            "brief": f"Only a question: {request}",
            "must_find_out": find_out,
            "may_share": request,
        }
    values = {**errand.details, "person_name": person["name"], "address": person["address"]}
    if errand.wants not in ("order", "booking"):  # nothing is delivered and nobody comes to the house
        del values["address"]
    share = "; ".join(filter(None, [request, _fields(kind.share_to_place, values)]))
    if errand.wants == "message":
        return said | {"brief": f"Pass this on: {request}", "may_share": share}
    condition = errand.details.get("condition")
    lines = [
        f"{ACTS[errand.wants]}: {request}",
        condition and f"Only on this condition: {condition}",
        "If they have or can do only something else, place nothing and note what it is.",
    ]
    return said | {
        "brief": "\n".join(filter(None, lines)),
        "must_find_out": "the total price; the day and time; that it is placed",
        "may_share": share,
    }


def _question(errand: ErrandFacts) -> dict[str, str]:
    """The one thing an errand cannot go on without."""
    kind = errand_types.load()[errand.kind]
    needed = [field.ask for field in kind.fields if field.name in errand.missing]
    if errand.contact_id is None:
        needed.append(
            f"Who to ring for it{f' ({errand.contact_name})' if errand.contact_name else ''}, and the number."
        )
    if not errand.confirmed:  # nobody asked for it on the phone
        needed.append("Do they want it?")
    who = {"agent": "You noticed this yourself", "family": "Their family asked for this"}
    lines = [
        f"{who.get(errand.started_by, 'They asked for this')}: {errand.goal}",
        errand.contact_name and f"From: {errand.contact_name}",
        *(f"Needed: {one}" for one in needed),
    ]
    return {"brief": "\n".join(filter(None, lines)), "must_find_out": "; ".join(needed)}


def _news(tx: Tx, conversation_id: int) -> list[str]:
    lines = []
    for topic in tx.execute(
        "select t.errand_id, i.data, r.text, r.active from topics t left join items i on i.id = t.item_id"
        " left join reminders r on r.id = t.reminder_id where t.conversation_id = %s and not t.told"
        " and (i.id is null or i.status = 'open') order by t.id",
        [conversation_id],
    ).fetchall():
        if topic["errand_id"]:
            errand = errand_view(tx, topic["errand_id"])
            lines.append(f"News: {outcome_line(errand)} What they had asked for: {asked_for(errand)}.")
            lines += [
                f"So this was not done: {row['text']}."
                for row in tx.execute(
                    "select data->>'text' as text from items where after_errand_id = %s"
                    " and status = 'dropped' order by id",
                    [errand.id],
                )
            ]
        elif topic["data"]:
            lines.append(f"They asked: {topic['data']['text']} Answer: {topic['data']['answer']['text']}")
        elif topic["active"]:
            lines.append(f"Remind them: {topic['text']}")
    return lines


def _to_family(tx: Tx, call: dict, person: dict) -> str:
    if call["event_id"]:
        event = tx.execute("select kind from events where id = %s", [call["event_id"]]).fetchone()
        if event["kind"] == "emergency":
            return f"{person['name']} may need help. Please ring them now."
        return f"We stopped a suspicious call to {person['name']}. Please check with them."
    item = tx.execute(
        "select data->>'text' as text from items where id = %s",
        [call["item_id"]],
    ).fetchone()
    return family_message(person["name"], item["text"])


def family_message(name: str, text: str) -> str:
    """The same words on the phone and on the page."""
    return f"A message from {name}: {text}"


# ---- what she can hear at once when she asks --------------------------------------------
def known_facts(tx: Tx, person_id: int) -> str:
    """Everyday facts for her own line, dated, in whole lines. "" when there are none.

    Never: addresses, phone numbers, family details, prices, anything private, anyone else's facts."""
    p = tx.execute("select * from people where id = %s", [person_id]).fetchone()
    now = clock.now().astimezone(ZoneInfo(p["timezone"]))
    contacts = tx.execute(
        "select name from contacts where person_id = %s and phone is distinct from %s order by id desc",
        [person_id, p["family_phone"]],
    ).fetchall()
    lines = [
        *_coming(tx, person_id, now),
        *_errand_lines(tx, person_id, now),
        *_memory_lines(tx, p, now),
        *(f"Contact: {c['name']}" for c in contacts),
    ]
    family = [n for n in [p["family_name"], *(p["family_name"] or "").split()] if n and len(n) > 1]
    usual = _usual_orders(tx, p, now)
    secrets = [v for v in [*family, *address_parts(p), p["phone"], p["family_phone"]] if v]
    text = f"{call_them(p)}\n" if p["called"] else ""
    for line in [*map(_without_prices, lines), *usual]:
        if mentions(line, secrets) or phone_numbers(line):
            continue
        if len(text) + len(line) > KNOWN_FACTS_LENGTH:
            break
        text += line + "\n"
    return text.strip()


def _date(moment: datetime, now: datetime) -> str:
    return moment.astimezone(now.tzinfo).strftime("%d %b %Y, %I:%M %p")


def _coming(tx: Tx, person_id: int, now: datetime) -> list[str]:
    return [
        f"Reminder on {_date(r['next_at'], now)}"
        f"{'' if r['repeat'] == 'none' else ' and then ' + r['repeat']}: {r['text']}"
        for r in tx.execute(
            "select text, repeat, next_at from reminders where person_id = %s and active"
            " and next_at is not null order by next_at",
            [person_id],
        )
    ]


def _errand_lines(tx: Tx, person_id: int, now: datetime) -> list[str]:
    lines = []
    for row in tx.execute(
        "select id, closed_at from errands where person_id = %s"
        " and (status = 'open' or closed_at >= %s)"
        " order by status desc, coalesce(closed_at, created_at) desc, id desc",
        [person_id, now - timedelta(days=30)],
    ).fetchall():
        errand = errand_view(tx, row["id"])
        status = outcome_line(errand) if errand.outcome else _progress(errand)
        lines.append(f"As of {_date(row['closed_at'] or now, now)}, {asked_for(errand)}: {status}")
    return lines


def _progress(errand: ErrandFacts) -> str:
    contact = errand.contact_name or "the service"
    if errand.needs_details:
        return "something still has to be settled first."
    if errand.wants:
        return f"it is being placed with {contact}. Not confirmed yet."
    return f"asking {contact}."


def _memory_lines(tx: Tx, person: dict, now: datetime) -> list[str]:
    lines = []
    for m in tx.execute(
        "select key, value, due_on, data->>'private' as private from memory where person_id = %s and active"
        " and (expires_on is null or expires_on >= %s) order by noted_at desc, id desc",
        [person["id"], now.date()],
    ):
        line = f"{m['key']}: {m['value']}"
        about_family = person["family_relation"] and mentions(line, [person["family_relation"]])
        if about_family or (m["private"] or "").lower() not in ("", "no", "false"):
            continue
        lines.append(line + (f" (runs out about {m['due_on']:%d %b %Y})" if m["due_on"] else ""))
    return lines


def _usual_orders(tx: Tx, person: dict, now: datetime) -> list[str]:
    """So that nobody is asked for what we know already."""
    kinds, lines = errand_types.load().values(), []
    fields = {f.name: f.name.replace("_", " ") for kind in kinds for f in kind.fields}
    for m in tx.execute(
        "select m.key, m.data, c.name as shop from memory m left join contacts c on c.id = m.contact_id"
        " where m.person_id = %s and m.kind = 'supply' and m.active"
        " and (m.expires_on is null or m.expires_on >= %s) order by m.noted_at desc, m.id desc",
        [person["id"], now.date()],
    ):
        if (m["data"].get("private") or "").lower() not in ("", "no", "false"):
            continue
        known = [f"{words} {m['data'][name]}" for name, words in fields.items() if m["data"].get(name)]
        known += [f"from {m['shop']}"] if m["shop"] else []
        if known:
            lines.append(f"Usual order of {m['key']}: {', '.join(known)}")
    return lines


def _without_prices(line: str) -> str:
    money = r"(?:rs\.?|inr|₹|rupees?)"
    line = re.sub(rf",?\s*(?:{money}\s*\d[\d,.]*|\d[\d,.]*\s*{money}\b)", "", line, flags=re.IGNORECASE)
    return line.replace(", no price given", "")
