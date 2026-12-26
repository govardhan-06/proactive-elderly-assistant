"""Every status and outcome shows its line, from facts, for any kind of errand."""

from datetime import timedelta

import pytest

from app import actions, clock
from app.db import FOREVER
from app.web import views, words
from tests.web.conftest import Home

NOW = "2027-01-10 11:00"


@pytest.fixture
def her(make, at):
    at(NOW)
    return Home(make)


def card(her, errand):
    return views.errand_card(views.Viewer(her.tx, her.her), errand)


def shown(her, errand):
    """All the words of an errand's card."""
    c = card(her, errand)
    return " | ".join([c["status"].line, c["status"].why, *(label for label, _ in c["steps"])])


def line(her, errand):
    return card(her, errand)["status"].line


def wake(her, reason, due_in, errand=None):
    due = clock.now() + due_in
    her.make.row(
        "wakeups", person_id=her.her, errand_id=errand, reason=reason, dedupe_key=f"{reason}{due}", due_at=due
    )


# ---- open errands
def test_checking_the_details(her):
    errand = her.errand(contact=None, confirmed=False)
    assert line(her, errand) == "Checking the details with Testa"
    her.call("ask_elder", errand, state="active")
    assert line(her, errand) == "Checking the details with Testa"


def test_calling_the_contact_only_while_it_happens(her):
    errand = her.errand(contact="Corner Shop")
    assert line(her, errand) == "Calling Corner Shop next"
    call = her.call("ask_service", errand, state="queued")
    assert line(her, errand) == "About to call Corner Shop"
    her.tx.execute("update conversations set state = 'active' where id = %s", [call])
    assert line(her, errand) == "Calling Corner Shop now"
    her.tx.execute("update conversations set state = 'ended', result = 'connected' where id = %s", [call])
    assert line(her, errand) == "Going through what was said"


def test_no_answer_so_far_is_said(her):
    errand = her.errand()
    her.call("ask_service", errand, state="ended", result="no_answer")
    assert "Corner Shop did not answer yet. Tried 1 time." in shown(her, errand)


def test_asking_her_then_placing_it(her):
    errand = her.errand()
    offer = her.offer(errand)
    assert line(her, errand) == "Asking Testa"
    assert "Nothing goes ahead until Testa says yes" in shown(her, errand)
    her.yes(errand, offer)
    assert line(her, errand) == "Testa said yes. Placing it"


def test_a_commit_in_progress_is_not_called_ordered(her):
    errand = her.errand()
    commitment = her.committed(errand, "placing", call=False)
    her.call("commit", errand, commitment_id=commitment, state="active")
    assert line(her, errand) == "Testa said yes. Placing it"
    assert "Ordered" not in shown(her, errand)


def test_letting_her_know(her):
    errand = her.errand()
    her.committed(errand, "confirmed")
    her.tx.execute("update errands set outcome = 'done' where id = %s", [errand])
    assert line(her, errand) == "Ordered" and "Letting Testa know" in shown(her, errand)
    call = her.heard("tell_elder")
    her.make.row("topics", conversation_id=call, person_id=her.her, errand_id=errand, told=True)
    assert "Testa has been told" in shown(her, errand)


def test_a_closed_errand_she_never_heard_about_says_so(her):
    errand = her.errand()
    her.close(errand, "unreachable")
    assert "Testa could not be told." in shown(her, errand) and "Letting Testa know" not in shown(her, errand)
    assert card(her, errand)["steps"][-1] == ("Told", "stop")
    her.tx.execute("update errands set outcome = 'declined' where id = %s", [errand])
    assert "could not be told" not in shown(her, errand)


def test_waiting_for_another_errand(her):
    first = her.errand("Move the visit")
    second = her.errand("Tell the driver", contact="Driver", after_errand_id=first)
    assert line(her, second) == "Waiting for Move the visit"


def test_will_continue_at_a_time_and_only_when_nothing_is_due_now(her, at):
    at("2027-01-10 21:30")
    errand = her.errand()
    actions.defer(her.tx, her.her, at("2027-01-11 08:00"))
    at("2027-01-10 21:30")
    assert line(her, errand) == "Will continue at 8:00 am tomorrow"
    at("2027-01-11 07:00")
    assert line(her, errand) == "Will continue at 8:00 am"
    wake(her, "conversation_ended", timedelta(0))
    assert line(her, errand) == "Calling Corner Shop next"


def test_paused_with_and_without_an_end(her):
    errand = her.errand()
    actions.pause(her.tx, her.her)
    assert line(her, errand) == "Paused"
    actions.resume(her.tx, her.her)
    assert line(her, errand) == "Calling Corner Shop next"
    assert views.now_page(views.Viewer(her.tx, her.her))["paused"] is None
    actions.pause(her.tx, her.her, clock.now() + timedelta(hours=2))
    assert views.now_page(views.Viewer(her.tx, her.her))["paused"] == "until 1:00 pm"
    assert line(her, errand) == "Will continue at 1:00 pm"


