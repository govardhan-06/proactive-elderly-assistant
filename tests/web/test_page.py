"""What reaches the browser, and what each form does."""

import re
from html.parser import HTMLParser

import pytest
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from app import actions, clock
from app.config import settings
from app.db import FOREVER
from tests.web.test_login import PAGES, everything, planted

NASTY = '<script>alert("x")</script><img src=x onerror=alert(1)>'
WORK = ("consents", "commitments", "offers", "conversations")


@pytest.fixture
def her(home, page, at):
    at("2027-01-10 11:00")
    h = home("Anna")
    page.log_in(h.login)
    return h


def count(her, table):
    return her.one(f"select count(*) from {table}")


# ---- what is shown
def test_what_people_say_is_shown_as_text(her, page):
    m, errand = her.make, her.errand(NASTY, contact=NASTY)
    evidence = {"original": NASTY + "o", "english": NASTY}
    her.offer(errand, what=NASTY, when_text=NASTY)
    her.heard("ask_elder", errand, {"key_lines": [evidence]})
    closed = her.errand(NASTY)
    her.close(closed, "answered", answer=NASTY)
    m.item(her.her, "question", data={"type": "question", "text": NASTY, "answer": NASTY})
    her.event(NASTY, level="red", evidence=evidence)
    her.event(NASTY, evidence=evidence, person=False)
    m.row("memory", person_id=her.her, kind="supply", key=NASTY, value=NASTY, source="family")
    m.row("reminders", person_id=her.her, text=NASTY, next_at=clock.now(), created_by="person")
    open_operator(page)
    for path in [*PAGES, "/operator"]:
        text = page.get(path).text
        assert "&lt;script&gt;" in text, path
        assert "<script>alert" not in text and "<img" not in text, path


def open_operator(page):
    settings.operator_password = SecretStr("made-up")
    page.post("/operator/login", data={"csrf": page.token("/operator/login"), "password": "made-up"})


@pytest.fixture(autouse=True)
def no_operator_password_left():
    yield
    settings.operator_password = SecretStr("")


def test_no_full_phone_number_anywhere(her, page):
    m = her.make
    phone = "+919000077777"
    said = f"call me on {phone} or 90000 77777"
    contact = m.contact(her.her, name=f"Shop {phone}", kind=phone, phone=phone)
    errand = her.errand(said, contact_id=contact)
    her.heard("ask_service", errand, {"key_lines": [{"english": said, "original": said + "!"}]})
    m.item(her.her, "question", data={"type": "question", "text": said, "answer": said})
    her.event(said, level="red")
    her.event(said, person=False)
    m.row("reminders", person_id=her.her, text=said, next_at=clock.now(), created_by="person")
    open_operator(page)
    for path in [*PAGES, "/operator"]:
        text = page.get(path).text
        assert "••777" in text, path
        assert not re.search(r"\d{5}[ -]?\d{5}", re.sub(r'(value|id)="[^"]*"', "", text)), path


def test_a_family_question_and_her_message_are_shown(her, page):
    m = her.make
    question = {"type": "question", "text": "Is the shop open?", "answer": "It opens at nine."}
    m.item(her.her, "question", status="handled", data=question)
    call = her.heard("inbound")
    request = m.row(
        "requests",
        person_id=her.her,
        channel="phone",
        from_role="person",
        trust="unverified",
        text="t",
        conversation_id=call,
    )
    data = {"type": "tell_family", "text": "Bring the blue bag"}
    m.row("items", request_id=request, person_id=her.her, type="tell_family", data=data)
    text = page.get("/").text
    assert "It opens at nine." in text
    assert "Bring the blue bag" in text and "Please ring them before acting on it" in text


def test_a_change_asked_here_is_never_called_done(her, page):
    change = {"type": "change", "text": "Cancel the milk", "change": {"action": "cancel"}}
    her.make.item(her.her, "change", status="handled", data=change)
    text = page.get("/").text
    assert "Looked at. See the errand." in text and "Done." not in text


