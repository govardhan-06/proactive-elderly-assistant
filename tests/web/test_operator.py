"""Stopping and starting all calls: only the operator can, and nothing is placed in between."""

import pytest
from pydantic import SecretStr

from app import actions, delivery
from app.config import settings
from app.db import FOREVER
from app.web.routes import router
from tests.web.conftest import PASSWORD

CONTROLS = ["/operator/stop", "/operator/start"]


@pytest.fixture
def operator(browser, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", SecretStr(PASSWORD))
    one = browser()
    data = {"csrf": one.token("/operator/login"), "password": PASSWORD}
    assert one.post("/operator/login", data=data).url.path == "/operator"
    return one


@pytest.fixture
def her(home, at):
    at("2027-01-10 14:10")
    return home("Anna")


def press(operator, path, **data):
    return operator.post(path, data={"csrf": operator.token("/operator"), **data})


def is_stopped(her):
    return her.one("select is_on from switches where name = 'pause_everything'")


def test_every_operator_page_and_control_is_tested_here():
    found = {route.path for route in router.routes if route.path.startswith("/operator")}
    reports = "/operator/reports/{row_id}"  # in test_ratings_and_reports.py
    assert found == {"/operator", "/operator/login", reports, *CONTROLS}


def test_stop_takes_one_click_and_start_asks_first(her, operator, at):
    assert "Calls are on" in operator.get("/operator").text
    assert "All calls are stopped since 2:10 pm" in press(operator, "/operator/stop").text
    at("2027-01-10 15:00")
    press(operator, "/operator/stop")  # again, from an old page: the time stays
    assert "All calls are stopped since 2:10 pm" in operator.get("/operator").text
    asked = press(operator, "/operator/start")
    assert asked.status_code == 400 and "Tick the box" in asked.text and is_stopped(her)
    assert "Calls are on" in press(operator, "/operator/start", sure="yes").text
    assert not is_stopped(her)
    at("2027-01-11 09:00")
    press(operator, "/operator/stop")
    at("2027-01-12 09:00")
    assert "since yesterday 9:00 am" in operator.get("/operator").text


def test_a_stop_made_without_the_page_shows_no_wrong_time(her, operator):
    press(operator, "/operator/stop")
    press(operator, "/operator/start", sure="yes")
    actions.stop_everything(her.tx)
    text = operator.get("/operator").text
    assert "All calls are stopped" in text and "stopped since" not in text


@pytest.mark.parametrize("path", CONTROLS)
def test_nobody_else_can_use_it(her, operator, browser, path):
    stranger, family = browser(), browser()
    family.log_in(her.login)
    before = is_stopped(her)
    if path == "/operator/start":
        actions.stop_everything(her.tx)
        before = True
    tries = [(stranger, stranger.token("/login")), (family, family.token()), (operator, ""), (operator, "x")]
    for who, csrf in tries:
        who.post(path, data={"csrf": csrf, "sure": "yes"})
        assert is_stopped(her) is before
    assert her.one("select count(*) from events") == 0


def test_no_operator_password_means_no_control(her, page, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", SecretStr(""))
    for path in CONTROLS:
        assert page.post(path, data={"sure": "yes"}).status_code == 404
    assert not is_stopped(her)


def test_a_queued_call_is_not_placed_while_stopped_and_goes_after(her, operator, fake_channel):
    errand = her.errand(contact="Corner Shop")
    number = her.one("select phone from contacts")
    call = her.call("ask_service", errand, state="queued", other_number=number)
    press(operator, "/operator/stop")
    delivery.deliver(call)
    assert fake_channel.sent == []
    assert her.one("select state from conversations") == "queued"
    press(operator, "/operator/start", sure="yes")
    delivery.deliver(call)
    assert [out.to_number for out in fake_channel.sent] == [number]


def test_work_put_off_by_the_stop_is_woken_by_the_start(her, operator):
    press(operator, "/operator/stop")
    actions.defer(her.tx, her.her, FOREVER)
    press(operator, "/operator/start", sure="yes")
    assert her.one("select due_at = 'infinity' from wakeups") is False


def test_family_reads_plainly_on_every_page_that_all_is_stopped(her, operator, browser):
    family = browser()
    family.log_in(her.login)
    actions.pause(her.tx, her.her)
    press(operator, "/operator/stop")
    for path in ("/", "/plans", "/places", "/history"):
        text = family.get(path).text
        assert "All calls are stopped since 2:10 pm." in text
        assert "Nobody is rung, not even for an urgent alert" in text
        assert "Only urgent alerts still ring" not in text
    press(operator, "/operator/start", sure="yes")
    assert "All calls are stopped" not in family.get("/").text


def test_stops_are_not_listed_as_messages_from_callers(her, operator):
    press(operator, "/operator/stop")
    text = operator.get("/operator").text
    assert "None." in text.split("nobody could be matched to")[1]
