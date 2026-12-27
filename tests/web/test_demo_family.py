"""The made-up family that visitors look at: complete, repeatable, never rung, and changed by nobody."""

import html
import re

import pytest

from app import db, guard, schedules
from app.config import DEMO_LOGIN, DEMO_PASSWORD, DEMO_SHOPS, settings
from app.models import prescription
from app.web import routes
from scripts import demo_family
from tests.web.test_login import everything
from tests.web.test_medicines import JPG

REFUSED = "This is a demo family, so nothing can be changed here."
HINT = "Just looking? Log in as demo with the password sahai-demo."
POSTS = sorted({r.path for r in routes.router.routes if "POST" in r.methods})


def words(answer):
    return " ".join(html.unescape(re.sub("<[^>]+>", "", answer.text)).split())


@pytest.fixture
def demo(live_make, page, at):
    at("2027-01-10 11:00")
    with db.transaction() as tx:
        her = demo_family.add(tx)
    assert page.log_in(DEMO_LOGIN, DEMO_PASSWORD).headers["location"] == "/"
    return her


def test_running_it_again_replaces_only_this_family(home, live_make, at):
    at("2027-01-10 11:00")
    other = home("Anna")
    other.committed(other.errand(), "confirmed", amount_paise=100)
    tx = live_make.tx
    before = everything(tx)
    with db.transaction() as script:
        demo_family.add(script)
    once = everything(tx)
    with db.transaction() as script:
        her = demo_family.add(script)
    twice = everything(tx)
    assert {name: len(rows) for name, rows in once.items()} == {n: len(rows) for n, rows in twice.items()}
    assert [p["id"] for p in twice["people"]] == [other.her, her]
    for name, rows in before.items():
        assert all(row in twice[name] for row in rows), name


def test_the_pages_show_what_was_asked_ordered_and_said(demo, page):
    now, plans, places, history = (words(page.get(p)) for p in ("/", "/plans", "/places", "/history"))
    assert "Book a taxi to the railway station at five. Booked, at five" in now
    assert "Metformin 500 mg" in plans and "Tue 9 Feb" in plans and "short walk" in plans
    for shop in ("Blue Lane Pharmacy", "Morning Basket Supermarket", "Easy Seat Taxi"):
        assert re.search(rf"{shop}[^.]*\. Used once", places), shop
    for shown in (
        *("₹180", "₹430", "₹300", "Ordered, six in the evening", "Ordered, within an hour"),
        "The assistant noticed that Metformin 500 mg is due on 10 Jan.",
        *("Kamala Nair said yes.", "They confirmed it.", "Kamala Nair has been told."),
        *("Yes dear, two strips are enough.", "ശരി മോളേ, രണ്ടു സ്ട്രിപ്പ് മതി."),
        *("I need two kilos of rice", "It is 300 rupees to the station.", "The taxi comes at five"),
    ):
        assert shown in history, shown


def test_three_and_four_calls(demo, live_make):
    rows = live_make.tx.execute("select purpose from conversations order by started_at").fetchall()
    assert [r["purpose"] for r in rows] == [
        *("ask_elder", "commit", "tell_elder"),
        *("inbound", "commit", "commit", "tell_elder"),
    ]


@pytest.mark.parametrize(
    "path", [p for p in POSTS if not p.startswith(("/logout", "/provider/", "/operator/"))]
)
def test_the_demo_login_changes_nothing(demo, page, live_make, monkeypatch, path):
    monkeypatch.setattr(prescription, "read", lambda data: pytest.fail("a photo costs money"))
    ids = {"reminders": "reminders", "errands": "errands", "places": "contacts", "schedules": "wakeups"}
    if table := ids.get(path.split("/")[1]):
        row = live_make.tx.execute(f"select min(id) as id from {table}").fetchone()
        path = path.replace("{row_id}", str(row["id"] or 1))
    form = {"csrf": page.token(), "text": "x", "stars": "5", "person": "another", "name": "x"}
    before = everything(live_make.tx)
    files = {"photo": ("photo.jpg", JPG)} if path == "/medicines/photo" else None
    answer = page.post(path, data=form, files=files)
    assert answer.url.path == "/" and REFUSED in words(answer)
    assert everything(live_make.tx) == before


