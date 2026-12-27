"""The shops and workers who signed up with us, and which of them fits what a person asked for."""

import re
from collections import Counter
from datetime import timedelta
from difflib import SequenceMatcher
from typing import Any

from app import clock
from app.contracts import ErrandDraft, ErrandView
from app.db import Tx

# What they do: its name on the page, and the words people and errand types use for it. When two fit equally
# well, the earlier one is rung.
KINDS = {
    "pharmacy": ("Pharmacy", "pharmacy chemist medical medicine tablet refill"),
    "groceries": ("Groceries", "grocery groceries kirana provision supermarket vegetable fruit milk"),
    "electrician": ("Electrician", "electrician electrical wiring fan light bulb switch"),
    "plumber": ("Plumber", "plumber plumbing tap pipe leak leaking drain toilet"),
    "clinic": ("Clinic", "clinic doctor dr dentist hospital"),
    "salon": ("Salon", "salon parlour barber haircut"),
    "taxi": ("Taxi", "taxi cab auto driver"),
    "cook": ("Cook or help", "cook cooking maid cleaner cleaning"),
    "repairs": ("Repairs", "repair mechanic fridge tv washing machine mixer"),
    "other": ("Something else", ""),
}
FILLER = set("a an the my our some any near nearby local new good shop store and in of for me".split())
SPELLINGS = [("x", "ks"), ("sh", "s"), ("th", "t"), ("ee", "i"), ("oo", "u"), (r"(.)\1", r"\1")]


HELLOS_A_DAY = 5
COST_OF_A_HELLO_PAISE = 1170  # three minutes at most, until the real cost is known
LOW = 2  # stars: that family is not given them again, unless they ask for them by name


def _stopped(provider: str, phone: str, person: str) -> str:
    """SQL: we blocked that provider, or stopped a call with them as a scam, or this person reported them,
    and nobody has said it was no problem. It goes with the number too, whoever has it now."""
    return (
        f"(exists (select 1 from providers p where p.id = {provider} and p.blocked_at is not null)"
        f" or exists (select 1 from reports r where (r.provider_id = {provider} or r.phone = {phone})"
        f" and (r.person_id = {person} or r.automatic) and not r.cleared))"
    )


STOPPED = _stopped("c.provider_id", "c.phone", "c.person_id")  # for a contact `c`
OWN_STARS = (  # for a contact `c`: what the family gave for the newest errand they gave stars
    "(select e.stars from errands e where e.contact_id = c.id and e.stars is not null"
    " order by e.id desc limit 1)"
)
RATINGS = (  # average and count by provider
    "(select o.provider_id, avg(e.stars)::float as average, count(e.stars) as ratings from errands e"
    " join contacts o on o.id = e.contact_id where e.stars is not null group by o.provider_id)"
)


def number_for(tx: Tx, person_id: int, draft: ErrandDraft) -> str | None:
    """Who would be rung for this, before anything is started. None: nobody."""
    found = _best(_available(tx, person_id), draft)
    return found and found["phone"]


def contact_for(tx: Tx, person_id: int, errand: ErrandView | ErrandDraft) -> int | None:
    """Their contact for the provider that fits the errand best, made if it is their first. None: nobody."""
    found = _best(_available(tx, person_id), errand)
    if found is None:
        return None
    # one they saved themselves stays theirs: whoever signs up with its number gets no hold on it
    tx.execute(
        "insert into contacts (person_id, name, kind, phone, source, provider_id)"
        " values (%s, %s, %s, %s, 'provider', %s) on conflict (person_id, phone) do nothing",
        [person_id, found["name"], found["kind"], found["phone"], found["id"]],
    )
    return tx.execute(
        "select id from contacts where person_id = %s and phone = %s", [person_id, found["phone"]]
    ).fetchone()["id"]