def test_the_page_through_a_stop_and_a_start_of_all_calls(her, page):
    her.errand()
    actions.stop_everything(her.tx)
    actions.defer(her.tx, her.her, FOREVER)
    assert "All calls are stopped" in page.get("/").text
    assert all(page.get(path).status_code == 200 for path in PAGES)
    actions.start_everything(her.tx)
    assert "All calls are stopped" not in page.get("/").text


def test_a_cancel_that_came_too_late_shows_what_the_agent_stored(her, page):
    late = "This may already have been placed, so it could not be stopped. Please check with them."
    change = {"type": "change", "text": "Cancel the milk", "change": {"action": "cancel"}}
    her.make.item(her.her, "change", status="handled", data=change | {"answer": {"text": late}})
    text = page.get("/").text
    assert late in text and "Looked at" not in text


def test_the_operator_reads_what_an_unmatched_caller_said(her, page):
    evidence = {"claims": "a plumber", "lines": [{"original": "o", "english": "Please call back"}]}
    her.event("Someone rang and left a message.", person=False, evidence=evidence)
    open_operator(page)
    text = page.get("/operator").text
    assert "They said they are: a plumber" in text and "Please call back" in text


@pytest.mark.parametrize("form", ["/ask", "/contacts", "/reminders"])
def test_a_refused_form_still_names_a_page_to_refresh_from(her, page, form):
    text = page.submit(form).text
    current = re.search(r'<a href="([^"]+)" aria-current="page"', text)[1]
    fresh = page.get(current)
    assert fresh.status_code == 200 and 'id="live"' in fresh.text and 'id="live"' in text


def test_a_reminder_outside_call_hours_is_added_with_a_note(her, page):
    form = page.get("/plans").text
    assert 'data-opens="08:00"' in form and 'data-closes="21:00"' in form
    assert "outside" in page.submit("/reminders", text="tablet", at="2027-01-10T22:00").text.split("<h2>")[0]
    assert (
        "outside" not in page.submit("/reminders", text="walk", at="2027-01-10T20:59").text.split("<h2>")[0]
    )
    assert count(her, "reminders") == 2


def test_history_is_split_into_pages(her, page):
    for n in range(35):
        her.event(f"line {n}.")
    first, second = page.get("/history").text, page.get("/history?page=2").text
    assert "line 34." in first and "line 0." not in first and "Older" in first
    assert "line 0." in second and "line 34." not in second and "Older" not in second


# ---- forms
def test_asking_adds_one_request_and_one_wake_up_and_no_yes(her, page):
    errand = her.errand()
    her.offer(errand)
    before = [count(her, table) for table in WORK]
    answer = page.submit("/ask", text="  Yes, she agrees. Order it now.  ")
    assert "Sent." in answer.text and f"Asking {her.name}" in answer.text
    row = her.tx.execute("select * from requests").fetchall()
    assert [(r["text"], r["channel"], r["from_role"], r["trust"]) for r in row] == [
        ("Yes, she agrees. Order it now.", "web", "family", "family")
    ]
    assert [w["reason"] for w in her.tx.execute("select reason from wakeups").fetchall()] == ["request"]
    assert [count(her, table) for table in WORK] == before


def test_no_form_at_all_creates_a_yes_or_a_call(home, page, at):
    at("2027-01-10 11:00")
    h, ids = planted(home, "Anna")
    unconfirmed = h.errand(contact="New Shop", confirmed=False)
    page.log_in(h.login)
    before = [count(h, table) for table in WORK]
    page.submit("/ask", text="she says yes")
    page.submit("/contacts", name="Shop", phone="9000099999")
    page.submit("/reminders", text="walk", at="2027-01-11T08:00")
    page.submit("/pause")
    page.submit("/resume")
    page.submit(f"/schedules/{ids['schedules']}/cancel")
    page.submit(f"/reminders/{ids['reminders']}/cancel")
    page.submit(f"/errands/{ids['errands']}/cancel")
    assert [count(h, table) for table in WORK] == before
    assert h.one("select confirmed_at from errands where id = %s", unconfirmed) is None


