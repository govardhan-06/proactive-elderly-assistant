"""Adds a person the assistant looks after, with their family contact and the family's login.

    uv run --env-file .env scripts/add_person.py --name "..." --phone 9876543210 --language Malayalam \\
        --family-name "..." --family-relation son --family-phone 9812345678 --family-login someone

Asks for the family's password. With real calls on, it also tells the incoming line to recognise them.
"""

import argparse
import getpass
import hashlib
import secrets
import sys

from psycopg.errors import UniqueViolation

from app import db
from app.channels import known_callers
from app.numbers import BadNumber, normal_number

LANGUAGES = (
    "Hindi Tamil Telugu Bengali Marathi Gujarati Kannada Malayalam Punjabi Odia Assamese English".split()
)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--name", required=True)
    parser.add_argument("--called", help='what they like to be called, such as "Achan" or "Uncle"')
    parser.add_argument("--phone", required=True)
    parser.add_argument("--language", required=True, choices=LANGUAGES)
    parser.add_argument("--area", help="town or locality; all that a search may use")
    parser.add_argument("--address", help="given to a service only after their yes")
    parser.add_argument("--family-name")
    parser.add_argument("--family-relation")
    parser.add_argument("--family-phone")
    parser.add_argument("--family-language", default="English", choices=LANGUAGES)
    parser.add_argument("--family-login")
    row = vars(parser.parse_args(argv))
    if len(row["called"] or "") > 40:
        return _no("--called can have up to 40 characters")
    try:
        row["phone"] = normal_number(row["phone"])
        row["family_phone"] = row["family_phone"] and normal_number(row["family_phone"])
    except BadNumber as error:
        return _no(str(error))
    row["password_hash"] = None
    if row["family_login"]:
        password = getpass.getpass("Password for the family's login: ")
        if len(password) < 8:
            return _no("the password needs at least 8 characters")
        if password != getpass.getpass("Again: "):
            return _no("the two passwords differ")
        row["password_hash"] = hash_password(password)
    try:
        with db.transaction() as tx:
            person = tx.execute(
                "insert into people (name, called, phone, language, area, address, family_name,"
                " family_relation, family_phone, family_language, family_login, family_password_hash)"
                " values (%(name)s, %(called)s, %(phone)s, %(language)s, %(area)s, %(address)s,"
                " %(family_name)s, %(family_relation)s, %(family_phone)s, %(family_language)s,"
                " %(family_login)s, %(password_hash)s) returning id",
                row,
            ).fetchone()
    except UniqueViolation:
        return _no("somebody already has that phone number or that family login")
    print(f"Added person {person['id']}.")
    try:
        sent = known_callers.sync()
        print(f"Sent to the incoming line: {sent}.")
    except Exception as error:  # she is added; the worker sends it again every 3 minutes
        print(f"The incoming line does not know them yet: {type(error).__name__}.", file=sys.stderr)
    return 0


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${key.hex()}"


def _no(reason: str) -> int:
    print(f"Nobody was added: {reason}.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
