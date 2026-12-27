"""Medicines from a photo: read, checked by the family, and only then saved as supplies."""

import logging
from datetime import date

import pytest

from app.contracts import ModelUnavailable, Usage
from app.models import prescription
from tests.web.test_login import everything
from tests.web.test_page import NASTY, Controls, count

JPG = b"\xff\xd8\xff\xe0 a picture"
FOUND = {"name": "Zinctab", "strength": "5 mg", "how_often": "twice a day", "days": "30", "count": ""}
TYPED = {
    "keep": "0",
    "name": "Zinctab",
    "strength": "10 mg",
    "how_often": "once a day",
    "count": "2 strips",
    "days": "30",
    "days_left": "4",
    "remind_at": "",
    "check": "strength",
}


@pytest.fixture
def reads(monkeypatch):
    """What the next photo is read as: a list of medicines, or an exception. `reads.files` were sent."""

    class Reads:
        found, files = [FOUND | {"check": ["strength"]}], []

        def read(self, data):
            self.files.append(data)
            if isinstance(self.found, Exception):
                raise self.found
            return self.found, Usage(what="read", model="m", latency_ms=1, cost_paise=100)

    fake = Reads()
    fake.files = []
    monkeypatch.setattr(prescription, "read", fake.read)
    return fake


@pytest.fixture
def her(home, page, at):
    at("2027-01-10 11:00")
    h = home("Anna")
    page.log_in(h.login)
    return h


def upload(page, data=JPG, name="photo.jpg"):
    return page.post("/medicines/photo", data={"csrf": page.token()}, files={"photo": (name, data)})


def supplies(her):
    query = "select key, value, data, due_on, source from memory where person_id = %s and active order by key"
    return her.tx.execute(query, [her.her]).fetchall()


def test_a_photo_shows_what_was_found_and_saves_nothing(her, page, reads, caplog):
    caplog.set_level(logging.DEBUG)
    before = everything(her.tx) | {"usage": None}
    answer = upload(page)
    assert answer.status_code == 200 and reads.files == [JPG]
    for value in ("Zinctab", "5 mg", "twice a day", "30"):
        assert f'value="{value}"' in answer.text
    assert answer.text.count("Please check") == 1
    assert everything(her.tx) | {"usage": None} == before
    assert her.one("select cost_paise from usage where person_id = %s", her.her) == 100
    assert "Zinctab" not in caplog.text and "Zinctab" not in page.get("/plans").text


def test_the_corrected_form_becomes_supplies_of_this_person(her, home, page, reads):
    other = home("Betty")
    upload(page)
    answer = page.submit("/medicines", **TYPED)
    assert answer.url.path == "/plans" and "Zinctab 10 mg" in answer.text and "Due Thu" in answer.text
    assert supplies(her) == [
        {
            "key": "Zinctab 10 mg",
            "value": "Zinctab 10 mg, once a day",
            "data": {"medicine": "Zinctab", "strength": "10 mg", "quantity": "2 strips", "lasts_days": "30"},
            "due_on": date(2027, 1, 14),
            "source": "family",
        }
    ]
    assert supplies(other) == [] and her.one("select count(*) from reminders") == 0


def test_only_the_ticked_ones_are_saved_and_empty_answers_are_not_guessed(her, page):
    rows = {field: [value, ""] for field, value in TYPED.items() if field != "keep"}
    rows |= {"name": ["Zinctab", "Coldex"], "keep": ["1"]}
    page.submit("/medicines", **rows)
    [row] = supplies(her)
    assert (row["key"], row["value"], row["due_on"]) == ("Coldex", "Coldex", None)
    assert row["data"] == {"medicine": "Coldex"}


def test_a_time_makes_a_daily_reminder(her, page):
    page.submit("/medicines", **TYPED | {"remind_at": "09:00"})
    row = her.tx.execute("select text, repeat, next_at, created_by from reminders").fetchone()
    assert (row["text"], row["repeat"], row["created_by"]) == ("Take Zinctab 10 mg", "daily", "family")
    assert row["next_at"].isoformat() == "2027-01-11T03:30:00+00:00"  # nine in India, which has passed today


@pytest.mark.parametrize(
    "wrong, said",
    [
        ({"name": " "}, "name"),
        ({"keep": []}, "Tick"),
        ({"days_left": "a few"}, "days"),
        ({"days": "0"}, "days"),
        ({"days_left": "0000000001999999999"}, "days"),
        ({"strength": "x" * 20}, "strength"),
        ({"remind_at": "03:00"}, "between 08:00 and 21:00"),
        ({"remind_at": "soon"}, "between 08:00 and 21:00"),
    ],
)
def test_a_mistake_is_shown_with_what_was_typed_and_saves_nothing(her, page, wrong, said):
    before = everything(her.tx)
    answer = page.submit("/medicines", **TYPED | wrong)
    alert = answer.text.split('id="problem">')[1].split("</p>")[0]
    assert answer.status_code == 400 and said in alert
    assert 'value="2 strips"' in answer.text and "Please check" in answer.text
    assert everything(her.tx) == before


