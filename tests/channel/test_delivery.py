"""Placing calls and taking in what comes back, against a real database."""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from app import delivery, guard, results
from app.agent import wording
from app.channels import known_callers
from app.config import settings
from app.contracts import ConversationResult, SendRefused, SendUncertain
from app.db import FOREVER
from tests.channel import payloads

pytestmark = pytest.mark.usefixtures("words", "sarvam_settings", "facts")
NOW = "2027-01-10 10:00"


@pytest.fixture(autouse=True)
def morning(at):
    return at(NOW)


def get(make, conversation_id):
    return make.tx.execute("select * from conversations where id = %s", [conversation_id]).fetchone()


def wakeups(make):
    return make.tx.execute("select * from wakeups order by id").fetchall()


def inbox(make):
    return make.tx.execute("select * from inbox order by id").fetchall()


@pytest.fixture
def person(live_make):
    return live_make.person(phone="+919000000001", family_phone="+919000000002")


@pytest.fixture
def call(live_make, person):
    return live_make.conversation(person, other_number="+919000000001", cost_paise=1950)


@pytest.fixture
def commit(live_make, person):
    shop = live_make.contact(person)
    errand = live_make.errand(person, contact_id=shop)
    commitment = live_make.commitment(errand, shop)
    number = live_make.tx.execute("select phone from contacts where id = %s", [shop]).fetchone()["phone"]
    return live_make.commit_call(commitment, cost_paise=1170, other_number=number)


# ---- sending -------------------------------------------------------------------


def test_a_call_is_placed_once(live_make, call, fake_channel, morning):
    delivery.deliver(call)
    delivery.deliver(call)
    [out] = fake_channel.sent
    row = get(live_make, call)
    assert (row["state"], row["provider_id"]) == ("active", f"fake-{out.ref}")
    assert row["started_at"] == morning
    assert row["claimed_until"] == morning + timedelta(minutes=8)  # when to look it up
    assert row["token_hash"] == hashlib.sha256(out.webhook_token.encode()).hexdigest()
    assert len(out.webhook_token) >= 43
    assert row["variables"] == out.variables
    assert (out.variables["purpose"], out.variables["known_facts"]) == ("tell_elder", "her facts")


def test_the_guard_is_asked_about_the_newest_reminder_a_person_set(
    live_make, person, call, fake_channel, monkeypatch, morning
):
    ids = {}
    for minutes, who in ((9, "person"), (5, "family"), (1, "agent")):
        since = morning - timedelta(minutes=minutes)
        ids[who] = live_make.row("reminders", person_id=person, text="t", created_by=who, pending_since=since)
        live_make.row("topics", conversation_id=call, person_id=person, reminder_id=ids[who])
    asked = []
    real = guard.may_contact
    monkeypatch.setattr(guard, "may_contact", lambda *a, **k: asked.append(a[5]) or real(*a, **k))
    delivery.deliver(call)
    assert asked == [ids["family"]]


def test_a_service_never_gets_her_facts(live_make, commit, fake_channel):
    delivery.deliver(commit)
    [out] = fake_channel.sent
    assert (out.variables["purpose"], out.variables["known_facts"]) == ("commit", "")
    assert get(live_make, commit)["variables"]["known_facts"] == ""


def test_a_red_alert_is_marked_for_the_voice_agent(live_make, person, fake_channel, at):
    at("2027-01-10 23:00")
    event = live_make.row("events", person_id=person, kind="emergency", level="red", text="t")
    delivery.deliver(
        live_make.conversation(person, "tell_family", event_id=event, other_number="+919000000002")
    )
    [out] = fake_channel.sent
    assert (out.variables["purpose"], out.variables["known_facts"]) == ("family_alert", "")


def test_a_message_to_family_never_carries_her_facts(live_make, person, fake_channel):
    item = live_make.item(person, "tell_family")
    call = live_make.conversation(person, "tell_family", item_id=item, other_number="+919000000002")
    delivery.deliver(call)
    [out] = fake_channel.sent
    assert (out.variables["purpose"], out.variables["known_facts"]) == ("tell_family", "")
    assert get(live_make, call)["variables"]["known_facts"] == ""


