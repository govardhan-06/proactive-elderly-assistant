"""Time becomes work, and nothing waiting is ever lost."""

import json
from collections import Counter
from datetime import timedelta
from uuid import uuid4

import pytest

from app import actions, clock, guard, results, schedules
from app.contracts import ConversationResult, Verdict
from app.db import FOREVER
from tests.results.conftest import reading


class Day:
    """Moves the clock and scans. Calls that may be placed end the way `answers` says, then no_answer."""

    def __init__(self, desk, at, monkeypatch):
        self.desk, self.at, self.tx = desk, at, desk.tx
        self.sent: list[tuple[str, int]] = []
        self.answers: list[str] = []  # heard, busy, no_answer, lost
        self.rung: list = []  # (purpose, when)
        self.answering = True
        monkeypatch.setattr(schedules, "_send", lambda task, row_id: self.sent.append((task, row_id)))
        monkeypatch.setattr(schedules, "_tell_provider_who_we_know", lambda: None)

    def go(self, until, step=timedelta(minutes=1)):
        until = until if not isinstance(until, str) else self.at_time(until)
        while clock.now() < until:
            self.at(clock.now() + step)
            self.scan()

    def at_time(self, moment):
        before = clock.now()
        found = self.at(moment)
        self.at(before)
        return found

    def scan(self):
        self.sent.clear()
        schedules.scan()
        if self.answering:
            for _, row_id in [s for s in self.sent if s[0] == "deliver"]:
                self.deliver(row_id)

    def deliver(self, call):
        """What delivery does, without a provider."""
        row = self.desk.one("select * from conversations where id = %s", call)
        reminder = self.desk.one(
            "select r.id from topics t join reminders r on r.id = t.reminder_id where t.conversation_id = %s"
            " order by r.created_by = 'person' desc",
            call,
        )
        verdict = guard.may_contact(
            self.tx,
            row["person_id"],
            row["other_number"],
            row["purpose"],
            row["errand_id"],
            reminder and reminder["id"],
            event_id=row["event_id"],
            conversation_id=call,
        )
        if verdict.status != "yes":
            self.tx.execute(
                "update conversations set state = 'cancelled', cost_paise = 0 where id = %s", [call]
            )
            return
        answer = self.answers.pop(0) if self.answers else "no_answer"
        self.rung.append((row["purpose"], clock.now()))
        state, result = (
            ("lost", None) if answer == "lost" else ("ended", "connected" if answer == "heard" else answer)
        )
        self.tx.execute(
            "update conversations set state = %s, result = %s, started_at = %s, ended_at = %s, cost_paise = 0"
            " where id = %s",
            [state, result, clock.now(), clock.now(), call],
        )
        if answer == "heard":
            self.desk.models.script("read", reading(heard=True))
        results.handle_result(
            call, ConversationResult(other_number=row["other_number"], result=result or "failed")
        )

    def times(self, purpose="tell_elder"):
        return [
            f"{when.astimezone(clock.now().tzinfo):%d %H:%M}" for what, when in self.rung if what == purpose
        ]


@pytest.fixture
def day(desk, at, monkeypatch, caplog):
    yield Day(desk, at, monkeypatch)
    failed = [r.getMessage() for r in caplog.get_records("call") if r.levelname == "ERROR"]
    assert failed in ([], ["<lambda> failed"])  # scan() hides what goes wrong in one step


def remind(day, moment, **columns):
    defaults = {"text": "Take the walk", "created_by": "person"}
    return day.desk.make.row(
        "reminders", person_id=day.desk.her, next_at=day.at_time(moment), **defaults | columns
    )


# ---- reminders


def test_a_plain_reminder_rings_her_at_its_time_and_ends_when_heard(day):
    remind(day, "2027-01-10 11:30")
    day.answers = ["heard"]
    day.go("2027-01-10 13:00", timedelta(seconds=30))
    assert day.times() == ["10 11:30"]
    assert day.desk.one("select active, pending_since from reminders") == {
        "active": False,
        "pending_since": None,
    }
    assert day.desk.count("wakeups", "reason = 'reminder_due'") == 0


def test_an_early_reminder_from_her_or_family_rings_early_and_the_agents_waits(day):
    day.go("2027-01-11 05:00", timedelta(hours=1))
    remind(day, "2027-01-11 06:00")
    remind(day, "2027-01-11 06:30", created_by="family")
    remind(day, "2027-01-11 07:00", created_by="agent")
    day.answers = ["heard", "heard", "heard"]
    day.go("2027-01-11 09:00")
    assert day.times() == ["11 06:00", "11 06:30", "11 08:00"]