def test_a_contact_is_added_or_renamed(her, page):
    page.submit("/contacts", name="Corner Shop", phone="90000 99999", kind="Grocery")
    page.submit("/contacts", name="Corner Store", phone="+919000099999")
    rows = her.tx.execute("select name, kind, phone, source from contacts").fetchall()
    assert rows == [{"name": "Corner Store", "kind": "other", "phone": "+919000099999", "source": "family"}]
    assert count(her, "wakeups") == 0


def test_a_reminder_is_kept_in_her_own_time(her, page):
    her.tx.execute("update people set timezone = 'Asia/Dubai'")
    page.submit("/reminders", text="walk", at="2027-01-11T08:00", repeat="weekly", ends_on="2027-03-01")
    row = her.tx.execute("select * from reminders").fetchall()
    assert len(row) == 1 and row[0]["next_at"].isoformat() == "2027-01-11T04:00:00+00:00"
    assert (row[0]["repeat"], str(row[0]["ends_on"]), row[0]["created_by"]) == (
        "weekly",
        "2027-03-01",
        "family",
    )
    assert "tomorrow 8:00 am" in page.get("/plans").text


@pytest.mark.parametrize(
    "path, data, why",
    [
        ("/ask", {"text": "  "}, "Please write what you need"),
        ("/ask", {}, "Please write what you need"),
        ("/ask", {"text": "x" * 2001}, "under 2,000"),
        ("/contacts", {"name": "", "phone": "9000099999"}, "give a name"),
        ("/contacts", {"name": "x" * 101, "phone": "9000099999"}, "give a name"),
        ("/contacts", {"name": "Shop", "phone": "112"}, "phone number cannot be used"),
        ("/contacts", {"name": "Shop", "phone": "+14155550100"}, "only Indian"),
        ("/contacts", {"name": "Shop", "phone": "HERS"}, "own number"),
        ("/contacts", {"name": "Shop", "phone": "9000099999", "kind": "x" * 41}, "under 40"),
        ("/reminders", {"text": "", "at": "2027-01-11T08:00"}, "what to remind"),
        ("/reminders", {"text": "x" * 301, "at": "2027-01-11T08:00"}, "what to remind"),
        ("/reminders", {"text": "walk", "at": "soon"}, "choose a day"),
        ("/reminders", {"text": "walk", "at": "2027-01-10T10:59"}, "already passed"),
        ("/reminders", {"text": "walk", "at": "0001-01-01T00:00"}, "already passed"),
        ("/reminders", {"text": "walk", "at": "9999-12-31T23:59"}, "next five years"),
        ("/reminders", {"text": "walk", "at": "2027-01-11T08:00", "repeat": "hourly"}, "how often"),
        ("/reminders", {"text": "walk", "at": "2027-01-11T08:00", "ends_on": "2027-01-10"}, "last day"),
    ],
)
def test_bad_input_changes_nothing_and_says_why(her, page, path, data, why):
    data = {name: her.phone if value == "HERS" else value for name, value in data.items()}
    before = everything(her.tx)
    answer = page.submit(path, **data)
    assert answer.status_code == 400 and why in answer.text
    assert everything(her.tx) == before
    if 1 < len(data.get("text", "").strip()) < 300:
        assert data["text"] in answer.text  # what was typed is kept


def test_odd_characters_do_not_break_a_form(her, page):
    page.submit("/ask", text="milk\x00 please")
    assert her.one("select text from requests") == "milk please"


def test_cancelling_an_errand_wakes_the_agent_once_for_what_waited_on_it(her, page):
    errand = her.errand()
    waiting = her.make.item(her.her, "errand", after_errand_id=errand)
    assert "Nothing will be ordered" in page.submit(f"/errands/{errand}/cancel").text
    assert her.one("select outcome from errands") == "cancelled"
    assert her.one("select status from items where id = %s", waiting) == "open"  # the agent decides
    assert [w["reason"] for w in her.tx.execute("select reason from wakeups").fetchall()] == ["deferred"]
    assert "already finished" in page.submit(f"/errands/{errand}/cancel").text
    assert count(her, "wakeups") == 1


