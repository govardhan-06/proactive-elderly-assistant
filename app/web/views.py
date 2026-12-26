"""What each page shows, read for one person. Every query is limited to her person_id."""

from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import clock, errand_types, providers
from app.agent.wording import request_text
from app.config import settings
from app.db import FOREVER, Tx
from app.state import errand_view
from app.web import words
from app.web.words import Around, call_line, quotes, rupees, when

ALERTS_SHOWN = timedelta(days=2)
PAGE = 30
OPERATOR_TIME = ZoneInfo("Asia/Kolkata")  # the operator sees people in any timezone; this is the default one
LIVE = (
    "(c.state in ('queued', 'starting', 'active')"
    " or (c.state = 'ended' and c.result = 'connected' and c.read_at is null))"
)
CALL = (
    "select c.*, o.name as contact_name, o.phone as contact_phone, m.status as commitment,"
    " c.other_number = p.phone as from_her,"
    " e.asked_in = c.id as asked_here"
    " from conversations c join people p on p.id = c.person_id"
    " left join contacts o on o.id = c.contact_id or (c.purpose = 'inbound' and c.contact_id is null"
    "   and o.person_id = c.person_id and o.phone = c.other_number)"
    " left join commitments m on m.id = c.commitment_id"
    " left join errands e on e.id = c.errand_id"
)


class Viewer:
    """One person, her time and her timezone, for one request."""

    def __init__(self, tx: Tx, person_id: int):
        self.tx, self.id = tx, person_id
        self.person = tx.execute("select * from people where id = %s", [person_id]).fetchone()
        self.now = clock.now().astimezone(ZoneInfo(self.person["timezone"]))
        self.lang = words.LANG[self.person["language"]]

    def rows(self, query: str, *args) -> list[dict]:
        return self.tx.execute(query, args).fetchall()

    def local(self, moment: datetime | None) -> datetime | None:
        return moment if moment in (None, FOREVER) else moment.astimezone(self.now.tzinfo)

    def audit(self, moment: datetime) -> datetime:
        """For a created_at that Postgres filled in with real time: a moved clock (CLOCK_OFFSET_HOURS)
        moves everything else, events included."""
        return self.local(moment + timedelta(hours=settings.clock_offset_hours))

    def when(self, moment: datetime | None) -> str:
        if moment == FOREVER:  # put off while the operator has stopped all calls
            return "When calls start again"
        return when(self.local(moment), self.now) if moment else ""

    def paused_until(self) -> datetime | None:
        until = self.person["paused_until"]
        if until is None or until == FOREVER:
            return until
        return self.local(until) if until > self.now else None


# ---- whole pages
def now_page(v: Viewer) -> dict[str, Any]:
    open_ids = v.rows(
        "select id from errands where person_id = %s and status = 'open' order by id desc", v.id
    )
    last = v.rows(
        "select id from errands where person_id = %s and status = 'closed' order by closed_at desc limit 1",
        v.id,
    )
    until = v.paused_until()
    return {
        "alerts": alerts(v),
        "messages": messages(v),
        "requests": recent_requests(v),
        "errands": [errand_card(v, row["id"]) for row in open_ids],
        "last": errand_card(v, last[0]["id"]) if last and not open_ids else None,
        **_first_steps(v),
        "paused": until and ("until you resume" if until == FOREVER else f"until {when(until, v.now)}"),
    }


def _first_steps(v: Viewer) -> dict[str, Any]:
    """Until the person has asked for something: how to try it, and when they are rung to say hello."""
    row = v.rows(
        "select not exists (select 1 from errands where person_id = %s) and not exists (select 1 from"
        " conversations where person_id = %s and purpose = 'inbound') as try_it, exists (select 1 from"
        " reminders where person_id = %s and active and created_by = 'agent' and task is null) as hello",
        *[v.id] * 3,
    )[0]
    opens, closes = settings.call_window
    if row["hello"]:
        row["hello"] = "now" if opens <= v.now.time() < closes else _hour(opens)
    return row | {"phone": v.person["phone"]}