def test_one_reminder_that_may_ring_now_is_enough(day, monkeypatch):
    first, second = remind(day, "2027-01-10 11:01", created_by="agent"), remind(day, "2027-01-10 11:01")
    asked = guard.may_contact

    def only_hers(tx, person, number, purpose, errand=None, reminder_id=None, **more):
        if reminder_id == first:
            return Verdict(status="not_now", until=clock.now() + timedelta(hours=9))
        return asked(tx, person, number, purpose, errand, reminder_id, **more)

    monkeypatch.setattr(schedules.guard, "may_contact", only_hers)
    day.answering = False
    day.go("2027-01-10 11:02")
    assert day.desk.count("topics") == 2 and second


def test_reminders_due_together_share_the_call_already_waiting(day):
    waiting = day.desk.make.conversation(day.desk.her, other_number=day.desk.her_phone)
    first, second = remind(day, "2027-01-10 11:01"), remind(day, "2027-01-10 11:01")
    day.answering = False
    day.go("2027-01-10 11:03")
    topics = day.tx.execute("select conversation_id, reminder_id from topics order by reminder_id").fetchall()
    assert [(t["conversation_id"], t["reminder_id"]) for t in topics] == [(waiting, first), (waiting, second)]
    assert day.desk.count("conversations") == 1


def test_a_reminder_with_a_task_wakes_the_agent_instead(day):
    reminder = remind(day, "2027-01-10 11:30", task={"kind": "general", "goal": "g"})
    day.go("2027-01-10 12:30")
    wake = day.desk.one("select * from wakeups where reason = 'reminder_due'")
    assert wake["reminder_id"] == reminder and day.desk.count("wakeups", "reason = 'reminder_due'") == 1
    assert day.rung == []
    assert day.desk.one("select pending_since from reminders")["pending_since"]


def test_a_one_time_reminder_survives_everything(day):
    """A pause, a worker that dies with the call queued, two unanswered tries: then it rings."""
    remind(day, "2027-01-10 11:30")
    actions.pause(day.tx, day.desk.her, day.at_time("2027-01-10 13:00"))
    day.go("2027-01-10 12:59")
    assert day.rung == []
    day.answering = False
    day.go("2027-01-10 13:10")
    assert day.desk.count("conversations", "state = 'queued'") == 1
    day.answering, day.answers = True, ["no_answer", "busy", "heard"]
    day.go("2027-01-10 15:00")
    assert day.times() == ["10 13:11", "10 13:21", "10 13:31"]
    assert day.desk.one("select active from reminders")["active"] is False
    assert day.desk.events("reminder_missed") == []


def test_a_reminder_waits_while_her_phone_is_busy_with_another_call_of_ours(day):
    remind(day, "2027-01-10 11:10")
    other = day.desk.make.conversation(
        day.desk.her,
        other_number=day.desk.her_phone,
        state="active",
        claimed_until=day.at_time("2027-01-10 20:00"),
    )
    day.answers = ["heard"]
    day.go("2027-01-10 11:30")
    assert day.rung == [] and day.desk.one("select tries from reminders")["tries"] == 0
    day.tx.execute(
        "update conversations set state = 'ended', result = 'failed', ended_at = %s where id = %s",
        [clock.now(), other],
    )
    day.go("2027-01-10 11:32")
    assert day.times() == ["10 11:31"]


@pytest.mark.parametrize("answers", [["no_answer"] * 3, ["lost", "busy", "failed"]])
def test_after_three_tries_family_is_told(day, answers):
    remind(day, "2027-01-10 11:30")
    day.answers = answers
    day.go("2027-01-10 15:00")
    assert len(day.rung) == 3
    [alert] = day.desk.events("reminder_missed")
    assert alert["level"] == "amber" and alert["evidence"] == {"reminder": "Take the walk"}
    assert "Take the walk" not in alert["text"]  # the agent reads the text as our own words
    assert day.desk.one("select active from reminders")["active"] is False