def test_another_family_and_a_page_from_before_a_switch_save_nothing_to_her(her, home, browser):
    home("Betty")
    theirs = browser()
    theirs.log_in("family-of-betty")
    old = theirs.token()
    before = everything(her.tx)
    assert theirs.post("/medicines", data=TYPED | {"csrf": "made up"}).url.params["said"] == "old_page"
    theirs.log_in("family-of-betty")  # as a switch to another person does: a new session, a new token
    assert theirs.post("/medicines", data=TYPED | {"csrf": old}).url.params["said"] == "old_page"
    assert everything(her.tx) == before
    theirs.submit("/medicines", person=str(her.her), **TYPED)
    assert supplies(her) == []


@pytest.mark.parametrize(
    "data, said",
    [
        (b"", "choose a photo"),
        (b"GIF89a", "JPG or PNG"),
        (JPG + b"x" * 10 * 1024 * 1024, "10 MB"),
        (b"%PDF-1.4", "JPG or PNG"),
    ],
)
def test_a_file_we_cannot_use_is_never_sent(her, page, reads, data, said):
    answer = upload(page, data)
    assert answer.status_code == 400 and said in answer.text
    assert reads.files == [] and 'name="name"' in answer.text  # to type it in by hand


@pytest.mark.parametrize(
    "found, said", [(ModelUnavailable("60 s"), "could not be read"), ([], "No medicine was found")]
)
def test_a_photo_that_gives_nothing_says_so(her, page, reads, found, said):
    reads.found = found
    answer = upload(page)
    assert answer.status_code == 400 and said in answer.text and 'name="name"' in answer.text


def test_ten_photos_a_day_are_read_and_failed_ones_count(her, page, reads, at):
    at("2027-01-10 23:50")
    reads.found = ModelUnavailable("60 s")
    counted = []
    reads.files = type("Files", (list,), {"append": lambda _, data: counted.append(count(her, "usage"))})()
    for _ in range(10):
        upload(page)
    assert counted == list(range(1, 11))  # each was written down before it was sent
    answer = upload(page)
    assert answer.status_code == 400 and "No more photos can be read today" in answer.text
    assert 'name="name"' in answer.text and len(counted) == 10
    at("2027-01-11 00:05")  # still the 10th in UTC
    upload(page)
    assert len(counted) == 11


def test_sixty_photos_a_day_for_the_whole_site(home, page, at, monkeypatch):
    at("2027-01-10 11:00")
    read = []
    monkeypatch.setattr(prescription, "read", lambda data: read.append(data) or pytest.fail("read"))
    anna, others = home("Anna"), home("Meera")
    row = {"what": "read", "model": prescription.MODEL, "latency_ms": 0}
    for hour in [9] * 59 + [0]:  # sixty today, none of them by Anna
        others.make.row("usage", person_id=others.her, created_at=f"2027-01-10 {hour:02}:00+05:30", **row)
    page.log_in(anna.login)
    answer = upload(page)
    assert answer.status_code == 400 and "No more photos can be read today." in answer.text and not read
    others.tx.execute("delete from usage where id = (select max(id) from usage)")
    with pytest.raises(pytest.fail.Exception):  # the sixtieth is read
        upload(page)
    assert len(read) == 1


def test_text_in_the_photo_is_only_text_and_every_control_has_a_name(her, page, reads):
    reads.found = [dict.fromkeys(FOUND, NASTY) | {"check": []}] * 2
    text = upload(page).text
    assert "&lt;script&gt;" in text and "<script>alert" not in text and "<img" not in text
    found = Controls(text)
    assert all(a.get("id") in found.labels for tag, a, _ in found.controls if tag == "input")
    ids = [a["id"] for _, a, _ in found.controls if a.get("id")]
    assert len(ids) == len(set(ids))


def test_a_medicine_that_runs_out_soon_is_looked_at_right_away(her, page):
    def saves(**typed):
        page.post("/medicines", data={"csrf": page.token()} | TYPED | typed)
        return her.one(
            "select count(*) from wakeups where person_id = %s and reason = 'daily_review'", her.her
        )

    assert saves(days_left="") == 0
    assert saves(days_left="2") == 1