def test_the_demo_login_can_log_out_and_others_can_change_things(demo, page, home, browser):
    assert page.submit("/logout").url.path == "/login"
    anna = home("Anna")
    other = browser()
    other.log_in(anna.login)
    assert REFUSED not in words(other.submit("/pause"))
    assert anna.one("select paused_until from people where id = %s", anna.her) is not None


def test_the_login_page_names_it_only_when_it_exists(page, live_make, monkeypatch):
    assert "Just looking?" not in words(page.get("/login"))
    with db.transaction() as tx:
        demo_family.add(tx)
    assert HINT in words(page.get("/login"))
    monkeypatch.setattr(settings, "operator_password", type(settings.operator_password)("made up"))
    assert "Just looking?" not in words(page.get("/operator/login"))


def test_she_is_never_rung_and_time_leaves_no_alert(demo, live_make, page, at, monkeypatch):
    monkeypatch.setattr(settings, "test_phones", "+919000000001,+919000000002")
    monkeypatch.setattr(settings, "demo_shop_phone", "+919000000002")
    monkeypatch.setattr(settings, "dial_mode", "test_phones")
    monkeypatch.setattr(schedules, "_send", lambda *_: None)
    monkeypatch.setattr(schedules, "_tell_provider_who_we_know", lambda: None)
    phone = demo_family.PHONE
    assert not phone.startswith(DEMO_SHOPS) and settings.rings(phone) == phone
    with db.transaction() as tx:
        for purpose in ("ask_elder", "tell_elder"):
            assert guard.may_contact(tx, demo, phone, purpose).status == "never"
    calls = live_make.tx.execute("select * from conversations order by id").fetchall()
    for day in ("2027-01-11 09:30", "2027-01-12 09:30", "2027-02-09 09:30"):
        at(day)
        schedules.scan()
    assert live_make.tx.execute("select * from conversations order by id").fetchall() == calls
    for table in ("events", "wakeups"):
        assert not live_make.tx.execute(f"select 1 from {table}").fetchall()
    page.log_in(DEMO_LOGIN, DEMO_PASSWORD)  # a session lasts two weeks
    assert "tomorrow 8:00 am" in words(page.get("/plans"))


def test_a_visitor_opens_the_demo_from_the_front_page(live_make, page, at):
    assert "See the demo" not in page.get("/").text
    at("2027-01-10 11:00")
    with db.transaction() as tx:
        demo_family.add(tx)
    front = page.get("/").text
    assert "See the demo" in front
    form = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', front))
    assert "Kamala Nair" in page.post("/login", data=form).text


def test_every_page_says_that_only_test_phones_ring(page, monkeypatch):
    for mode, said in (("test_phones", True), ("open", False)):
        monkeypatch.setattr(settings, "dial_mode", mode)
        for path in ("/", "/login", "/join/family", "/join/provider"):
            assert ("This is a demo. It rings only our own test phones" in page.get(path).text) == said, path


def test_visitors_listen_to_calls_and_do_not_get_the_number_of_a_demo(page, monkeypatch):
    monkeypatch.setattr(settings, "sarvam_phone_number", "+918000000001")
    for mode, shown in (("test_phones", False), ("open", True)):
        monkeypatch.setattr(settings, "dial_mode", mode)
        front = page.get("/")
        assert ("tel:+918000000001" in front.text) == shown
        assert "media-src 'self'" in front.headers["content-security-policy"]
        for name in ("call-groceries.mp3", "call-medicine.mp3"):
            assert f"/static/{name}" in front.text
            # Safari plays nothing without this
            part = page.get(f"/static/{name}", headers={"Range": "bytes=0-99"})
            assert (part.status_code, part.headers["content-type"]) == (206, "audio/mpeg")
