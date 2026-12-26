"""Shapes shared by every module. Changed only by the owner of the foundation ticket."""
from datetime import date, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class Shape(BaseModel):
    model_config = ConfigDict(extra="forbid")


Purpose = Literal["inbound", "ask_service", "commit", "ask_elder", "tell_elder", "tell_family"]
Result = Literal["connected", "no_answer", "busy", "failed"]
OfferKind = Literal["order", "booking", "cancellation", "message"]


# ---- may we contact this number now? (app/guard.py) -----------------------------
class Verdict(Shape):
    status: Literal["yes", "not_now", "never"]
    reason: str = ""
    until: datetime | None = None          # not_now: when to try again; None = when that number is free


# ---- errand types: errand_types/<kind>.toml ------------------------------------
class FieldSpec(Shape):
    name: str
    ask: str
    required: bool = True


class ErrandType(Shape):
    kind: str                              # the file name
    use_when: str
    fields: list[FieldSpec]
    find_out: list[str]                    # what to learn from the service
    share_before_yes: list[str]            # field names only
    share_after_yes: list[str] = []        # field names, or "person_name" / "address"
    commits: list[OfferKind]
    exact_match: bool = False              # True: a substitute is a refusal
    guidance: list[str]                    # short rules for the agent and the voice agents


# ---- channel -------------------------------------------------------------------
class Turn(Shape):
    role: Literal["agent", "user"]
    original: str | None = None
    english: str | None = None


VOICE_VARIABLES = ("ref", "purpose", "speaking_to", "brief", "must_find_out", "may_share", "rules", "known_facts")


class Outgoing(Shape):
    ref: str                               # conversations.ref
    agent: Literal["elder", "connector"]
    to_number: str
    language: str
    variables: dict[str, str]              # exactly the names in VOICE_VARIABLES
    webhook_token: str


class ConversationResult(Shape):
    ref: str | None = None                 # None on inbound
    provider_id: str | None = None
    interaction_id: str | None = None
    inbound: bool = False
    other_number: str
    result: Result
    turns: list[Turn] = []
    output_variables: dict[str, Any] = {}
    duration_s: float = 0
    started_at: datetime | None = None
    ended_at: datetime | None = None


class Channel(Protocol):
    def start(self, out: Outgoing) -> str: ...  # provider id; raises SendUncertain or SendRefused
    def lookup(self, ref: str, since: datetime) -> ConversationResult | None: ...
    def recent_inbound(self, since: datetime) -> list[ConversationResult]: ...


class SendUncertain(Exception):
    """The provider may have placed it. Never send again; look it up."""


class SendRefused(Exception):
    """The provider definitely did not place it."""


# ---- what people ask for -------------------------------------------------------
class Usage(Shape):
    what: Literal["understand", "read", "judge", "decide", "answer", "translate"]
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int
    cost_paise: float = 0


class Evidence(Shape):                     # one redacted line
    original: str
    english: str


class YesUpTo(Shape):                      # "if it is up to Rs 500, just order it": her clear yes, given before anyone was rung
    kind: OfferKind                        # one of the errand type's `commits`, never message
    amount_paise: int | None = Field(None, ge=0)  # the most it may cost; an order always has one
    when_text: str | None = Field(None, max_length=200)  # by when, or which times suit her
    evidence: Evidence                     # the line where she agreed
    scores: dict[str, float] = {}


class ErrandDraft(Shape):
    kind: str
    goal: str = Field(max_length=300)
    details: dict[str, str] = {}
    contact_id: int | None = None          # a known contact
    contact_name: str | None = None        # or a new one
    contact_phone: str | None = None       # only when two extractions agree and it was read back
    message: bool = False                  # pass something on, rather than ask
    has_personal: bool = False             # needs her yes before anyone hears it
    confirmed: bool = False                # she said yes to "Shall I call X and ask ...?"
    yes_up_to: YesUpTo | None = None       # only from a call with her; set only when both models agree
    allowed: bool = True                   # False: money transfer, bank account, emergency service


class ReminderDraft(Shape):
    text: str = Field(max_length=300)
    at: datetime
    repeat: Literal["none", "daily", "weekly", "monthly"] = "none"
    ends_on: date | None = None
    task: ErrandDraft | None = None


class MemoryDraft(Shape):
    kind: Literal["fact", "supply", "preference"]
    key: str = Field(max_length=80)
    value: str = Field(max_length=300)
    data: dict[str, str] = {}
    due_on: date | None = None
    expires_on: date | None = None


class Change(Shape):
    errand_id: int | None = None           # None: unclear which, or everything (pause / resume)
    action: Literal["cancel", "pause", "resume", "update"]
    details: dict[str, str] = {}


class Item(Shape):
    type: Literal["errand", "reminder", "remember", "forget", "change", "question", "tell_family", "unsupported"]
    text: str = Field(max_length=300)      # plain English
    errand: ErrandDraft | None = None
    reminder: ReminderDraft | None = None
    memory: MemoryDraft | None = None
    memory_id: int | None = None           # forget
    reminder_id: int | None = None         # forget
    change: Change | None = None
    after_item: int | None = None          # index of an earlier item in the same list
    after_errand_id: int | None = None     # or an errand already open
    evidence: Evidence | None = None


class Answer(Shape):
    text: str
    basis: Literal["facts", "general", "none"]  # none: not known, or advice we never give
    offer_to_ask: bool = False             # it changes (hours, prices): offer to ring and ask


class Found(Shape):                        # always new and untrusted
    name: str
    phone: str | None = None
    text: str
    source_url: str


class Finder(Protocol):                    # raises FinderUnavailable when there is no provider
    def find(self, query: str, area: str | None) -> list[Found]: ...


class FinderUnavailable(Exception):
    pass