# ---- outcomes
@pytest.mark.parametrize(
    "kind, word",
    [
        ("order", "Ordered"),
        ("booking", "Booked"),
        ("cancellation", "Cancelled"),
        ("message", "Message given"),
    ],
)
def test_done_is_named_by_what_was_agreed_and_only_when_confirmed(her, kind, word):
    errand = her.errand()
    commitment = her.committed(errand, "placing", kind=kind)
    assert word not in shown(her, errand)
    for status in ("unknown", "refused", "not_placed"):
        her.tx.execute("update commitments set status = %s where id = %s", [status, commitment])
        her.close(errand, "done")  # even if an outcome were ever wrong
        assert word not in shown(her, errand)
    her.tx.execute("update commitments set status = 'confirmed' where id = %s", [commitment])
    assert line(her, errand) == word


LINES = {
    "answered": "Answered",
    "declined": "Testa said no",
    "not_approved": "Testa did not give a clear yes",
    "unreachable": "Couldn't reach Corner Shop",
    "refused": "Corner Shop could not do it",
    "unclear": "No clear answer from Corner Shop",
    "fraud": "Stopped. The call looked like a scam",
    "stopped_unsure": "Stopped to be safe",
    "cancelled": "Stopped, as asked",
    "needs_family": "This needs you",
    "not_allowed": "Not something the assistant does",
}


def test_every_outcome_the_database_allows_has_a_line(her):
    allowed = her.one(
        "select pg_get_constraintdef(oid) from pg_constraint where conname = 'errands_outcome_check'"
    )
    assert {word for word in allowed.split("'")[1::2]} == {*LINES, "done", "unknown"}


@pytest.mark.parametrize("outcome, expected", LINES.items())
def test_every_other_outcome_says_that_nothing_happened(her, outcome, expected):
    errand = her.errand()
    her.close(errand, outcome, answer="They open at nine." if outcome == "answered" else None)
    text = shown(her, errand)
    assert line(her, errand) == expected
    assert "Nothing was ordered, booked or sent." in text
    assert not any(f"{word} " in text or text.endswith(word) for word in ("Ordered", "Booked"))


def test_nothing_was_ordered_uses_the_word_of_the_offer(her):
    errand = her.errand()
    her.offer(errand, "booking", None)
    her.close(errand, "declined")
    assert "Nothing was booked." in shown(her, errand)


def test_unknown_asks_the_family_to_check(her):
    errand = her.errand()
    her.committed(errand, "unknown")
    her.close(errand, "unknown")
    assert line(her, errand) == "We don't know if this went through. Please check with Corner Shop"
    assert "Nothing was" not in shown(her, errand)


def test_a_scam_after_her_yes_says_what_was_already_given(her):
    errand = her.errand()
    her.committed(errand, "unknown", reading={"safety": {"fraud": "yes"}})
    her.close(errand, "unknown")
    assert "Testa's name and address were already given to Corner Shop." in shown(her, errand)


def test_a_scam_before_her_yes_does_not(her):
    errand = her.errand()
    her.heard("ask_service", errand, {"safety": {"fraud": "yes"}})
    her.close(errand, "fraud")
    assert "address" not in shown(her, errand)


def test_needs_family_says_why(her):
    errand = her.errand(contact=None)
    her.close(errand, "needs_family")
    assert "There is no phone number to call." in shown(her, errand)
    errand = her.errand(contact="Big Shop")
    her.offer(errand, amount=2_500_000)
    her.close(errand, "needs_family")
    assert "₹25,000 is more than the assistant may agree to." in shown(her, errand)


def test_a_changed_errand_is_not_called_stopped(her):
    errand = her.errand()
    actions.restart_errand(her.tx, her.her, errand, {"request": "two litres"}, None)
    assert line(her, errand) == "Changed and started again"


# ---- offers, steps, alerts, timeline
def test_an_offer_shows_price_or_that_there_is_none_and_a_new_number(her):
    contact = her.make.contact(her.her, name="New Clinic")
    errand = her.errand(contact_id=contact)
    her.offer(errand, "booking", None, when_text="Monday at ten")
    offer = card(her, errand)["offer"]
    assert offer["no_price"] and offer["amount"] is None and offer["is_new"]
    assert (offer["who"], offer["when"]) == ("New Clinic", "Monday at ten")
    priced = her.errand()
    her.offer(priced, amount=48050)
    assert card(her, priced)["offer"]["amount"] == "₹480.50"


