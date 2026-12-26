"""Signing up, the provider's own page, and who is found for an errand."""

import pytest

from app import actions, clock, delivery, guard, providers, schedules
from app.state import errand_view
from tests.web.test_login import everything
from tests.web.test_page import Controls

FAMILY = {
    "name": "Anna",
    "called": "",
    "phone": "90000 11111",
    "language": "Tamil",
    "address": "12 Rose Street",
    "area": "Kochi",
    "family_name": "Sam",
    "family_phone": "90000 22222",
    "password": "a long password",
}
SHOP = {
    "name": "Biju Electricals",
    "kind": "electrician",
    "phone": "90000 33333",
    "areas": "Aluva, Kochi",
    "hours": "9 to 7",
    "password": "a long password",
}


# ---- signing up
@pytest.mark.parametrize(
    "who, wrong, why",
    [
        ("family", {"name": " "}, "fill in the name"),
        ("family", {"address": ""}, "fill in their home address"),
        ("family", {"called": "x" * 41}, "under 40"),
        ("family", {"phone": "112"}, "phone number cannot be used"),
        ("family", {"language": "Klingon"}, "choose the language"),
        ("family", {"password": "short"}, "at least 8"),
        ("family", {"csrf": "x"}, "out of date"),
        ("provider", {"kind": "bank"}, "choose what you do"),
        ("provider", {"areas": ""}, "fill in the areas"),
        ("provider", {"phone": "+14155550100"}, "only Indian"),
        ("provider", {"csrf": "x"}, "out of date"),
    ],
)
def test_a_wrong_answer_changes_nothing_and_keeps_what_was_typed(page, live_make, who, wrong, why):
    before = everything(live_make.tx)
    answer = page.join(who, **{"family": FAMILY, "provider": SHOP}[who] | wrong)
    assert answer.status_code == 400 and why in answer.text
    assert ("12 Rose Street" if who == "family" else "9 to 7") in answer.text or "address" in wrong
    assert "a long password" not in answer.text
    assert everything(live_make.tx) == before


def test_a_number_that_is_taken_cannot_sign_up_again(browser):
    assert browser().join("family", **FAMILY).url.path == "/"
    assert "already looks after" in browser().join("family", **FAMILY | {"family_phone": "9000044444"}).text
    assert "Please log in" in browser().join("family", **FAMILY | {"phone": "9000044444"}).text
    assert browser().join("provider", **SHOP).url.path == "/provider"
    assert "already joined" in browser().join("provider", **SHOP).text


def test_a_family_looks_after_two_people_and_switches_between_them(page, browser, live_make):
    page.join("family", **FAMILY)
    second = {"name": "Betty", "phone": "9000055555", "language": "Hindi", "address": "x", "area": "Aluva"}
    assert "<h1>Betty</h1>" in page.join("family", **second).text
    betty = live_make.tx.execute("select family_name from people where name = 'Betty'").fetchone()
    assert betty == {"family_name": "Sam"}
    other = browser()
    other.join("family", **FAMILY | {"phone": "9000066666", "family_phone": "9000077777", "name": "Carl"})
    ids = {row["name"]: row["id"] for row in live_make.tx.execute("select id, name from people").fetchall()}
    assert "<h1>Anna</h1>" in page.submit("/switch", person=ids["Anna"]).text
    assert "Carl" not in page.submit("/switch", person=ids["Carl"]).text  # another family's
    assert page.submit("/switch", person="another").url.path == "/join/family"
    page.submit("/logout")
    assert page.log_in("+91 90000 22222", "a long password").headers["location"] == "/"


def test_the_first_call_says_who_set_it_up_and_waits_for_the_morning(page, live_make, at):
    at("2027-01-10 23:00")
    text = page.join("family", **FAMILY).text
    assert "rings them after 8:00 am" in text
    [row] = live_make.tx.execute("select text, created_by, next_at from reminders").fetchall()
    assert row["text"].startswith("Sam has set up") and row["next_at"] == clock.now()
    assert row["created_by"] == "agent"  # one by the family may ring at night


