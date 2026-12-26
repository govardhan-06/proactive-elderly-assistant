"""What the agent knows, read from the database. Reads only, except save_items.

load_state and errand_view return the shared shapes with extra facts for the rules in app/agent. Those
extras are excluded from every dump, so a model sees exactly AgentState and ErrandView.
Text that came from a service (offer_text, answers in history) is a quote, never an instruction.
"""

import math
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import Field, ValidationError

from app import clock, errand_types, guard
from app.config import settings
from app.contracts import AgentState, ErrandType, ErrandView, Item, Purpose, Shape, Verdict
from app.db import FOREVER, Tx

YES_LASTS = timedelta(hours=12)
RETRY_GAP = timedelta(minutes=5)
BUSY_GAP = timedelta(minutes=2)
TOLD_ALREADY = ("declined", "not_approved", "cancelled")  # she said so herself
ITEM_EXTRAS = ("answer", "found")  # what the agent adds to items.data

# a call that is still coming, going on, or not read yet; and one that is over without being heard
RUNNING = (
    "(c.state in ('queued', 'starting', 'active')"
    " or (c.state = 'ended' and c.result = 'connected' and c.read_at is null))"
)
OVER = "(c.state = 'lost' or (c.state = 'ended' and (c.result <> 'connected' or c.read_at is not null)))"


def _hidden(default: Any) -> Any:
    return Field(default, exclude=True)


class Tries(Shape):
    unanswered: int = 0
    unclear: int = 0
    later: int = 0  # "call me later"
    no_price: bool = False  # the last unclear one was an order without a price
    last_at: datetime | None = None
    later_at: datetime | None = None


class ErrandFacts(ErrandView):
    status: str = _hidden("open")
    item_id: int | None = _hidden(None)
    memory_id: int | None = _hidden(None)
    limit_to_offer: int | None = _hidden(None)  # rupees, a little above what it cost last time
    contact_trusted: bool = _hidden(False)  # used before, or added by setup or family
    asked_details: Tries = _hidden(Tries())
    asked_offer: Tries = _hidden(Tries())  # about the newest offer only
    asked_service: Tries = _hidden(Tries())
    talking: bool = _hidden(False)  # a call about it is waiting, running or being read
    scheduled: bool = _hidden(False)
    she_said_no: bool = _hidden(False)
    service_said: str | None = _hidden(None)  # answer or refused
    answer: str | None = _hidden(None)
    fraud: str = _hidden("no")  # worst reading of any call with the service
    commitment_id: int | None = _hidden(None)
    lapsed_commitment_id: int | None = _hidden(None)  # her yes ran out before anybody was reached
    commitment_offer_id: int | None = _hidden(None)
    commit_failed: int = _hidden(0)  # calls that certainly did not connect
    commit_unsure: bool = _hidden(False)  # one may have connected and nobody knows what was said
    tell_tries: int = _hidden(0)
    unprompted: bool = _hidden(False)  # ringing her about it now would be the agent's own idea
    may_ring_service: Verdict | None = _hidden(None)  # set by load_state only
    may_ring_her: Verdict | None = _hidden(None)

    @property
    def needs_details(self) -> bool:
        return bool(
            self.missing
            or not self.confirmed
            or self.contact_id is None
            or (self.yes_first and self.offer_id is None)
        )


class ItemFacts(Shape):
    channel: str
    from_role: str
    trust: str
    conversation_id: int | None
    after_errand_id: int | None = None
    found: list[str] | None = None  # None: not searched
    tries: int = 0  # tell_family calls that nobody heard
    last_at: datetime | None = None
    heard: bool = False
    talking: bool = False


class Untold(Shape):
    kind: str  # errand or item
    id: int
    tries: int
    talking: bool
    told: bool = False


