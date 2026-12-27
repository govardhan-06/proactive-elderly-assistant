"""Adds one made-up family with finished requests, so that a visitor has something to look at.

Safe to run again: it replaces only this family, with fresh dates. Everybody may log in as DEMO_LOGIN, and
that login can change nothing. Nobody is ever rung: her number cannot exist.

    uv run --env-file .env python -m scripts.demo_family
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from psycopg import sql
from psycopg.types.json import Jsonb

from app import actions, clock, db
from app.config import DEMO_LOGIN, DEMO_PASSWORD, DEMO_SHOPS
from app.contracts import ErrandDraft, Evidence, Item, MemoryDraft, ReminderDraft
from app.web.auth import hash_password
from scripts import demo_shops

PHONE = "+912000001001"  # no real number starts with a 0 after its area code; not one of DEMO_SHOPS either
TZ = ZoneInfo("Asia/Kolkata")
Lines = list[tuple[str, str]]  # what was said, and the same in English


def _row(tx: db.Tx, table: str, **columns) -> int:
    values = [Jsonb(value) if isinstance(value, dict) else value for value in columns.values()]
    query = sql.SQL("insert into {} ({}) values ({}) returning id").format(
        sql.Identifier(table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
    )
    return tx.execute(query, values).fetchone()["id"]


def remove(tx: db.Tx) -> None:
    """In one statement, because her rows point at each other in circles."""
    tables = tx.execute(
        "select table_name as name from information_schema.columns"
        " where table_schema = 'public' and column_name = 'person_id'"
    ).fetchall()
    hers = sql.SQL("(select id from people where family_login = {})").format(sql.Literal(DEMO_LOGIN))
    gone = [
        sql.SQL("{} as (delete from {} where person_id in {})").format(
            sql.Identifier(f"gone_{table['name']}"), sql.Identifier(table["name"]), hers
        )
        for table in tables
    ]
    tx.execute(sql.SQL("with {} delete from people where id in {}").format(sql.SQL(", ").join(gone), hers))


class _Family:
    def __init__(self, tx: db.Tx):
        self.tx = tx
        self.id = _row(
            tx,
            "people",
            name="Kamala Nair",
            called="Amma",
            phone=PHONE,
            language="Malayalam",
            address="14 Lotus Lane",
            area="Kochi",
            family_name="Anu",
            family_login=DEMO_LOGIN,
            family_password_hash=hash_password(DEMO_PASSWORD),
        )

    def shop(self, name: str, used_at: datetime) -> int:
        shop = self.tx.execute(
            "select id as provider_id, name, kind, phone from providers where name = %s and phone like %s",
            [name, f"{DEMO_SHOPS}%"],
        ).fetchone()
        return _row(self.tx, "contacts", person_id=self.id, source="provider", used_at=used_at, **shop)

    def call(self, purpose: str, at: datetime, lines: Lines, number: str = PHONE, **columns) -> int:
        """A finished call of two minutes."""
        end = at + timedelta(minutes=2)
        said = [{"original": original, "english": english} for original, english in lines]
        return _row(
            self.tx,
            "conversations",
            person_id=self.id,
            purpose=purpose,
            other_number=number,
            state="ended",
            result="connected",
            reading={"safety": {"fraud": "no"}, "key_lines": said},
            created_at=at,
            started_at=at,
            ended_at=end,
            read_at=end,
            duration_s=120,
            cost_paise=780,
            **columns,
        )

    def order(
        self, errand: int, asked_in: int, at: datetime, lines: Lines, kind: str, rupees: int, when: str
    ) -> None:
        """The call that placed it."""
        shop = self.tx.execute(
            "select c.id, c.phone from errands e join contacts c on c.id = e.contact_id where e.id = %s",
            [errand],
        ).fetchone()
        ids = {"errand_id": errand, "contact_id": shop["id"]}
        placed = _row(
            self.tx,
            "commitments",
            person_id=self.id,
            asked_in=asked_in,
            kind=kind,
            status="confirmed",
            amount_paise=rupees * 100,
            when_text=when,
            created_at=at,
            updated_at=at,
            **ids,
        )
        self.call("commit", at, lines, shop["phone"], commitment_id=placed, **ids)

    def tell(self, at: datetime, lines: Lines, *errands: int) -> None:
        """The call that tells her about them, after which they are closed."""
        call = self.call("tell_elder", at, lines, heard=True)
        for second, errand in enumerate(errands):  # the last one is the one the page starts with
            _row(self.tx, "topics", conversation_id=call, person_id=self.id, errand_id=errand, told=True)
            self.tx.execute(
                "update errands set status = 'closed', outcome = 'done', closed_at = %s where id = %s",
                [at + timedelta(minutes=2, seconds=second), errand],
            )


def add(tx: db.Tx) -> int:
    """Her id."""
    demo_shops.add(tx)
    remove(tx)
    her = _Family(tx)
    today = clock.now().astimezone(TZ).date()
    _medicine(her, today - timedelta(days=2), today)
    _shopping_and_taxi(her, today - timedelta(days=1))
    tomorrow = datetime.combine(today + timedelta(days=1), time(8), TZ)
    walk = ReminderDraft(text="Take a short walk before breakfast", at=tomorrow, repeat="daily")
    actions.add_reminder(tx, her.id, walk, created_by="family")
    return her.id


def _medicine(her: _Family, day: date, today: date) -> None:
    """Nobody asked for this one: the assistant saw that it was running out."""

    def at(minute: int) -> datetime:
        return datetime.combine(day, time(9, minute), TZ)

    details = {"medicine": "Metformin", "strength": "500 mg", "quantity": "2 strips"}
    supply = MemoryDraft(
        kind="supply",
        key="Metformin 500 mg",
        value="Metformin 500 mg, twice a day",
        data=details | {"lasts_days": "30"},
        due_on=today + timedelta(days=30),
    )
    errand = _row(
        her.tx,
        "errands",
        person_id=her.id,
        kind="refill",
        goal="Order Metformin 500 mg, which is running out",
        details=details,
        contact_id=her.shop("Blue Lane Pharmacy", at(10)),
        memory_id=actions.add_memory(her.tx, her.id, supply, source="family"),
        memory_due_on=day + timedelta(days=2),
        started_by="agent",
        wants="order",
        confirmed_at=at(6),
        created_at=at(2),
    )
    asked = her.call(
        "ask_elder",
        at(4),
        [
            (
                "മെറ്റ്ഫോർമിൻ രണ്ടു ദിവസത്തേക്കേ ഉള്ളൂ. ഞാൻ ഓർഡർ ചെയ്യട്ടേ?",
                "There is Metformin for only two more days. Shall I order it?",
            ),
            ("ശരി മോളേ, രണ്ടു സ്ട്രിപ്പ് മതി.", "Yes dear, two strips are enough."),
        ],
        errand_id=errand,
        unprompted=True,
        reaction="yes",
    )
    her.tx.execute("update errands set asked_in = %s where id = %s", [asked, errand])
    lines = [
        (
            "മെറ്റ്ഫോർമിൻ 500 രണ്ടു സ്ട്രിപ്പ് ഉണ്ട്, നൂറ്റിയെൺപത് രൂപ.",
            "We have two strips of Metformin 500. It is 180 rupees.",
        ),
        ("വൈകിട്ട് ആറു മണിക്ക് വീട്ടിൽ എത്തിക്കാം.", "We will bring it home at six in the evening."),
    ]
    her.order(errand, asked, at(8), lines, "order", 180, "six in the evening")
    lines = [
        (
            "മരുന്ന് വൈകിട്ട് ആറു മണിക്ക് എത്തും. നൂറ്റിയെൺപത് രൂപ കൊടുത്താൽ മതി.",
            "The medicine comes at six in the evening. You pay 180 rupees when it arrives.",
        ),
        ("നന്നായി, ഞാൻ വീട്ടിലുണ്ടാകും.", "Good, I will be at home."),
    ]
    her.tell(at(12), lines, errand)


def _shopping_and_taxi(her: _Family, day: date) -> None:
    """She rang once and asked for two things."""

    def at(minute: int) -> datetime:
        return datetime.combine(day, time(15, minute), TZ)

    wanted = [
        (
            "Order 2 kg rice and 1 litre coconut oil",
            "grocery",
            {"items": "2 kg rice, 1 litre coconut oil"},
            "order",
            "Morning Basket Supermarket",
            (
                "രണ്ടു കിലോ അരിയും ഒരു ലിറ്റർ വെളിച്ചെണ്ണയും വേണം.",
                "I need two kilos of rice and a litre of coconut oil.",
            ),
        ),
        (
            "Book a taxi to the railway station at five",
            "general",
            {"request": "a taxi from home to the railway station at five in the evening"},
            "booking",
            "Easy Seat Taxi",
            (
                "അഞ്ചു മണിക്ക് റെയിൽവേ സ്റ്റേഷനിൽ പോകാൻ ഒരു ടാക്സിയും വേണം.",
                "I also need a taxi to the railway station at five.",
            ),
        ),
    ]
    asked = her.call("inbound", at(5), [line for *_, line in wanted])
    request = _row(
        her.tx,
        "requests",
        person_id=her.id,
        channel="phone",
        from_role="person",
        text=" ".join(english for *_, (_, english) in wanted),
        conversation_id=asked,
        understood_at=at(7),
        created_at=at(7),
    )
    errands = []
    for goal, kind, details, wants, shop, (original, english) in wanted:
        draft = ErrandDraft(kind=kind, goal=goal, details=details, wants=wants)
        said = Evidence(original=original, english=english)
        item = Item(type="errand", text=goal, errand=draft, evidence=said).model_dump(mode="json")
        item_id = _row(
            her.tx,
            "items",
            request_id=request,
            person_id=her.id,
            type="errand",
            data=item,
            status="handled",
        )
        errand = _row(
            her.tx,
            "errands",
            person_id=her.id,
            kind=kind,
            goal=goal,
            details=details,
            contact_id=her.shop(shop, at(14)),
            item_id=item_id,
            started_by="person",
            wants=wants,
            confirmed_at=at(7),
            asked_in=asked,
            created_at=at(7),
        )
        errands.append(errand)
    rice, taxi = errands
    lines = [
        ("അരിയും വെളിച്ചെണ്ണയും കൂടി നാനൂറ്റി മുപ്പത് രൂപ.", "The rice and the coconut oil come to 430 rupees."),
        ("ഒരു മണിക്കൂറിനുള്ളിൽ എത്തിക്കാം.", "We will deliver within an hour."),
    ]
    her.order(rice, asked, at(9), lines, "order", 430, "within an hour")
    lines = [
        ("അഞ്ചു മണിക്ക് വണ്ടി വീട്ടിൽ വരും.", "The car will be at the house at five."),
        ("സ്റ്റേഷൻ വരെ മുന്നൂറ് രൂപ.", "It is 300 rupees to the station."),
    ]
    her.order(taxi, asked, at(12), lines, "booking", 300, "at five")
    lines = [
        (
            "അരിയും എണ്ണയും ഒരു മണിക്കൂറിനുള്ളിൽ വരും, നാനൂറ്റി മുപ്പത് രൂപ.",
            "The rice and oil come within an hour, for 430 rupees.",
        ),
        ("ടാക്സി അഞ്ചു മണിക്ക് വരും, മുന്നൂറ് രൂപ.", "The taxi comes at five, for 300 rupees."),
        ("വളരെ സന്തോഷം മോളേ.", "That makes me very happy, dear."),
    ]
    her.tell(at(15), lines, rice, taxi)


if __name__ == "__main__":
    with db.transaction() as tx:
        add(tx)
    print(f"added the demo family; log in as {DEMO_LOGIN}")
