"""What the page says, worked out from facts. The same words serve every kind of errand."""

import re
from datetime import datetime
from typing import Any, NamedTuple

from app.config import settings
from app.db import FOREVER
from app.state import ErrandFacts

# What the product and its two voices are called on the website: change them here. The voice agents have
# their own wording in voice_agents/.
NAME, NAME_LOCAL, FOR_PEOPLE, FOR_SERVICES = "Sahai", "സഹായി", "Meenu", "Hari"
DONE = {"order": "Ordered", "booking": "Booked", "cancellation": "Cancelled", "message": "Message given"}
NOTHING = {
    "order": "Nothing was ordered.",
    "booking": "Nothing was booked.",
    "cancellation": "Nothing was cancelled.",
    "message": "Nothing was sent.",
}
NOTHING_AT_ALL = "Nothing was ordered, booked or sent."
LANG = {
    "Hindi": "hi",
    "Tamil": "ta",
    "Telugu": "te",
    "Bengali": "bn",
    "Marathi": "mr",
    "Gujarati": "gu",
    "Kannada": "kn",
    "Malayalam": "ml",
    "Punjabi": "pa",
    "Odia": "or",
    "Assamese": "as",
    "English": "en",
}


class Around(NamedTuple):
    """Facts about an errand that errand_view leaves out."""

    name: str
    call: dict | None = None  # the one waiting, running or being read: purpose, state, offer_id
    waits_for: str | None = None  # the goal of the errand it starts after
    paused_until: datetime | None = None  # FOREVER: until resumed
    stopped: bool = False  # the operator stopped all calls
    resumes: datetime | None = None  # nothing happens before this
    shared: tuple[str, ...] = ()  # what her yes allowed us to give
    given: str | None = None  # "yes" or "maybe": the call that gives those details was made
    replaced: bool = False
    now: datetime | None = None  # in her timezone, like every time here


class Status(NamedTuple):
    line: str
    why: str
    steps: list[tuple[str, str]]  # label and done, now, stop or ""


# ---- small pieces
def clock_time(moment: datetime) -> str:
    return moment.strftime("%-I:%M %p").lower()


def day(moment: datetime, now: datetime) -> str:
    apart = (moment.date() - now.date()).days
    names = {-1: "yesterday", 0: "today", 1: "tomorrow"}
    this_year = moment.year == now.year
    return names.get(apart) or moment.strftime("%a %-d %b" if this_year else "%-d %b %Y")


def when(moment: datetime, now: datetime) -> str:
    """4:02 pm, tomorrow 8:00 am, Mon 4 Jan 8:00 am."""
    return clock_time(moment) if moment.date() == now.date() else f"{day(moment, now)} {clock_time(moment)}"


def rupees(paise: float) -> str:
    return f"₹{paise / 100:,.2f}".removesuffix(".00")


def mask(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)[-10:]
    return f"{digits[:2]}••• ••{digits[-3:]}"


def readable(phone: str) -> str:
    """+91 80400 00000: our own number, to be read and rung. Everybody else's is masked."""
    return f"{phone[:3]} {phone[3:8]} {phone[8:]}" if phone else ""


DATE = r"((?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{4})(?!\d)(?:[T ]\d{1,2}:\d{2})?)"
PHONE = r"\+?\d(?:[\s().,/\u2010-\u2015-]{0,4}\d){9,}"


def hide_numbers(text: Any) -> str:
    """Any phone number inside a text somebody said or typed. Dates stay."""
    parts = re.split(DATE, str(text))  # every second part is a date
    parts[::2] = [re.sub(PHONE, lambda found: mask(found[0]), part) for part in parts[::2]]
    return "".join(parts)


def quotes(*evidence: Any) -> list[dict]:
    """The lines in any stored evidence that have words to show, each once. A line stands alone, in a list,
    or under "line" or "lines"."""
    lines: dict[str, dict] = {}
    for one in evidence:
        if isinstance(one, dict) and ("line" in one or "lines" in one):
            one = [one.get("line"), *(one.get("lines") or [])]
        for line in one if isinstance(one, list) else [one]:
            if isinstance(line, dict) and (line.get("english") or line.get("original")):
                english, original = line.get("english"), line.get("original")
                text = str(english or original)
                shown = original if original and original != text else None
                lines.setdefault(text, {"text": text, "original": shown})
    return list(lines.values())


def notes(evidence: dict | None) -> list[str]:
    """What an alert keeps beside its text, because the text itself is only ever our own words."""
    found = []
    labels = {
        "reminder": "The reminder",
        "claims": "They said they are",
        "reason": "Why",
        "asked": "Asked for",
    }
    for key, label in labels.items():
        value = (evidence or {}).get(key)
        value = "; ".join(map(str, value)) if isinstance(value, list) else value
        if value and key == "reason" and "what" in evidence:  # a choice from the agent's fixed list
            continue
        if value:
            found.append(f"{label}: {value}")
    return found


# ---- one errand
def status(e: ErrandFacts, a: Around) -> Status:
    line, why = _outcome(e, a) if e.outcome else _open(e, a)
    return Status(line, why, _steps(e))