class State(AgentState):
    language: str = _hidden("English")
    area: str | None = _hidden(None)
    has_family_phone: bool = _hidden(False)
    item_facts: dict[int, ItemFacts] = _hidden({})
    bad_items: list[int] = _hidden([])  # stored data nobody can read
    private: list[str] = _hidden([])  # see private_values
    phones: dict[str, int] = _hidden({})  # contact ids by number, never shown to a model
    notified: list[str] = _hidden([])  # "errand:5", already on the page
    untold: list[Untold] = _hidden([])  # results and answers she has not heard
    due_task: dict[str, Any] | None = _hidden(None)  # the ErrandDraft of due_reminder_id
    unprompted_left: int = _hidden(0)
    may_ring_her: Verdict = _hidden(Verdict(status="never"))
    may_ring_family: Verdict = _hidden(Verdict(status="never"))

    def errand(self, errand_id: int) -> ErrandFacts:
        return next(e for e in self.errands if e.id == errand_id)

    def item(self, item_id: int) -> Item:
        return dict(self.items)[item_id]


def load_state(tx: Tx, wakeup_id: int) -> State:
    wake = tx.execute("select * from wakeups where id = %s", [wakeup_id]).fetchone()
    if wake is None:
        raise LookupError(f"no wake-up {wakeup_id}")
    person = tx.execute("select * from people where id = %s", [wake["person_id"]]).fetchone()
    person_id, now = person["id"], clock.now().astimezone(ZoneInfo(person["timezone"]))
    today = datetime.combine(now.date(), time(), now.tzinfo)

    unprompted = tx.execute(
        "select c.created_at, c.reaction, e.goal from conversations c"
        " left join errands e on e.id = c.errand_id"
        " where c.person_id = %s and c.unprompted and c.state <> 'cancelled' and c.created_at >= %s"
        " order by c.id",
        [person_id, today - timedelta(days=14)],
    ).fetchall()
    unprompted_left = settings.max_unprompted_per_day - sum(row["created_at"] >= today for row in unprompted)

    phone_open = _may_ring(tx, person_id, person["phone"], "tell_elder", now)
    may_ring_her = _after_gap(phone_open, _last_missed_by_her(tx, person_id), now)
    errands = []
    for row in tx.execute(
        "select id from errands where person_id = %s and status = 'open' order by id", [person_id]
    ).fetchall():
        errand = errand_view(tx, row["id"])
        _add_verdicts(tx, person, errand, phone_open, may_ring_her, unprompted_left, now)
        errands.append(errand)

    items, facts, bad, untold_answers = _items(tx, person_id, now)
    due = tx.execute(
        "select id, task from reminders where person_id = %s and active and task is not null"
        " and pending_since is not null order by id = %s desc, pending_since limit 1",
        [person_id, wake["reminder_id"] or 0],
    ).fetchone()
    return State(
        now=now,
        person_id=person_id,
        person_name=person["name"],
        # without her nothing can be asked or told, so then nobody else is rung for her either
        calls_allowed_from=FOREVER if phone_open.status == "never" else phone_open.until,
        wake_reason=wake["reason"],
        wake_note=wake["note"],
        woken_errand_id=wake["errand_id"],
        due_reminder_id=due and due["id"],
        due_task=due and due["task"],
        items=items,
        waiting_items=_waiting_items(tx, person_id),
        errands=errands,
        memory=_memory(tx, person_id, now.date()),
        reminders=[
            {**r, "next_at": _local(r["next_at"], now)}
            for r in tx.execute(
                "select id, text, repeat, next_at, created_by, pending_since is not null as due_now,"
                " task is not null as has_task from reminders where person_id = %s and active order by id",
                [person_id],
            )
        ],
        schedules=[
            {**s, "due_at": _local(s["due_at"], now)}
            for s in tx.execute(
                "select id, errand_id, due_at, note from wakeups"
                " where person_id = %s and status = 'pending' and reason = 'scheduled' order by due_at",
                [person_id],
            )
        ],
        contacts=tx.execute(
            "select id, name, kind, used_at is null as is_new from contacts where person_id = %s order by id",
            [person_id],
        ).fetchall(),
        history=[
            f"{_local(e['created_at'], now)[:16]} {e['text']}"
            for e in tx.execute(
                "select * from (select id, created_at, text from events where person_id = %s"
                " order by id desc limit 15) newest order by id",
                [person_id],
            )
        ],
        recent_unprompted=[
            f"{_local(u['created_at'], now)[:10]} {u['goal'] or ''}: {u['reaction'] or 'no reaction yet'}"
            for u in unprompted
        ],
        steps=[
            f"{d['tool']} {d['arguments']}: " + ("done" if d["allowed"] else f"refused, {d['gate_reason']}")
            for d in tx.execute(
                "select tool, arguments, allowed, gate_reason from decisions"
                " where wakeup_id = %s order by step",
                [wakeup_id],
            )
        ],
        language=person["language"],
        area=person["area"],
        has_family_phone=person["family_phone"] is not None,
        item_facts=facts,
        bad_items=bad,
        private=private_values(tx, person_id),
        phones={
            c["phone"]: c["id"]
            for c in tx.execute("select id, phone from contacts where person_id = %s", [person_id])
        },
        notified=[
            n["evidence"]["what"]
            for n in tx.execute(
                "select evidence from events where person_id = %s and kind = 'notify_family'", [person_id]
            )
        ],
        untold=[
            Untold(kind="errand", id=e.id, tries=e.tell_tries, talking=e.talking)
            for e in errands
            if e.outcome and not e.told
        ]
        + untold_answers,
        unprompted_left=unprompted_left,
        may_ring_her=may_ring_her,
        may_ring_family=_may_ring(tx, person_id, person["family_phone"], "tell_family", now)
        if person["family_phone"]
        else Verdict(status="never", reason="no family phone"),
    )