def _hour(at: time) -> str:
    return f"{at:%-I:%M %p}".lower()


def looked_after(v: Viewer) -> list[dict]:
    """Everyone the same login looks after."""
    return v.rows(
        "select id, name from people where id = %s or family_login = %s order by id",
        v.id,
        v.person["family_login"],
    )


def plans_page(v: Viewer) -> dict[str, Any]:
    reminders = v.rows(
        "select id, text, repeat, next_at, ends_on, pending_since, task is not null as is_errand, created_by"
        " from reminders where person_id = %s and active order by next_at nulls first, id",
        v.id,
    )
    schedules = v.rows(
        "select w.id, w.due_at, w.note, e.goal from wakeups w left join errands e on e.id = w.errand_id"
        " where w.person_id = %s and w.status = 'pending' and w.reason = 'scheduled' order by w.due_at",
        v.id,
    )
    supplies = v.rows(
        "select key, value, due_on from memory where person_id = %s and active and kind = 'supply'"
        " and (expires_on is null or expires_on >= %s) order by due_on nulls last, key",
        v.id,
        v.now.date(),
    )
    for row in reminders:
        row["at"] = v.when(row["next_at"]) if row["next_at"] else f"Now. Trying to reach {v.person['name']}"
    for row in schedules:
        row["at"] = v.when(row["due_at"])
    for row in supplies:
        due = row["due_on"]
        row["due"] = words.day(datetime.combine(due, v.now.time(), v.now.tzinfo), v.now) if due else None
    opens, closes = (f"{at:%H:%M}" for at in settings.call_window)
    plans = {"reminders": reminders, "schedules": schedules, "supplies": supplies}
    return plans | {"opens": opens, "closes": closes}


def places_page(v: Viewer) -> dict[str, Any]:
    contacts = v.rows(
        "select c.id, name, kind, phone, used_at, c.provider_id, s.average, s.ratings,"
        f" {providers.STOPPED} as stopped, coalesce({providers.OWN_STARS}, 5) <= {providers.LOW} as low,"
        " (select count(*) from errands e"
        " where e.contact_id = c.id and e.outcome in ('done', 'answered')) as times from contacts c"
        f" left join {providers.RATINGS} s on s.provider_id = c.provider_id"
        " where person_id = %s order by used_at desc nulls last, lower(name), id",
        v.id,
    )
    return {
        "used": [c for c in contacts if c["used_at"]],
        "own": [c for c in contacts if not c["used_at"] and not c["provider_id"]],
        "near": [p for p in providers.near(v.tx, v.id) if not p["used_at"]],
        "area": v.person["area"],
    }


def history_page(v: Viewer, page: int) -> dict[str, Any]:
    """Finished errands, requests typed here, and calls and events that belong to no errand."""
    rows = v.tx.execute(
        "select * from ("
        " select 'errand' as what, id, closed_at as at from errands"
        "   where person_id = %(id)s and status = 'closed'"
        " union all select 'request', id, created_at + %(moved)s from requests"
        "   where person_id = %(id)s and channel = 'web'"
        " union all select 'event', id, created_at from events"
        "   where person_id = %(id)s and errand_id is null and conversation_id is null"
        " union all select 'call', id, coalesce(started_at, ended_at, created_at + %(moved)s)"
        "   from conversations"
        "   where person_id = %(id)s and errand_id is null and state in ('ended', 'lost')"
        ") h order by at desc, what, id desc limit %(limit)s offset %(skip)s",
        {
            "id": v.id,
            "moved": timedelta(hours=settings.clock_offset_hours),
            "limit": PAGE + 1,
            "skip": (page - 1) * PAGE,
        },
    ).fetchall()
    build = {"errand": errand_card, "request": _request_entry, "event": _event_entry, "call": _call_entry}
    entries = [
        {"what": r["what"], "at": v.when(r["at"]), "it": build[r["what"]](v, r["id"])} for r in rows[:PAGE]
    ]
    return {"entries": entries, "page": page, "more": len(rows) > PAGE, "spent": _spent_today(v)}


