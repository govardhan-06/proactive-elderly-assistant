"""home(name) is one made-up person with a family login; page is a browser that is not logged in."""

import itertools
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import clock
from app.main import app
from app.web import auth
from app.web.auth import hash_password

PASSWORD = "a made-up password"


HASH = hash_password(PASSWORD)


class Home:
    """Short ways to put an errand in each state. `make` is conftest's, on `tx` or committing."""

    def __init__(self, make, name="Testa", **columns):
        self.make, self.tx, self.name = make, make.tx, name
        self.login = f"family-of-{name.lower()}"
        self.phone = make.phone()
        defaults = {"family_login": self.login, "family_password_hash": HASH, "family_phone": make.phone()}
        self.her = make.person(name=name, phone=self.phone, **defaults | columns)
        self.tries = itertools.count(1)

    def one(self, query, *args):
        row = self.tx.execute(query, args).fetchone()
        return row and next(iter(row.values()))

    def errand(self, goal="Get milk", contact="Corner Shop", confirmed=True, **columns):
        if contact and "contact_id" not in columns:
            columns["contact_id"] = self.make.contact(self.her, name=contact, used_at=clock.now())
        if confirmed:
            columns["confirmed_at"] = clock.now()
        defaults = {"kind": "general", "details": {"request": "milk"}}
        return self.make.errand(self.her, **defaults | {"goal": goal} | columns)

    def call(self, purpose, errand=None, **columns):
        if errand:
            columns |= {"errand_id": errand, "try": next(self.tries)}
            if purpose in ("ask_service", "commit"):
                columns["contact_id"] = self.one("select contact_id from errands where id = %s", errand)
        return self.make.conversation(self.her, purpose, **columns)

    def heard(self, purpose, errand=None, reading=None, **columns):
        """A connected call that was read."""
        times = {
            "started_at": clock.now() - timedelta(minutes=5),
            "ended_at": clock.now(),
            "read_at": clock.now(),
        }
        reading = {"safety": {"fraud": "no"}} | (reading or {})
        return self.call(
            purpose, errand, **{"state": "ended", "result": "connected", "reading": reading} | times | columns
        )

    def event(self, text, person=True, **columns):
        """As actions.record_event writes it, with the app's clock."""
        defaults = {"kind": "k", "created_at": clock.now(), "person_id": self.her if person else None}
        return self.make.row("events", text=text, **defaults | columns)

    def committed(self, errand, status, kind="order", call=True, reading=None, **columns):
        """What they asked for, in a call of its own, and what came of it. `columns` are the commitment's."""
        self.tx.execute("update errands set wants = %s where id = %s", [kind, errand])
        contact = self.one("select contact_id from errands where id = %s", errand)
        ids = {"person_id": self.her, "errand_id": errand, "contact_id": contact}
        asked = self.heard("inbound", other_number=self.phone)
        commitment = self.make.row("commitments", **ids, asked_in=asked, kind=kind, status=status, **columns)
        if call:
            self.heard("commit", errand, reading, commitment_id=commitment)
        return commitment

    def close(self, errand, outcome, **columns):
        values = {"status": "closed", "outcome": outcome, "closed_at": clock.now()} | columns
        sets = ", ".join(f"{name} = %s" for name in values)
        self.tx.execute(f"update errands set {sets} where id = %s", [*values.values(), errand])


class Browser(TestClient):
    def token(self, path="/"):
        return re.search(r'name="csrf" value="([^"]+)"', self.get(path).text)[1]

    def join(self, who, **answers):
        path = f"/join/{who}"
        return self.post(path, data={"csrf": self.token(path), **answers})

    def log_in(self, login, password=PASSWORD):
        data = {"csrf": self.token("/login"), "login": login, "password": password}
        return self.post("/login", data=data, follow_redirects=False)

    def submit(self, path, **data):
        return self.post(path, data={"csrf": self.token(), **data})


@pytest.fixture
def home(live_make):
    return lambda name="Testa", **columns: Home(live_make, name, **columns)


@pytest.fixture
def browser(live_make):  # which empties the database afterwards
    auth.attempts.clear()
    return lambda: Browser(app)


@pytest.fixture
def page(browser):
    return browser()