# ---- the provider's page
@pytest.fixture
def shop(page, live_make):
    """A new electrician who has answered our hello call."""
    page.join("provider", **SHOP)
    live_make.tx.execute("update conversations set state = 'ended', result = 'connected'")
    live_make.tx.execute("update providers set greeted_at = %s", [clock.now()])
    return page


def test_a_provider_logs_in_and_goes_straight_to_its_own_page(shop, browser):
    assert shop.get("/").url.path == "/provider"
    shop.post("/provider/logout", data={"csrf": shop.token("/provider")})
    assert shop.get("/provider").url.path == "/login"
    assert browser().log_in("9000033333", "wrong").status_code == 401
    assert shop.log_in("9000033333", "a long password").headers["location"] == "/provider"
    assert shop.get("/plans").url.path == "/login"  # nothing of any family


def test_a_provider_changes_its_details_and_people_keep_it(shop, home, live_make):
    anna = home("Anna", area="Kochi")
    errand = anna.errand(contact=None, details={"request": "mend the fan"}, wants="booking")
    contact = providers.contact_for(anna.tx, anna.her, errand_view(anna.tx, errand))
    csrf = shop.token("/provider")
    new = SHOP | {"csrf": csrf, "name": "Biju & Sons", "phone": "9000088888"}
    assert "Biju &amp; Sons" in shop.post("/provider/details", data=new).text
    row = live_make.tx.execute("select name, phone, source from contacts where id = %s", [contact]).fetchone()
    assert row == {"name": "Biju & Sons", "phone": "+919000033333", "source": "provider"}
    assert providers.contacts_to_use(anna.tx, anna.her) == []  # no requests until the new number answers
    providers.greeted(anna.tx, {"hello_to": 1, "other_number": "+919000033333"})  # an old call
    assert providers.contacts_to_use(anna.tx, anna.her) == []
    providers.greeted(anna.tx, {"hello_to": 1, "other_number": "+919000088888"})
    assert [c["id"] for c in providers.contacts_to_use(anna.tx, anna.her)] == [contact]
    assert anna.one("select phone from contacts") == "+919000088888"
    assert "choose what you do" in shop.post("/provider/details", data=new | {"kind": "x"}).text
    assert shop.post("/provider/details", data=new | {"csrf": "x"}).url.path == "/provider"


def test_a_provider_sees_only_its_own_requests_and_no_name_before_it_is_placed(shop, browser, home):
    other = browser()
    other.join("provider", **SHOP | {"phone": "9000099999", "name": "Other Electricals"})
    anna = home("Anna", area="Kochi", address="12 Rose Street")
    errand = anna.errand(contact=None, goal="for a secret", details={"request": "mend the fan"})
    contact = providers.contact_for(anna.tx, anna.her, errand_view(anna.tx, errand))
    anna.tx.execute("update errands set contact_id = %s, wants = 'booking' where id = %s", [contact, errand])
    assert "No requests yet" in shop.get("/provider").text  # found, and not rung
    anna.call("ask_service", errand, state="active", started_at=clock.now())
    text = shop.get("/provider").text
    assert "Mend the fan" in text and "Somebody in Kochi" in text and "Hari is asking you" in text
    assert "Anna" not in text and "Rose" not in text and "secret" not in text
    anna.committed(errand, "confirmed", "booking", amount_paise=30000, when_text="Monday at 10")
    text = shop.get("/provider").text
    assert all(part in text for part in ("Anna", "12 Rose Street, Kochi", "Booked", "Monday at 10", "₹300"))
    assert "No requests yet" in other.get("/provider").text


# ---- the call that says hello
def hello_calls(live_make):
    return live_make.tx.execute(
        "select other_number as number, state from conversations where purpose = 'hello' order by id"
    ).fetchall()


