"""The shops and workers who signed up with us, and which of them fits what a person asked for."""

import re
from difflib import SequenceMatcher
from typing import Any

from app import clock
from app.contracts import ErrandView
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


LOW = 2  # stars: that family is not given them again, unless they ask for them by name


def _stopped(provider: str, person: str) -> str:
    """SQL: we blocked that provider, or stopped a call with them as a scam, or this person reported them,
    and nobody has said it was no problem."""
    return (
        f"(exists (select 1 from providers p where p.id = {provider} and p.blocked_at is not null)"
        f" or exists (select 1 from reports r where r.provider_id = {provider}"
        f" and (r.person_id = {person} or r.automatic) and not r.cleared))"
    )


STOPPED = _stopped("c.provider_id", "c.person_id")  # for a contact `c`
OWN_STARS = (  # for a contact `c`: what the family gave for the newest errand they gave stars
    "(select e.stars from errands e where e.contact_id = c.id and e.stars is not null"
    " order by e.id desc limit 1)"
)
RATINGS = (  # average and count by provider
    "(select o.provider_id, avg(e.stars)::float as average, count(e.stars) as ratings from errands e"
    " join contacts o on o.id = e.contact_id where e.stars is not null group by o.provider_id)"
)


def contact_for(tx: Tx, person_id: int, errand: ErrandView) -> int | None:
    """Their contact for the provider that fits the errand best, made if it is their first. None: nobody."""
    found = _best(_available(tx, person_id), errand)
    if found is None:
        return None
    return tx.execute(
        "insert into contacts (person_id, name, kind, phone, source, provider_id)"
        " values (%s, %s, %s, %s, 'provider', %s) on conflict (person_id, phone)"
        " do update set provider_id = excluded.provider_id returning id",
        [person_id, found["name"], found["kind"], found["phone"], found["id"]],
    ).fetchone()["id"]


def contacts_to_use(tx: Tx, person_id: int) -> list[dict[str, Any]]:
    """Their contacts, as the models see them: without those reported, blocked or given one or two stars."""
    return tx.execute(
        "select id, name, kind, used_at is null as is_new from contacts c where person_id = %s"
        f" and not {STOPPED} and coalesce({OWN_STARS}, 5) > {LOW} order by id",
        [person_id],
    ).fetchall()


def is_stopped(tx: Tx, person_id: int, number: str) -> bool:
    return bool(
        tx.execute(
            f"select 1 from contacts c where person_id = %s and phone = %s and {STOPPED}", [person_id, number]
        ).fetchone()
    )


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


def report(tx: Tx, person_id: int, contact_id: int, text: str, automatic: bool = False) -> bool:
    """False: that contact did not sign up with us. From now on this person never gets them."""
    row = tx.execute(
        "insert into reports (person_id, provider_id, errand_id, text, automatic, created_at)"
        " select person_id, provider_id, (select max(id) from errands where contact_id = c.id), %s, %s, %s"
        " from contacts c where id = %s and person_id = %s and provider_id is not null returning id",
        [text[:1000], automatic, clock.now(), contact_id, person_id],
    ).fetchone()
    if row:
        _not_the_usual_place(tx, [contact_id])
    return row is not None


def _not_the_usual_place(tx: Tx, contact_ids: list[int]) -> None:
    """A supply that was always bought there is bought somewhere else next time."""
    tx.execute("update memory set contact_id = null where contact_id = any(%s)", [contact_ids])


def close_report(tx: Tx, report_id: int, block: bool) -> list[int]:
    """Blocks the provider for everybody, or says it was no problem. Returns the people with something open
    there, who must be looked at again."""
    row = tx.execute(
        "update reports set closed_at = %s, cleared = %s where id = %s and closed_at is null"
        " returning provider_id, automatic",
        [clock.now(), not block, report_id],
    ).fetchone()
    if row is None:
        return []
    provider, now = row["provider_id"], clock.now()
    contacts = tx.execute("select id from contacts where provider_id = %s", [provider]).fetchall()
    contact_ids = [contact["id"] for contact in contacts]
    if block:
        tx.execute("update providers set blocked_at = %s where id = %s", [now, provider])
        tx.execute(
            "update reports set closed_at = %s where provider_id = %s and closed_at is null", [now, provider]
        )
        _not_the_usual_place(tx, contact_ids)
    elif row["automatic"]:  # the number was blocked together with the report
        tx.execute(
            "delete from blocked_numbers where direction = 'out'"
            " and phone = (select phone from providers where id = %s)",
            [provider],
        )
    waiting = tx.execute(
        "select distinct person_id from errands where contact_id = any(%s) and status = 'open'"
        " and outcome is null",
        [contact_ids],
    ).fetchall()
    return [found["person_id"] for found in waiting]


def change(tx: Tx, form: dict[str, Any]) -> None:
    """A provider's own details. The people who use it keep their contact, under the new name and number."""
    tx.execute(
        "update providers set name = %(name)s, kind = %(kind)s, phone = %(phone)s, areas = %(areas)s,"
        " hours = %(hours)s where id = %(id)s",
        form,
    )
    tx.execute(
        "update contacts c set name = %(name)s, kind = %(kind)s, phone = %(phone)s where provider_id = %(id)s"
        " and not exists (select 1 from contacts o where o.person_id = c.person_id and o.id <> c.id"
        "   and o.phone = %(phone)s)",
        form,
    )


def near(tx: Tx, person_id: int) -> list[dict[str, Any]]:
    """Those who take requests and serve where the person lives."""
    # shortcut: reads every open provider each time; give the areas a table of their own past a few thousand
    person = tx.execute("select area, address from people where id = %s", [person_id]).fetchone()
    rows = tx.execute(
        "select v.id, v.name, v.kind, v.phone, v.areas, v.hours, c.used_at, s.average, s.ratings,"
        " coalesce(s.average, avg(s.average) over (), 3) as score,"
        f" coalesce({OWN_STARS} <= {LOW}, false) as low from providers v"
        " left join lateral (select * from contacts where person_id = %(person)s and"
        "   (provider_id = v.id or phone = v.phone) order by provider_id = v.id desc nulls last limit 1) c"
        f" on true left join {RATINGS} s on s.provider_id = v.id"
        f" where v.is_open and not {_stopped('v.id', '%(person)s')} order by v.id",
        {"person": person_id},
    ).fetchall()
    return [row for row in rows if _serves(row["areas"], person["area"] or "", person["address"] or "")]


def _available(tx: Tx, person_id: int) -> list[dict[str, Any]]:
    """Without the numbers guard.may_contact refuses, and those busy with another errand for this person."""
    taken = tx.execute(
        "select phone from blocked_numbers where direction = 'out' union select phone from people union"
        " select c.phone from errands e join contacts c on c.id = e.contact_id"
        " where e.person_id = %s and e.status = 'open'",
        [person_id],
    ).fetchall()
    taken = {row["phone"] for row in taken}
    return [row for row in near(tx, person_id) if row["phone"] not in taken]


def _best(rows: list[dict[str, Any]], errand: ErrandView) -> dict[str, Any] | None:
    """By the name they gave, then by what the provider does: someone used before, else the best rated."""
    asked = _name(errand.contact_name or "")
    named = [row for row in rows if asked and _sound_alike(asked, _name(row["name"]))]
    if named:
        return min(named, key=lambda row: (len(_name(row["name"])), row["used_at"] is None, row["id"]))
    if errand.wants == "message":  # it is for the one they named, and for nobody else
        return None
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