def test_a_question_to_her_carries_her_facts(live_make, person, fake_channel):
    errand = live_make.errand(person)
    call = live_make.conversation(person, "ask_elder", errand_id=errand, other_number="+919000000001")
    delivery.deliver(call)
    assert fake_channel.sent[0].variables["known_facts"] == "her facts"


def test_her_own_reminder_rings_before_calling_hours(live_make, person, fake_channel, at, call):
    moment = at("2027-01-10 06:00")
    reminder = live_make.row("reminders", person_id=person, text="t", created_by="person", next_at=moment)
    live_make.row("topics", conversation_id=call, person_id=person, reminder_id=reminder)
    delivery.deliver(call)
    assert len(fake_channel.sent) == 1


@pytest.mark.parametrize(
    "hour, until", [("21:04", "2027-01-11 08:00+05:30"), ("07:00", "2027-01-10 08:00+05:30")]
)
def test_not_now_cancels_without_a_try_and_comes_back(live_make, person, call, fake_channel, at, hour, until):
    at(f"2027-01-10 {hour}")
    delivery.deliver(call)
    row = get(live_make, call)
    assert (row["state"], row["cost_paise"], row["started_at"]) == ("cancelled", 0, None)
    [wake] = wakeups(live_make)
    assert (wake["reason"], wake["due_at"]) == ("deferred", datetime.fromisoformat(until))
    assert fake_channel.sent == []


def test_a_pause_without_an_end_comes_back_when_she_resumes(live_make, person, call, fake_channel):
    live_make.tx.execute("update people set paused_until = 'infinity'")
    delivery.deliver(call)
    assert [w["due_at"] for w in wakeups(live_make)] == [FOREVER]
    assert fake_channel.sent == []


def test_pausing_everything_leaves_it_queued(live_make, call, fake_channel):
    live_make.tx.execute("update switches set is_on = true")
    delivery.deliver(call)
    assert get(live_make, call)["state"] == "queued"
    assert fake_channel.sent == []


def test_never_cancels_and_wakes_the_agent(live_make, call, fake_channel, monkeypatch):
    monkeypatch.setattr(settings, "dial_mode", "test_phones")
    delivery.deliver(call)
    row = get(live_make, call)
    assert (row["state"], row["cost_paise"]) == ("cancelled", 0)
    assert "test phones" in row["cancel_reason"]
    [wake] = wakeups(live_make)
    assert (wake["reason"], wake["conversation_id"]) == ("conversation_ended", call)
    assert fake_channel.sent == []


@pytest.mark.parametrize("number", ["+919000000001", "09000000001"])
def test_a_commit_waits_until_her_last_call_is_processed(live_make, commit, fake_channel, number):
    row = live_make.row(
        "inbox", source="webhook", dedupe_key="inbound:x", payload={"user_phone_number": number}
    )
    delivery.deliver(commit)
    assert get(live_make, commit)["state"] == "queued"
    assert fake_channel.sent == []
    live_make.tx.execute("update inbox set processed_at = now() where id = %s", [row])
    delivery.deliver(commit)
    assert len(fake_channel.sent) == 1


def her_yes(make, when):
    """Moves the yes, which can never be edited otherwise."""
    make.tx.execute("alter table consents disable trigger consents_fixed")
    make.tx.execute("update consents set created_at = %s", [when])
    make.tx.execute("alter table consents enable trigger consents_fixed")


def commitment(make):
    return make.tx.execute("select status from commitments").fetchone()["status"]


def test_an_old_yes_places_nothing(live_make, commit, fake_channel, morning):
    her_yes(live_make, morning - timedelta(hours=12))
    delivery.deliver(commit)
    assert (get(live_make, commit)["state"], commitment(live_make)) == ("cancelled", "not_placed")
    assert [(w["reason"], w["conversation_id"]) for w in wakeups(live_make)] == [
        ("conversation_ended", commit)
    ]
    assert fake_channel.sent == []


def test_an_old_yes_after_a_long_pause_places_nothing(live_make, commit, fake_channel, at, morning):
    her_yes(live_make, morning)
    live_make.tx.execute("update switches set is_on = true")
    delivery.deliver(commit)
    live_make.tx.execute("update switches set is_on = false")
    at(morning + timedelta(days=2))
    delivery.deliver(commit)
    assert get(live_make, commit)["state"] == "cancelled" and fake_channel.sent == []