def test_the_next_firing_records_the_unheard_one_as_missed(day):
    remind(day, "2027-01-10 11:30", repeat="daily")
    actions.pause(day.tx, day.desk.her)
    day.go("2027-01-11 11:30", timedelta(minutes=10))
    [missed] = day.desk.events("reminder_missed")
    assert missed["evidence"] == {"reminder": "Take the walk"} and "Take the walk" not in missed["text"]
    assert day.desk.one("select pending_since from reminders")["pending_since"] == clock.now()


def test_forty_days_of_reminders_and_reviews(day):
    for repeat, hour in (("daily", 9), ("weekly", 10), ("monthly", 12)):
        remind(day, f"2027-01-11 {hour:02}:00", repeat=repeat, text=repeat)
    remind(
        day, "2027-01-11 15:00", repeat="daily", text="ends", ends_on=day.at_time("2027-01-13 00:00").date()
    )
    day.answers = ["heard"] * 200
    day.go("2027-02-20 11:00", timedelta(hours=1))
    heard = Counter(
        (r["text"], f"{r['ended_at'].astimezone(clock.now().tzinfo):%m-%d %H}")
        for r in day.tx.execute(
            "select r.text, c.ended_at from topics t join reminders r on r.id = t.reminder_id"
            " join conversations c on c.id = t.conversation_id where t.told"
        )
    )
    assert max(heard.values()) == 1
    days = {
        text: sorted(when for name, when in heard if name == text)
        for text in ("daily", "weekly", "monthly", "ends")
    }
    assert len(days["daily"]) == 41 and all(when.endswith(" 09") for when in days["daily"])
    assert days["weekly"] == ["01-11 10", "01-18 10", "01-25 10", "02-01 10", "02-08 10", "02-15 10"]
    assert days["monthly"] == ["01-11 12", "02-11 12"]
    assert days["ends"] == ["01-11 15", "01-12 15", "01-13 15"]
    reviews = day.desk.count("wakeups", "reason = 'daily_review'")
    assert reviews == 42  # 10 January to 20 February


def test_after_two_days_of_silence_a_daily_reminder_rings_once(day, at):
    remind(day, "2027-01-10 11:30", repeat="daily")
    at("2027-01-12 12:00")
    day.answers = ["heard"]
    day.scan()
    day.scan()
    assert len(day.rung) == 1 and len(day.desk.events("reminder_missed")) == 1
    assert day.desk.one("select next_at from reminders")["next_at"] == day.at_time("2027-01-13 11:30")


def test_a_month_without_the_day_uses_its_last_day(day):
    remind(day, "2027-01-31 12:00", repeat="monthly")
    day.answers = ["heard"]
    day.go("2027-01-31 13:00", timedelta(hours=1))
    assert day.desk.one("select next_at from reminders")["next_at"] == day.at_time("2027-02-28 12:00")


# ---- red alerts


def test_an_emergency_rings_family_at_night_three_times_then_stays_on_the_page(day, at):
    at("2027-01-10 23:00")
    day.desk.finish(day.desk.call("inbound"), reading(emergency=True))
    day.go("2027-01-11 02:00")
    assert day.times("tell_family") == ["10 23:01", "10 23:06", "10 23:11"]
    call = day.desk.one("select * from conversations where purpose = 'tell_family' limit 1")
    [alert] = day.desk.events("emergency")
    assert (call["other_number"], call["event_id"]) == ("+919000099999", alert["id"])
    assert alert["level"] == "red"


def test_family_that_heard_it_is_not_rung_again(day):
    day.desk.finish(day.desk.call("ask_service"), reading(fraud="yes"))
    day.answers = ["no_answer", "heard"]
    day.go("2027-01-10 13:00")
    assert len(day.times("tell_family")) == 2


def stranger_rings(day, number="+919111111111", live=False, **said):
    """Somebody who is not her names her."""
    if live:  # raised during the call, by a number that is only in her contacts
        number = day.desk.one("select phone from contacts")["phone"]
        kind = "emergency" if said.get("emergency") else "fraud"
        payload = {"kind": kind, "number": number}
        inbox = day.desk.make.row("inbox", source="alert", dedupe_key=str(uuid4()), payload=payload)
        results.handle_alert(inbox)
    call = day.desk.call("inbound", person_id=None, other_number=number)
    day.desk.finish(call, reading(caller_claims="about Kamala Nair", **said))


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("said, rings", [({"emergency": True}, 3), ({"fraud": "yes"}, 1)])
def test_one_strangers_number_can_ring_family_only_so_often_a_day(day, said, rings, live):
    for _ in range(4):
        stranger_rings(day, live=live, **said)
        day.go(clock.now() + timedelta(minutes=20))
    assert len(day.times("tell_family")) == rings
    assert len(day.desk.events("emergency", "fraud")) == 4  # all on the page
    day.go("2027-01-11 12:40", timedelta(minutes=10))
    stranger_rings(day, live=live, **said)
    day.go(clock.now() + timedelta(minutes=20))
    assert len(day.times("tell_family")) == 2 * rings


