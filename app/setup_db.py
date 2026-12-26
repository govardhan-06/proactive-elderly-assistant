"""Creates the tables in an empty database. Safe to run at every start: with tables there it does nothing.

python -m app.setup_db
"""

from pathlib import Path

import psycopg

from app.config import settings

SCHEMA = Path(__file__).with_name("schema.sql")


def main() -> None:
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("select pg_advisory_xact_lock(42)")  # two services can start at the same moment
        if conn.execute("select to_regclass('people')").fetchone()[0]:
            print("The database is ready.")
            return
        conn.execute(SCHEMA.read_text())
    print("Created the tables.")


if __name__ == "__main__":
    main()