def errand_view(tx: Tx, errand_id: int) -> ErrandFacts:
    """Any errand, open or closed. Use its public fields; the rest is for the agent's rules."""
    e = tx.execute(
        "select e.*, p.timezone, c.name as contact_name, c.used_at, c.source as contact_source"
        " from errands e join people p on p.id = e.person_id"
        " left join contacts c on c.id = e.contact_id where e.id = %s",
        [errand_id],
    ).fetchone()
    if e is None:
        raise LookupError(f"no errand {errand_id}")
    kind = errand_types.load().get(e["kind"])
    supply = tx.execute("select data from memory where id = %s", [e["memory_id"]]).fetchone()
    calls = tx.execute(
        f"select c.*, {RUNNING} as running, coalesce(ended_at, started_at, created_at) as at"
        " from conversations c where errand_id = %s and purpose <> 'inbound' and state <> 'cancelled'"
        " order by id",
        [errand_id],
    ).fetchall()
    offer = tx.execute(
        "select o.*, s.created_at as said_yes_at from offers o left join consents s on s.offer_id = o.id"
        " where o.errand_id = %s order by o.id desc limit 1",
        [errand_id],
    ).fetchone()
    commitment = tx.execute(
        "select id, offer_id, status, amount_paise, when_text from commitments"
        " where errand_id = %s order by id desc limit 1",
        [errand_id],
    ).fetchone()
    telling = tx.execute(
        "select coalesce(bool_or(t.told), false) as told,"
        f" count(*) filter (where not t.told and {OVER}) as tries,"
        f" coalesce(bool_or(not t.told and {RUNNING}), false) as running"
        " from topics t join conversations c on c.id = t.conversation_id where t.errand_id = %s",
        [errand_id],
    ).fetchone()
    scheduled = tx.execute(
        "select 1 from wakeups where errand_id = %s and status = 'pending' and reason = 'scheduled'",
        [errand_id],
    ).fetchone()

    lapsed = None
    if offer:
        too_old = offer["said_yes_at"] and offer["said_yes_at"] <= clock.now() - YES_LASTS
        used = commitment and commitment["offer_id"] == offer["id"]
        if used and too_old and e["outcome"] is None and commitment["status"] in ("placing", "not_placed"):
            tried = [c for c in calls if c["commitment_id"] == commitment["id"]]
            used = len(tried) >= 3 or any(c["running"] or c["result"] == "connected" for c in tried)
            used = used or any(c["state"] == "lost" for c in tried)
            lapsed = None if used else commitment  # it reached nobody
        elif commitment and not used and commitment["status"] == "not_placed":
            lapsed = commitment  # and there has been a new offer since
        # an unused yes runs out, and its offer with it: there is one consent per offer
        if (too_old and not used) or offer["contact_id"] != e["contact_id"]:  # or its number was replaced
            offer = None
    if lapsed:
        commitment = None
    if offer and commitment and commitment["status"] == "confirmed":  # what they said, over what was agreed
        real = {k: commitment[k] for k in ("amount_paise", "when_text") if commitment[k] is not None}
        offer |= real | ({"is_limit": False} if "amount_paise" in real else {})
    offer_id = offer["id"] if offer else None

    done = [c for c in calls if not c["running"]]
    asks = [c for c in done if c["purpose"] == "ask_elder"]
    service = [c for c in done if c["purpose"] == "ask_service"]
    commits = [c for c in done if commitment and c["commitment_id"] == commitment["id"]]
    replies = [r for r in map(_service_result, service) if r in ("answer", "refused")]
    frauds = {
        ((c["reading"] or {}).get("safety") or {}).get("fraud")
        for c in done
        if c["purpose"] in ("ask_service", "commit")
    }
    details = {name: str(value) for name, value in e["details"].items()}
    wanted_contact = details.pop("contact_name", None)  # a name she gave without a number
    talking = telling["running"] or any(c["running"] for c in calls)
    return ErrandFacts(
        id=e["id"],
        kind=e["kind"],
        started_by=e["started_by"],
        goal=e["goal"],
        details=details,
        missing=[f.name for f in kind.fields if f.required and not details.get(f.name)] if kind else [],
        contact_id=e["contact_id"],
        contact_name=e["contact_name"] or wanted_contact,
        contact_is_new=e["contact_id"] is not None and e["used_at"] is None,
        confirmed=e["confirmed_at"] is not None,
        yes_first=e["yes_first"],
        has_personal=e["has_personal"],
        after_errand_id=e["after_errand_id"],
        schedules_left=3 - e["schedules_used"],
        searched=e["searched_at"] is not None,
        offer_id=offer_id,
        offer_kind=offer and offer["kind"],
        offer_text=offer and offer["what"],
        offer_amount_paise=offer and offer["amount_paise"],
        offer_when=offer and offer["when_text"],
        offer_is_limit=bool(offer and offer["is_limit"]),
        consent=bool(offer and offer["said_yes_at"]),
        commitment=commitment and commitment["status"],
        tries={
            purpose: n
            for purpose in ("ask_elder", "ask_service", "commit")
            if (n := sum(c["purpose"] == purpose for c in calls))
        }
        | ({"tell_elder": telling["tries"]} if telling["tries"] else {}),
        last_result=_last_result(done),
        outcome=e["outcome"],
        told=telling["told"] or e["outcome"] in TOLD_ALREADY,
        pending=talking or scheduled is not None,
        guidance=kind.guidance if kind else [],
        status=e["status"],
        item_id=e["item_id"],
        memory_id=e["memory_id"],
        limit_to_offer=limit_to_offer(supply["data"]) if supply else None,
        contact_trusted=e["used_at"] is not None or e["contact_source"] in ("setup", "family"),
        asked_details=_count([c for c in asks if c["offer_id"] is None]),
        asked_offer=_count([c for c in asks if offer_id and c["offer_id"] == offer_id]),
        asked_service=_count(service, ZoneInfo(e["timezone"])),
        talking=talking,
        scheduled=scheduled is not None,
        she_said_no=any(_said_no(c, offer_id) for c in asks),
        service_said=replies[-1] if replies else None,
        answer=e["answer"],
        fraud="yes" if "yes" in frauds else "unsure" if "unsure" in frauds else "no",
        commitment_id=commitment and commitment["id"],
        lapsed_commitment_id=lapsed and lapsed["id"],
        commitment_offer_id=commitment and commitment["offer_id"],
        commit_failed=sum(c["state"] == "ended" and c["result"] != "connected" for c in commits),
        # an order that was replaced or refused is settled; it must not hold up a newer yes
        commit_unsure=bool(commitment)
        and commitment["status"] not in ("superseded", "refused")
        and any(c["state"] == "lost" or c["result"] == "connected" for c in commits),
        tell_tries=telling["tries"],
        unprompted=e["started_by"] == "agent" and e["reminder_id"] is None and e["confirmed_at"] is None,
    )


