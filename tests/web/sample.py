"""The page with made-up people, on its own database: uv run python -m tests.web.sample [port]

Log in as family-of-lakshmi (busy), family-of-george (an alert) or family-of-meera (nothing yet).
The electrician's login is the first phone in the providers table.
The password is PASSWORD in tests/web/conftest.py. The operator page has the same one.
"""

import sys
from datetime import timedelta

import psycopg
import uvicorn
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from app import clock, db, providers
from app.config import settings
from tests.conftest import TEST_DB, Make, create_database
from tests.web.conftest import HASH, PASSWORD, Home


def fill(make: Make) -> None:
    def said(original, english):
        return {"key_lines": [{"original": original, "english": english}]}

    def ago(minutes):
        return {"started_at": clock.now() - timedelta(minutes=minutes), "cost_paise": 400}

    her = Home(make, "Lakshmi", family_name="Sam", called="Amma", area="Kochi", address="12 Rose Street")
    shops = [
        ("Biju Electricals", "electrician"),
        ("Fresh Basket", "groceries"),
        ("City Pharmacy", "pharmacy"),
    ]
    where = {"areas": "Kochi, Aluva", "hours": "9 to 7", "password_hash": HASH, "greeted_at": clock.now()}
    contacts = []
    for name, kind in shops:
        named = {"name": name, "kind": kind, "phone": make.phone()}
        provider = make.row("providers", **named, **where)
        if kind != "pharmacy":
            known = {"source": "provider", "provider_id": provider, "used_at": clock.now()}
            contacts.append(make.contact(her.her, **named, **known))
    electrician, grocer = contacts
    fan = her.errand(
        "Fan not working, electrician", details={"request": "the fan is not turning"}, contact_id=electrician
    )
    booked = {"amount_paise": 30000, "when_text": "tomorrow at 10:30"}
    reading = {
        "commit": {"result": "confirmed"},
        **said("നാളെ രാവിലെ പത്തരയ്ക്ക് വരാം.", "I can come tomorrow at half past ten."),
    }
    her.committed(fan, "confirmed", "booking", reading=reading, **booked)
    milk = her.errand(
        "Milk and rice", kind="grocery", details={"items": "milk, 5 kg rice"}, contact_id=grocer
    )
    her.committed(milk, "confirmed", amount_paise=31200, when_text="this evening")
    her.close(milk, "done", closed_at=clock.now() - timedelta(hours=3), stars=4)
    providers.report(make.tx, her.her, electrician, "He asked for twice the price when he came.")
    visit = her.errand("Book a visit with the eye doctor", kind="appointment", contact="Hill Clinic")
    placing = her.committed(visit, "placing", "booking", call=False)
    her.call("commit", visit, state="active", commitment_id=placing, started_at=clock.now())
    hours = her.errand("Ask when the library opens", contact="Library")
    her.heard("ask_service", hours, {"service": {"result": "answer"}}, **ago(1500))
    her.close(hours, "answered", answer="It opens at nine.", closed_at=clock.now() - timedelta(days=1))
    make.item(her.her, "question", data={"type": "question", "text": "Is Monday a holiday?"})
    make.tx.execute("update requests set text = 'Is Monday a holiday?'")
    tomorrow = clock.now() + timedelta(days=1)
    make.row(
        "reminders",
        person_id=her.her,
        text="Water the plants",
        next_at=tomorrow,
        repeat="daily",
        created_by="person",
    )
    due = {"due_on": tomorrow.date() + timedelta(days=4)}
    make.row(
        "memory", person_id=her.her, kind="supply", key="Tablets", value="Mednol 5 mg", source="family", **due
    )

    his = Home(make, "George", language="Hindi")
    taxi = his.errand("Tell the driver to come at six", contact="Driver")
    his.committed(taxi, "unknown", kind="message", reading={"safety": {"fraud": "yes"}})
    his.close(taxi, "unknown")
    alert = his.event(
        kind="fraud",
        level="red",
        errand_id=taxi,
        text="We stopped a suspicious call. Please check with him.",
        evidence={"line": {"original": "अभी पैसे भेजो", "english": "Send the money now"}},
    )
    make.conversation(his.her, "tell_family", event_id=alert, state="ended", result="no_answer")
    wake = make.row("wakeups", person_id=his.her, reason="request", dedupe_key="w", due_at=clock.now())
    usage = {"what": "decide", "model": "sample", "tokens_in": 900, "tokens_out": 40, "latency_ms": 1200}
    usage = make.row("usage", person_id=his.her, cost_paise=12, **usage)
    make.row(
        "decisions",
        wakeup_id=wake,
        person_id=his.her,
        step=1,
        input_summary={},
        offered=Jsonb(["call_service", "do_nothing"]),
        tool="call_service",
        arguments={"errand": taxi},
        allowed=True,
        usage_id=usage,
    )
    his.event("Someone on 9000012345 asked for a deposit", person=False)
    Home(make, "Meera")


if __name__ == "__main__":
    settings.database_url = create_database(f"{TEST_DB}_page")
    settings.operator_password = SecretStr(PASSWORD)
    settings.sarvam_phone_number = "+918040000000"  # made up, like everybody here
    with psycopg.connect(settings.database_url, autocommit=True, **db.CONNECT) as conn:
        fill(Make(conn))
    uvicorn.run("app.main:app", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8017)
