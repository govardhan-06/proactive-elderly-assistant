"""The shops and workers who signed up with us, and which of them fits what a person asked for."""

import re
from difflib import SequenceMatcher
from typing import Any

from app.db import Tx
from app.state import ErrandFacts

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


def contact_for(tx: Tx, person_id: int, errand: ErrandFacts) -> int | None:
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
        "select v.id, v.name, v.kind, v.phone, v.areas, v.hours, c.used_at from providers v"
        " left join contacts c on c.person_id = %s and c.phone = v.phone where v.is_open order by v.id",
        [person_id],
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


def _best(rows: list[dict[str, Any]], errand: ErrandFacts) -> dict[str, Any] | None:
    """By the name they gave, then by what the provider does. Someone they used before comes first."""
    asked = _name(errand.contact_name or "")
    named = [row for row in rows if asked and _sound_alike(asked, _name(row["name"]))]
    if named:
        return min(named, key=lambda row: (len(_name(row["name"])), row["used_at"] is None, row["id"]))
    if errand.wants == "message":  # it is for the one they named, and for nobody else
        return None
    for text in (errand.contact_name or "", errand.kind, " ".join([errand.goal, *errand.details.values()])):
        said = _stems(text)
        hits = {kind: len(said & _stems(words)) for kind, (_, words) in KINDS.items()}
        fitting = [row for row in rows if hits[row["kind"]]]
        if fitting:
            order = list(KINDS)
            return min(
                fitting,
                key=lambda r: (-hits[r["kind"]], order.index(r["kind"]), r["used_at"] is None, r["id"]),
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