# ---- one errand
def errand_card(v: Viewer, errand_id: int) -> dict[str, Any]:
    e = errand_view(v.tx, errand_id)
    around, extra = _around(v, errand_id)
    status = words.status(e, around)
    priced = e.commitment == "confirmed" and e.price_paise is not None
    return {
        "id": errand_id,
        "goal": e.goal,
        "status": status,
        "steps": status.steps,
        "who": e.contact_name,
        "price": rupees(e.price_paise) if priced else None,
        "is_open": e.status == "open",
        "can_cancel": e.status == "open" and e.outcome is None,
        "why": extra["why"],
        "stars": extra["stars"],
        "can_rate": e.outcome == "done" and extra["provider_id"] is not None,
        "timeline": _timeline(v, errand_id, extra),
        "calls": _calls(v, errand_id),
    }


def _around(v: Viewer, errand_id: int) -> tuple[Around, dict]:
    row = v.rows(
        "select e.started_by, e.stars, c.provider_id, e.item_id, e.memory_id, e.memory_due_on,"
        " m.key as supply, r.text as reminder,"
        " w.goal as waits_for, n.id as new_id, i.data as item, q.from_role, q.channel, q.text as asked,"
        " q.created_at as asked_at from errands e left join memory m on m.id = e.memory_id"
        " left join contacts c on c.id = e.contact_id"
        " left join reminders r on r.id = e.reminder_id left join items i on i.id = e.item_id"
        " left join requests q on q.id = i.request_id"
        " left join errands w on w.id = e.after_errand_id and w.outcome is null"
        " left join errands n on n.replaces_errand_id = e.id where e.id = %s and e.person_id = %s",
        errand_id,
        v.id,
    )[0]
    call = v.rows(
        "select case when c.errand_id = %s then c.purpose else 'tell_elder' end as purpose, c.state,"
        f" c.id from conversations c where c.person_id = %s and {LIVE} and c.purpose <> 'inbound'"
        " and (c.errand_id = %s"
        " or exists (select 1 from topics t where t.conversation_id = c.id and t.errand_id = %s))"
        " order by c.state = 'queued', c.id desc limit 1",
        errand_id,
        v.id,
        errand_id,
        errand_id,
    )
    wakes = v.rows(
        "select min(due_at) as due_at from wakeups where person_id = %s and (status = 'running' or"
        " (status = 'pending' and (due_at <= %s or errand_id = %s or reason = 'deferred')))",
        v.id,
        v.now,
        errand_id,
    )[0]
    yes = v.rows(
        "select bool_or(c.state = 'lost' or (c.result = 'connected'"
        "   and c.reading #>> '{commit,result}' = 'changed')) as maybe, bool_or(c.result = 'connected'"
        "   and c.reading #>> '{commit,result}' is distinct from 'changed') as reached"
        " from commitments m"
        " left join conversations c on c.commitment_id = m.id where m.errand_id = %s"
        " group by m.id order by reached desc nulls last, maybe desc nulls last limit 1",
        errand_id,
    )
    given = yes and ("yes" if yes[0]["reached"] else "maybe" if yes[0]["maybe"] else None)
    why = ""
    if row["started_by"] == "agent":
        why = f"The assistant noticed that {row['supply'] or 'something'} is due"
        due = row["memory_due_on"]
        why += f" on {due.strftime('%-d %b')}." if due else "."
    if row["reminder"]:
        why = f"From the reminder “{row['reminder']}”."
    around = Around(
        name=v.person["name"],
        call=call[0] if call else None,
        waits_for=row["waits_for"],
        paused_until=v.paused_until(),
        stopped=calls_stopped(v.tx)[0],
        resumes=v.local(wakes["due_at"]) if v.now < (wakes["due_at"] or v.now) < FOREVER else None,
        given=given or None,
        replaced=row["new_id"] is not None,
        now=v.now,
    )
    return around, row | {"why": why}


