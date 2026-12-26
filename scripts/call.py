"""Places one real call to one of your own test phones, waits for the result and prints it.

Needs DIAL_MODE=test_phones, the number in TEST_PHONES, and a person with that number (signed up on the website).
It goes through the same checks as every call. The result arrives through the web app and worker if they run
at PUBLIC_URL, otherwise it is looked up a few minutes after the longest possible call.

    uv run --env-file .env scripts/call.py 9876543210 --say "This is a test. Ask how her day was."
"""

import argparse
import json
import sys
import time

from psycopg.errors import UniqueViolation

from app import clock, db, delivery, guard
from app.config import settings
from app.contracts import Outgoing
from app.numbers import BadNumber, normal_number

# everything else in a saved payload is replaced: names, numbers, ids and what was said
KEPT = {"role", "status", "completion_status", "connectivity_status", "next_action_status"}
KEPT |= {"start_datetime", "end_datetime", "executed_at", "started_at", "ended_at", "result"}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("number")
    parser.add_argument("--say", default="This is a test call. Ask how her day was, then say goodbye.")
    parser.add_argument("--save", help="write the raw result here, with everything private replaced")
    args = parser.parse_args(argv)

    if settings.dial_mode != "test_phones":
        return _no("DIAL_MODE is not test_phones")
    try:
        number = normal_number(args.number)
    except BadNumber as error:
        return _no(str(error))
    if number not in settings.test_phones.split(","):
        return _no("that number is not in TEST_PHONES")
    with db.transaction() as tx:
        person = tx.execute("select id, name, language from people where phone = %s", [number]).fetchone()
    if person is None:
        return _no("nobody has that number yet: sign them up on the website first")
    try:
        with db.transaction() as tx:
            call_id = tx.execute(
                "insert into conversations (person_id, purpose, other_number, state, cost_paise)"
                " values (%s, 'tell_elder', %s, 'queued', %s) returning id",
                [person["id"], number, guard.worst_cost_paise("tell_elder")],
            ).fetchone()["id"]
    except UniqueViolation:
        return _no("another call to that number is waiting or running")

    def words(_tx, _id) -> Outgoing:
        return Outgoing(
            ref="",  # delivery fills in the empty ones
            agent="elder",
            to_number=number,
            language=person["language"],
            variables={"speaking_to": person["name"], "brief": args.say},
            webhook_token="",
        )

    delivery.deliver(call_id, words)
    call = _wait_for_the_end(call_id, args.save)
    if call["state"] == "queued":
        with db.transaction() as tx:  # nobody is waiting for it any more
            tx.execute(
                "update conversations set state = 'cancelled', cost_paise = 0"
                " where id = %s and state = 'queued'",
                [call_id],
            )
        return _no("everything is paused")
    if call["state"] == "cancelled":
        return _no(call["cancel_reason"])
    print(f"{call['state']}: {call['result']}, {call['duration_s'] or 0} s, Rs {call['cost_paise'] / 100}")
    return 0 if call["state"] == "ended" else 1


def _wait_for_the_end(call_id: int, save: str | None) -> dict:
    while True:
        with db.transaction() as tx:
            call = tx.execute("select * from conversations where id = %s", [call_id]).fetchone()
            raw = tx.execute(
                "select payload from inbox where conversation_id = %s and source <> 'alert'"
                " and payload is not null",
                [call_id],
            ).fetchone()
        if save and raw:
            with open(save, "w") as file:
                json.dump(redact(raw["payload"]), file, ensure_ascii=False, indent=2)
            save = None
        if call["state"] not in ("starting", "active"):
            return call
        if call["claimed_until"] <= clock.now():
            delivery.look_up(call_id)
        time.sleep(1)


def redact(value, key: str = ""):
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    return "redacted" if isinstance(value, str) and key not in KEPT else value


def _no(reason: str) -> int:
    print(f"No call was placed: {reason}.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