def test_a_yes_under_12_hours_old_still_counts(live_make, commit, fake_channel, morning):
    her_yes(live_make, morning - timedelta(hours=11, minutes=59))
    delivery.deliver(commit)
    assert len(fake_channel.sent) == 1


def test_an_old_yes_does_not_hide_an_earlier_call_that_may_have_placed_it(
    live_make, commit, fake_channel, morning
):
    row = get(live_make, commit)
    live_make.commit_call(row["commitment_id"], state="lost", other_number=row["other_number"], **{"try": 2})
    her_yes(live_make, morning - timedelta(days=1))
    delivery.deliver(commit)
    assert (get(live_make, commit)["state"], commitment(live_make)) == ("cancelled", "placing")


def test_a_call_of_hers_that_nobody_can_read_never_lets_the_order_out(
    live_make, commit, fake_channel, monkeypatch, at, morning
):
    her_yes(live_make, morning)
    monkeypatch.setattr(results, "handle_result", lambda *_: 1 / 0)
    payload = payloads.inbound("+919000000001", "x")
    inbox_id = take(live_make, "webhook", "inbound:x", None, payload)
    for minutes in range(0, 14 * 60, 5):
        at(morning + timedelta(minutes=minutes))
        delivery.process_inbox(inbox_id)
        delivery.deliver(commit)
        if minutes == 20:  # family knows early, and it is still being tried
            assert len(live_make.tx.execute("select 1 from events where level = 'amber'").fetchall()) == 1
            assert inbox(live_make)[0]["payload"] is not None
            assert get(live_make, commit)["state"] == "queued"
    assert fake_channel.sent == []
    assert (get(live_make, commit)["state"], commitment(live_make)) == ("cancelled", "not_placed")
    [row] = inbox(live_make)
    assert row["processed_at"] and row["payload"] is None
    assert len(live_make.tx.execute("select 1 from events where level = 'amber'").fetchall()) == 1
    read = live_make.tx.execute("select read_at from conversations where purpose = 'inbound'").fetchone()
    assert read["read_at"] is not None


def test_someone_elses_unprocessed_call_does_not_hold_a_commit(live_make, commit, fake_channel):
    live_make.row("inbox", source="poll", dedupe_key="inbound:x", payload={"other_number": "+919000099999"})
    delivery.deliver(commit)
    assert len(fake_channel.sent) == 1


def test_a_clear_refusal_ends_as_failed(live_make, call, fake_channel, facts):
    fake_channel.starts = [SendRefused("no")]
    delivery.deliver(call)
    row = get(live_make, call)
    assert (row["state"], row["result"], row["cost_paise"]) == ("ended", "failed", 0)
    [(conversation_id, result)] = facts.results
    assert (conversation_id, result.result) == (call, "failed")
    assert fake_channel.looked_up == []


def test_wording_that_cannot_be_built_is_a_failed_call(live_make, call, fake_channel, facts, monkeypatch):
    monkeypatch.setattr(wording, "build", lambda *_: 1 / 0)
    delivery.deliver(call)
    assert get(live_make, call)["result"] == "failed"
    assert fake_channel.sent == [] and len(facts.results) == 1


def test_nothing_left_to_say_is_not_a_missed_call(live_make, call, fake_channel, facts, monkeypatch):
    class NothingToSay(Exception):
        pass

    def build(*_):
        raise NothingToSay

    monkeypatch.setattr(wording, "NothingToSay", NothingToSay, raising=False)
    monkeypatch.setattr(wording, "build", build)
    delivery.deliver(call)
    row = get(live_make, call)
    assert (row["state"], row["cost_paise"], row["result"]) == ("cancelled", 0, None)
    assert [w["reason"] for w in wakeups(live_make)] == ["conversation_ended"]
    assert fake_channel.sent == facts.results == []


def killed():
    raise SystemExit