def _timeline(v: Viewer, errand_id: int, start: dict) -> list[dict]:
    """Newest first. An event about a call is shown with that call."""
    calls = v.rows(
        f"{CALL} where c.person_id = %s and c.state <> 'cancelled' and (c.errand_id = %s"
        " or exists (select 1 from topics t where t.conversation_id = c.id and t.errand_id = %s))"
        " order by c.id desc",
        v.id,
        errand_id,
        errand_id,
    )
    entries = [_call_entry(v, call["id"], call, errand_id) for call in calls]
    for event in v.rows(
        "select * from events where person_id = %s and errand_id = %s and (conversation_id is null"
        " or conversation_id <> all(%s))",
        v.id,
        errand_id,
        [call["id"] for call in calls],
    ):
        entries.append(_event_entry(v, event["id"], event))
    if start["asked_at"]:
        entries.append(_asked_entry(v, start))
    return sorted(entries, key=lambda entry: entry["at"], reverse=True)


def _asked_entry(v: Viewer, start: dict) -> dict:
    by_family, item = start["from_role"] == "family", start["item"] or {}
    return {
        "key": "asked",
        "at": v.audit(start["asked_at"]),
        "text": "You asked for this." if by_family else f"{v.person['name']} asked for this.",
        "quotes": quotes({"english": start["asked"]} if start["channel"] == "web" else item.get("evidence")),
        "notes": [],
    }


def _call_entry(v: Viewer, call_id: int, call: dict | None = None, errand_id: int | None = None) -> dict:
    c = call or v.rows(f"{CALL} where c.person_id = %s and c.id = %s", v.id, call_id)[0]
    reading = c["reading"] or {}
    contact = c["contact_name"] and f"{c['contact_name']}, number ending {c['contact_phone'][-4:]}"
    parts = [(reading.get(part) or {}).get("evidence") for part in ("commit", "safety")]
    events = v.rows(
        "select text, evidence from events where person_id = %s and conversation_id = %s"
        " and errand_id is not distinct from coalesce(%s, errand_id) order by id",
        v.id,
        c["id"],
        errand_id,
    )
    about_this = errand_id is None or c["errand_id"] == errand_id
    if about_this:
        text = call_line(c, contact, v.person["name"])
        said = quotes(reading.get("key_lines"), *parts, *(e["evidence"] for e in events))
    else:  # a call mostly about something else, which also told her this
        text = call_line({**c, "purpose": "tell_elder"}, None, v.person["name"])
        said = quotes(*(e["evidence"] for e in events))
    return {
        "key": f"call-{c['id']}",
        "at": v.local(c["started_at"] or c["ended_at"]) or v.audit(c["created_at"]),
        "text": text,
        "quotes": said,
        "notes": [line for e in events for line in (e["text"], *words.notes(e["evidence"]))],
        "items": _items(v, "q.conversation_id = %s", c["id"]) if errand_id is None else [],
        "cost": _cost_words(1, c["cost_paise"]) if errand_id is None else None,
    }


def _event_entry(v: Viewer, event_id: int, event: dict | None = None) -> dict:
    e = event or v.rows("select * from events where person_id = %s and id = %s", v.id, event_id)[0]
    return {
        "key": f"event-{e['id']}",
        "at": v.local(e["created_at"]),
        "text": e["text"],
        "quotes": quotes(e["evidence"]),
        "notes": words.notes(e["evidence"]),
    }


# ---- requests, answers and messages
def _items(v: Viewer, condition: str, *args) -> list[dict]:
    """Things asked for, each with what became of it. `condition` is ours, never typed text."""
    rows = v.rows(
        "select i.*, q.from_role, e.goal, e.id as errand_id, w.goal as waits_for,"
        " q.created_at from items i join requests q on q.id = i.request_id"
        " left join errands e on e.item_id = i.id left join errands w on w.id = i.after_errand_id"
        f" and w.outcome is null where i.person_id = %s and {condition} order by i.id",
        v.id,
        *args,
    )
    return [
        {
            "id": row["id"],
            "type": row["type"],
            "person": v.person["name"],
            "text": row["data"].get("text") or "",
            "became": _became(row),
            "has_errand": row["errand_id"] is not None,
            "at": v.when(v.audit(row["created_at"])),
        }
        for row in rows
    ]


