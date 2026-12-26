"""The page with made-up people, on its own database: uv run python -m tests.web.sample [port]

Log in as family-of-lakshmi (busy), family-of-george (an alert) or family-of-meera (nothing yet).
The password is PASSWORD in tests/web/conftest.py. The operator page has the same one.
"""

import sys
from datetime import timedelta

import psycopg
import uvicorn
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from app import clock, db
from app.config import settings
from tests.conftest import TEST_DB, Make, create_database
from tests.web.conftest import PASSWORD, Home


def fill(make: Make) -> None:
    def said(original, english):
        return {"key_lines": [{"original": original, "english": english}]}

    def ago(minutes):
        return {"started_at": clock.now() - timedelta(minutes=minutes), "cost_paise": 400}

    her = Home(make, "Lakshmi", family_name="Sam")
    clinic = make.contact(her.her, name="Hill Clinic", kind="clinic")
    visit = her.errand("Book a visit with the eye doctor", kind="appointment", contact_id=clinic)
    reading = {
        "service": {"result": "offer"},
        **said("തിങ്കളാഴ്ച പത്തുമണിക്ക് വരാം.", "She can come on Monday at ten."),
    }
    her.heard("ask_service", visit, reading, **ago(20))
    offer = her.offer(visit, "booking", None, "Eye check-up", when_text="Monday at 10 am")
    her.call("ask_elder", visit, offer_id=offer, state="active", started_at=clock.now())
    milk = her.errand("Order milk and rice", kind="grocery", contact="Corner Shop")
    her.committed(milk, "confirmed", reading={"commit": {"result": "confirmed"}}, **ago(200))
    her.close(milk, "done", closed_at=clock.now() - timedelta(hours=3))
    hours = her.errand("Ask when the library opens", contact="Library")
    her.heard("ask_service", hours, {"service": {"result": "answer"}}, **ago(1500))
    her.close(hours, "answered", answer="It opens at nine.", closed_at=clock.now() - timedelta(days=1))
    make.item(her.her, "question", data={"type": "question", "text": "Is Monday a holiday?"})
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
    his.committed(taxi, "unknown", kind="message", reading={"safety": {"fraud": "yes"}}, **ago(15))
    his.close(taxi, "unknown")
    alert = make.row(
        "events",
        person_id=his.her,
        kind="fraud",
        level="red",
        errand_id=taxi,
        text="We stopped a suspicious call. Please check with him.",
        evidence={"original": "अभी पैसे भेजो", "english": "Send the money now"},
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
    make.row(
        "events", person_id=None, kind="unknown_caller", text="Someone on 9000012345 asked for a deposit"
    )
    Home(make, "Meera")


if __name__ == "__main__":
    settings.database_url = create_database(f"{TEST_DB}_page")
    settings.operator_password = SecretStr(PASSWORD)
    with psycopg.connect(settings.database_url, autocommit=True, **db.CONNECT) as conn:
        fill(Make(conn))
    uvicorn.run("app.main:app", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8017)
