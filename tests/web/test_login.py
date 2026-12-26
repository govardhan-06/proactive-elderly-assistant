"""Who gets in, and that nobody sees or changes anything about another person."""

from datetime import timedelta

import pytest

from app import clock
from app.config import settings
from app.web.routes import router
from tests.web.conftest import scrypt

PAGES = ["/", "/plans", "/contacts", "/history"]
FORMS = [
    "/ask",
    "/contacts",
    "/reminders",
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
    h.offer(open_errand, what=f"{name} offer")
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
    make.row("events", person_id=her, kind="k", text=f"{name} alert", level="red")
    return h, {"reminders": reminder, "schedules": schedule, "errands": open_errand}


def test_every_page_and_form_is_in_these_lists():
    routes = {(method, route.path) for route in router.routes for method in route.methods - {"HEAD"}}
    outside = {("GET", "/login"), ("POST", "/login"), ("POST", "/logout"), ("GET", "/static/{name}")}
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
    assert page.get("/", follow_redirects=False).status_code == 303


def test_no_password_hash_or_a_broken_one_never_lets_anyone_in(home, browser):
    for n, stored in enumerate([None, "", "plain", "scrypt$$", "scrypt$zz$zz"]):
        h = home(f"P{n}", family_password_hash=stored)
        assert browser().log_in(h.login, "").status_code == 401
        assert browser().log_in(h.login, stored or "x").status_code == 401


def test_five_wrong_tries_close_the_login_for_a_while(home, page, at):
    at("2027-01-10 11:00")
    home("Anna")
    assert [page.log_in("family-of-anna", "wrong").status_code for _ in range(6)] == [401] * 5 + [429]
    assert page.log_in("family-of-anna").status_code == 429  # even the right one
    at("2027-01-10 11:16")
    assert page.log_in("family-of-anna").status_code == 303


def test_without_login_every_page_and_form_gives_and_changes_nothing(home, page, live_make):
    _, ids = planted(home, "Anna")
    before = everything(live_make.tx)
    for path in PAGES:
        answer = page.get(path)
        assert answer.url.path == "/login" and "Anna" not in answer.text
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
    assert page.get("/").url.path == "/login"
    page.cookies.clear()
    page.log_in(h.login)
    live_make.tx.execute("update people set family_password_hash = %s", [scrypt("another")])
    assert page.get("/").url.path == "/login"
    page.cookies.clear()
    page.log_in(h.login, "another")
    assert page.get("/").url.path == "/"
    at("2027-01-30 11:00")
    assert page.get("/").url.path == "/login"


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
