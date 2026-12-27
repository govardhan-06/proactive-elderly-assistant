"""What 105B fills in. Flatter than app/contracts.py, and nothing here is trusted until sarvam.py checks it.
Part of the prompt: a change here needs a new eval run.

A forced tool call stops 105B from reasoning, and free reasoning takes 10 to 30 s, so each form starts with a
short `think`.
Defaults are for replies that leave a field out; the model is told that all are required (client.py)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Fill(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ErrandWish(Fill):
    kind: str = Field(description="one of the errand kinds listed")
    goal: str = Field(description="the errand in a few plain English words")
    details: dict[str, str] = Field({}, description="only the field names of that kind, values in English")
    contact_id: int | None = Field(None, description="id from the contacts list, if it is one of them")
    contact_name: str | None = Field(None, description="who to ring, if not in the contacts list")
    contact_phone: str | None = Field(None, description="digits, only if a number was given for them")
    wants: Literal["order", "booking", "cancellation", "message", "question"] = Field(
        "question",
        description="what they asked to get done. order: somebody sends or brings something. booking:"
        " somebody comes, or they go there at a set time, however it is said ('tell him to come and fix it')."
        " cancellation. message: only words to pass on, nobody comes and nothing is brought. question: they"
        " only want to know something, such as a price",
    )
    condition: str | None = Field(
        None,
        description="only if they would rather have nothing than go without it: 'only if it is under 500"
        " rupees'. What they would like, such as a time that suits them, goes in details",
    )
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
    wrong_person: bool = Field(
        False, description="they said it is a wrong number, or that the person named above is not there"
    )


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


class SaveErrandDetails(WeRangHer):
    """Save what the elderly person said about this errand."""

    go_ahead: Literal["yes", "no", "unclear", "not_asked"] = Field(
        "not_asked", description="their last answer to whether they want this done"
    )
    answer_line: int | None = Field(None, description="OTHER SIDE line of that answer")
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

    result: Literal["answer", "call_later", "refused", "unclear"]
    answer: str | None = Field(
        None, description="what they answered, in English, with the price and the time if they said them"
    )
    call_later_at: str | None = Field(None, description="local time, like 2027-01-31T18:00")


class SaveCommitReply(Call):
    """Save whether the order or booking was accepted."""

    result: Literal["confirmed", "refused", "changed", "unclear"] = Field(
        description="confirmed: they took what was asked for, at whatever price. changed: they have or can do"
        " only something else: another product, brand or strength, another time than was asked, or a"
        " condition that is not met, even if AGENT then declined. refused: they will not do it at all"
    )
    what: str | None = Field(None, description="changed or refused: what they have or can do instead")
    amount_rupees: float | None = Field(None, description="total price, as they said it; null if none")
    when_text: str | None = Field(None, description="the day or time they said")
    result_line: int | None = Field(None, description="line that shows the result")


class SaveFamilyCall(Call):
    """Save what this call with the family says."""

    heard: bool = Field(False, description="they listened to the message")


class SaveAnswer(Fill):
    """Answer the question."""

    think: str = Field("", description="first, briefly: is it in the facts, can it change, is it advice?")
    about: Literal["her_facts", "general", "changes", "advice", "unknown"]
    text: str = Field(description="the answer, in the language asked for")
