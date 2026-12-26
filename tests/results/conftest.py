import pytest

from app import clock, results, tasks
from app.contracts import ConsentRead, ConversationResult, Evidence, OfferSeen, Reading, Safety, Turn

SAID = Evidence(original="അതെ", english="Yes")


def reading(**columns) -> Reading:
    """A harmless call with the right person, plus what the test says."""
    fraud, emergency = columns.pop("fraud", "no"), columns.pop("emergency", False)
    safety = Safety(fraud=fraud, emergency=emergency, evidence=SAID)
    return Reading(**{"safety": safety, "identity_confirmed": True, "key_lines": [SAID]} | columns)


def yes(**columns) -> ConsentRead:
    good = {"answer": "yes", "offer_stated_first": True, "sharing_stated": True, "not_withdrawn": True}
    return ConsentRead(**good | {"evidence": SAID, "scores": {"prism": 0.95}} | columns)


def order(**columns) -> OfferSeen:
    return OfferSeen(**{"kind": "order", "what": "10 strips", "amount_paise": 48000} | columns)


class Desk:
    """One person, her pharmacy and a refill that is under way, in a committing database."""

    def __init__(self, make, models):
        self.make, self.tx, self.models = make, make.tx, models
        self.her = make.person(name="Kamala Nair", address="12 Rose Lane, Kochi", area="Kochi")
        self.make.tx.execute(
            "update people set family_name = 'Arun', family_phone = '+919000099999' where id = %s", [self.her]
        )
        self.her_phone = self.one("select phone from people where id = %s", self.her)["phone"]
        self.shop = make.contact(self.her, name="City Pharmacy")
        self.errand = make.errand(
            self.her,
            kind="refill",
            contact_id=self.shop,
            confirmed_at=clock.now(),
            details={"medicine": "Amlodipine", "strength": "5 mg", "quantity": "2 strips"},
        )
        self.tries = 0

    def one(self, query, *values):
        return self.tx.execute(query, values).fetchone()

    def count(self, table, where="true", *values) -> int:
        return self.one(f"select count(*) as n from {table} where {where}", *values)["n"]

    def events(self, *kinds) -> list[dict]:
        return self.tx.execute(
            "select * from events where kind = any(%s) order by id", [list(kinds)]
        ).fetchall()

    def offer(self, **columns) -> int:
        ids = {"person_id": self.her, "errand_id": self.errand, "contact_id": self.shop}
        return self.make.row(
            "offers", **ids | {"kind": "order", "what": "x", "amount_paise": 48000} | columns
        )

    def call(self, purpose="tell_elder", *, result="connected", **columns) -> int:
        """A call that has just ended, as delivery leaves it."""
        self.tries += 1
        ids = {}
        if purpose in ("ask_service", "commit"):
            phone = self.one("select phone from contacts where id = %s", self.shop)["phone"]
            ids = {"errand_id": self.errand, "contact_id": self.shop, "other_number": phone}
        elif purpose == "tell_family":
            ids = {"other_number": "+919000099999"}
        else:
            ids = {"other_number": self.her_phone}
            if purpose == "ask_elder":
                ids["errand_id"] = self.errand
        ended = {"state": "ended", "result": result, "started_at": clock.now(), "ended_at": clock.now()}
        person = columns.pop("person_id", self.her)
        return self.make.conversation(person, purpose, **ids | ended | {"try": self.tries} | columns)

    def finish(self, conversation, read=None, *turns: Turn) -> None:
        """What delivery does next. `read` is a Reading, or exceptions to raise."""
        row = self.one("select * from conversations where id = %s", conversation)
        if read is not None:
            self.models.script("read", *(read if isinstance(read, list) else [read]))
        results.handle_result(
            conversation,
            ConversationResult(
                inbound=row["purpose"] == "inbound",
                other_number=row["other_number"],
                result=row["result"] or "failed",
                turns=list(turns),
            ),
        )

    def commit_call(self, status="placing", **columns) -> tuple[int, int]:
        commitment = self.make.commitment(self.errand, self.shop, status)
        return commitment, self.call("commit", commitment_id=commitment, **columns)


@pytest.fixture(autouse=True)
def morning(at):
    return at("2027-01-10 11:00")


@pytest.fixture(autouse=True)
def scans(monkeypatch):
    """Scans asked for right after a call, instead of sending them to the shared Redis."""
    asked = []
    monkeypatch.setattr(tasks.scan, "apply_async", lambda **options: asked.append(options))
    return asked


@pytest.fixture
def desk(live_make, fake_models):
    return Desk(live_make, fake_models)