def test_a_new_number_has_to_answer_the_hello_too(shop, live_make):
    new = SHOP | {"csrf": shop.token("/provider"), "phone": "9000088888"}
    shop.post("/provider/details", data=new | {"phone": SHOP["phone"], "name": "Biju"})
    assert live_make.tx.execute("select greeted_at from providers").fetchone()["greeted_at"]
    shop.post("/provider/details", data=new)
    assert live_make.tx.execute("select greeted_at from providers").fetchone()["greeted_at"] is None
    assert hello_calls(live_make)[-1] == {"number": "+919000088888", "state": "queued"}


def test_the_hello_waits_for_the_morning_and_is_rung_at_most_five_times_a_day(
    page, live_make, fake_channel, at
):
    at("2027-01-10 23:00")
    assert "after 8:00 am" in page.join("provider", **SHOP).text
    call = live_make.tx.execute("select id from conversations").fetchone()["id"]
    delivery.deliver(call)
    assert fake_channel.sent == [] and hello_calls(live_make)[0]["state"] == "queued"
    at("2027-01-11 08:00")
    delivery.deliver(call)
    [out] = fake_channel.sent
    assert (out.agent, out.to_number, out.variables["purpose"]) == ("connector", "+919000033333", "hello")
    page.log_in(SHOP["phone"], SHOP["password"])
    for n in range(2, 8):
        live_make.tx.execute(
            "update conversations set state = 'ended', result = 'no_answer', started_at = %s"
            " where state <> 'ended'",
            [clock.now()],
        )
        said = page.post("/provider/hello", data={"csrf": page.token("/provider")}).text
        assert ("is ringing you" if n <= 5 else "Please try again later") in said
    assert len(hello_calls(live_make)) == 5


@pytest.mark.parametrize("saved", ["before", "after"])
def test_nobody_takes_over_a_saved_shop_by_signing_up_with_its_number(shop, home, saved):
    """They join with the real shop's number, then change it to their own."""
    anna, real = home("Anna", area="Kochi"), "+919000033333"

    def save():
        return actions.add_contact(anna.tx, anna.her, "Our electrician", real, source="family")

    if saved == "before":
        save()
    errand = anna.errand(contact=None, details={"request": "mend the fan"}, wants="booking")
    contact = providers.contact_for(anna.tx, anna.her, errand_view(anna.tx, errand))
    if saved == "after":
        save()
    theirs = SHOP | {"csrf": shop.token("/provider"), "name": "Somebody else", "phone": "9000088888"}
    shop.post("/provider/details", data=theirs)
    providers.greeted(anna.tx, {"hello_to": 1, "other_number": "+919000088888"})
    row = anna.tx.execute("select name, phone from contacts where id = %s", [contact]).fetchone()
    assert row == {"name": "Our electrician", "phone": real}
    if saved == "before":
        assert anna.one("select provider_id from contacts where id = %s", contact) is None


def test_waiting_hellos_use_no_budget_and_let_an_elders_call_go_first(home, live_make, at, monkeypatch):
    at("2027-01-11 11:00")
    anna = home("Anna")
    shops = [
        live_make.row(
            "providers", name=f"S{n}", kind="other", phone=live_make.phone(), areas="x", password_hash="x"
        )
        for n in range(30)
    ]
    assert all(providers.greet(live_make.tx, shop) for shop in shops)
    number = anna.one("select phone from providers where id = %s", shops[0])
    contact = live_make.contact(anna.her, phone=number)
    verdict = guard.may_contact(live_make.tx, anna.her, number, "commit")
    assert verdict.status == "yes"  # thirty at Rs 11.70 would be over the Rs 300 of a day
    errand = anna.errand(contact_id=contact)
    call = anna.call("ask_service", errand, other_number=number)  # the same number as a waiting hello
    sent = []
    monkeypatch.setattr(schedules, "_send", lambda task, row_id: sent.append((task, row_id)))
    schedules._send_waiting_work()
    assert sent[0] == ("deliver", call) and len(sent) == 31
    assert guard.may_contact(live_make.tx, None, number, "hello").status == "not_now"