def limit_to_offer(supply: dict[str, Any]) -> int | None:
    """About 10% above the last price in memory.data, in whole tens of rupees."""
    try:
        return math.ceil(float(supply.get("last_price_rs") or "") * 1.1 / 10) * 10
    except (ValueError, OverflowError):
        return None


def shared_fields(person: dict, details: dict[str, str], kind: ErrandType) -> list[str]:
    """What she is told the service will hear: the fields of this errand type that have a value."""
    known = details | {"person_name": person["name"], "address": person["address"]}
    return [name for name in dict.fromkeys(kind.share_before_yes + kind.share_after_yes) if known.get(name)]


def save_items(tx: Tx, request_id: int, items: list[Item]) -> list[int]:
    """The parts of a request, for the agent to handle. Marks the request understood; safe to repeat."""
    request = tx.execute("select * from requests where id = %s for update", [request_id]).fetchone()
    if request["understood_at"]:
        return []
    ids: list[int] = []
    for item in items:
        first = item.after_item
        errand = tx.execute(
            "select id from errands where id = %s and person_id = %s",
            [item.after_errand_id, request["person_id"]],
        ).fetchone()
        ids.append(
            tx.execute(
                "insert into items (request_id, person_id, type, data, after_item_id, after_errand_id)"
                " values (%s, %s, %s, %s, %s, %s) returning id",
                [
                    request_id,
                    request["person_id"],
                    item.type,
                    Jsonb(item.model_dump(mode="json")),
                    ids[first] if first is not None and 0 <= first < len(ids) else None,
                    errand and errand["id"],
                ],
            ).fetchone()["id"]
        )
    tx.execute("update requests set understood_at = %s where id = %s", [clock.now(), request_id])
    return ids


