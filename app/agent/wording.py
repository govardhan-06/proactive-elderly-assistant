"""What a call may say, built from facts by code. No model writes any of it.

A service hears the request and nothing else until she has said yes; after it, only the fields she was
told would be shared, for that contact. Results and known_facts are only for calls to her.
"""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app import clock, errand_types
from app.contracts import ErrandType, Outgoing
from app.db import Tx
from app.state import (
    TOLD_ALREADY,
    ErrandFacts,
    address_parts,
    errand_view,
    limit_to_offer,
    private_values,
)

KNOWN_FACTS_LENGTH = 2000
DONE = {"order": "Ordered", "booking": "Booked", "cancellation": "Cancelled", "message": "Message given"}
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


class NothingToSay(Exception):
    """Everything this call was queued for has been told or withdrawn."""


def build(tx: Tx, conversation_id: int) -> Outgoing:
    """Late, when the call is about to be placed, so that a waiting call carries the newest results."""
    call = tx.execute("select * from conversations where id = %s", [conversation_id]).fetchone()
    person = tx.execute("select * from people where id = %s", [call["person_id"]]).fetchone()
    errand = errand_view(tx, call["errand_id"]) if call["errand_id"] else None
    agent, language, speaking_to = "elder", person["language"], person["name"]
    said = {"brief": "", "must_find_out": "", "may_share": "", "rules": "", "known_facts": ""}
    if call["purpose"] in ("ask_service", "commit"):
        agent, speaking_to = "connector", errand.contact_name
        said |= _to_service(tx, call, person, errand)
    elif call["purpose"] == "tell_family":
        language, speaking_to = person["family_language"], person["family_name"] or "the family"
        said["brief"] = _to_family(tx, call, person)
    else:
        cover(tx, conversation_id)
        news = _news(tx, conversation_id)
        if call["purpose"] == "ask_elder":
            said |= _question(errand, person)
        elif not news:
            raise NothingToSay
        said["brief"] = "\n".join(filter(None, [call_them(person), said["brief"], *news]))
        said["known_facts"] = known_facts(tx, person["id"])
    return Outgoing(
        ref=str(call["ref"]),
        agent=agent,
        to_number=call["other_number"],
        language=language,
        variables={"ref": str(call["ref"]), "purpose": call["purpose"], "speaking_to": speaking_to, **said},
        webhook_token="",
    )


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
        what = f"{DONE[errand.offer_kind]}: {offer_line(errand)}" if errand.offer_kind else "Done"
        return f"{what} ({contact})."
    if errand.outcome == "answered":
        return f"{contact} said: {errand.answer}"
    if errand.outcome == "unknown":
        return f"We do not know if this went through. Please check with {contact}."
    return f"{NOTHING_DONE[errand.outcome].format(contact=contact)} Nothing was ordered, booked or sent."


def offer_line(errand: ErrandFacts) -> str:
    if errand.offer_is_limit:
        most = errand.offer_amount_paise and f"up to {_terms('', '', errand.offer_amount_paise, None)}"
        return ", ".join(filter(None, [errand.offer_text, most, errand.offer_when]))
    return _terms(errand.offer_kind, errand.offer_text, errand.offer_amount_paise, errand.offer_when)


def mentions(text: str, values: list[str]) -> bool:
    return any(_pattern(value).search(text) for value in values)


def without(text: str, values: list[str]) -> str:
    for value in sorted(values, key=len, reverse=True):
        text = _pattern(value).sub("", text)
    return " ".join(text.split())