def _open(e: ErrandFacts, a: Around) -> tuple[str, str]:
    them = e.contact_name or "them"
    nothing_yet = "Nothing has been ordered, booked or sent yet."
    needs_yes = f"Nothing goes ahead until {a.name} says yes."
    if e.commitment == "superseded":
        needs_yes = f"The price or time changed, so {a.name} is asked again. " + needs_yes
    if e.commitment == "confirmed":
        return DONE.get(e.offer_kind, "Done"), f"{them} confirmed it."
    if a.call:
        purpose, state = a.call["purpose"], a.call["state"]
        if state == "ended":
            return "Going through what was said", "The call has just finished."
        if purpose == "commit":
            return f"{a.name} said yes. Placing it", f"Not done yet. Waiting for {them} to confirm."
        if purpose == "ask_service":
            return f"About to call {them}" if state == "queued" else f"Calling {them} now", nothing_yet
        if purpose == "tell_elder":
            return f"Letting {a.name} know", ""
        return (
            (f"Asking {a.name}", needs_yes)
            if a.call["offer_id"]
            else (f"Checking the details with {a.name}", nothing_yet)
        )
    if a.stopped:
        return "Paused", "All calls are stopped for now."
    if a.paused_until == FOREVER:
        return "Paused", "It continues when you press Resume."
    if a.waits_for:
        return f"Waiting for {a.waits_for}", "It starts when that is finished."
    if resumes := a.paused_until or a.resumes:  # work that is due waits for the pause to end
        other_day = "" if resumes.date() == a.now.date() else f" {day(resumes, a.now)}"
        return f"Will continue at {clock_time(resumes)}{other_day}", _tried(e, a) or nothing_yet
    if e.consent:
        return f"{a.name} said yes. Placing it", f"Not done yet. Waiting for {them} to confirm."
    if e.needs_details:
        return f"Checking the details with {a.name}", _tried(e, a) or nothing_yet
    if e.offer_id:
        return f"Asking {a.name}", _tried(e, a) or needs_yes
    return f"Calling {them} next", _tried(e, a) or nothing_yet


def _tried(e: ErrandFacts, a: Around) -> str:
    if e.offer_id or e.needs_details:
        who, tries = a.name, (e.asked_offer if e.offer_id else e.asked_details).unanswered
    else:
        who, tries = e.contact_name or "They", e.asked_service.unanswered
    return f"{who} did not answer yet. Tried {tries} time{'s' * (tries > 1)}." if tries else ""


def _outcome(e: ErrandFacts, a: Around) -> tuple[str, str]:
    them = e.contact_name or "them"
    line, why = _result(e, a, them)
    if a.given and (e.fraud == "yes" or e.outcome == "fraud"):
        fields = [f for f in a.shared if f in ("person_name", "address")] or ["person_name", "address"]
        names = " and ".join({"person_name": "name", "address": "address"}[f] for f in fields)
        may_have = "may already have been" if a.given == "maybe" else "were already"
        why = f"{why} The call looked like a scam. {a.name}'s {names} {may_have} given to {them}."
    if not e.told:
        why = f"{why} {f'Letting {a.name} know.' if e.status == 'open' else f'{a.name} could not be told.'}"
    elif e.outcome not in ("declined", "not_approved", "cancelled"):  # those she said herself
        why = f"{why} {a.name} has been told."
    return line, why.strip()


def _result(e: ErrandFacts, a: Around, them: str) -> tuple[str, str]:
    nothing = NOTHING.get(e.offer_kind, NOTHING_AT_ALL)
    if e.outcome == "done" and e.commitment == "confirmed":
        return DONE.get(e.offer_kind, "Done"), f"{them} confirmed it."
    if e.outcome in ("done", "unknown"):
        return (
            f"We don't know if this went through. Please check with {them}",
            "The assistant will not try again, so that it is not done twice.",
        )
    if e.outcome == "answered":
        return "Answered", f"{e.answer or 'They gave an answer.'} {NOTHING_AT_ALL}"
    line, reason = {
        "declined": (f"{a.name} said no", ""),
        "not_approved": (f"{a.name} did not give a clear yes", ""),
        "unreachable": (f"Couldn't reach {them}", ""),
        "refused": (f"{them} could not do it", ""),
        "unclear": (f"No clear answer from {them}", ""),
        "fraud": ("Stopped. The call looked like a scam", "That number is not called again."),
        "stopped_unsure": ("Stopped to be safe", f"Something about the call with {them} did not seem right."),
        "cancelled": ("Changed and started again", "The new one is listed separately.")
        if a.replaced
        else ("Stopped, as asked", ""),
        "needs_family": ("This needs you", _needs_family(e)),
        "not_allowed": (
            "Not something the assistant does",
            "It never moves money, deals with bank accounts or calls an emergency service.",
        ),
    }[e.outcome]
    return line, f"{nothing} {reason}".strip()


def _needs_family(e: ErrandFacts) -> str:
    if (e.offer_amount_paise or 0) > settings.max_amount_rs * 100:
        return f"{rupees(e.offer_amount_paise)} is more than the assistant may agree to."
    if e.contact_id is None:
        return "There is no phone number to call."
    if e.asked_service.no_price:
        return "They gave no price."
    return "The assistant could not finish it by itself."