@pytest.mark.parametrize("answer", [SendUncertain("timeout"), RuntimeError("odd"), killed])
def test_an_uncertain_send_is_looked_up_and_never_repeated(
    live_make, commit, fake_channel, facts, at, morning, answer
):
    fake_channel.starts = [answer]
    try:
        delivery.deliver(commit)
    except SystemExit:
        pass
    assert get(live_make, commit)["state"] == "starting"
    delivery.deliver(commit)
    delivery.look_up(commit)  # too early: the call could still be running
    assert fake_channel.looked_up == []
    for minutes in (6, 7, 8):
        at(morning + timedelta(minutes=minutes))
        delivery.look_up(commit)
        delivery.look_up(commit)  # a second worker with the same task
    row = get(live_make, commit)
    assert (row["state"], row["lookups"], len(fake_channel.looked_up)) == ("lost", 3, 3)
    assert row["cost_paise"] == 1170  # it may have happened, so it still counts
    assert row["ended_at"] == morning + timedelta(minutes=8)
    assert [conversation_id for conversation_id, _ in facts.results] == [commit]
    assert len(fake_channel.sent) == 1


def test_a_worker_killed_while_a_lost_call_is_handled(
    live_make, commit, fake_channel, facts, monkeypatch, at, morning
):
    with monkeypatch.context() as patch:
        patch.setattr(results, "handle_result", lambda *_: killed())
        delivery.deliver(commit)
        for minutes in (6, 7):
            at(morning + timedelta(minutes=minutes))
            delivery.look_up(commit)
        at(morning + timedelta(minutes=8))
        with pytest.raises(SystemExit):
            delivery.look_up(commit)
    assert get(live_make, commit)["state"] == "lost"
    [row] = inbox(live_make)
    assert row["processed_at"] is None
    at(morning + timedelta(minutes=40))
    delivery.process_inbox(row["id"])  # the scan
    assert [conversation_id for conversation_id, _ in facts.results] == [commit]


def test_a_real_result_beats_lost_that_was_not_handled_yet(live_make, call, fake_channel, facts):
    live_make.tx.execute("update conversations set state = 'lost' where id = %s", [call])
    row = get(live_make, call)
    lost = take(
        live_make, "lookup", f"lost:{call}", call, found(row, result="failed").model_dump(mode="json")
    )
    delivery.process_inbox(
        take(live_make, "lookup", f"outbound:{row['ref']}", call, found(row).model_dump(mode="json"))
    )
    delivery.process_inbox(lost)
    assert [result.result for _, result in facts.results] == ["connected"]


def test_a_worker_killed_before_sending_never_sends(live_make, call, fake_channel, monkeypatch, at, morning):
    monkeypatch.setattr(wording, "build", lambda *_: killed())
    with pytest.raises(SystemExit):
        delivery.deliver(call)
    monkeypatch.undo()
    at(morning + timedelta(minutes=1))
    row = get(live_make, call)
    assert (row["state"], row["claimed_until"]) == ("starting", morning + timedelta(minutes=8))


def found(row, **changes):
    values = {"ref": str(row["ref"]), "other_number": row["other_number"], "result": "connected"}
    turns = [{"role": "user", "original": "ശരി", "english": "ok"}]
    return ConversationResult(**values | {"turns": turns, "duration_s": 61} | changes)


def test_a_lost_worker_is_recovered_by_ref(live_make, call, fake_channel, facts, at, morning):
    fake_channel.starts = [SendUncertain("timeout")]
    delivery.deliver(call)
    row = get(live_make, call)
    fake_channel.results[str(row["ref"])] = found(row)
    at(morning + timedelta(minutes=8))
    delivery.look_up(call)
    row = get(live_make, call)
    assert (row["state"], row["result"], row["cost_paise"]) == ("ended", "connected", 760)
    assert [conversation_id for conversation_id, _ in facts.results] == [call]
    assert len(fake_channel.sent) == 1


def test_a_lookup_that_answers_about_another_number_is_not_used(
    live_make, call, fake_channel, facts, at, morning
):
    delivery.deliver(call)
    row = get(live_make, call)
    fake_channel.results[str(row["ref"])] = found(row, other_number="+919000099999")
    at(morning + timedelta(minutes=8))
    delivery.look_up(call)
    assert facts.results == [] and get(live_make, call)["state"] == "active"


def test_a_lookup_that_breaks_counts_as_one(live_make, call, fake_channel, at, morning, monkeypatch):
    delivery.deliver(call)
    monkeypatch.setattr(fake_channel, "lookup", lambda *_: 1 / 0)
    for minutes in (8, 9, 10):
        at(morning + timedelta(minutes=minutes))
        delivery.look_up(call)
    assert get(live_make, call)["state"] == "lost"


# ---- receiving -----------------------------------------------------------------