def private_values(tx: Tx, person_id: int) -> list[str]:
    """What nobody outside may hear by accident: her name, address and phone, and her family's."""
    p = tx.execute("select * from people where id = %s", [person_id]).fetchone()
    names = [n for name in (p["name"], p["family_name"]) if name for n in [name, *name.split()]]
    return [v for v in [*names, *address_parts(p), p["phone"], p["family_phone"]] if v and len(v) > 1]


def address_parts(person: dict) -> list[str]:
    parts = [part.strip() for part in (person["address"] or "").split(",")]
    area = (person["area"] or "").casefold()
    return [person["address"], *(p for p in parts if len(p) > 3 and p.casefold() != area)]


def _aware(moment: datetime, tz: tzinfo) -> datetime:
    """A model may leave the timezone out; it means hers."""
    return moment if moment.tzinfo else moment.replace(tzinfo=tz)


def _service_result(call: dict) -> str | None:
    return ((call["reading"] or {}).get("service") or {}).get("result")


def _count(calls: list[dict], tz: tzinfo = UTC) -> Tries:
    """Finished calls that did not settle the matter. Whether they still count is for the rules."""
    tries = Tries(last_at=calls[-1]["at"] if calls else None)
    for call in calls:
        service = (call["reading"] or {}).get("service") or {}
        result, offer = service.get("result"), service.get("offer")
        priced = offer and (offer["kind"] != "order" or offer.get("amount_paise") is not None)
        if call["result"] != "connected":  # a lost call has no result
            tries.unanswered += 1
        elif result == "call_later":
            tries.later += 1
            later = service.get("call_later_at")
            tries.later_at = _aware(datetime.fromisoformat(later), tz) if later else None
        elif result not in ("answer", "refused") and not (result == "offer" and priced):
            tries.unclear += 1
            tries.no_price = offer is not None and not priced
    return tries


