"""home(name) is one made-up person with a family login; page is a browser that is not logged in."""

import hashlib
import itertools
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import clock
from app.main import app
from app.web import auth

PASSWORD = "a made-up password"


def scrypt(password: str) -> str:
    salt = b"0123456789abcdef"
    return f"scrypt${salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()}"


HASH = scrypt(PASSWORD)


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
        reading = {"safety": {"fraud": "no"}, "identity_confirmed": True} | (reading or {})
        return self.call(
            purpose, errand, **{"state": "ended", "result": "connected", "reading": reading} | times | columns
        )

    def event(self, text, person=True, **columns):
        """As actions.record_event writes it, with the app's clock."""
        defaults = {"kind": "k", "created_at": clock.now(), "person_id": self.her if person else None}
        return self.make.row("events", text=text, **defaults | columns)

    def offer(self, errand, kind="order", amount=48000, what="2 litres of milk", **columns):
        contact = self.one("select contact_id from errands where id = %s", errand)
        ids = {"person_id": self.her, "errand_id": errand, "contact_id": contact}
        return self.make.row("offers", **ids, kind=kind, amount_paise=amount, what=what, **columns)

    def yes(self, errand, offer, shared=("person_name", "address"), evidence=None):
        contact = self.one("select contact_id from errands where id = %s", errand)
        return self.make.row(
            "consents",
            offer_id=offer,
            errand_id=errand,
            contact_id=contact,
            conversation_id=self.heard("ask_elder", errand, offer_id=offer),
            shared_fields=list(shared),
            created_at=clock.now(),
            evidence=evidence or {},
            scores={},
        )

    def committed(self, errand, status, kind="order", call=True, reading=None, **columns):
        offer = self.offer(errand, kind)
        consent = self.yes(errand, offer)
        contact = self.one("select contact_id from errands where id = %s", errand)
        ids = {"errand_id": errand, "contact_id": contact, "offer_id": offer}
        commitment = self.make.row("commitments", **ids, consent_id=consent, status=status)
        if call:
            self.heard("commit", errand, reading, commitment_id=commitment, **columns)
        return commitment

    def close(self, errand, outcome, **columns):
        values = {"status": "closed", "outcome": outcome, "closed_at": clock.now()} | columns
        sets = ", ".join(f"{name} = %s" for name in values)
        self.tx.execute(f"update errands set {sets} where id = %s", [*values.values(), errand])


class Browser(TestClient):
    def token(self, path="/"):
        return re.search(r'name="csrf" value="([^"]+)"', self.get(path).text)[1]

    def log_in(self, login, password=PASSWORD):
        data = {"csrf": self.token("/login"), "login": login, "password": password}
        return self.post("/login", data=data, follow_redirects=False)

    def submit(self, path, **data):
        return self.post(path, data={"csrf": self.token(), **data})


@pytest.fixture
def home(live_make):
    return lambda name="Testa", **columns: Home(live_make, name, **columns)


@pytest.fixture
def browser(database):
    auth.attempts.clear()
    return lambda: Browser(app)


@pytest.fixture
def page(browser):
    return browser()
