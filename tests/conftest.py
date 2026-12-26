"""Shared fixtures. Needs `docker compose up -d --wait postgres redis`.

tx         an open transaction on an empty database, rolled back afterwards
make       builds rows in `tx` with made-up data: make.person(), make.errand(...), make.commitment(...)
live_make  the same on a committing connection, for code that opens its own `db.transaction()`
at         at("2027-01-10 21:04") fixes the clock (India time unless a timezone is given)
fake_channel, fake_models, fake_finder
           what channels.get_channel(), models.get_models() and fakes.get_finder() then return

Change a setting with `monkeypatch.setattr(settings, "dial_mode", "test_phones")`.
"""

import itertools
import os
import zlib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

for name in list(os.environ):  # a developer's own settings and keys must never reach a test
    if name.startswith("SARVAM_") or name in (
        "DIAL_MODE",
        "TEST_PHONES",
        "CLOCK_OFFSET_HOURS",
        "DATABASE_URL",
    ):
        del os.environ[name]

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from app import channels, clock, db, fakes, models
from app.config import settings

ROOT = Path(__file__).parent.parent
SERVER = settings.database_url.rsplit("/", 1)[0]
# one database per checkout, so parallel worktrees can share the compose Postgres
TEST_DB = f"test_{zlib.crc32(str(ROOT).encode()):08x}"
settings.database_url = f"{SERVER}/{TEST_DB}"


def create_database(name: str) -> str:
    """Creates an empty database with the schema and returns its URL."""
    with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("drop database if exists {} with (force)").format(sql.Identifier(name)))
        admin.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
    with psycopg.connect(f"{SERVER}/{name}") as conn:
        conn.execute((ROOT / "app/schema.sql").read_text())
    return f"{SERVER}/{name}"


@pytest.fixture(scope="session")
def database():
    yield create_database(TEST_DB)
    if db.pool.cache_info().currsize:
        db.pool().close()


@pytest.fixture
def empty_database():
    """The URL of a second empty database, for a test that must run on its own."""
    return create_database(f"{TEST_DB}_2")


@pytest.fixture
def tx(database):
    with psycopg.connect(database, **db.CONNECT) as conn:
        yield conn
        conn.rollback()


class Make:
    """Every method returns the new row's id. Any column can be passed by name."""

    def __init__(self, tx):
        self.tx = tx
        self._n = itertools.count(1)

    def row(self, table: str, **columns) -> int:
        values = [Jsonb(v) if isinstance(v, dict) else v for v in columns.values()]
        query = sql.SQL("insert into {} ({}) values ({}) returning id").format(
            sql.Identifier(table),
            sql.SQL(",").join(map(sql.Identifier, columns)),
            sql.SQL(",").join(sql.Placeholder() * len(columns)),
        )
        return self.tx.execute(query, values).fetchone()["id"]

    def phone(self) -> str:
        return f"+9190000{next(self._n):05d}"

    def person(self, **columns) -> int:
        return self.row("people", **{"name": "A", "phone": self.phone(), "language": "Malayalam"} | columns)

    def contact(self, person_id: int, **columns) -> int:
        defaults = {"name": "Shop", "phone": self.phone(), "source": "setup"}
        return self.row("contacts", person_id=person_id, **defaults | columns)

    def errand(self, person_id: int, **columns) -> int:
        defaults = {"kind": "general", "goal": "g", "started_by": "person"}
        return self.row("errands", person_id=person_id, **defaults | columns)

    def item(self, person_id: int, type: str = "errand", **columns) -> int:
        """An item of its own family web request."""
        request = self.row(
            "requests", person_id=person_id, channel="web", from_role="family", trust="family", text="t"
        )
        return self.row(
            "items", **{"request_id": request, "person_id": person_id, "type": type, "data": {}} | columns
        )

    def conversation(self, person_id: int | None, purpose: str = "tell_elder", **columns) -> int:
        """Queued by default. An ended one needs state="ended" and a result; ask_service and commit need
        errand_id and contact_id, ask_elder needs errand_id."""
        defaults = {"other_number": self.phone(), "state": "queued"}
        return self.row("conversations", person_id=person_id, purpose=purpose, **defaults | columns)

    def commitment(self, errand_id: int, contact_id: int, status: str = "placing") -> int:
        """An offer, her yes to it, and the commitment. Add its call with make.commit_call."""
        person = self.tx.execute("select person_id from errands where id = %s", [errand_id]).fetchone()[
            "person_id"
        ]
        ids = {"errand_id": errand_id, "contact_id": contact_id}
        offer = self.row("offers", person_id=person, **ids, kind="order", what="x", amount_paise=48000)
        asked = self.conversation(
            person, "ask_elder", errand_id=errand_id, offer_id=offer, state="ended", result="connected"
        )
        consent = self.row(
            "consents",
            **ids,
            offer_id=offer,
            conversation_id=asked,
            evidence={},
            scores={},
            created_at=clock.now(),
        )
        return self.row("commitments", **ids, consent_id=consent, offer_id=offer, status=status)

    def commit_call(self, commitment_id: int, **columns) -> int:
        row = self.tx.execute(
            "select e.person_id, c.errand_id, c.contact_id from commitments c"
            " join errands e on e.id = c.errand_id where c.id = %s",
            [commitment_id],
        ).fetchone()
        return self.conversation(purpose="commit", commitment_id=commitment_id, **row | columns)


@pytest.fixture
def make(tx):
    return Make(tx)


@pytest.fixture
def live_make(database):
    with psycopg.connect(database, autocommit=True, **db.CONNECT) as conn:
        yield Make(conn)
        tables = conn.execute(
            "select string_agg(quote_ident(tablename), ',') as t from pg_tables"
            " where schemaname = 'public' and tablename <> 'switches'"
        ).fetchone()["t"]
        conn.execute(f"truncate {tables} restart identity cascade")
        conn.execute("update switches set is_on = false")


@pytest.fixture
def at(monkeypatch):
    def fix(moment: str | datetime, tz: str = "Asia/Kolkata") -> datetime:
        if isinstance(moment, str):
            moment = datetime.fromisoformat(moment)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo(tz))
        monkeypatch.setattr(clock, "now", lambda: moment)
        return moment

    return fix


@pytest.fixture
def fake_channel(monkeypatch):
    fake = fakes.FakeChannel()
    monkeypatch.setattr(channels, "get_channel", lambda: fake)
    return fake


@pytest.fixture
def fake_models(monkeypatch):
    fake = fakes.FakeModels()
    monkeypatch.setattr(models, "get_models", lambda: fake)
    return fake


@pytest.fixture
def fake_finder(monkeypatch):
    fake = fakes.FakeFinder()
    monkeypatch.setattr(fakes, "get_finder", lambda: fake)
    return fake