def _became(row: dict) -> str:
    answer = row["data"].get("answer")
    if isinstance(answer, dict):
        answer = answer.get("text")
    if answer:
        return str(answer)
    if row["errand_id"]:
        return f"Errand: {row['goal']}"
    if row["status"] == "dropped":
        return "This could not be done."
    if row["status"] == "open":
        return f"Waiting for {row['waits_for']}" if row["waits_for"] else "Working on it"
    if row["type"] == "change":  # a cancel can come too late, and the item does not say so
        about_errand = (row["data"].get("change") or {}).get("action") in ("cancel", "update")
        return "Looked at. See the errand." if about_errand else "Looked at."
    done = {
        "reminder": "Reminder set.",
        "remember": "Saved.",
        "forget": "Removed.",
        "tell_family": "Passed on.",
        "unsupported": "The assistant cannot do this.",
    }
    return done.get(row["type"], "Finished.")


def recent_requests(v: Viewer) -> list[dict]:
    """Typed here in the last day, or still open, and not yet shown as errands."""
    rows = v.rows(
        "select id from requests q where person_id = %s and channel = 'web' and (understood_at is null"
        " or created_at > now() - interval '1 day' or exists (select 1 from items i"
        "   where i.request_id = q.id and i.status = 'open')) order by id desc limit 10",
        v.id,
    )
    entries = [_request_entry(v, row["id"]) for row in rows]
    return [e for e in entries if not e["items"] or not all(i["has_errand"] for i in e["items"])]


def _request_entry(v: Viewer, request_id: int) -> dict:
    q = v.rows("select * from requests where person_id = %s and id = %s", v.id, request_id)[0]
    items = _items(v, "i.request_id = %s", request_id)
    return {
        "at": v.when(v.audit(q["created_at"])),
        "text": q["text"],
        "reading": q["understood_at"] is None and not items,
        "items": items,
    }


def messages(v: Viewer) -> list[dict]:
    """What she asked to pass on to her family in the last two days."""
    recent = "i.type = 'tell_family' and i.status <> 'dropped' and q.from_role = 'person'"
    return _items(v, f"{recent} and q.created_at > now() - interval '2 days'")[::-1]


# ---- alerts
def alerts(v: Viewer) -> list[dict]:
    rows = v.rows(
        "select * from events where person_id = %s and level <> 'info' and created_at > %s"
        " order by level = 'red' desc, id desc limit 10",
        v.id,
        v.now - ALERTS_SHOWN,
    )
    return [
        _event_entry(v, row["id"], row)
        | {"red": row["level"] == "red", "time": v.when(row["created_at"])}
        | {"reached": _family_reached(v, row["id"]) if row["level"] == "red" else None}
        for row in rows
    ]


def _family_reached(v: Viewer, event_id: int) -> str:
    calls = v.rows(
        "select state, heard, coalesce(ended_at, started_at) as at from conversations c"
        " where person_id = %s and event_id = %s and state <> 'cancelled' order by id",
        v.id,
        event_id,
    )
    if heard := next((c for c in calls if c["heard"]), None):
        return f"The family phone was reached{', ' + v.when(heard['at']) if heard['at'] else ''}."
    if any(c["state"] in ("queued", "starting", "active") for c in calls):
        return "Ringing the family phone now."
    if calls:
        times = f"{len(calls)} time{'s' * (len(calls) > 1)}"
        return f"The family phone was not reached. Tried {times}."
    if not v.person["family_phone"]:
        return "There is no family phone number to ring."
    return "The family phone has not been rung about this."


# ---- money and pauses
def _calls(v: Viewer, errand_id: int) -> int:
    return v.rows(
        "select count(*) as calls from conversations where person_id = %s and errand_id = %s"
        " and state in ('active', 'ended', 'lost')",
        v.id,
        errand_id,
    )[0]["calls"]