def test_the_dots_follow_the_facts(her):
    errand = her.errand()
    assert [state for _, state in card(her, errand)["steps"]] == ["done", "now", "", "", ""]
    her.committed(errand, "confirmed")
    steps = card(her, errand)["steps"]
    assert [label for label, _ in steps] == ["Details", "Price", "Agreed", "Ordered", "Told"]
    assert [state for _, state in steps] == ["done"] * 4 + ["now"]
    lost = her.errand(contact="Far Shop")
    her.close(lost, "unreachable")
    assert [state for _, state in card(her, lost)["steps"]][:3] == ["done", "stop", ""]


@pytest.mark.parametrize(
    "calls, phone, expected",
    [
        ([], True, "has not been rung"),
        ([], False, "no family phone number"),
        ([{"state": "active"}], True, "Ringing the family phone now"),
        ([{"state": "ended", "result": "no_answer"}] * 3, True, "was not reached. Tried 3 times"),
        (
            [
                {"state": "ended", "result": "no_answer"},
                {"state": "ended", "result": "connected", "heard": True},
            ],
            True,
            "The family phone was reached",
        ),
    ],
)
def test_a_red_alert_says_whether_the_family_was_reached(make, at, calls, phone, expected):
    at(NOW)
    her = Home(make, **({} if phone else {"family_phone": None}))
    event = her.event("She may need help", kind="emergency", level="red")
    for n, call in enumerate(calls, 1):
        make.conversation(her.her, "tell_family", event_id=event, **{"try": n}, **call)
    her.event("Later amber", level="amber")
    first, second = views.now_page(views.Viewer(her.tx, her.her))["alerts"]
    assert first["red"] and expected in first["reached"]
    assert second["text"] == "Later amber" and second["reached"] is None


def test_what_happened_shows_her_words_once_and_not_a_yes_she_did_not_give(her):
    errand = her.errand()
    said = {"original": "ശരി", "english": "Yes, go ahead"}
    offer = her.offer(errand)
    her.yes(errand, offer, evidence=said)
    call = her.one("select conversation_id from consents")
    her.tx.execute(
        "update conversations set reading = jsonb_set(reading, '{key_lines}', %s::jsonb) where id = %s",
        ['[{"original": "ശരി", "english": "Yes, go ahead"}]', call],
    )
    entry = card(her, errand)["timeline"][0]
    assert entry["text"] == "Called Testa. Testa said yes."
    assert entry["quotes"] == [{"text": "Yes, go ahead", "original": "ശരി"}]
    other = her.errand(contact="Far Shop")
    her.heard("ask_elder", other, {"consent": {"answer": "yes"}}, offer_id=her.offer(other))
    assert "Testa did not give a clear yes." in card(her, other)["timeline"][0]["text"]


def test_a_call_about_two_things_shows_each_errand_only_its_own_part(her):
    mine, other = her.errand(contact="One Shop"), her.errand(contact="Two Shop")
    call = her.heard("ask_elder", other, {"key_lines": [{"english": "about the other"}]})
    her.make.row("topics", conversation_id=call, person_id=her.her, errand_id=mine, told=True)
    entry = card(her, mine)["timeline"][0]
    assert entry["text"].startswith("Called Testa.") and entry["quotes"] == []


def said(her, errand):
    return card(her, errand)["timeline"][0]["text"]


def test_a_call_says_only_what_was_stored_as_fact(her):
    errand = her.errand()
    call = her.heard("tell_elder", errand, {"heard": True, "handed_over": True}, heard=False)
    assert "was not heard" in said(her, errand)
    her.tx.execute("update conversations set heard = true where id = %s", [call])
    assert "Testa heard the news." in said(her, errand)

    details = her.errand(contact="One Shop")
    call = her.heard("ask_elder", details, {"details_confirmed": True})
    assert "confirmed" not in said(her, details)
    her.tx.execute(
        "update errands set confirmed_evidence = jsonb_build_object('conversation_id', %s::bigint)"
        " where id = %s",
        [call, details],
    )
    assert "Testa confirmed the details." in said(her, details)

    asked = her.errand(contact="Two Shop")
    no = {"consent": {"answer": "no"}, "handed_over": True}
    her.heard("ask_elder", asked, no, offer_id=her.offer(asked))
    assert "Testa said no" not in said(her, asked) and "not be sure it was Testa" in said(her, asked)

    priced = her.errand(contact="Three Shop")
    her.heard("ask_service", priced, {"service": {"result": "offer"}})
    assert "They made an offer" not in said(her, priced)


@pytest.mark.parametrize("read", ["confirmed", "changed", "refused"])
@pytest.mark.parametrize(
    "stored, words_",
    [
        ("confirmed", "They confirmed it."),
        ("refused", "They could not do it."),
        ("superseded", "had changed, so it was not placed"),
        ("unknown", "not clear if it went through"),
    ],
)
def test_a_commit_call_is_told_from_the_commitment(her, stored, words_, read):
    errand = her.errand()
    her.committed(errand, stored, reading={"commit": {"result": read}})
    assert words_ in said(her, errand)