# ---- what a finished conversation says -----------------------------------------
class Safety(Shape):
    fraud: Literal["no", "unsure", "yes"]
    fraud_reason: str | None = None
    emergency: bool = False
    evidence: Evidence | None = None


class OfferSeen(Shape):
    kind: OfferKind
    what: str = Field(max_length=300)
    amount_paise: int | None = Field(None, ge=0)  # an order without one is stored as unclear, not as an offer
    when_text: str | None = None
    exact_match: bool = True
    is_limit: bool = False                 # ReadInput only: amount_paise is the most she agreed to, not a price


class ServiceReply(Shape):                 # ask_service
    result: Literal["offer", "answer", "call_later", "refused", "unclear"]
    offer: OfferSeen | None = None
    answer: str | None = None
    call_later_at: datetime | None = None


class ConsentRead(Shape):                  # ask_elder about an offer; "yes" and every bool True = consent
    answer: Literal["yes", "no", "unclear"]
    offer_stated_first: bool
    sharing_stated: bool
    not_withdrawn: bool
    evidence: Evidence | None = None
    scores: dict[str, float] = {}


class CommitReply(Shape):                  # commit
    result: Literal["confirmed", "refused", "changed", "unclear"]
    new_offer: OfferSeen | None = None
    answer: str | None = None
    amount_paise: int | None = Field(None, ge=0)  # confirmed: the real total they said
    when_text: str | None = None           # confirmed: the day or time they said
    evidence: Evidence | None = None


class Reading(Shape):
    safety: Safety
    identity_confirmed: bool = False       # she said who she is before anything was disclosed
    handed_over: bool = False
    heard: bool = False                    # every call we place to her or her family: what we had to tell was listened to
    reaction: Literal["yes", "no", "ignored"] | None = None  # to something we raised ourselves
    details_confirmed: bool = False        # ask_elder about details
    details: dict[str, str] = {}
    yes_up_to: YesUpTo | None = None       # ask_elder about details: she also agreed to go ahead within a limit
    contact_phone: str | None = None
    service: ServiceReply | None = None
    consent: ConsentRead | None = None
    commit: CommitReply | None = None
    items: list[Item] = Field([], max_length=6)
    caller_claims: str | None = None       # unknown caller: who they say they are, for whom
    key_lines: list[Evidence] = []
    usage: list[Usage] = []


# ---- the agent -----------------------------------------------------------------
class ErrandView(Shape):
    id: int
    kind: str
    started_by: Literal["person", "agent", "family"]
    goal: str
    details: dict[str, str] = {}
    missing: list[str] = []
    contact_id: int | None = None
    contact_name: str | None = None
    contact_is_new: bool = False
    confirmed: bool = False
    yes_first: bool = False
    has_personal: bool = False
    after_errand_id: int | None = None
    schedules_left: int = 3
    searched: bool = False
    offer_id: int | None = None
    offer_kind: OfferKind | None = None
    offer_text: str | None = None
    offer_amount_paise: int | None = None
    offer_when: str | None = None
    offer_is_limit: bool = False           # offer_amount_paise is the most she agreed to; no price is known yet
    consent: bool = False
    commitment: str | None = None
    tries: dict[str, int] = {}             # by purpose
    last_result: str | None = None
    outcome: str | None = None
    told: bool = False
    pending: bool = False                  # a conversation or wake-up is already coming
    guidance: list[str] = []


class AgentState(Shape):
    now: datetime                          # in the person's timezone
    person_id: int
    person_name: str
    calls_allowed_from: datetime | None = None  # None: now. Otherwise no call tool is offered
    wake_reason: Literal["request", "conversation_ended", "scheduled", "reminder_due", "daily_review", "deferred"]
    wake_note: str | None = None
    woken_errand_id: int | None = None
    due_reminder_id: int | None = None     # only reminders that carry a task
    items: list[tuple[int, Item]] = []     # open items with their ids
    waiting_items: list[int] = []          # of those, waiting for another errand to close
    errands: list[ErrandView] = []
    memory: list[dict[str, Any]] = []
    reminders: list[dict[str, Any]] = []
    schedules: list[dict[str, Any]] = []   # its own pending wake-ups
    contacts: list[dict[str, Any]] = []
    history: list[str] = []
    recent_unprompted: list[str] = []      # what it raised by itself, and yes / no / ignored
    steps: list[str] = []                  # this wake: what was done or refused, and why


class ToolOffer(Shape):                    # only what is allowed right now, with real ids as enums
    name: str
    description: str
    parameters: dict[str, Any]             # JSON Schema
    risk: Literal["free", "shares", "commits"]


class Decision(Shape):
    tool: str
    arguments: dict[str, Any]
    usage: Usage


class ReadInput(Shape):
    purpose: Purpose
    now: datetime
    language: str
    person_name: str | None = None         # None: unknown caller
    turns: list[Turn]
    output_variables: dict[str, Any] = {}
    errand: ErrandView | None = None
    errand_type: ErrandType | None = None
    offer: OfferSeen | None = None
    contact_name: str | None = None
    share_fields: list[str] = []
    contacts: list[dict[str, Any]] = []
    errands: list[ErrandView] = []
    memory: list[dict[str, Any]] = []
    reminders: list[dict[str, Any]] = []


class Models(Protocol):                    # every method raises ModelUnavailable after its own retries
    def understand(self, text: str, state: AgentState) -> tuple[list[Item], list[Usage]]: ...
    def read(self, inp: ReadInput) -> Reading: ...
    def decide(self, state: AgentState, offers: list[ToolOffer]) -> Decision: ...
    def answer(self, question: str, facts: list[str], language: str) -> tuple[Answer, Usage]: ...


class ModelUnavailable(Exception):
    pass
