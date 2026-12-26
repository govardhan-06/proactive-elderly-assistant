"""Tells the incoming line who may ring and what it may then use. Everyone else stays `unknown` there.

Sent when it changed, at most once a minute. A number that is no longer hers is sent as unknown. Redis keeps
which numbers were sent, with a hash of what was said about each.
shortcut: if Redis loses that list, a number removed since the last update stays known at Sarvam; keep the
list in a table when people are removed often.
"""

import hashlib
import json

from redis import Redis

from app import channels, db, errand_types
from app.agent import wording
from app.channels.sarvam import SarvamChannel
from app.config import settings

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
                "app_overrides": {"initial_language_name": person["language"]},
            }
            for person in tx.execute("select id, name, phone, language from people order by id").fetchall()
        ]
    key = f"known_callers:{settings.database_url.rsplit('/', 1)[-1]}"
    with Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5) as redis:
        sent = redis.hgetall(key)
        hashes = {user["user_phone_number"]: _hash(user) for user in users}
        changed = [u for u in users if sent.get(u["user_phone_number"]) != hashes[u["user_phone_number"]]]
        gone = sorted(set(sent) - set(hashes))
        changed += [{"user_phone_number": number, "app_variables": UNKNOWN} for number in gone]
        if not changed or not redis.set(f"{key}:wait", 1, nx=True, ex=60):
            return 0
        channel.stream_known_callers(changed)
        if hashes:
            redis.hset(key, mapping=hashes)
        if gone:
            redis.hdel(key, *gone)
    return len(changed)


def errand_guide() -> str:
    """What to ask her for each kind of errand, from the type files, so a new kind needs no prompt change."""
    parts = []
    for kind in errand_types.load().values():
        asks = " ".join(f.ask + ("" if f.required else " (only if she brings it up)") for f in kind.fields)
        parts.append(f"{kind.use_when}\nAsk her: {asks}\nRules: {' '.join(kind.guidance)}")
    return "\n\n".join(parts)


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