def test_a_strangers_emergency_that_was_heard_is_enough_for_that_day(day):
    day.answers = ["no_answer", "heard"]
    for _ in range(2):
        stranger_rings(day, emergency=True)
        day.go(clock.now() + timedelta(minutes=20))
    assert len(day.times("tell_family")) == 2


def test_a_nuisance_caller_does_not_use_up_a_neighbours_emergency(day):
    day.answers = ["heard", "heard"]
    stranger_rings(day, emergency=True)
    day.go("2027-01-10 11:10")
    stranger_rings(day, number="+919111111112", emergency=True)
    day.go("2027-01-10 11:20")
    assert len(day.times("tell_family")) == 2


def test_unknown_numbers_together_stop_after_five_heard_but_never_hers_or_a_contacts(day):
    day.answers = ["heard"] * 9
    for n in range(7):
        stranger_rings(day, number=f"+9191111111{n:02}", emergency=True)
        day.go(clock.now() + timedelta(minutes=5))
    assert len(day.times("tell_family")) == 5
    shop = day.desk.one("select phone from contacts")["phone"]
    stranger_rings(day, number=shop, emergency=True)
    day.go(clock.now() + timedelta(minutes=5))
    day.desk.finish(day.desk.call("inbound"), reading(emergency=True))
    day.go(clock.now() + timedelta(minutes=5))
    assert len(day.times("tell_family")) == 7


def test_alerts_of_one_kind_share_one_call(day):
    for _ in range(3):
        actions.record_event(day.tx, day.desk.her, "fraud", "t", level="red")
    day.answers = ["heard"]
    day.go("2027-01-10 12:00")
    assert len(day.times("tell_family")) == 1


def test_strangers_never_hold_up_her_own_emergency(day):
    stranger_rings(day, emergency=True)
    stranger_rings(day, fraud="yes", number="+919111111112")
    day.go("2027-01-10 11:30")  # both have had their rings
    assert len(day.times("tell_family")) == 4
    day.desk.finish(day.desk.call("inbound"), reading(emergency=True))
    day.go("2027-01-10 12:00")
    assert len(day.times("tell_family")) == 7
    day.desk.finish(day.desk.call("inbound"), reading(emergency=True))  # and again, later
    day.go("2027-01-10 13:00")
    assert len(day.times("tell_family")) == 10


def test_her_own_emergency_goes_first_even_when_a_strangers_call_is_queued(day):
    day.answering = False
    stranger_rings(day, emergency=True)
    day.scan()
    day.desk.finish(day.desk.call("inbound"), reading(emergency=True))
    day.scan()
    rows = day.tx.execute(
        "select state, event_id from conversations where purpose = 'tell_family' order by id"
    ).fetchall()
    first, hers = day.desk.events("emergency")
    assert [(r["state"], r["event_id"]) for r in rows] == [("cancelled", first["id"]), ("queued", hers["id"])]
    day.answering = True
    day.go("2027-01-10 12:00")
    assert len(day.times("tell_family")) == 6  # three for her, then the stranger's


@pytest.mark.parametrize("kind, level", [("leak", "red"), ("stopped_unsure", "amber")])
def test_other_alerts_are_for_the_page_only(day, kind, level):
    actions.record_event(day.tx, day.desk.her, kind, "t", level=level)
    day.go("2027-01-10 11:10")
    assert day.rung == []


def test_an_alert_a_day_old_does_not_ring(day, at):
    actions.record_event(day.tx, day.desk.her, "fraud", "t", level="red")
    at("2027-01-11 11:00")
    day.scan()
    assert day.rung == []


def test_one_family_phone_for_two_people_hears_both(day):
    other = day.desk.make.person(family_phone="+919000099999")
    for person in (day.desk.her, other):
        actions.record_event(day.tx, person, "emergency", "t", level="red")
    day.answers = ["heard", "heard"]
    day.go("2027-01-10 11:05")
    assert len(day.times("tell_family")) == 2


