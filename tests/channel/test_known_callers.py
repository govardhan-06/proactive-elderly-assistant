import csv
import io
import json
from email import message_from_bytes

import httpx
import pytest
from redis import Redis

from app import errand_types
from app.agent import wording
from app.channels import known_callers
from app.config import settings
from tests.channel import payloads

LINE = {"deployment_id": "d-1", "app_id": payloads.ELDER, "status": "active", "phone_numbers": [payloads.US]}


def sent(line):
    """The callers in each upload, as {column: value}."""
    uploads = []
    for request in line.requests:
        if request.url.path.endswith("/deployments/d-1/cohorts/upload"):
            head = b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n"
            parts = {
                part.get_param("name", header="Content-Disposition"): part.get_payload(decode=True).decode()
                for part in message_from_bytes(head + request.content).get_payload()
            }
            columns = json.loads(parts["cohort_transformation_file"])
            rows = list(csv.DictReader(io.StringIO(parts["cohort_file"], newline="")))
            named = [columns["phone_number"], *columns["app_variables"].values()]
            named += columns["app_overrides"].values()
            assert {column["column_name"] for column in named} == set(rows[0])
            uploads.append(rows)
    return uploads


def saved(status="completed", rejected=0):
    result = None if status == "processing" else {"rejected_records": rejected}
    return {"cohort_id": "k-1", "status": status, "result": result}


@pytest.fixture
def redis(database):
    with Redis.from_url(settings.redis_url) as redis:
        key = f"known_callers:{settings.database_url.rsplit('/', 1)[-1]}"
        keys = [key, f"{key}:wait", f"{key}:sent"]
        redis.delete(*keys)
        yield lambda: redis.delete(f"{key}:wait")  # a minute passes
        redis.delete(*keys)


@pytest.fixture
def facts_text(monkeypatch):
    texts = {}
    monkeypatch.setattr(wording, "known_facts", lambda tx, pid: texts.get(pid, ""), raising=False)
    return texts


@pytest.fixture
def line(provider, redis, facts_text):
    provider.answers = {
        "/deployments": {"items": [LINE]},
        "/cohorts/upload": saved("processing"),
        "/cohorts/k-1": saved(),
    }
    return provider


def test_a_changed_fact_is_sent_once(line, live_make, redis, facts_text):
    first = live_make.person(phone="+919000000001", name="A", language="Malayalam")
    live_make.person(phone="+919000000002", name="B", language="Tamil")
    facts_text[first] = "Tablets: ordered today."
    assert (known_callers.sync(), known_callers.sync()) == (2, 0)
    facts_text[first] = 'Tablets: "delivered",\nall 30.'
    assert known_callers.sync() == 0  # at most once a minute
    redis()
    assert (known_callers.sync(), known_callers.sync()) == (1, 0)
    assert [len(rows) for rows in sent(line)] == [2, 1]
    assert sent(line)[1] == [
        {
            "phone": "+919000000001",
            "language": "Malayalam",
            "opening": wording.opening("inbound", "Malayalam", call_them="A"),
            "caller_status": "known",
            "speaking_to": "A",
            "known_facts": 'Tablets: "delivered",\nall 30.',
            "errand_guide": known_callers.errand_guide(),
        }
    ]


UNKNOWN = {
    "language": "",
    "opening": "",
    "caller_status": "unknown",
    "speaking_to": "",
    "known_facts": "",
    "errand_guide": "",
}


def test_a_number_that_is_no_longer_hers_becomes_unknown(line, live_make, redis, facts_text):
    moved = live_make.person(phone="+919000000001")
    removed = live_make.person(phone="+919000000002")
    facts_text[moved] = facts_text[removed] = "private"
    known_callers.sync()
    redis()
    live_make.tx.execute("update people set phone = '+919000000003' where id = %s", [moved])
    assert known_callers.sync() == 2
    redis()
    live_make.tx.execute("delete from people where id = %s", [removed])
    line.answers["/cohorts/upload"] = httpx.Response(500)
    with pytest.raises(httpx.HTTPStatusError):
        known_callers.sync()
    line.answers["/cohorts/upload"] = saved("processing")
    redis()
    assert known_callers.sync() == 1  # nobody else changed, and the failed one is sent again
    redis()
    assert known_callers.sync() == 0
    _, change, _, last = sent(line)
    assert change[0]["phone"] == "+919000000003"
    assert change[1] == {"phone": "+919000000001"} | UNKNOWN
    assert last == [{"phone": "+919000000002"} | UNKNOWN]


def test_a_failed_update_is_sent_again(line, live_make, redis):
    live_make.person()
    line.answers["/cohorts/upload"] = httpx.Response(500)
    with pytest.raises(httpx.HTTPStatusError):
        known_callers.sync()
    line.answers["/cohorts/upload"] = saved("processing")
    redis()
    assert known_callers.sync() == 1


@pytest.mark.parametrize("answer", [saved("failed"), saved(rejected=1)])
def test_an_update_sarvam_did_not_take_is_sent_again(line, live_make, redis, answer):
    live_make.person()
    line.answers["/cohorts/k-1"] = answer
    assert known_callers.sync() == 1
    redis()
    assert known_callers.sync() == 1
    line.answers["/cohorts/k-1"] = saved()
    redis()
    assert known_callers.sync() == 0


def test_somebody_removed_before_sarvam_confirmed_her_is_still_forgotten(line, live_make, redis):
    live_make.person(phone="+919000000001")
    line.answers["/cohorts/k-1"] = saved("failed")  # it may have taken some of them
    known_callers.sync()
    live_make.tx.execute("delete from people")
    redis()
    assert known_callers.sync() == 1
    assert sent(line)[-1] == [{"phone": "+919000000001"} | UNKNOWN]


def test_an_update_still_being_taken_is_waited_for(line, live_make, redis, facts_text):
    person = live_make.person()
    line.answers["/cohorts/k-1"] = saved("processing")
    assert known_callers.sync() == 1
    facts_text[person] = "newer"
    redis()
    assert known_callers.sync() == 0
    line.answers["/cohorts/k-1"] = saved()
    assert known_callers.sync() == 1  # what changed meanwhile


def test_only_registered_people_are_known(line, live_make):
    person = live_make.person(phone="+919000000001", family_phone="+919000000008")
    live_make.contact(person, phone="+919000000009")
    known_callers.sync()
    [rows] = sent(line)
    assert [row["phone"] for row in rows] == ["+919000000001"]


def test_an_unclear_line_is_not_guessed(line, live_make):
    live_make.person()
    line.answers["/deployments"] = {"items": [LINE, LINE]}
    with pytest.raises(RuntimeError, match="found 2"):
        known_callers.sync()


def test_fake_calls_send_nothing(fake_channel, live_make):
    live_make.person()
    assert known_callers.sync() == 0


def test_a_new_errand_type_reaches_the_guide_from_its_file(tmp_path, monkeypatch):
    (tmp_path / "taxi.toml").write_text(
        'use_when = "She needs a ride."\nfind_out = []\nshare_always = []\ncommits = ["booking"]\n'
        'guidance = ["Never pay in advance."]\n[[fields]]\nname = "where"\nask = "Where to?"\n'
    )
    monkeypatch.setattr(errand_types, "FOLDER", tmp_path)
    guide = known_callers.errand_guide()
    assert guide == "She needs a ride.\nAsk: Where to?\nRules: Never pay in advance."