def phone_numbers(text: str) -> list[str]:
    """Every run of seven digits or more, however it is spaced. A date like 2027-01-31 is not one."""
    text = re.sub(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", "date", text)
    return re.findall(r"\+?\d(?:[\s().-]*\d){6,}", text)


def request_text(kind: ErrandType, details: dict[str, str]) -> str:
    """The only details a service may hear before she says yes."""
    return _fields(kind.share_before_yes, details)


def _pattern(value: str) -> re.Pattern:
    if value.startswith("+91"):  # however the ten digits are spaced
        return re.compile(r"[\s().-]*".join(value[3:]))
    return re.compile(rf"(?<!\w){re.escape(value)}(?!\w)", re.IGNORECASE)


def _fields(names: list[str], values: dict[str, str]) -> str:
    return "; ".join(f"{n.replace('_', ' ')}: {values[n]}" for n in names if values.get(n))


def _terms(kind: str, what: str, paise: int | None, when: str | None) -> str:
    price = "no price given" if paise is None else f"Rs {paise / 100:.2f}".removesuffix(".00")
    return ", ".join(filter(None, [what, None if kind == "message" else price, when]))


def _to_service(tx: Tx, call: dict, person: dict, errand: ErrandFacts) -> dict[str, str]:
    kind = errand_types.load()[errand.kind]
    rules = "\n".join(kind.guidance)
    request = "; ".join(
        filter(None, [request_text(kind, errand.details), errand.details.get("earlier_result")])
    )
    if call["purpose"] == "ask_service":
        if errand.has_personal:  # a new number: find out who they are before anything personal
            who = "Ask who they are, and whether they can take a message for a customer. Say nothing more."
            return {"brief": who, "must_find_out": "who they are; if they can take a message", "rules": rules}
        request = without(request, private_values(tx, person["id"]))
        return {
            "brief": f"Ask about this request, and promise nothing. {request}",
            "must_find_out": "; ".join(kind.find_out),
            "may_share": request,
            "rules": rules,
        }
    agreed = tx.execute(
        "select s.shared_fields, o.* from commitments m join consents s on s.id = m.consent_id"
        " join offers o on o.id = m.offer_id where m.id = %s",
        [call["commitment_id"]],
    ).fetchone()
    values = {**errand.details, "person_name": person["name"], "address": person["address"]}
    shared = _fields([f for f in kind.share_after_yes if f in agreed["shared_fields"]], values)
    if agreed["kind"] == "message":
        brief = f"Give this message: {request}"
        find_out = "that they understood the message"
    elif agreed["is_limit"]:
        most = (
            agreed["amount_paise"]
            and f"the total with delivery is Rs {agreed['amount_paise'] // 100} or less"
        )
        within = " and ".join(
            filter(None, [most, agreed["when_text"] and f"the time fits: {agreed['when_text']}"])
        )
        brief = (
            f"The customer wants this {agreed['kind']}: {request}. Ask for the total price and time first."
        )
        find_out = (
            "the total price with delivery; the day and time; a clear confirmation, or that none was made"
        )
        rules += (
            f"\nWITH A LIMIT. Place it in this call only if it is exactly this{within and ', and ' + within}."
            " Otherwise say please do not place it, note their price and time, and end."
            " Never tell them this limit."
        )
    else:
        terms = _terms(agreed["kind"], agreed["what"], agreed["amount_paise"], agreed["when_text"])
        brief = (
            f"The customer agreed to this {agreed['kind']}: {terms}. First check that it is still the same."
            f" If anything changed, say please do not place it, and end. If not, confirm it. {request}"
        )
        find_out = "a clear confirmation; the final price and time"
    return {
        "brief": brief,
        "must_find_out": find_out,
        "may_share": "; ".join(filter(None, [request, shared])),
        "rules": rules,
    }


def _question(errand: ErrandFacts, person: dict) -> dict[str, str]:
    kind = errand_types.load()[errand.kind]
    contact = errand.contact_name or "the service"
    said = {"rules": "\n".join(kind.guidance), "must_find_out": "a clear yes or no"}
    if errand.offer_id and not errand.needs_details:
        values = {**errand.details, "person_name": person["name"], "address": person["address"]}
        share = _fields(kind.share_after_yes, values)
        verb = "The message for" if errand.offer_kind == "message" else "The offer from"
        lines = [
            f"About: {errand.goal}.",
            f"{verb} {contact}: {offer_line(errand)}.",
            share and f"After a yes, {contact} will be told: {share}.",
            "Say all of this first. Then ask: shall I go ahead?",
        ]
        return said | {"brief": " ".join(filter(None, lines)), "may_share": share}
    new = errand.contact_is_new and not errand.contact_trusted
    asks = [field.ask for field in kind.fields if field.name in errand.missing]
    if errand.contact_id is None:
        who = f" for {contact}" if errand.contact_name else ""
        asks.append(f"Who should I ring{who}, and on which number? Read the number back digit by digit.")
    request = request_text(kind, errand.details) or errand.goal
    earlier = errand.details.get("earlier_result")
    go_ahead = _go_ahead_question(errand, kind, contact, person)
    lines = [
        f"About: {errand.goal}.",
        errand.unprompted and "The assistant is raising this by itself: ask first if they want it.",
        new and f"The number for {contact} is new. Say so, and ask if it is right.",
        *asks,
        earlier and f"{contact} will also be told: {earlier}.",
        f"Then ask: shall I call {contact} and {'pass on' if errand.yes_first else 'ask about'} this:"
        f" {request}?"
        if not go_ahead
        else f"What {contact} will hear: {request}. {go_ahead}",
    ]
    return said | {
        "brief": " ".join(filter(None, lines)),
        "must_find_out": "; ".join([*asks, "a clear yes or no"]),
    }


def _go_ahead_question(errand: ErrandFacts, kind: ErrandType, contact: str, person: dict) -> str | None:
    """One question instead of a second call: may it be placed at once, within a limit?"""
    if errand.yes_first or not errand.contact_trusted or not {"order", "booking"} & set(kind.commits):
        return None
    share = " and ".join(
        words
        for field, words in (("person_name", "their name"), ("address", "their address"))
        if field in kind.share_after_yes and person["name" if field == "person_name" else field]
    )
    told = f" {contact} will also be told {share}: say so before they answer." if share else ""
    if "order" in kind.commits:
        limit = errand.limit_to_offer
        ask = "" if limit else "Ask how much is fine at most. "
        amount = f"Rs {limit}" if limit else "that amount"
        question = f"{ask}Then ask: if it is up to {amount} in all, shall I just order it?"
    else:
        question = (
            f"Ask which days and times suit them. Then ask: if {contact} has one of those,"
            " shall I just book it?"
        )
    return (
        f"{question}{told} If they would rather hear the price or time first, that is fine:"
        f" offer to ask {contact} first."
    )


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
            lines.append(f"Tell them about: {errand.goal}. {outcome_line(errand)}")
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
        "select i.data->>'text' as text, r.trust from items i join requests r on r.id = i.request_id"
        " where i.id = %s",
        [call["item_id"]],
    ).fetchone()
    return family_message(person["name"], item["text"], item["trust"])