# ---- wake-ups and abandoned work


def wake(day, person=None, **columns):
    person = person or day.desk.her
    values = {"reason": "scheduled", "dedupe_key": str(uuid4()), "due_at": clock.now()}
    return day.desk.make.row("wakeups", person_id=person, **values | columns)


def test_a_pause_ends_by_itself_and_her_work_goes_on(day):
    other = day.desk.make.person()
    day.desk.finish(day.desk.call("inbound"), reading(emergency=True))
    hers = day.desk.one("select id from wakeups")["id"]
    theirs = wake(day, other)
    day.scan()
    assert ("run_wakeup", theirs) in day.sent and ("run_wakeup", hers) not in day.sent
    day.go("2027-01-10 12:59")
    assert ("run_wakeup", hers) not in day.sent
    day.go("2027-01-10 13:00")
    assert ("run_wakeup", hers) in day.sent


def test_nothing_runs_early_and_a_pause_without_an_end_holds(day):
    later = wake(day, due_at=clock.now() + timedelta(minutes=5))
    day.scan()
    assert ("run_wakeup", later) not in day.sent
    actions.pause(day.tx, day.desk.her, FOREVER)
    day.go("2027-01-10 12:00", timedelta(minutes=30))
    assert ("run_wakeup", later) not in day.sent
    assert day.desk.count("wakeups", "reason = 'daily_review'") == 1  # from before the pause


def test_work_abandoned_at_each_stage_goes_on_without_a_second_call(day):
    day.answering = False
    past, future = clock.now() - timedelta(minutes=1), clock.now() + timedelta(minutes=5)
    make = day.desk.make
    queued = make.conversation(day.desk.her)
    dead = [make.conversation(day.desk.her, state=s, claimed_until=past) for s in ("starting", "active")]
    make.conversation(day.desk.her, state="active", claimed_until=future)
    raw = make.row("inbox", source="webhook", dedupe_key="a", payload={})
    crashed = make.row("inbox", source="webhook", dedupe_key="b", payload={}, claimed_until=past)
    make.row("inbox", source="webhook", dedupe_key="c", payload={}, claimed_until=future)
    make.row("inbox", source="webhook", dedupe_key="d", processed_at=past)
    stuck = wake(day, status="running", claimed_until=past)
    busy = wake(day, make.person(), status="running", claimed_until=future)
    day.scan()
    sent = [s for s in day.sent if s[0] != "run_wakeup"]
    assert sent == [
        ("deliver", queued),
        ("look_up", dead[0]),
        ("look_up", dead[1]),
        ("process_inbox", raw),
        ("process_inbox", crashed),
    ]
    assert ("run_wakeup", stuck) in day.sent and ("run_wakeup", busy) not in day.sent


def test_an_abandoned_wakeup_another_one_covers_is_dropped(day):
    old = wake(day, errand_id=day.desk.errand, status="running", claimed_until=clock.now())
    new = wake(day, errand_id=day.desk.errand)
    day.scan()
    rows = {r["id"]: r["status"] for r in day.tx.execute("select id, status from wakeups")}
    assert (rows[old], rows[new]) == ("cancelled", "pending")


def test_one_step_that_fails_does_not_stop_the_others(day, monkeypatch):
    monkeypatch.setattr(schedules, "_fire_reminders", lambda: 1 / 0)
    ready = wake(day)
    day.scan()
    assert ("run_wakeup", ready) in day.sent


def test_expired_memory_is_put_away_on_her_day(day):
    today = clock.now().date()
    for key, day_off in (("old", -1), ("today", 0), ("never", None)):
        expires = None if day_off is None else today + timedelta(days=day_off)
        day.desk.make.row(
            "memory",
            person_id=day.desk.her,
            kind="fact",
            key=key,
            value="v",
            source="setup",
            expires_on=expires,
        )
    day.scan()
    rows = day.tx.execute("select key from memory where active order by id").fetchall()
    assert [r["key"] for r in rows] == ["today", "never"]


def test_tasks_carry_only_an_id_and_do_not_pile_up(monkeypatch):
    from app import tasks

    seen = []
    monkeypatch.setattr(tasks.deliver, "apply_async", lambda args, **options: seen.append((args, options)))
    schedules._send("deliver", 7)
    assert json.loads(json.dumps(seen)) == [[[7], {"expires": 30}]]