def _cost_words(calls: int, paise: float) -> str:
    return f"{calls} call{'s' * (calls != 1)}, about ₹{float(paise) / 100:.0f}"


def _spent_today(v: Viewer) -> str:
    midnight = v.now.replace(hour=0, minute=0, second=0, microsecond=0)
    row = v.rows(
        "select count(*) as calls, coalesce(sum(cost_paise), 0) as paise from conversations"
        " where person_id = %s and state in ('active', 'ended', 'lost')"
        " and coalesce(started_at, ended_at) >= %s",
        v.id,
        midnight,
    )[0]
    return _cost_words(row["calls"], row["paise"])


def calls_stopped(tx: Tx) -> tuple[bool, datetime | None]:
    """Whether the operator stopped all calls, and when if it was done on the operator page."""
    row = tx.execute(
        "select is_on, (select case when kind = 'calls_stopped' then created_at end from events"
        "   where person_id is null and kind in ('calls_stopped', 'calls_started') order by id desc limit 1"
        " ) as since from switches where name = 'pause_everything'"
    ).fetchone()
    return row["is_on"], row["since"] if row["is_on"] else None


def stopped_line(tx: Tx, now: datetime) -> str | None:
    """`now` is in the reader's timezone. None while calls are on."""
    stopped, since = calls_stopped(tx)
    if not stopped:
        return None
    return "All calls are stopped" + (f" since {when(since.astimezone(now.tzinfo), now)}." if since else ".")


# ---- for a provider, who sees only what it was rung about
def provider_page(tx: Tx, provider_id: int) -> dict[str, Any]:
    provider = tx.execute(
        f"select v.*, s.average, s.ratings from providers v left join {providers.RATINGS} s"
        " on s.provider_id = v.id where v.id = %s",
        [provider_id],
    ).fetchone()
    now = clock.now().astimezone(OPERATOR_TIME)
    rows = tx.execute(
        "select e.kind, e.details, e.outcome, p.name, p.address, p.area, m.status, m.kind as placed_as,"
        " m.amount_paise, m.when_text, rung.at from errands e join contacts o on o.id = e.contact_id"
        " join people p on p.id = e.person_id"
        " cross join lateral (select max(started_at) as at from conversations where errand_id = e.id"
        "   and contact_id = o.id and purpose in ('ask_service', 'commit')) rung"
        " left join lateral (select * from commitments where errand_id = e.id order by id desc limit 1) m"
        " on true where o.provider_id = %s and rung.at is not null order by rung.at desc, e.id desc limit 50",
        [provider_id],
    ).fetchall()
    requests = [_provider_request(row, now) for row in rows]
    waiting = None if provider["greeted_at"] else _hello_line(tx, provider_id, now)
    return {
        "provider": provider,
        "waiting": waiting,
        "requests": requests,
        "updated": words.clock_time(now),
    }


def _hello_line(tx: Tx, provider_id: int, now: datetime) -> tuple[str, bool]:
    """What a new provider is waiting for, and whether they can ask to be rung now."""
    call = tx.execute(
        "select state from conversations where hello_to = %s order by id desc limit 1", [provider_id]
    ).fetchone()
    who = words.FOR_SERVICES
    if call is None:
        return f"{who} has not rung you yet to say hello. Requests start once you answer.", True
    if call["state"] not in ("queued", "starting", "active"):
        return (
            f"{who} rang to say hello and could not reach you. Requests start once you answer.",
            True,
        )
    opens, closes = settings.call_window
    if call["state"] == "queued" and not opens <= now.time() < closes:
        return f"{who} rings you after {_hour(opens)} to say hello. Requests start once you answer.", False
    return f"{who} is ringing you now to say hello. Requests start once you answer.", False