def family_message(name: str, text: str, trust: str) -> str:
    """The same words on the phone and on the page."""
    message = f"A message from {name}: {text}"
    if trust == "unverified":
        message += f" This came from a call using {name}'s number. Please ring them before acting on it."
    return message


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
        "select id, closed_at from errands where person_id = %s and not has_personal"
        " and (status = 'open' or closed_at >= %s)"
        " order by status desc, coalesce(closed_at, created_at) desc, id desc",
        [person_id, now - timedelta(days=30)],
    ).fetchall():
        errand = errand_view(tx, row["id"])
        status = outcome_line(errand) if errand.outcome else _progress(errand)
        lines.append(f"As of {_date(row['closed_at'] or now, now)}, {errand.goal}: {status}")
    return lines


def _progress(errand: ErrandFacts) -> str:
    contact = errand.contact_name or "the service"
    if errand.consent:
        return f"agreed, and it is being placed with {contact}. Not confirmed yet."
    if errand.offer_id:
        return "waiting for a yes or no. Nothing is ordered or booked yet."
    if errand.needs_details:
        return "some details still have to be checked."
    return f"asking {contact}. Nothing is ordered or booked yet."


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
    """So that she is not asked for what we know, and can say yes to a limit while she asks."""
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
        limit = limit_to_offer(m["data"])
        known += [f"from {m['shop']}"] if m["shop"] else []
        known += [f"limit to suggest: Rs {limit} in all"] if limit else []
        if known:
            lines.append(f"Usual order of {m['key']}: {', '.join(known)}")
    return lines


def _without_prices(line: str) -> str:
    money = r"(?:rs\.?|inr|₹|rupees?)"
    line = re.sub(rf",?\s*(?:{money}\s*\d[\d,.]*|\d[\d,.]*\s*{money}\b)", "", line, flags=re.IGNORECASE)
    return line.replace(", no price given", "")