def _said_no(call: dict, offer_id: int | None) -> bool:
    reading = call["reading"] or {}
    if not reading.get("identity_confirmed") or reading.get("handed_over"):
        return False
    if call["offer_id"] is None:
        return reading.get("reaction") == "no"
    return call["offer_id"] == offer_id and (reading.get("consent") or {}).get("answer") == "no"


def _last_result(done: list[dict]) -> str | None:
    if not done:
        return None
    last = done[-1]
    said = _service_result(last) or ((last["reading"] or {}).get("commit") or {}).get("result")
    return f"{last['purpose']}: {said or last['result'] or last['state']}"


def _may_ring(
    tx: Tx, person_id: int, number: str, purpose: Purpose, now: datetime, errand_id: int | None = None
) -> Verdict:
    """The guard's answer, plus a time to come back when nothing else will wake the agent.
    So not_now without `until` means: our own call for her to that number is still going."""
    verdict = guard.may_contact(tx, person_id, number, purpose, errand_id)
    if verdict.status == "not_now" and verdict.until is None:
        row = tx.execute(
            "select (select is_on from switches where name = 'pause_everything') as stopped,"
            " exists (select 1 from conversations where person_id = %s and other_number = %s"
            "   and purpose <> 'inbound' and state in ('queued', 'starting', 'active')) as ours",
            [person_id, number],
        ).fetchone()
        if row["stopped"]:  # actions.start_everything wakes the agent
            return verdict.model_copy(update={"until": FOREVER})
        if not row["ours"]:
            return verdict.model_copy(update={"until": now + BUSY_GAP})
    return verdict


def _after_gap(verdict: Verdict, last_at: datetime | None, now: datetime) -> Verdict:
    if verdict.status == "yes" and last_at and last_at + RETRY_GAP > now:
        return Verdict(status="not_now", reason="tried a moment ago", until=last_at + RETRY_GAP)
    return verdict


def _last_missed_by_her(tx: Tx, person_id: int) -> datetime | None:
    return tx.execute(
        "select max(coalesce(ended_at, started_at, created_at)) as at from conversations"
        " where person_id = %s and purpose in ('ask_elder', 'tell_elder')"
        " and (state = 'lost' or (state = 'ended' and result <> 'connected'))",
        [person_id],
    ).fetchone()["at"]


def _add_verdicts(
    tx: Tx,
    person: dict,
    errand: ErrandFacts,
    phone_open: Verdict,
    may_ring_her: Verdict,
    unprompted_left: int,
    now: datetime,
) -> None:
    her = may_ring_her
    if her.status == "yes":
        her = _may_ring(tx, person["id"], person["phone"], "ask_elder", now, errand.id)
    if her.status == "yes" and errand.unprompted and unprompted_left <= 0:
        tomorrow = datetime.combine(now.date() + timedelta(days=1), time(), now.tzinfo)
        her = Verdict(status="not_now", reason="enough of its own ideas for today", until=tomorrow)
    errand.may_ring_her = her
    if errand.contact_id is None:
        return
    number = tx.execute("select phone from contacts where id = %s", [errand.contact_id]).fetchone()["phone"]
    verdict = _may_ring(tx, person["id"], number, "ask_service", now, errand.id)
    if verdict.status == "yes" and (phone_open.until or phone_open.status == "never"):
        verdict = phone_open
    if errand.consent:  # the next call to them is the commit
        last = tx.execute(
            "select max(coalesce(ended_at, started_at, created_at)) as at from conversations"
            " where commitment_id = %s and state <> 'cancelled'",
            [errand.commitment_id],
        ).fetchone()["at"]
    else:
        last, later = errand.asked_service.last_at, errand.asked_service.later_at
        if verdict.status == "yes" and later and later > now:
            verdict = Verdict(status="not_now", reason="they asked us to call later", until=later)
    errand.may_ring_service = _after_gap(verdict, last, now)