BOTH = [
    {"role": "agent", "original": "നമസ്കാരം", "english": "Hello, I am an AI assistant."},
    {"role": "user", "original": "പറയൂ", "english": "Yes, tell me."},
]


def transcript_is_ready(make, call, fake_channel):
    row = get(make, call)
    fake_channel.results[str(row["ref"])] = found(row, turns=BOTH)


def take(make, source, key, conversation_id, payload):
    with make.tx.transaction():
        return delivery.receive(make.tx, source, key, conversation_id, payload)


def test_an_outbound_result_ends_the_call_once(live_make, call, fake_channel, facts):
    delivery.deliver(call)
    ref = str(get(live_make, call)["ref"])
    transcript_is_ready(live_make, call, fake_channel)
    payload = payloads.outbound(ref)
    ids = [take(live_make, "webhook", f"outbound:{ref}", call, payload) for _ in range(3)]
    assert ids[1:] == [None, None]
    for _ in range(3):
        delivery.process_inbox(ids[0])
    row = get(live_make, call)
    assert (row["state"], row["result"], float(row["duration_s"])) == ("ended", "connected", 42.5)
    assert row["cost_paise"] == 350 + 2 * 20
    assert row["interaction_id"] == f"20250920/{ref}"
    [(conversation_id, result)] = facts.results
    assert (conversation_id, result.turns[1].english) == (call, "Yes, tell me.")
    assert result.turns[1].original == "പറയൂ"
    [saved] = inbox(live_make)
    assert saved["payload"] is None and saved["processed_at"] is not None


@pytest.mark.parametrize("status", ["busy", "no_answer", "failed"])
def test_a_call_that_did_not_connect_costs_nothing(live_make, call, fake_channel, facts, status):
    delivery.deliver(call)
    ref = str(get(live_make, call)["ref"])
    payload = payloads.not_connected(ref, status)
    delivery.process_inbox(take(live_make, "webhook", f"outbound:{ref}", call, payload))
    row = get(live_make, call)
    assert (row["state"], row["result"], row["cost_paise"]) == ("ended", status, 0)
    assert facts.results[0][1].result == status


def test_a_result_can_come_before_the_answer_to_our_send(live_make, call, fake_channel, facts):
    def answered_at_once():
        ref = str(get(live_make, call)["ref"])
        payload = payloads.not_connected(ref)
        delivery.process_inbox(take(live_make, "webhook", f"outbound:{ref}", call, payload))
        return f"attempt-{ref}"

    fake_channel.starts = [answered_at_once]
    delivery.deliver(call)
    assert get(live_make, call)["state"] == "ended"


def test_a_late_result_replaces_lost(live_make, call, fake_channel, facts):
    live_make.tx.execute("update conversations set state = 'lost', lookups = 3 where id = %s", [call])
    ref = str(get(live_make, call)["ref"])
    transcript_is_ready(live_make, call, fake_channel)
    payload = payloads.outbound(ref)
    delivery.process_inbox(take(live_make, "webhook", f"outbound:{ref}", call, payload))
    assert get(live_make, call)["state"] == "ended" and len(facts.results) == 1


def said(*texts, language="english"):
    return [{"role": "user", language: text} for text in texts]


@pytest.mark.parametrize(
    "looked_up, kept",
    [
        (said("വേണം", language="original"), [(None, "yes"), (None, "no, wait")]),
        (
            said("വേണം", "വേണ്ട", language="original"),
            [("വേണം", "yes"), ("വേണ്ട", "no, wait")],
        ),
    ],
    ids=["shorter: waits, then English alone", "same length: joined"],
)
def test_original_text_never_removes_what_the_webhook_said(
    live_make, call, fake_channel, facts, looked_up, kept, at, morning
):
    delivery.deliver(call)
    row = get(live_make, call)
    ref = str(row["ref"])
    fake_channel.results[ref] = found(row, turns=looked_up)
    spoken = [{"role": "user", "en_text": text} for text in ("yes", "no, wait")]
    payload = payloads.outbound(ref, interaction_transcript=spoken)
    inbox_id = take(live_make, "webhook", f"outbound:{ref}", call, payload)
    for minutes in (0, 1, 3):
        at(morning + timedelta(minutes=minutes))
        delivery.process_inbox(inbox_id)
    assert [(t.original, t.english) for t in facts.results[0][1].turns] == kept


