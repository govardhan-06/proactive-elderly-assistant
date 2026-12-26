import re
from pathlib import Path

import psycopg

CHECKS = (Path(__file__).parent / "constraint_checks.sql").read_text()


def test_the_database_refuses_and_accepts_what_each_check_says(empty_database):
    setup, *parts = re.split(r"^-- CHECK ", CHECKS, flags=re.M)
    wrong, refused = [], []
    with psycopg.connect(empty_database, autocommit=True) as conn:
        conn.execute(setup)
        for part in parts:
            label, statement = part.split("\n", 1)
            expect_refusal = " refused:" in label
            try:
                conn.execute(statement)
                happened = "accepted"
            except (psycopg.errors.IntegrityError, psycopg.errors.RaiseException) as error:
                happened = f"refused by {error.diag.constraint_name or error.diag.message_primary}"
                refused.append(label)
            print(label, "->", happened)
            if happened.startswith("refused") != expect_refusal:
                wrong.append((label, happened))
    assert not wrong
    assert (len(refused), len(parts) - len(refused)) == (50, 16)
