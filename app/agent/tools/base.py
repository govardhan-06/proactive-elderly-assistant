"""What every tool is made of."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, NamedTuple

from app import clock
from app.contracts import Purpose, Usage, Verdict
from app.db import Tx
from app.guard import worst_cost_paise
from app.state import State


class Choice(NamedTuple):
    """One allowed set of arguments, and the things ("errand:5", "item:3") it moves forward."""

    arguments: dict[str, Any]
    helps: tuple[str, ...] = ()


class Wait(NamedTuple):
    """The tool is right for this thing, but not now. until None: something of ours will wake the agent."""

    thing: str
    until: datetime | None


@dataclass
class Rule:
    choices: list[Choice] = field(default_factory=list)
    waits: list[Wait] = field(default_factory=list)

    def ring(self, verdict: Verdict, arguments: dict[str, Any], *helps: str) -> None:
        """Offer a call if it may be made now, wait if it may be made later."""
        if verdict.status == "yes":
            self.choices.append(Choice(arguments, helps))
        elif verdict.status == "not_now":
            self.waits += [Wait(thing, verdict.until) for thing in helps]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    risk: Literal["free", "shares", "commits"]
    rule: Callable[[State], Rule]
    run: Callable[[Tx, State, dict[str, Any], Any], None]
    # Arguments that are not a choice of ids, as JSON Schemas; "optional": True may be left out.
    extras: Callable[[State], dict[str, dict[str, Any]]] = lambda state: {}
    check: Callable[[State, dict[str, Any]], str | None] = lambda state, arguments: None
    # Slow outside work (a model, a search), done before the lock. Its result is passed to run.
    prepare: Callable[[State, dict[str, Any]], Any] = lambda state, arguments: None
    progress: bool = True  # False: using it does not move anything forward


def number_of(thing: str) -> int:
    return int(thing.split(":")[1])


def queue_call(tx: Tx, state: State, purpose: Purpose, number: str, **columns: Any) -> int:
    """Only writes the row; delivery places the call. A cancelled row keeps its try number."""
    about = "item_id" if "item_id" in columns else "errand_id"
    last = tx.execute(
        f"select max(try) as n from conversations where {about} = %s and purpose = %s",
        [columns.get(about), purpose],
    ).fetchone()["n"]
    columns |= {
        "person_id": state.person_id,
        "purpose": purpose,
        "other_number": number,
        "state": "queued",
        "cost_paise": worst_cost_paise(purpose),
        "created_at": clock.now(),
        "try": (last or 0) + 1,
    }
    query = f"insert into conversations ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})"
    return tx.execute(query + " returning id", list(columns.values())).fetchone()["id"]


def her_number(tx: Tx, state: State) -> str:
    return tx.execute("select phone from people where id = %s", [state.person_id]).fetchone()["phone"]


def close_item(tx: Tx, item_id: int, status: Literal["handled", "dropped"] = "handled") -> None:
    tx.execute("update items set status = %s where id = %s", [status, item_id])


def record_usage(tx: Tx, person_id: int, usage: Usage, errand_id: int | None = None) -> int:
    columns = {"person_id": person_id, "errand_id": errand_id, **usage.model_dump()}
    query = f"insert into usage ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})"
    return tx.execute(query + " returning id", list(columns.values())).fetchone()["id"]