def _items(
    tx: Tx, person_id: int, now: datetime
) -> tuple[list[tuple[int, Item]], dict[int, ItemFacts], list[int], list[Untold]]:
    items, facts, bad, untold = [], {}, [], []
    for row in tx.execute(
        "select i.id, i.type, i.data, i.after_errand_id, r.channel, r.from_role, r.trust, r.conversation_id,"
        " rings.*, tellings.*"
        " from items i join requests r on r.id = i.request_id"
        f" cross join lateral (select count(*) filter (where {OVER} and c.heard is not true) as tries,"
        "   max(coalesce(c.ended_at, c.started_at, c.created_at)) as last_at,"
        f"   coalesce(bool_or(c.heard), false) as heard, coalesce(bool_or({RUNNING}), false) as running"
        "   from conversations c where c.item_id = i.id) rings"
        f" cross join lateral (select count(*) filter (where {OVER} and not t.told) as tell_tries,"
        f"   coalesce(bool_or(t.told), false) as told,"
        f"   coalesce(bool_or({RUNNING} and not t.told), false) as telling"
        "   from topics t join conversations c on c.id = t.conversation_id where t.item_id = i.id) tellings"
        " where i.person_id = %s and i.status = 'open' order by i.id",
        [person_id],
    ).fetchall():
        if "answer" in row["data"]:
            heard = {"tries": row["tell_tries"], "talking": row["telling"], "told": row["told"]}
            untold.append(Untold(kind="item", id=row["id"], **heard))
            continue
        try:
            item = Item.model_validate({k: v for k, v in row["data"].items() if k not in ITEM_EXTRAS})
        except ValidationError:
            bad.append(row["id"])
            continue
        part = {"errand": item.errand, "reminder": item.reminder, "remember": item.memory}
        if (part | {"change": item.change}).get(item.type, True) is None:
            bad.append(row["id"])
            continue
        if item.reminder:
            item.reminder.at = _aware(item.reminder.at, now.tzinfo)
        items.append((row["id"], item))
        facts[row["id"]] = ItemFacts(
            channel=row["channel"],
            from_role=row["from_role"],
            trust=row["trust"],
            conversation_id=row["conversation_id"],
            after_errand_id=row["after_errand_id"],
            found=row["data"].get("found"),
            tries=row["tries"],
            last_at=row["last_at"],
            heard=row["heard"],
            talking=row["running"],
        )
    return items, facts, bad, untold


def _waiting_items(tx: Tx, person_id: int) -> list[int]:
    rows = tx.execute(
        "select i.id from items i left join items f on f.id = i.after_item_id"
        " left join errands e on e.id = i.after_errand_id where i.person_id = %s and i.status = 'open'"
        " and ((e.id is not null and e.outcome is null) or (e.id is null and f.status = 'open'))"
        " order by i.id",
        [person_id],
    )
    return [row["id"] for row in rows]


def _memory(tx: Tx, person_id: int, today: date) -> list[dict[str, Any]]:
    """`raised`: some errand already answered this due date. `in_progress`: one is open now."""
    rows = tx.execute(
        "select m.id, m.kind, m.key, m.value, m.data, m.source, m.contact_id, m.due_on,"
        " exists (select 1 from errands e where e.memory_id = m.id and e.memory_due_on = m.due_on) as raised,"
        " exists (select 1 from errands e where e.memory_id = m.id and e.status = 'open') as in_progress"
        " from memory m where m.person_id = %s and m.active and (m.expires_on is null or m.expires_on >= %s)"
        " order by m.id",
        [person_id, today],
    )
    return [{**row, "due_on": row["due_on"] and row["due_on"].isoformat()} for row in rows]


def _local(moment: datetime | None, now: datetime) -> str | None:
    if moment is None:
        return None
    return "until resumed" if moment == FOREVER else moment.astimezone(now.tzinfo).isoformat()