def test_her_incoming_call_is_recorded_with_its_cost(live_make, person, fake_channel, facts):
    key = "inbound:20260828/x"
    payload = payloads.inbound("+919000000001", "20260828/x")
    delivery.process_inbox(take(live_make, "webhook", key, None, payload))
    [(conversation_id, result)] = facts.results
    row = get(live_make, conversation_id)
    assert (row["person_id"], row["purpose"], row["state"]) == (person, "inbound", "ended")
    assert (row["result"], row["cost_paise"]) == ("connected", 700 + 3 * 20)
    assert result.turns[1].original == "എന്റെ ഓർഡർ വേണ്ട."
    assert row["ended_at"] == datetime(2026, 8, 28, 7, 17, 26, tzinfo=UTC)


@pytest.mark.parametrize("transcript", [None, []])
def test_a_connected_call_without_words_waits_for_them(
    live_make, call, fake_channel, facts, at, morning, transcript
):
    delivery.deliver(call)
    ref = str(get(live_make, call)["ref"])
    payload = payloads.outbound(ref, interaction_transcript=transcript)
    inbox_id = take(live_make, "webhook", f"outbound:{ref}", call, payload)
    delivery.process_inbox(inbox_id)
    assert facts.results == [] and get(live_make, call)["state"] == "ended"
    transcript_is_ready(live_make, call, fake_channel)
    at(morning + timedelta(minutes=1))
    delivery.process_inbox(inbox_id)
    assert [turn.original for turn in facts.results[0][1].turns] == ["നമസ്കാരം", "പറയൂ"]


def test_a_caller_who_hung_up_at_once_is_not_waited_for(live_make, person, fake_channel, facts):
    payload = payloads.inbound("+919000000001", "x", duration=2, interaction_transcript=None)
    delivery.process_inbox(take(live_make, "webhook", "inbound:x", None, payload))
    assert facts.results[0][1].turns == []


def test_a_poll_before_the_words_are_there_leaves_the_call_to_the_webhook(
    live_make, person, provider, facts, monkeypatch
):
    monkeypatch.setattr(known_callers, "sync", lambda: 0)
    bare = {"original_transcript": [], "translate_transcript": [], "interaction_id": "x"}
    provider.answers["/elder-app/interactions"] = {
        "items": [payloads.interaction("x", "+919000000001", **bare)]
    }
    delivery.poll_inbound()
    payload = payloads.inbound("+919000000001", "x")
    delivery.process_inbox(take(live_make, "webhook", "inbound:x", None, payload))
    assert [result.turns[1].english for _, result in facts.results] == ["Cancel my order."]


def test_an_unknown_caller_has_no_person(live_make, fake_channel, facts):
    delivery.process_inbox(take(live_make, "webhook", "inbound:x", None, payloads.inbound("+14155550100")))
    [(conversation_id, _)] = facts.results
    row = get(live_make, conversation_id)
    assert (row["person_id"], row["other_number"]) == (None, "+14155550100")


def block(make, number):
    make.tx.execute("insert into blocked_numbers (phone, direction, reason) values (%s, 'in', 'r')", [number])


def test_a_blocked_callers_words_go_nowhere(live_make, fake_channel, facts):
    block(live_make, "+919000000005")
    inbox_id = take(live_make, "webhook", "inbound:x", None, payloads.inbound("+919000000005"))
    delivery.process_inbox(inbox_id)
    assert facts.results == []
    assert inbox(live_make)[0]["payload"] is None
    assert live_make.tx.execute("select cost_paise from conversations").fetchone()["cost_paise"] > 0


def test_a_number_blocked_before_it_was_registered_is_still_heard(live_make, fake_channel, facts):
    live_make.person(phone="+919000000005", family_phone="+919000000006")
    for number in ("+919000000005", "+919000000006"):
        block(live_make, number)
        payload = payloads.inbound(number, number)
        delivery.process_inbox(take(live_make, "webhook", f"inbound:{number}", None, payload))
    assert len(facts.results) == 2


