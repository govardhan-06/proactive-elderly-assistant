"""Who gets in, and that nobody sees or changes anything about another person."""

import hashlib
from datetime import timedelta

import pytest
from pydantic import SecretStr

from app import clock
from app.config import settings
from app.web import auth
from app.web.auth import hash_password
from app.web.routes import router
from tests.web.conftest import HASH

PAGES = ["/", "/plans", "/places", "/history"]
FORMS = [
    "/ask",
    "/switch",
    "/places",
    "/reminders",
    "/medicines/photo",
    "/medicines",
    "/reminders/{id}/cancel",
    "/schedules/{id}/cancel",
    "/errands/{id}/cancel",
    "/pause",
    "/resume",
]


def everything(tx):
    tables = tx.execute("select tablename as t from pg_tables where schemaname = 'public'").fetchall()
    return {t["t"]: tx.execute(f"select * from {t['t']} order by 1").fetchall() for t in tables}


def planted(home, name):
    """Someone with `name` in every kind of row the page shows. Returns the home and her ids by form."""
    h = home(name, address=f"{name} street")
    make, her = h.make, h.her
    open_errand = h.errand(f"{name} open", contact=f"{name} shop")
    h.heard("ask_elder", open_errand, {"key_lines": [{"original": f"{name} o", "english": f"{name} e"}]})
    closed = h.errand(f"{name} closed", contact=f"{name} clinic")
    h.close(closed, "answered", answer=f"{name} answer")
    make.item(her, "question", data={"type": "question", "text": f"{name} q", "answer": f"{name} a"})
    make.row("memory", person_id=her, kind="supply", key=f"{name} pills", value="v", source="setup")
    reminder = make.row(
        "reminders", person_id=her, text=f"{name} walk", next_at=clock.now(), created_by="family"
    )
    schedule = make.row(
        "wakeups",
        person_id=her,
        errand_id=open_errand,
        reason="scheduled",
        note=f"{name} note",
        dedupe_key=name,
        due_at=clock.now() + timedelta(days=1),
    )
    h.event(f"{name} alert", level="red")
    return h, {"reminders": reminder, "schedules": schedule, "errands": open_errand}


def test_every_page_and_form_is_in_these_lists():
    routes = {(method, route.path) for route in router.routes for method in route.methods - {"HEAD"}}
    outside = {("GET", "/login"), ("POST", "/login"), ("POST", "/logout"), ("GET", "/static/{name}")}
    outside |= {(m, p) for m, p in routes if p.startswith(("/join/", "/provider"))}  # see test_providers.py
    outside |= {(m, p) for m, p in routes if p.endswith(("/report", "/stars"))}  # test_ratings_and_reports.py
    operator = {(m, p) for m, p in routes if p.startswith("/operator")}
    known = {("GET", p) for p in PAGES} | {("POST", p.replace("{id}", "{row_id}")) for p in FORMS}
    assert routes - outside - operator == known


def test_the_right_password_opens_the_page(home, page):
    planted(home, "Anna")
    assert page.log_in("family-of-anna").headers["location"] == "/"
    assert "Anna open" in page.get("/").text
    page.post("/logout", data={"csrf": page.token()})
    assert "Anna" not in page.get("/").text


@pytest.mark.parametrize("login, password", [("family-of-anna", "wrong"), ("nobody", "x"), ("", "")])
def test_a_wrong_login_is_refused_without_saying_which_part(home, page, login, password):
    home("Anna")
    answer = page.log_in(login, password)
    assert answer.status_code == 401 and "do not match" in answer.text
    assert page.get("/plans", follow_redirects=False).status_code == 303


def test_no_password_hash_or_a_broken_one_never_lets_anyone_in(home, browser):
    for n, stored in enumerate([None, "", "plain", "scrypt$$", "scrypt$zz$zz"]):
        h = home(f"P{n}", family_password_hash=stored)
        assert browser().log_in(h.login, "").status_code == 401
        assert browser().log_in(h.login, stored or "x").status_code == 401