def test_a_scam_read_as_a_changed_price_still_warns_about_her_details(her):
    errand = her.errand()
    her.committed(errand, "unknown", reading={"safety": {"fraud": "yes"}, "commit": {"result": "changed"}})
    her.close(errand, "unknown")
    assert "Testa's name and address may already have been given to Corner Shop." in shown(her, errand)


def test_only_a_call_from_her_own_number_says_she_called(her):
    her.make.contact(her.her, name="Corner Shop", phone="+919000055555")
    for number in (her.phone, "+919000055555", "+919000066666"):
        her.heard("inbound", other_number=number)
    entries = views.history_page(views.Viewer(her.tx, her.her), 1)["entries"]
    assert [e["it"]["text"] for e in entries] == [
        "Someone on 90••• ••666 called.",
        "Corner Shop, number ending 5555, called.",
        "Testa called.",
    ]


def test_alerts_show_the_words_kept_beside_them(her):
    line_ = {"original": "ശരി", "english": "Send money"}
    her.event("rang", level="amber", evidence={"claims": "the new driver", "lines": [line_]})
    her.event("missed", level="amber", evidence={"reminder": "Take the blue tablet"})
    her.event("scam", level="amber", evidence={"line": line_, "reason": "asked for money", "asked": ["pay"]})
    her.event("change", level="amber", evidence={"asked": "Stop everything"})
    her.event("reason only", level="amber", evidence={"line": None, "reason": None, "asked": []})
    empty, change, scam, missed, rang = views.now_page(views.Viewer(her.tx, her.her))["alerts"]
    assert missed["notes"] == ["The reminder: Take the blue tablet"]
    assert rang["notes"] == ["They said they are: the new driver"]
    assert rang["quotes"] == scam["quotes"] == [{"text": "Send money", "original": "ശരി"}]
    assert scam["notes"] == ["Why: asked for money", "Asked for: pay"]
    assert change["notes"] == ["Asked for: Stop everything"]
    assert empty["notes"] == empty["quotes"] == []


def test_what_code_really_writes_for_a_missed_reminder_is_shown(her):
    from app import schedules

    schedules._missed(
        her.tx, {"person_id": her.her, "text": "Take the blue tablet"}, "We could not reach her."
    )
    alert = views.now_page(views.Viewer(her.tx, her.her))["alerts"][0]
    assert alert["notes"] == ["The reminder: Take the blue tablet"] and alert["time"] == "11:00 am"


def test_alerts_leave_after_two_days_by_the_apps_clock(her, at):
    her.event("old", level="red")
    at("2027-01-12 10:59")
    assert views.now_page(views.Viewer(her.tx, her.her))["alerts"]
    at("2027-01-12 11:01")
    assert not views.now_page(views.Viewer(her.tx, her.her))["alerts"]


def test_phone_numbers_inside_any_text_are_hidden():
    numbers = "+919000012345|90000 12345|0 90000-12345|(90000) 12345|90000,12345|90000/12345|90000 - 12345"
    numbers += "|90000–12345|9-0-0-0-0-1-2-3-4-5|90000 , 12345|+91 (0) 90000 12345"
    for number in numbers.split("|"):
        assert "2345" not in words.hide_numbers(f"ring {number} please"), number
        assert "2-3" not in words.hide_numbers(number), number
    kept = "2027-01-04 08:00|2027-01-04T08:00, 2027-01-05 09:00|04/01/2027 08:30|10, 2027-01-04 08:00"
    kept += "|480 rupees by 5 on 12 January 2027|1,20,000|10:30, 11:30, 12:30"
    for text in kept.split("|"):
        assert words.hide_numbers(text) == text
    assert words.hide_numbers("9000012345 on 2027-01-04 08:00") == "90••• ••345 on 2027-01-04 08:00"


def test_a_pause_without_end_never_breaks_the_page(her):
    her.errand()
    her.tx.execute("update people set paused_until = %s where id = %s", [FOREVER, her.her])
    assert views.now_page(views.Viewer(her.tx, her.her))["paused"] == "until you resume"


def test_work_put_off_without_end_never_breaks_a_page(her):
    errand = her.errand()
    for reason in ("deferred", "scheduled"):
        her.make.row(
            "wakeups",
            person_id=her.her,
            errand_id=errand,
            reason=reason,
            dedupe_key=reason,
            due_at=FOREVER,
        )
    her.tx.execute("update switches set is_on = true")
    v = views.Viewer(her.tx, her.her)
    assert views.now_page(v)["errands"][0]["status"].line == "Paused"
    assert views.plans_page(v)["schedules"][0]["at"] == "When calls start again"
    her.tx.execute("update switches set is_on = false")
    assert line(her, errand) == "Calling Corner Shop next"
