"""Builds the situations the agent's tests start from, in one transaction."""

from datetime import timedelta

from app import clock, state
from app.agent import registry
from app.contracts import ErrandDraft, Item, MemoryDraft, ReminderDraft

DETAILS = {
    "refill": {"medicine": "Mednol", "strength": "5 mg", "quantity": "30"},
    "grocery": {"items": "milk"},
    "general": {"request": "ask for the opening hours"},
}


class World:
    def __init__(self, make):
        self.make, self.tx = make, make.tx
        self.phone, self.family_phone = make.phone(), make.phone()
        self.her = make.person(
            name="Testa Person",
            phone=self.phone,
            address="12 Rose Street, Hilltown",
            area="Hilltown",
            family_name="Sample Child",
            family_phone=self.family_phone,
        )
        self.wake = self.new_wake()

    def new_wake(self, reason="request", **columns):
        key = f"w{next(self.make._n)}"
        defaults = {"person_id": self.her, "reason": reason, "dedupe_key": key, "due_at": clock.now()}
        return self.make.row("wakeups", **defaults | columns)

    def one(self, query, *args):
        """The first column of the first row."""
        row = self.tx.execute(query, args).fetchone()
        return row and next(iter(row.values()))

    # ---- things on her list
    def item(self, type="question", phone=False, text="something", trust="unverified", **parts):
        columns = {k: parts.pop(k) for k in ("after_errand_id", "after_item_id", "request_id") if k in parts}
        item = Item(type=type, text=text, **parts)
        if phone:
            call = self.call("inbound", state="ended", result="connected", read_at=clock.now())
            columns["request_id"] = self.make.row(
                "requests",
                person_id=self.her,
                channel="phone",
                from_role="person",
                trust=trust,
                text="t",
                conversation_id=call,
            )
        item_id = self.make.item(self.her, type, data=item.model_dump(mode="json"), **columns)
        self.tx.execute(
            "update requests set understood_at = %s where person_id = %s", [clock.now(), self.her]
        )
        return item_id

    def errand_item(self, phone=False, columns=None, **draft):
        draft = {"kind": "grocery", "goal": "Get milk", "details": DETAILS["grocery"]} | draft
        return self.item("errand", phone, errand=ErrandDraft(**draft), **columns or {})

    def reminder_item(self, at=None):
        reminder = ReminderDraft(text="walk", at=at or clock.now() + timedelta(hours=5))
        return self.item("reminder", reminder=reminder)

    def memory_item(self, key="doctor", value="Dr Y", phone=False):
        return self.item("remember", phone, memory=MemoryDraft(kind="fact", key=key, value=value))

    def supply(self, days=3, **columns):
        due = clock.now().date() + timedelta(days=days)
        defaults = {"kind": "supply", "key": "tablets", "value": "Mednol", "source": "setup", "due_on": due}
        defaults |= {"data": {**DETAILS["refill"], "lasts_days": "30"}}
        return self.make.row("memory", person_id=self.her, **defaults | columns)

    def due_task(self, **draft):
        task = ErrandDraft(**{"kind": "grocery", "goal": "Get milk", "details": DETAILS["grocery"]} | draft)
        return self.make.row(
            "reminders",
            person_id=self.her,
            text="milk",
            pending_since=clock.now(),
            created_by="person",
            task=task.model_dump(mode="json"),
        )

    # ---- errands at each stage
    def contact(self, **columns):
        return self.make.contact(self.her, **{"used_at": clock.now()} | columns)

    def errand(self, kind="grocery", confirmed=True, contact=True, **columns):
        defaults = {"kind": kind, "goal": f"a {kind} errand", "details": DETAILS.get(kind, {})}
        if contact and "contact_id" not in columns:
            defaults["contact_id"] = self.contact()
        if confirmed:
            defaults["confirmed_at"] = clock.now()
        return self.make.errand(self.her, **defaults | columns)

    def contact_of(self, errand):
        return self.one("select contact_id from errands where id = %s", errand)

    def offer(self, errand, kind="order", amount=48000, **columns):
        ids = {"person_id": self.her, "errand_id": errand, "contact_id": self.contact_of(errand)}
        columns = {"what": "2 litres of milk", "amount_paise": amount} | columns
        return self.make.row("offers", **ids, kind=kind, **columns)

    def yes(self, errand, offer, hours_ago=1.0, shared=("person_name", "address")):
        return self.make.row(
            "consents",
            offer_id=offer,
            errand_id=errand,
            contact_id=self.contact_of(errand),
            conversation_id=self.answered("ask_elder", errand, offer_id=offer),
            shared_fields=list(shared),
            created_at=clock.now() - timedelta(hours=hours_ago),
            evidence={},
            scores={},
        )

    def approved(self, hours_ago=1.0, amount=48000, **errand):
        """An errand whose newest offer she said yes to. Returns errand, offer, consent."""
        errand = self.errand(**errand)
        offer = self.offer(errand, amount=amount)
        return errand, offer, self.yes(errand, offer, hours_ago)

    def committed(self, status="placing", call=None, **errand):
        """An approved errand with a commitment and, if given, the columns of its call."""
        errand, offer, consent = self.approved(**errand)
        ids = {"errand_id": errand, "contact_id": self.contact_of(errand)}
        commitment = self.make.row("commitments", **ids, offer_id=offer, consent_id=consent, status=status)
        if call:
            self.call("commit", errand, commitment_id=commitment, **call)
        return errand, offer, commitment

    def call(self, purpose, errand=None, minutes_ago=30, **columns):
        """Queued unless it has a state."""
        columns = {"created_at": clock.now() - timedelta(minutes=minutes_ago)} | columns
        columns.setdefault("other_number", self.family_phone if purpose == "tell_family" else self.phone)
        if errand:
            columns["errand_id"] = errand
            if purpose in ("ask_service", "commit"):
                columns["contact_id"] = contact = self.contact_of(errand)
                columns["other_number"] = self.one("select phone from contacts where id = %s", contact)
            columns["try"] = self.one(
                "select coalesce(max(try), 0) + 1 from conversations where errand_id = %s and purpose = %s",
                errand,
                purpose,
            )
        return self.make.conversation(self.her, purpose, **columns)

    def missed(self, purpose, errand=None, times=1, **columns):
        return [
            self.call(purpose, errand, state="ended", result="no_answer", **columns) for _ in range(times)
        ]

    def answered(self, purpose, errand=None, reading=None, **columns):
        reading = {"safety": {"fraud": "no"}, "identity_confirmed": True} | (reading or {})
        defaults = {"state": "ended", "result": "connected", "read_at": clock.now(), "reading": reading}
        return self.call(purpose, errand, **defaults | columns)

    def told(self, call, told=True, **about):
        return self.make.row("topics", conversation_id=call, person_id=self.her, told=told, **about)

    # ---- the agent's side
    def state(self, wake=None):
        return state.load_state(self.tx, wake or self.wake)

    def offers(self, wake=None):
        return {offer.name: offer for offer in registry.allowed_tools(self.state(wake))}

    def refusal(self, tool, wake=None, **arguments):
        return registry.refusal(self.state(wake), tool, arguments)

    def snapshot(self):
        """Everything in the database except what the loop writes about itself."""
        tables = self.tx.execute(
            "select tablename as t from pg_tables where schemaname = 'public'"
            " and tablename not in ('decisions', 'usage') order by 1"
        ).fetchall()
        return {t["t"]: self.tx.execute(f"select * from {t['t']} order by 1").fetchall() for t in tables}