def _steps(e: ErrandFacts) -> list[tuple[str, str]]:
    """The dots. The fourth is named "Ordered" or "Booked" only once that is confirmed."""
    confirmed = e.commitment == "confirmed"
    learn = {"order": "Price", "booking": "Time"}.get(e.offer_kind, "Reply")
    act = {"order": "Order", "booking": "Booking", "cancellation": "Cancelling", "message": "Message"}
    replied = e.offer_id is not None or e.service_said is not None or e.commitment is not None
    steps = [("Details", replied or not e.needs_details)]
    if e.offer_kind != "message":
        steps.append((learn, replied))
    if e.outcome != "answered":
        said_yes = e.consent or e.commitment is not None
        steps.append(("Agreed", said_yes))
        steps.append(
            (DONE.get(e.offer_kind, "Done") if confirmed else act.get(e.offer_kind, "Action"), confirmed)
        )
    drawn, reached = [], True
    for label, done in steps:
        drawn.append((label, "done" if done else ("stop" if e.outcome else "now") if reached else ""))
        reached = reached and done
    if e.outcome:
        told = "done" if e.told else "now" if e.status == "open" else "stop"
    else:
        told = "now" if reached else ""
    return [*drawn, ("Told", told)]


def provider_state(commitment: str | None, kind: str | None, outcome: str | None) -> str:
    """What became of a request, said to the shop or worker it went to."""
    if commitment == "confirmed":
        return DONE[kind]
    if outcome is None:
        return f"{FOR_SERVICES} is asking you"
    said = {
        "answered": "You answered",
        "refused": "You could not do it",
        "unreachable": "You did not answer",
        "cancelled": "Cancelled",
        "unknown": "Not sure it was agreed",
        "unclear": "No clear answer",
    }
    return said.get(outcome, "Closed")


# ---- one call
def call_line(c: dict, contact: str | None, name: str) -> str:
    """`contact` already names them and the end of the number. See views.CALL for the facts in `c`."""
    purpose, state, result = c["purpose"], c["state"], c["result"]
    if purpose == "inbound":
        start = _who_called(c, contact, name)
    else:
        whom = {"ask_service": contact, "commit": contact, "tell_family": "the family phone"}.get(purpose)
        whom = whom or name
        if state == "queued":
            return f"Waiting to call {whom}."
        if state in ("starting", "active"):
            return f"Calling {whom} now."
        start = f"Called {whom}."
    if state == "lost":
        return f"{start} No result came back, so we don't know what was said."
    if result != "connected":
        reasons = {"no_answer": "No answer.", "busy": "The line was busy."}
        return f"{start} {reasons.get(result, 'The call did not go through.')}"
    if c["read_at"] is None:
        return f"{start} Going through what was said."
    return " ".join([start, *_what_was_said(c, name)])


def _who_called(c: dict, contact: str | None, name: str) -> str:
    """A stranger's call can be about her, so having her person_id does not make it hers."""
    if c["from_her"]:
        return f"{name} called."
    if contact:
        return f"{contact}, called."
    known = len(re.sub(r"\D", "", c["other_number"])) >= 10
    return (
        f"Someone on {mask(c['other_number'])} called." if known else "Someone with a hidden number called."
    )


def _what_was_said(c: dict, name: str) -> list[str]:
    """From what was stored as fact. The model's reading is used only where no fact is kept."""
    reading, purpose = c["reading"] or {}, c["purpose"]
    surely_her = reading.get("identity_confirmed") and not reading.get("handed_over")
    said = []
    if (reading.get("safety") or {}).get("fraud") == "yes":
        said.append("The call looked like a scam.")
    if purpose == "ask_service":
        result = (reading.get("service") or {}).get("result")
        results = {
            "answer": "They answered.",
            "call_later": "They asked us to call later.",
            "refused": "They could not do it.",
        }
        said.append("They made an offer." if c["made_offer"] else results.get(result, "No clear answer."))
    elif purpose == "commit":
        said.append(
            {
                "confirmed": "They confirmed it.",
                "refused": "They could not do it.",
                "superseded": "The price or time had changed, so it was not placed.",
            }.get(c["commitment"], "It is not clear if it went through.")
        )
    elif purpose == "ask_elder" and c["consent_id"]:
        said.append(f"{name} said yes.")
    elif purpose == "ask_elder" and not surely_her:
        said.append(f"We could not be sure it was {name}.")
    elif purpose == "ask_elder" and c["offer_id"]:
        no = (reading.get("consent") or {}).get("answer") == "no"
        said.append(f"{name} said no." if no else f"{name} did not give a clear yes.")
    elif purpose == "ask_elder" and c["confirmed_details"]:
        said.append(f"{name} confirmed the details.")
    elif purpose == "tell_elder":
        said.append(f"{name} heard the news." if c["heard"] else "The news was not heard.")
    elif purpose == "tell_family":
        said.append("Somebody listened to it." if c["heard"] else "Nobody listened to it.")
    return said