def test_the_poll_finds_what_the_webhook_missed_and_nothing_twice(live_make, person, fake_channel, facts):
    fake_channel.inbound = [
        found({"ref": None, "other_number": "+919000000001"}, ref=None, inbound=True, interaction_id="i-1")
    ]
    take(live_make, "webhook", "inbound:i-2", None, payloads.inbound("+919000000001", "i-2"))
    fake_channel.inbound.append(fake_channel.inbound[0].model_copy(update={"interaction_id": "i-2"}))
    delivery.poll_inbound()
    delivery.poll_inbound()
    assert [result.interaction_id for _, result in facts.results] == ["i-1"]


def test_a_live_alert_is_handed_on_during_the_call(live_make, facts, fake_channel):
    inbox_id = take(live_make, "alert", "alert:x", None, {"kind": "emergency", "number": "n"})
    delivery.process_inbox(inbox_id)
    delivery.process_inbox(inbox_id)
    assert facts.alerts == [inbox_id]
    assert inbox(live_make)[0]["payload"] is None


def test_an_alert_that_fails_does_not_hide_what_was_said(
    live_make, call, fake_channel, facts, monkeypatch, at, morning
):
    monkeypatch.setattr(results, "handle_alert", lambda _: 1 / 0)
    live_make.tx.execute(
        "update conversations set state = 'ended', result = 'connected' where id = %s", [call]
    )
    inbox_id = take(live_make, "alert", "alert:x", call, {"kind": "emergency"})
    for hour in range(5):
        at(morning + timedelta(hours=hour))
        delivery.process_inbox(inbox_id)
    [row] = inbox(live_make)
    assert (row["attempts"], row["payload"]) == (5, None)
    assert get(live_make, call)["read_at"] is None
    assert wakeups(live_make) == []
    [event] = live_make.tx.execute("select level from events").fetchall()
    assert event["level"] == "amber"  # family still hears that something went wrong


def test_a_result_that_cannot_be_handled_is_tried_again_then_reported(
    live_make, call, fake_channel, monkeypatch, at, morning, caplog
):
    def broken(*_):
        raise ValueError("she said +919000000001")

    monkeypatch.setattr(results, "handle_result", broken)
    delivery.deliver(call)
    ref = str(get(live_make, call)["ref"])
    transcript_is_ready(live_make, call, fake_channel)
    inbox_id = take(live_make, "webhook", f"outbound:{ref}", call, payloads.outbound(ref))
    for hour in range(1, 8):
        delivery.process_inbox(inbox_id)
        delivery.process_inbox(inbox_id)  # not again until it is due
        assert inbox(live_make)[0]["attempts"] == min(hour, 5)
        at(morning + timedelta(hours=hour))
    [row] = inbox(live_make)
    assert row["processed_at"] and row["payload"] is None and "ValueError" in row["error"]
    assert get(live_make, call)["read_at"] is not None  # or everything would wait for it for ever
    [event] = live_make.tx.execute("select * from events").fetchall()
    assert (event["level"], event["conversation_id"]) == ("amber", call)
    assert [w["reason"] for w in wakeups(live_make)] == ["conversation_ended"]
    assert "9000000001" not in caplog.text and "9000000001" not in row["error"]


def test_the_demo_clock_moves_provider_times_too(live_make, person, fake_channel, facts, monkeypatch):
    monkeypatch.setattr(settings, "clock_offset_hours", 48)
    delivery.process_inbox(
        take(live_make, "webhook", "inbound:x", None, payloads.inbound("+919000000001", "x"))
    )
    assert facts.results[0][1].ended_at == datetime(2026, 8, 30, 7, 17, 26, tzinfo=UTC)


def test_the_whole_path_logs_no_number_and_no_token(live_make, call, provider, facts, caplog):
    caplog.set_level(logging.DEBUG)
    ref = str(get(live_make, call)["ref"])
    talk = payloads.interaction(ref, "+919000000001")
    provider.answers = {
        "/outbounds": {"attempt_id": "a-1"},
        "/attempts": {"items": [payloads.attempt(ref, "+919000000001")]},
        "/interactions": {"items": [talk]},
    }
    delivery.deliver(call)
    token = json.loads(provider.requests[0].content)["webhook_config"]["url"].rsplit("/", 1)[1]
    ref = str(get(live_make, call)["ref"])
    payload = payloads.outbound(ref)
    delivery.process_inbox(take(live_make, "webhook", f"outbound:{ref}", call, payload))
    assert get(live_make, call)["state"] == "ended"
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "9000000001" not in text and token not in text and "Yes, tell me" not in text
