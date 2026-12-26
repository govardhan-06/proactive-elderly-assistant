"""Tells the incoming line who may ring and what it may then use. Everyone else stays `unknown` there.

Sent when it changed, at most once a minute. A number that is no longer hers is sent as unknown. Redis keeps
which numbers Sarvam has taken, with a hash of what was said about each, and the update still in progress.
shortcut: if Redis loses that list, a number removed since the last update stays known at Sarvam; keep the
list in a table when people are removed often.
"""

import hashlib
import json
import logging

from redis import Redis

from app import channels, db, errand_types
from app.agent import wording
from app.channels.sarvam import SarvamChannel
from app.config import settings

log = logging.getLogger(__name__)

FORGET_AFTER_S = 900  # an update that never finishes, or cannot be asked about, is sent again
UNKNOWN = {"caller_status": "unknown", "speaking_to": "", "known_facts": "", "errand_guide": ""}


def sync() -> int:
    """How many numbers were sent. Nothing happens with fake calls."""
    channel = channels.get_channel()
    if not isinstance(channel, SarvamChannel):
        return 0
    guide = errand_guide()
    with db.transaction() as tx:
        users = [
            {
                "user_phone_number": person["phone"],
                "app_variables": {
                    "caller_status": "known",
                    "speaking_to": person["name"],
                    "known_facts": wording.known_facts(tx, person["id"]),
                    "errand_guide": guide,
                },
                "app_overrides": {
                    "initial_language_name": person["language"],
                    "initial_bot_message": wording.opening(
                        "inbound", person["language"], call_them=person["called"] or person["name"]
                    ),
                },
            }
            for person in tx.execute("select * from people order by id").fetchall()
        ]
    key = f"known_callers:{settings.database_url.rsplit('/', 1)[-1]}"
    with Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5) as redis:
        if waiting := redis.get(f"{key}:sent"):
            waiting = json.loads(waiting)
            taken = channel.known_callers_taken(waiting["batches"])
            if taken is None:
                return 0
            redis.delete(f"{key}:sent")
            if taken:
                _remember(redis, key, waiting["hashes"])
            else:
                log.warning("Sarvam did not take the last update of the known callers; it is sent again")
        sent = redis.hgetall(key)
        hashes = {user["user_phone_number"]: _hash(user) for user in users}
        changed = [u for u in users if sent.get(u["user_phone_number"]) != hashes[u["user_phone_number"]]]
        gone = sorted(set(sent) - set(hashes))
        changed += [{"user_phone_number": number, "app_variables": UNKNOWN} for number in gone]
        if not changed or not redis.set(f"{key}:wait", 1, nx=True, ex=60):
            return 0
        # first, without a hash: whatever happens next, Sarvam may know these numbers
        redis.hset(key, mapping={user["user_phone_number"]: "" for user in changed})
        batches = channel.stream_known_callers(changed)
        told = {u["user_phone_number"]: hashes.get(u["user_phone_number"]) for u in changed}
        redis.set(f"{key}:sent", json.dumps({"batches": batches, "hashes": told}), ex=FORGET_AFTER_S)
    return len(changed)


def _remember(redis: Redis, key: str, hashes: dict[str, str | None]) -> None:
    """None: it is no longer anybody's."""
    for number, value in hashes.items():
        if value is None:
            redis.hdel(key, number)
        else:
            redis.hset(key, number, value)


def errand_guide() -> str:
    """What to ask her for each kind of errand, from the type files, so a new kind needs no prompt change."""
    parts = []
    for kind in errand_types.load().values():
        asks = " ".join(f.ask + ("" if f.required else " (only if they bring it up)") for f in kind.fields)
        parts.append(f"{kind.use_when}\nAsk: {asks}\nRules: {' '.join(kind.guidance)}")
    return "\n\n".join(parts)


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