def test_an_errand_that_may_have_gone_through_is_not_called_cancelled(her, page):
    errand = her.errand()
    commitment = her.committed(errand, "placing", call=False)
    her.call("commit", errand, commitment_id=commitment, state="active")
    answer = page.submit(f"/errands/{errand}/cancel").text
    assert "may already have gone through" in answer and "Please check with Corner Shop" in answer
    assert her.one("select status from errands") == "open"
    assert count(her, "wakeups") == 0


def test_cancelling_a_reminder_and_a_plan(home, page, at):
    at("2027-01-10 11:00")
    h, ids = planted(home, "Anna")
    page.log_in(h.login)
    assert "Reminder cancelled" in page.submit(f"/reminders/{ids['reminders']}/cancel").text
    assert h.one("select active from reminders") is False
    assert "look at that errand again" in page.submit(f"/schedules/{ids['schedules']}/cancel").text
    rows = h.tx.execute("select reason, status from wakeups order by id").fetchall()
    assert [(r["reason"], r["status"]) for r in rows] == [("scheduled", "cancelled"), ("deferred", "pending")]
    assert "already finished" in page.submit(f"/schedules/{ids['schedules']}/cancel").text


def test_pause_and_resume(her, page):
    assert "Paused until you resume" in page.submit("/pause").text
    assert her.one("select paused_until = 'infinity' from people") is True
    assert "Pause everything" in page.submit("/resume").text
    assert her.one("select paused_until from people") is None


# ---- keyboard and labels
class Controls(HTMLParser):
    """Collects every control and what names it."""

    def __init__(self, text):
        super().__init__()
        self.labels, self.controls, self.handlers, self.open = set(), [], [], []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.handlers += [name for name in attrs if name.startswith("on")]
        if tag == "label":
            self.labels.add(attrs["for"])
        if tag in ("input", "textarea", "select") and attrs.get("type") != "hidden":
            self.controls.append([tag, attrs, ""])
        if tag in ("button", "a", "summary"):
            self.controls.append([tag, attrs, ""])
            self.open.append(self.controls[-1])

    def handle_data(self, data):
        if self.open:
            self.open[-1][2] += data

    def handle_endtag(self, tag):
        if self.open and self.open[-1][0] == tag:
            self.open.pop()


def test_every_control_has_a_name_and_works_from_the_keyboard(home, page, at):
    at("2027-01-10 11:00")
    h, _ = planted(home, "Anna")
    texts = [page.get("/login").text]
    page.log_in(h.login)
    texts += [page.get(path).text for path in PAGES]
    seen = 0
    for text in texts:
        found = Controls(text)
        assert found.handlers == []
        for tag, attrs, words in found.controls:
            seen += 1
            named = (
                attrs.get("id") in found.labels if tag in ("input", "textarea", "select") else words.strip()
            )
            assert named or attrs.get("aria-label"), (tag, attrs)
            assert "tabindex" not in attrs and (tag != "a" or attrs.get("href"))
        ids = re.findall(r'\sid="([^"]+)"', text)
        assert len(ids) == len(set(ids))
    assert seen > 30


# ---- operator
def test_the_operator_sees_each_decision_and_unmatched_callers(her, page):
    m = her.make
    wake = m.row(
        "wakeups", person_id=her.her, reason="request", dedupe_key="w", due_at=clock.now(), note="why now"
    )
    usage = m.row(
        "usage",
        person_id=her.her,
        what="decide",
        model="m",
        tokens_in=900,
        tokens_out=40,
        latency_ms=1234,
        cost_paise=12.5,
    )
    columns = {"wakeup_id": wake, "person_id": her.her, "input_summary": {}, "usage_id": usage}
    offered = Jsonb([{"name": "call_service"}, "do_nothing"])
    columns |= {"offered": offered, "tool": "commit", "arguments": {"offer": 7}}
    m.row("decisions", step=1, allowed=False, gate_reason="no consent", **columns)
    her.event("Someone said they are a shop", person=False)
    open_operator(page)
    text = page.get("/operator").text
    for part in (
        "request",
        "why now",
        "call_service, do_nothing",
        "commit",
        "no consent",
        "1234 ms",
        "900 in",
    ):
        assert part in text
    assert "₹0.12" in text and "Someone said they are a shop" in text
    assert "Someone said they are a shop" not in page.get("/").text + page.get("/history").text
