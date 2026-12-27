"""The database is set up by the app itself, so a cloud host needs nothing else."""

import psycopg
from psycopg import sql

from app import setup_db
from app.config import settings


def test_tables_are_made_once_and_then_left_alone(monkeypatch, database, capsys):
    base, name = settings.database_url.rsplit("/", 1)
    empty = f"{name}_empty"
    with psycopg.connect(f"{base}/postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("create database {}").format(sql.Identifier(empty)))
        try:
            monkeypatch.setattr(settings, "database_url", f"{base}/{empty}")
            setup_db.main()
            with psycopg.connect(settings.database_url) as conn:
                conn.execute(
                    "insert into people (name, phone, language) values ('A', '+919000000001', 'Tamil')"
                )
            setup_db.main()
            with psycopg.connect(settings.database_url) as conn:
                assert conn.execute("select count(*) from people").fetchone() == (1,)
            assert capsys.readouterr().out == "Created the tables.\nThe database is ready.\n"
        finally:
            admin.execute(sql.SQL("drop database {} with (force)").format(sql.Identifier(empty)))