def test_wrong_tries_make_each_next_one_wait_longer_but_never_lock(home, page, at):
    start = at("2027-01-10 11:00")
    home("Anna")
    assert [page.log_in("family-of-anna", "wrong").status_code for _ in range(6)] == [401] * 5 + [429]
    assert "Please wait 2 seconds" in page.log_in("family-of-anna").text  # even the right one
    at(start + timedelta(seconds=2))
    assert page.log_in("family-of-anna", "wrong").status_code == 401
    at(start + timedelta(seconds=4))
    assert page.log_in("family-of-anna").status_code == 429  # now it is 4 seconds
    at(start + timedelta(seconds=6))
    assert page.log_in("family-of-anna").status_code == 303
    assert page.log_in("family-of-anna", "wrong").status_code == 401  # and it starts again


def test_the_wait_has_a_limit_and_refused_tries_do_not_make_it_longer(home, page, at):
    now = at("2027-01-10 11:00")
    home("Anna")
    for _ in range(30):
        page.log_in("family-of-anna", "wrong")
        now = at(now + timedelta(seconds=61))
    page.log_in("family-of-anna", "wrong")
    for _ in range(20):
        assert page.log_in("family-of-anna", "wrong").status_code == 429
    at(now + timedelta(seconds=60))
    assert page.log_in("family-of-anna").status_code == 303


def test_a_stranger_cannot_keep_out_a_browser_that_was_logged_in_before(home, browser, at):
    at("2027-01-10 11:00")
    home("Anna")
    home("Betty")
    hers, stranger = browser(), browser()
    hers.log_in("family-of-anna")
    hers.post("/logout", data={"csrf": hers.token()})
    for name in ("anna", "betty"):
        for _ in range(8):
            stranger.log_in(f"family-of-{name}", "wrong")
    assert stranger.log_in("family-of-anna").status_code == 429
    assert hers.log_in("family-of-betty").status_code == 429  # it is only known for her own login
    assert hers.log_in("family-of-anna").status_code == 303


def test_a_known_browser_has_to_wait_after_its_own_wrong_tries(home, page, at):
    at("2027-01-10 11:00")
    home("Anna")
    page.log_in("family-of-anna")
    assert [page.log_in("family-of-anna", "wrong").status_code for _ in range(6)] == [401] * 5 + [429]


def test_a_forged_known_browser_cookie_gives_nothing(home, page, at):
    at("2027-01-10 11:00")
    home("Anna")
    page.log_in("family-of-anna")
    forged = "x" + page.cookies["family_known"][1:]
    page.cookies.clear()
    page.cookies.set("family_known", forged)
    for _ in range(5):
        page.log_in("family-of-anna", "wrong")
    assert page.log_in("family-of-anna").status_code == 429


def known_as_anna(browser):
    """A new browser that logged in as her once."""
    one = browser()
    assert one.log_in("family-of-anna").status_code == 303
    return one


def test_a_new_password_makes_every_browser_a_stranger_again(home, browser, at, live_make):
    at("2027-01-10 11:00")
    home("Anna")
    old, stranger = known_as_anna(browser), browser()
    live_make.tx.execute("update people set family_password_hash = %s", [hash_password("another")])
    for _ in range(5):
        stranger.log_in("family-of-anna", "wrong")
    assert old.log_in("family-of-anna", "another").status_code == 429
    at("2027-01-10 11:01")
    assert old.log_in("family-of-anna", "another").status_code == 303
    for _ in range(6):
        stranger.log_in("family-of-anna", "wrong")
    assert old.log_in("family-of-anna", "another").status_code == 303  # known by the new password


def test_known_browsers_of_one_login_share_a_generous_limit(home, browser, at):
    at("2027-01-10 11:00")
    home("Anna")
    many = [known_as_anna(browser) for _ in range(7)]
    answers = [one.log_in("family-of-anna", "wrong").status_code for one in many for _ in range(5)]
    assert answers == [401] * 30 + [429] * 5
    at("2027-01-10 11:01")
    assert many[-1].log_in("family-of-anna").status_code == 303


def test_logging_in_again_keeps_the_same_known_browser(home, page):
    home("Anna")
    page.log_in("family-of-anna")
    first = auth._read(page, "family_known")["browser"]
    page.log_in("family-of-anna")
    assert auth._read(page, "family_known")["browser"] == first