def contacts_to_use(tx: Tx, person_id: int) -> list[dict[str, Any]]:
    """Their contacts, as the models see them: without those reported, blocked, given one or two stars, or not
    yet reached on a new number."""
    return tx.execute(
        "select id, name, kind, used_at is null as is_new from contacts c where person_id = %s"
        f" and not {STOPPED} and coalesce({OWN_STARS}, 5) > {LOW} and not exists"
        " (select 1 from providers v where v.id = c.provider_id and v.greeted_at is null) order by id",
        [person_id],
    ).fetchall()


def is_stopped(tx: Tx, person_id: int, number: str) -> bool:
    return bool(
        tx.execute(
            f"select 1 from contacts c where person_id = %s and phone = %s and {STOPPED}", [person_id, number]
        ).fetchone()
    )


def greet(tx: Tx, provider_id: int) -> bool:
    """Queues the call that says hello. False: one is under way, or they were rung enough today."""
    return bool(
        tx.execute(
            "insert into conversations (purpose, hello_to, other_number, state, cost_paise)"
            " select 'hello', id, phone, 'queued', %s from providers where id = %s and greeted_at is null"
            " and (select count(*) from conversations where hello_to = providers.id and state <> 'cancelled'"
            "   and coalesce(started_at, %s) > %s) < %s on conflict do nothing returning id",
            [COST_OF_A_HELLO_PAISE, provider_id, clock.now(), clock.now() - timedelta(days=1), HELLOS_A_DAY],
        ).fetchone()
    )


def greeted(tx: Tx, call: dict[str, Any]) -> None:
    """They answered, on the number they still have. The people who use them get that number now."""
    ids = {"id": call["hello_to"], "phone": call["other_number"], "now": clock.now()}
    if tx.execute(
        "update providers set greeted_at = %(now)s where id = %(id)s and phone = %(phone)s"
        " and greeted_at is null returning id",
        ids,
    ).fetchone():
        tx.execute(
            "update contacts c set phone = %(phone)s where provider_id = %(id)s and source = 'provider'"
            " and not exists (select 1"
            " from contacts o where o.person_id = c.person_id and o.id <> c.id and o.phone = %(phone)s)",
            ids,
        )


def language(tx: Tx, areas: str) -> str:
    """What most of the people they would serve speak: nobody asks a provider for a language."""
    people = tx.execute("select language, area, address from people").fetchall()
    near_them = [p["language"] for p in people if _serves(areas, p["area"] or "", p["address"] or "")]
    return Counter(near_them).most_common(1)[0][0] if near_them else "English"


def rate(tx: Tx, person_id: int, errand_id: int, stars: int) -> bool:
    """False: it is not a finished errand of theirs with a provider."""
    row = tx.execute(
        "update errands e set stars = %s from contacts c where e.id = %s and e.person_id = %s"
        " and e.outcome = 'done' and c.id = e.contact_id and c.provider_id is not null returning c.id",
        [stars, errand_id, person_id],
    ).fetchone()
    if row and stars <= LOW:
        _not_the_usual_place(tx, [row["id"]])
    return row is not None


def report(tx: Tx, person_id: int, contact_id: int, text: str, automatic: bool = False) -> int | None:
    """None: that contact did not sign up with us. From now on this person never gets them."""
    row = tx.execute(
        "insert into reports (person_id, provider_id, phone, errand_id, text, automatic, created_at)"
        " select person_id, provider_id, phone, (select max(id) from errands where contact_id = c.id),"
        " %s, %s, %s"
        " from contacts c where id = %s and person_id = %s and provider_id is not null returning id",
        [text[:1000], automatic, clock.now(), contact_id, person_id],
    ).fetchone()
    if row:
        _not_the_usual_place(tx, [contact_id])
    return row and row["id"]


def _not_the_usual_place(tx: Tx, contact_ids: list[int]) -> None:
    """A supply that was always bought there is bought somewhere else next time."""
    tx.execute("update memory set contact_id = null where contact_id = any(%s)", [contact_ids])