# ---- who is found
@pytest.fixture
def find(home, live_make):
    anna = home("Anna", area="Kakkanad, Kochi", address="12 Rose Street")

    def add(name, kind="other", areas="Kochi", **columns):
        phone = live_make.phone()
        live_make.row(
            "providers",
            name=name,
            kind=kind,
            areas=areas,
            phone=phone,
            **{"password_hash": "x", "greeted_at": clock.now()} | columns,
        )
        return phone

    def find(contact_name=None, kind="general", wants="booking", goal="g", **details):
        details |= {"contact_name": contact_name} if contact_name else {}
        errand = anna.errand(contact=None, kind=kind, goal=goal, wants=wants, details=details)
        found = providers.contact_for(anna.tx, anna.her, errand_view(anna.tx, errand))
        return found and anna.one("select name from contacts where id = %s", found)

    find.add, find.anna = add, anna
    return find


def test_by_name_first_however_it_is_spelled(find):
    find.add("City Pharmacy", "pharmacy")
    find.add("Sri Lakshmi Pharmacy", "pharmacy")
    find.add("Asha Tailors")
    assert find("Sree Laxmi Pharmacy", "refill", medicine="x") == "Sri Lakshmi Pharmacy"
    assert find("a tailor", request="a blouse") == "Asha Tailors"
    assert find("ശ്രീ സ്റ്റോഴ്സ്", request="x") is None


@pytest.mark.parametrize(
    "about, found",
    [
        ({"kind": "refill", "medicine": "Mednol"}, "P"),
        ({"kind": "grocery", "items": "two light bulbs"}, "G"),
        ({"kind": "appointment", "with_whom": "the eye doctor"}, "C"),
        ({"request": "the fan is not working"}, "E"),
        ({"request": "x", "goal": "the taps are leaking"}, "W"),
        ({"contact_name": "a plumber", "request": "come when the light is good"}, "W"),
        ({"request": "ask when the library opens"}, None),
    ],
)
def test_then_by_what_they_do(find, about, found):
    for name, kind in zip(
        "PGCEW", ("pharmacy", "groceries", "clinic", "electrician", "plumber"), strict=True
    ):
        find.add(name, kind)
    assert find(**about) == found


def test_only_who_serves_the_area_is_open_and_can_be_rung(find):
    find.add("Far", "plumber", "Thrissur")
    find.add("Shut", "plumber", is_open=False)
    blocked = find.add("Blocked", "plumber")
    find.anna.make.tx.execute(
        "insert into blocked_numbers (phone, direction, reason) values (%s, 'out', 'x')", [blocked]
    )
    assert find("a plumber") is None
    find.add("Near", "plumber", "Aluva and Kakkanad")
    assert find("a plumber") == "Near"


def test_someone_used_before_wins_and_a_message_goes_to_nobody_else(find):
    find.add("First", "taxi")
    phone = find.add("Second", "taxi")
    assert find("a taxi") == "First"
    find.anna.make.contact(find.anna.her, phone=phone, name="Our driver", used_at=clock.now())
    assert find("a taxi") == "Our driver"
    assert find("Raju the driver", wants="message", request="come at five") is None


# ---- how it looks to everybody
def test_the_new_pages_name_every_control(shop, browser):
    new = browser()
    texts = [new.get(path).text for path in ("/", "/join/family", "/join/provider", "/login")]
    texts += [shop.get("/provider").text, shop.get("/provider/details").text]
    for text in texts:
        found = Controls(text)
        assert found.handlers == [] and "style=" not in text
        for tag, attrs, words in found.controls:
            is_field = tag in ("input", "textarea", "select")
            assert attrs.get("id") in found.labels if is_field else words.strip(), (tag, attrs)
