"""Turns one recorded decision into an eval case, with names, numbers and addresses replaced.

uv run --env-file .env scripts/decision_to_eval.py DECISION_ID ["right choice" ...]

A right choice looks like "ask_elder 12 offer" or "do_nothing"; without one, what the agent chose counts as
right. Adds a line to evals/cases/recorded.jsonl: read it before you commit it, then run
`uv run evals/run.py .env OUT_FOLDER tune recorded`.
"""

import json
import re
import sys
import tomllib
from pathlib import Path

from app import db
from app.models.redact import hide_text

EVALS = Path(__file__).parent.parent / "evals"
RECORDED = EVALS / "cases" / "recorded.jsonl"
PHONE = re.compile(r"(?:\+?91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}(?!\d)")


def case_from(tx: db.Tx, decision_id: int, right: list[str]) -> dict:
    row = tx.execute("select * from decisions where id = %s", [decision_id]).fetchone()
    if row is None:
        raise SystemExit(f"no decision {decision_id}")
    names = _names(tx, row["person_id"])

    def clean(value):
        if isinstance(value, dict):
            return {key: clean(part) for key, part in value.items()}
        if isinstance(value, list):
            return [clean(part) for part in value]
        if not isinstance(value, str):
            return value
        for name, stand_in in names:
            value = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", stand_in, value, flags=re.IGNORECASE)
        return PHONE.sub("[number]", hide_text(value))

    if not right:
        ids = tomllib.loads((EVALS / "tools.toml").read_text()).get(row["tool"], {}).get("ids", [])
        right = [" ".join([row["tool"], *(str(row["arguments"].get(name)) for name in ids)])]
    raw = {"state": clean(row["input_summary"]), "offers": clean(row["offered"])}
    raw["state"]["person_id"] = 1
    return {"id": f"recorded-{decision_id}", "right": right, "raw": raw}


def _names(tx: db.Tx, person_id: int) -> list[tuple[str, str]]:
    """Everything that could tell who this is, longest first, and what to write instead."""
    person = tx.execute("select * from people where id = %s", [person_id]).fetchone()
    found = {person["name"]: "Person", person["family_name"]: "Family", person["address"]: "[address]"}
    found[person["area"]] = "[area]"
    for contact in tx.execute("select id, name from contacts where person_id = %s", [person_id]):
        found[contact["name"]] = f"Contact {contact['id']}"
    for name, stand_in in list(found.items()):  # "Ammini" in a note about "Ammini Nair"
        for part in (name or "").split() if stand_in in ("Person", "Family") else []:
            found.setdefault(part, stand_in)
    return sorted(((n, s) for n, s in found.items() if n), key=lambda pair: -len(pair[0]))


if __name__ == "__main__":
    with db.transaction() as tx:
        case = case_from(tx, int(sys.argv[1]), sys.argv[2:])
    with RECORDED.open("a") as file:
        file.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"added {case['id']} to {RECORDED}, right: {case['right']}. Read it before you commit it.")