def close_report(tx: Tx, report_id: int, block: bool) -> list[int]:
    """Blocks the provider for everybody, or says it was no problem. Returns the people with something open
    there, who must be looked at again."""
    row = tx.execute(
        "update reports set closed_at = %s, cleared = %s where id = %s and closed_at is null"
        " returning provider_id",
        [clock.now(), not block, report_id],
    ).fetchone()
    if row is None:
        return []
    if block:
        _block(tx, row["provider_id"])
    else:
        _take_back_block(tx, report_id)
    waiting = tx.execute(
        "select distinct e.person_id from errands e join contacts c on c.id = e.contact_id"
        " where c.provider_id = %s and e.status = 'open' and e.outcome is null",
        [row["provider_id"]],
    ).fetchall()
    return [found["person_id"] for found in waiting]


def _block(tx: Tx, provider_id: int) -> None:
    """Them, and every number they have or had."""
    now = clock.now()
    provider = tx.execute(
        "update providers set blocked_at = %s where id = %s returning phone, past_phones", [now, provider_id]
    ).fetchone()
    for phone in {provider["phone"], *provider["past_phones"]}:
        tx.execute(
            "insert into blocked_numbers (phone, direction, reason) values (%s, 'out', 'blocked by our team')"
            " on conflict (phone, direction) do update set report_id = null, reason = excluded.reason",
            [phone],
        )
    tx.execute(
        "update reports set closed_at = %s where provider_id = %s and closed_at is null", [now, provider_id]
    )
    contacts = tx.execute("select id from contacts where provider_id = %s", [provider_id]).fetchall()
    _not_the_usual_place(tx, [contact["id"] for contact in contacts])


def _take_back_block(tx: Tx, report_id: int) -> None:
    """Only the block this report brought. Another open report about the same number takes it over."""
    tx.execute(
        "update blocked_numbers b set report_id = r.id from reports r where b.report_id = %s"
        " and r.phone = b.phone and r.closed_at is null",
        [report_id],
    )
    tx.execute("delete from blocked_numbers where report_id = %s", [report_id])


def may_have(tx: Tx, phone: str) -> bool:
    """Nobody signs up with, or moves to, a number that is blocked."""
    return not tx.execute(
        "select 1 from blocked_numbers where phone = %s and direction = 'out'", [phone]
    ).fetchone()


def change(tx: Tx, form: dict[str, Any]) -> bool:
    """A provider's own details. The people who use it see the new name. A new number first has to answer our
    hello call: until then they get no requests, and contacts keep the old one. False: the number is blocked,
    or the provider is."""
    now = tx.execute("select phone, blocked_at from providers where id = %(id)s", form).fetchone()
    if form["phone"] != now["phone"] and (now["blocked_at"] or not may_have(tx, form["phone"])):
        return False
    tx.execute(
        "update providers set greeted_at = case when phone = %(phone)s then greeted_at end,"
        " past_phones = case when phone = %(phone)s then past_phones else past_phones || phone end,"
        " name = %(name)s, kind = %(kind)s, phone = %(phone)s, areas = %(areas)s,"
        " hours = %(hours)s where id = %(id)s",
        form,
    )
    tx.execute(
        "update contacts set name = %(name)s, kind = %(kind)s"
        " where provider_id = %(id)s and source = 'provider'",
        form,
    )
    greet(tx, form["id"])  # does nothing once they have answered
    return True


def near(tx: Tx, person_id: int) -> list[dict[str, Any]]:
    """Those who take requests, answered our hello call and serve where the person lives."""
    # shortcut: reads every open provider each time; give the areas a table of their own past a few thousand
    person = tx.execute("select area, address from people where id = %s", [person_id]).fetchone()
    rows = tx.execute(
        "select v.id, v.name, v.kind, v.phone, v.areas, v.hours, c.used_at, s.average, s.ratings,"
        " coalesce(s.average, avg(s.average) over (), 3) as score,"
        f" coalesce({OWN_STARS} <= {LOW}, false) as low from providers v"
        " left join lateral (select * from contacts where person_id = %(person)s and"
        "   (provider_id = v.id or phone = v.phone) order by provider_id = v.id desc nulls last limit 1) c"
        f" on true left join {RATINGS} s on s.provider_id = v.id"
        " where v.is_open and v.greeted_at is not null"
        f" and not {_stopped('v.id', 'v.phone', '%(person)s')} order by v.id",
        {"person": person_id},
    ).fetchall()
    return [row for row in rows if _serves(row["areas"], person["area"] or "", person["address"] or "")]


