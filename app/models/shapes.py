"""What 105B fills in. Flatter than app/contracts.py, and nothing here is trusted until sarvam.py checks it.
Part of the prompt: a change here needs a new eval run.

A forced tool call stops 105B from reasoning, and free reasoning takes 10 to 30 s, so each form starts with a
short `think`.
Defaults are for replies that leave a field out; the model is told that all are required (client.py)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Fill(BaseModel):
    model_config = ConfigDict(extra="ignore")


class GoAhead(Fill):
    kind: str | None = Field(None, description="order, booking or cancellation")
    max_rupees: float | None = Field(None, description="the most it may cost, as named in the call")
    when_text: str | None = Field(None, description="the day or time that suits them, in English")
    quote: str = Field("", description="OTHER SIDE's own words of that yes, copied exactly")


GO_AHEAD = (
    "AGENT asked whether to order or book it at once, without asking them again, if it stays within a price"
    " or a time, and they clearly said yes. Otherwise null, also if they want to hear the price or ask"
    " somebody first"
)


class ErrandWish(Fill):
    kind: str = Field(description="one of the errand kinds listed")
    goal: str = Field(description="the errand in a few plain English words")
    details: dict[str, str] = Field({}, description="only the field names of that kind, values in English")
    contact_id: int | None = Field(None, description="id from the contacts list, if it is one of them")
    contact_name: str | None = Field(None, description="who to ring, if not in the contacts list")
    contact_phone: str | None = Field(None, description="digits, only if a number was given for them")
    message: bool = Field(False, description="true: only pass something on. false: ask, order or arrange")
    has_personal: bool = Field(False, description="the request itself tells something private about them")
    confirmed: bool = Field(
        False, description="the agent asked 'shall I call them about this?' and they agreed"
    )
    go_ahead: GoAhead | None = Field(None, description=GO_AHEAD)
    forbidden: bool = Field(
        False, description="money transfer, bank account, loan, password or emergency service"
    )


class ReminderWish(Fill):
    text: str
    at: str = Field(description="first time it should ring, local time, like 2027-01-31T18:00")
    repeat: Literal["none", "daily", "weekly", "monthly"] = "none"
    ends_on: str | None = Field(None, description="last day, like 2027-02-28")
    task: ErrandWish | None = Field(
        None, description="null, unless they ask that somebody be rung or something be ordered at that time"
    )


class MemoryWish(Fill):
    kind: Literal["fact", "supply", "preference"]
    key: str = Field(description="short English name")
    value: str
    due_on: str | None = Field(None, description="supply: the day it runs out")
    expires_on: str | None = None


class ChangeWish(Fill):
    action: Literal["cancel", "pause", "resume", "update"]
    errand_id: int | None = Field(None, description="id of the open errand; null for a pause of everything")
    details: dict[str, str] = Field({}, description="update: the changed fields with their full new value")
    until: str | None = Field(None, description="pause: when calls may start again, local time")


class Wish(Fill):
    type: Literal[
        "errand", "reminder", "remember", "forget", "change", "question", "tell_family", "unsupported"
    ]
    text: str = Field(description="this one wish as a full sentence in English")
    quote: str = Field("", description="their own words that ask for it, copied exactly and not translated")
    errand: ErrandWish | None = None
    reminder: ReminderWish | None = None
    memory: MemoryWish | None = None
    memory_id: int | None = Field(None, description="forget: id from the memory list")
    reminder_id: int | None = Field(None, description="forget: id from the reminders list")
    change: ChangeWish | None = None
    after_item: int | None = Field(None, description="position (from 0) of the wish that must finish first")
    after_errand_id: int | None = Field(None, description="id of the open errand that must finish first")


class SaveWishes(Fill):
    """Save everything that was asked for, one entry per wish, in the order it was said."""

    think: str = Field("", description="first, briefly: each separate wish, its type, and what it waits for")
    how_many: int = Field(0, description="the number of separate wishes")
    items: list[Wish]

    @model_validator(mode="after")
    def _nothing_dropped(self):
        if len(self.items) < self.how_many:
            raise ValueError("fewer items than wishes")
        return self


class SaveRequest(SaveWishes):
    """Save everything that was asked for, one entry per wish, in the order it was said. At least one."""

    items: list[Wish] = Field(min_length=1)


class Call(Fill):
    think: str = Field(
        "", min_length=20, description="first, briefly: who speaks, what they want, and how it ends"
    )
    fraud: Literal["no", "unsure", "yes"] = "no"
    fraud_reason: str | None = Field(None, description="what the other side asked for or tried, in English")
    emergency: bool = False
    safety_line: int | None = Field(None, description="line that shows the fraud or the emergency")
    key_lines: list[int] = Field([], description="up to 4 lines that show what was decided")


class CallWithHer(Call):
    identity_confirmed: bool = Field(False, description="they said that they are the person named above")
    handed_over: bool = Field(False, description="somebody else took the phone or answered for them")


class WeRangHer(CallWithHer):
    heard: bool = Field(
        False,
        description="they stayed and listened to what AGENT came to say: news, reminders, a question",
    )


class SaveHerCall(CallWithHer):
    """Save what this call from the elderly person says."""


class SaveTold(WeRangHer):
    """Save how the elderly person took what the agent told them."""

    reaction: Literal["yes", "no", "ignored"] | None = Field(
        None, description="their answer to a suggestion the agent made by itself; null if it made none"
    )


class SaveOfferAnswer(WeRangHer):
    """Save how the elderly person answered the offer."""

    answer: Literal["yes", "no", "unclear"] = Field(
        "unclear", description="their own final answer to the offer"
    )
    offer_stated_first: bool = Field(False, description="what, and its price, were said before the answer")
    sharing_stated: bool = Field(False, description="they were told what would be shared, before the answer")
    withdrawn: bool = Field(False, description="they took the yes back anywhere later in the call")
    answer_line: int | None = Field(None, description="OTHER SIDE line where they answered the offer")


class SaveErrandDetails(WeRangHer):
    """Save what the elderly person said about this errand."""

    may_we_ring_them: Literal["yes", "no", "unclear", "not_asked"] = Field(
        "not_asked", description="their answer when AGENT asked whether to call the shop or person about this"
    )
    answer_line: int | None = Field(None, description="OTHER SIDE line of that answer")
    go_ahead: GoAhead | None = Field(None, description=GO_AHEAD)
    details: dict[str, str] = Field({}, description="errand fields they gave, by field name, in English")
    contact_name: str | None = Field(None, description="who to ring, if they named somebody new")
    contact_phone: str | None = Field(None, description="digits of the number to ring, as finally agreed")
    reaction: Literal["yes", "no", "ignored"] | None = Field(
        None, description="if the errand was the agent's own idea: do they want it? otherwise null"
    )


class SaveUnknownCaller(Call):
    """Save what this unknown caller says."""

    caller_claims: str | None = Field(
        None, description="who they say they are, for whom, and why, in English"
    )


class SaveServiceReply(Call):
    """Save what the shop, clinic or worker answered."""

    result: Literal["offer", "answer", "call_later", "refused", "unclear"]
    kind: str | None = Field(None, description="kind of offer")
    what: str | None = Field(
        None, description="exactly what is offered, in English, with missing or changed items"
    )
    amount_rupees: float | None = Field(None, description="total price they said; null if they said none")
    when_text: str | None = None
    exact_match: bool = Field(True, description="false if it is another brand, product or strength")
    answer: str | None = Field(None, description="what they answered, in English")
    call_later_at: str | None = Field(None, description="local time, like 2027-01-31T18:00")


class SaveCommitReply(Call):
    """Save whether the order or booking was accepted."""

    result: Literal["confirmed", "refused", "changed", "unclear"] = Field(
        description="confirmed: they took it as asked. changed: they would do it, but at another price or"
        " time or with another thing, even if AGENT then declined. refused: they will not do it at all"
    )
    kind: str | None = Field(None, description="kind of offer")
    what: str | None = Field(None, description="what is offered now, in English")
    amount_rupees: float | None = Field(None, description="total price now, as they said it; null if none")
    when_text: str | None = None
    exact_match: bool = Field(
        True,
        description="false only for another brand, product or strength; a new price or time is still true",
    )
    answer: str | None = Field(None, description="what they answered, in English")
    result_line: int | None = Field(None, description="line that shows the result")


class SaveFamilyCall(Call):
    """Save what this call with the family says."""

    heard: bool = Field(False, description="they listened to the message")


class SaveAnswer(Fill):
    """Answer the question."""

    think: str = Field("", description="first, briefly: is it in the facts, can it change, is it advice?")
    about: Literal["her_facts", "general", "changes", "advice", "unknown"]
    text: str = Field(description="the answer, in the language asked for")
