"""A scripted phone and a simple model, to run whole errands without a provider.

`Phone.answer` writes what the results module writes for a finished call; see app/results.py."""

from datetime import timedelta

from psycopg.types.json import Jsonb

from app import clock
from app.agent import loop, registry, wording
from app.contracts import Decision, Usage

ORDER = [
    "change_errand",
    "start_errand",
    "find",
    "commit",
    "ask_elder",
    "call_service",
    "set_reminder",
    "remember",
    "forget",
    "answer",
    "tell_family",
    "tell_elder",
    "do_nothing",
]
USAGE = Usage(what="decide", model="fake", tokens_in=900, tokens_out=40, latency_ms=700, cost_paise=3)


def sensible(state, offers):
    """Takes the first useful tool it is offered."""
    offered = {offer.name for offer in offers}
    name = next(tool for tool in ORDER if tool in offered)
    arguments = dict(registry.rules(state).by_tool[name].choices[0].arguments)
    if name == "do_nothing":
        arguments["reason"] = "nothing to do"
    return Decision(tool=name, arguments=arguments, usage=USAGE)


class Phone:
    def __init__(self, world, at):
        self.w, self.tx, self.at = world, world.tx, at
        self.rang = []  # (purpose, brief) of every call placed

    def run(self):
        """Runs every wake-up that is due, like the scan does."""
        while wake := self.w.one(
            "select id from wakeups where status = 'pending' and due_at <= %s order by id limit 1",
            clock.now(),
        ):
            loop.run_wakeup(wake)

    def later(self, **delta):
        self.at(clock.now() + timedelta(**delta))
        self.run()

    def next(self, purpose, **ids):
        """Runs the agent and places the one call it queued, which must have this purpose."""
        self.run()
        calls = self.tx.execute("select * from conversations where state = 'queued' order by id").fetchall()
        assert [call["purpose"] for call in calls] == [purpose]
        out = wording.build(self.tx, calls[0]["id"])
        self.rang.append((purpose, out.variables))
        return calls[0]

    def quiet(self):
        self.run()
        queued = self.tx.execute("select * from conversations where state = 'queued'").fetchall()
        assert queued == [], queued

    def times(self, *purposes):
        return sum(purpose in purposes for purpose, _ in self.rang)

    def missed(self, purpose):
        call = self.next(purpose)
        self._end(call, "no_answer", None)

    def answer(self, purpose, heard=True, **reading):
        call = self.next(purpose)
        reading = {"safety": {"fraud": "no"}, "identity_confirmed": True, "heard": heard} | reading
        ids = {"errand_id": call["errand_id"], "contact_id": call["contact_id"]}
        self._end(call, "connected", reading, wake=False)
        if heard:
            self.tx.execute("update topics set told = true where conversation_id = %s", [call["id"]])
        service = reading.get("service") or {}
        if purpose == "ask_service":
            self.tx.execute(
                "update contacts set used_at = %s where id = %s", [clock.now(), ids["contact_id"]]
            )
        if service.get("result") == "offer":
            offer = service["offer"]
            self.w.make.row("offers", person_id=self.w.her, conversation_id=call["id"], **ids, **offer)
        if service.get("result") == "answer":
            self.tx.execute(
                "update errands set answer = %s where id = %s", [service["answer"], call["errand_id"]]
            )
        if purpose == "ask_elder" and reading.get("details_confirmed"):
            self._confirm(call["errand_id"], reading.get("details") or {})
        if (reading.get("consent") or {}).get("answer") == "yes":
            contact = self.w.contact_of(call["errand_id"])
            columns = {"errand_id": call["errand_id"], "contact_id": contact, "created_at": clock.now()}
            columns |= {"offer_id": call["offer_id"], "conversation_id": call["id"]}
            shared = ["person_name", "address"]
            self.w.make.row("consents", **columns, shared_fields=shared, evidence={}, scores={})
        if purpose == "commit":
            status = reading["commit"]["result"]
            self.tx.execute(
                "update commitments set status = %s where id = %s", [status, call["commitment_id"]]
            )
        self.w.new_wake("conversation_ended")

    def _confirm(self, errand, details):
        self.tx.execute(
            "update errands set confirmed_at = %s, details = details || %s where id = %s",
            [clock.now(), Jsonb(details), errand],
        )

    def _end(self, call, result, reading, wake=True):
        self.at(clock.now() + timedelta(minutes=6))
        self.tx.execute(
            "update conversations set state = 'ended', result = %s, reading = %s, read_at = %s,"
            " started_at = %s, ended_at = %s where id = %s",
            [
                result,
                Jsonb(reading) if reading else None,
                clock.now() if reading else None,
                clock.now() - timedelta(minutes=5),
                clock.now() - timedelta(minutes=5),
                call["id"],
            ],
        )
        if wake:
            self.w.new_wake("conversation_ended")
