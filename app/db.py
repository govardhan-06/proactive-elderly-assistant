"""Postgres access: `with db.transaction() as tx:` then plain SQL. Rows are dicts."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cache

import psycopg
from psycopg.rows import dict_row
from psycopg.types.datetime import DatetimeDumper, TimestamptzLoader
from psycopg_pool import ConnectionPool

from app.config import settings

Tx = psycopg.Connection[dict]

# Postgres 'infinity' (people.paused_until, "until resumed"), which psycopg refuses to read by default.
# It cannot be converted to another timezone: compare it with FOREVER first.
FOREVER = datetime.max.replace(tzinfo=UTC)


class _Dumper(DatetimeDumper):
    def dump(self, obj):
        return b"infinity" if obj == FOREVER else super().dump(obj)


class _Loader(TimestamptzLoader):
    def load(self, data):
        return FOREVER if bytes(data) == b"infinity" else super().load(data)


psycopg.adapters.register_dumper(datetime, _Dumper)
psycopg.adapters.register_loader("timestamptz", _Loader)

CONNECT = {"row_factory": dict_row, "options": "-c timezone=UTC"}


@cache  # opened on first use, so each Celery child gets its own after the fork
def pool() -> ConnectionPool:
    return ConnectionPool(
        settings.database_url, min_size=1, max_size=10, timeout=5, kwargs=CONNECT, open=True
    )


@contextmanager
def transaction() -> Iterator[Tx]:
    """Commits at the end, rolls back on an exception."""
    with pool().connection() as tx:
        yield tx


def lock_person(tx: Tx, person_id: int) -> None:
    """One change at a time per person, until the transaction ends. Take it before any other row lock."""
    if not tx.execute("select 1 from people where id = %s for no key update", [person_id]).fetchone():
        raise LookupError(f"no person {person_id}")