def _provider_request(row: dict, now: datetime) -> dict[str, Any]:
    """The name and the address once it is placed; before that only where it is."""
    placed = row["status"] == "confirmed"
    asked = request_text(errand_types.load()[row["kind"]], row["details"])
    return {
        "what": words.capital("; ".join(part.split(": ", 1)[-1] for part in asked.split("; ")))
        or "A question",
        "who": row["name"] if placed else f"Somebody in {row['area']}",
        "address": ", ".join(filter(None, [row["address"], row["area"]])) if placed else None,
        "price": rupees(row["amount_paise"]) if placed and row["amount_paise"] is not None else None,
        "when": words.capital(row["when_text"] or "") if placed else None,
        "state": words.provider_state(row["status"], row["placed_as"], row["outcome"]),
        "placed": placed,
        "at": when(row["at"].astimezone(OPERATOR_TIME), now),
    }


def provider_contact(v: Viewer, contact_id: int) -> dict | None:
    """A contact of this person that signed up with us, and so can be reported."""
    found = v.rows(
        "select id, name from contacts where id = %s and person_id = %s and provider_id is not null",
        contact_id,
        v.id,
    )
    return found[0] if found else None


# ---- for the operator, who sees everyone
def operator_page(tx: Tx) -> dict[str, Any]:
    now = clock.now().astimezone(OPERATOR_TIME)
    decisions = tx.execute(
        "select d.id, d.created_at, d.person_id, d.errand_id, d.step, d.offered, d.tool, d.arguments,"
        " d.allowed, d.gate_reason, w.reason, w.note, u.latency_ms, u.tokens_in, u.tokens_out, u.cost_paise"
        " from decisions d join wakeups w on w.id = d.wakeup_id left join usage u on u.id = d.usage_id"
        " order by d.id desc limit 100"
    ).fetchall()
    for row in decisions:
        row["at"] = when(row["created_at"].astimezone(OPERATOR_TIME), now)
        offered = row["offered"] if isinstance(row["offered"], list) else list(row["offered"])
        row["offered"] = [str(o.get("name", o)) if isinstance(o, dict) else str(o) for o in offered]
        row["cost"] = f"₹{float(row['cost_paise']) / 100:.2f}" if row["cost_paise"] is not None else ""
    unmatched = tx.execute(
        "select id, created_at, level, text, evidence from events where person_id is null"
        " and kind not in ('calls_stopped', 'calls_started') order by id desc limit 50"
    ).fetchall()
    for row in unmatched:
        row["at"] = when(row["created_at"].astimezone(OPERATOR_TIME), now)
        row["quotes"] = quotes(row["evidence"])
        row["notes"] = words.notes(row["evidence"])
    people = tx.execute(
        "select p.*, (select count(*) from errands where person_id = p.id) as requests from people p"
        " order by id"
    ).fetchall()
    services = tx.execute(
        "select v.*, (select count(*) from errands e join contacts c on c.id = e.contact_id"
        " where c.provider_id = v.id) as requests from providers v order by id"
    ).fetchall()
    signed_up = {"people": people, "services": services, "reports": _open_reports(tx, now)}
    return signed_up | {"decisions": decisions, "unmatched": unmatched, "stopped": stopped_line(tx, now)}


def _open_reports(tx: Tx, now: datetime) -> list[dict]:
    """What the team has to look at, oldest first, each with the request it is about and its calls."""
    rows = tx.execute(
        "select r.*, p.name as person, v.name as provider, v.phone, s.average, s.ratings,"
        " (select count(*) from reports o where o.provider_id = r.provider_id and o.id <> r.id) as others"
        " from reports r join people p on p.id = r.person_id join providers v on v.id = r.provider_id"
        f" left join {providers.RATINGS} s on s.provider_id = r.provider_id"
        " where r.closed_at is null order by r.id"
    ).fetchall()
    for row in rows:
        row["at"] = when(row["created_at"].astimezone(OPERATOR_TIME), now)
        viewer = Viewer(tx, row["person_id"])
        row["card"] = errand_card(viewer, row["errand_id"]) if row["errand_id"] else None
        row["lang"], row["when"] = viewer.lang, viewer.when
    return rows