def test_a_new_operator_password_forgets_known_browsers_too(browser, at, monkeypatch):
    at("2027-01-10 11:00")

    def log_in(who, password):
        data = {"csrf": who.token("/operator/login"), "password": password}
        return who.post("/operator/login", data=data, follow_redirects=False).status_code

    monkeypatch.setattr(settings, "operator_password", SecretStr("made-up"))
    old, stranger = browser(), browser()
    assert log_in(old, "made-up") == 303
    for _ in range(5):
        log_in(stranger, "wrong")
    assert log_in(old, "made-up") == 303
    for _ in range(5):
        log_in(stranger, "wrong")
    monkeypatch.setattr(settings, "operator_password", SecretStr("another"))
    assert log_in(old, "another") == 429


def test_cookies_hold_nothing_a_password_could_be_guessed_from(home, page, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", SecretStr("made-up"))
    page.log_in(home("Anna").login)
    page.post("/operator/login", data={"csrf": page.token("/operator/login"), "password": "made-up"})
    for who, secret in (("family", HASH), ("operator", "made-up")):
        mark = auth.read_cookie(page, who)["mark"]
        assert mark and not hashlib.sha256(secret.encode()).hexdigest().startswith(mark)
        assert len(mark) == 64


def test_without_login_every_page_and_form_gives_and_changes_nothing(home, page, live_make):
    _, ids = planted(home, "Anna")
    before = everything(live_make.tx)
    for path in PAGES:
        answer = page.get(path)  # the first address is the front page for visitors
        assert answer.url.path == ("/" if path == "/" else "/login") and "Anna" not in answer.text
    for form in FORMS:
        path = form.format(id=ids.get(form.split("/")[1]))
        answer = page.post(path, data={"csrf": page.token("/login"), "text": "x"})
        assert answer.url.path == "/login" and "Anna" not in answer.text
    assert everything(live_make.tx) == before


def test_another_persons_login_sees_and_changes_nothing_of_hers(home, page, live_make):
    _, ids = planted(home, "Anna")
    planted(home, "Betty")
    page.log_in("family-of-betty")
    for path in PAGES:
        text = page.get(path).text
        assert "Betty" in text and "Anna" not in text
    before = everything(live_make.tx)
    for kind, row_id in ids.items():
        answer = page.submit(f"/{kind}/{row_id}/cancel")
        assert "Anna" not in answer.text
    assert everything(live_make.tx) == before


def test_a_form_without_the_right_token_changes_nothing(home, page, browser, live_make):
    _, ids = planted(home, "Anna")
    page.log_in("family-of-anna")
    other = browser().token("/login")
    before = everything(live_make.tx)
    for form in FORMS:
        for token in ("", other):
            answer = page.post(form.format(id=ids.get(form.split("/")[1])), data={"csrf": token, "text": "x"})
            assert "Nothing was changed" in answer.text
    assert everything(live_make.tx) == before


def test_a_changed_cookie_an_old_one_and_a_new_password_all_log_out(home, page, at, live_make):
    at("2027-01-10 11:00")
    h = home("Anna")
    page.log_in(h.login)
    good = page.cookies["family"]
    page.cookies.clear()
    page.cookies.set("family", ("B" if good[0] == "A" else "A") + good[1:])
    assert page.get("/plans").url.path == "/login"
    page.cookies.clear()
    page.log_in(h.login)
    live_make.tx.execute("update people set family_password_hash = %s", [hash_password("another")])
    assert page.get("/plans").url.path == "/login"
    page.cookies.clear()
    page.log_in(h.login, "another")
    assert page.get("/plans").url.path == "/plans"
    at("2027-01-30 11:00")
    assert page.get("/plans").url.path == "/login"


def test_pages_are_private_and_run_no_foreign_script(home, page):
    page.log_in(home("Anna").login)
    headers = page.get("/").headers
    assert headers["cache-control"] == "no-store"
    assert "script-src 'self'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    cookie = page.log_in("family-of-anna").headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_the_operator_page_needs_its_own_password(home, page, monkeypatch):
    planted(home, "Anna")
    page.log_in("family-of-anna")
    assert page.get("/operator", follow_redirects=False).status_code == 404  # no password set, no page
    monkeypatch.setattr(settings, "operator_password", type(settings.operator_password)("made-up"))
    assert page.get("/operator").url.path == "/operator/login"
    data = {"csrf": page.token("/operator/login"), "password": "wrong"}
    assert page.post("/operator/login", data=data).status_code == 401
    page.post("/operator/login", data=data | {"password": "made-up"})
    assert page.get("/operator").url.path == "/operator"