def _available(tx: Tx, person_id: int) -> list[dict[str, Any]]:
    """Without the numbers guard.may_contact refuses, and those busy with another errand for this person."""
    taken = tx.execute(
        "select phone from blocked_numbers where direction = 'out' union select phone from people union"
        " select c.phone from errands e join contacts c on c.id = e.contact_id"
        " where e.person_id = %s and e.status = 'open' and e.outcome is null",
        [person_id],
    ).fetchall()
    taken = {row["phone"] for row in taken}
    return [row for row in near(tx, person_id) if row["phone"] not in taken]


def _best(rows: list[dict[str, Any]], errand: ErrandView | ErrandDraft) -> dict[str, Any] | None:
    """By the name they gave, then by what the provider does: someone used before, else the best rated."""
    asked = _name(errand.contact_name or "")
    named = [row for row in rows if asked and _sound_alike(asked, _name(row["name"]))]
    if named:
        return min(named, key=lambda row: (len(_name(row["name"])), row["used_at"] is None, row["id"]))
    if errand.wants == "message":  # it is for the one they named, and for nobody else
        return None
    wanted = _stems(" ".join([errand.goal, *errand.details.values()])) - FILLER
    for text in (errand.contact_name or "", errand.kind, " ".join([errand.goal, *errand.details.values()])):
        said = _stems(text)
        hits = {kind: len(said & _stems(words)) for kind, (_, words) in KINDS.items()}
        fitting = [row for row in rows if hits[row["kind"]] and not row["low"]]
        if fitting:
            order = list(KINDS)
            return min(
                fitting,
                key=lambda r: (
                    -hits[r["kind"]],
                    order.index(r["kind"]),
                    -len(wanted & _stems(r["name"])),  # an eye clinic for the eye doctor
                    r["used_at"] is None,
                    -r["score"],
                    r["id"],
                ),
            )
    return None


def _serves(areas: str, area: str, address: str) -> bool:
    here = [_sounds(part) for part in re.split(r"[,;\n]", area)]
    everywhere = _sounds(f"{area} {address}")
    theirs = [_sounds(part) for part in re.split(r"[,;/\n]|\band\b", areas)]
    return any(t and (t <= everywhere or any(h and h <= t for h in here)) for t in theirs)


def _words(text: str) -> list[str]:
    return re.findall(r"[^\s!-/:-@\[-`{-~]+", text.casefold())  # \w would split words in Indian scripts


def _stems(text: str) -> set[str]:
    return {word.rstrip("s") for word in _words(text)}


ALL_KIND_WORDS = set().union(*(_stems(words) for _, words in KINDS.values()))


def _name(text: str) -> set[str]:
    """The words that tell one shop from another: "the Sree Pharmacy" is {"sri"}, "a plumber" is nothing."""
    own = [w for w in _words(text) if w not in FILLER and w.rstrip("s") not in ALL_KIND_WORDS]
    return _sounds(" ".join(own))


def _sounds(text: str) -> set[str]:
    """Indian names are spelled in many ways: Sree, Shri and Sri, or Lakshmi and Laxmi."""
    words = set()
    for word in _words(text):
        for old, new in SPELLINGS:
            word = re.sub(old, new, word)
        words.add(word)
    return words


def _sound_alike(some: set[str], others: set[str]) -> bool:
    return all(any(SequenceMatcher(None, one, other).ratio() >= 0.8 for other in others) for one in some)
