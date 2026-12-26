"""Stand-ins for the phone provider, the models and the search. They return what a test scripted and
record what they were given. An exception in a script is raised."""

from datetime import datetime
from typing import Any

from app.contracts import (
    AgentState,
    Answer,
    ConversationResult,
    Decision,
    FinderUnavailable,
    Found,
    Item,
    Outgoing,
    Reading,
    ReadInput,
    ToolOffer,
    Usage,
)


def _play(result: Any, *args: Any) -> Any:
    if isinstance(result, Exception):
        raise result
    return result(*args) if callable(result) else result


class FakeChannel:
    """Accepts every call. `starts` scripts the next answers to start(): provider ids or exceptions."""

    def __init__(self) -> None:
        self.sent: list[Outgoing] = []
        self.looked_up: list[str] = []
        self.starts: list[str | Exception] = []
        self.results: dict[str, ConversationResult] = {}  # by ref, for lookup()
        self.inbound: list[ConversationResult] = []

    def start(self, out: Outgoing) -> str:
        self.sent.append(out)
        return _play(self.starts.pop(0)) if self.starts else f"fake-{out.ref}"

    def lookup(self, ref: str, since: datetime) -> ConversationResult | None:
        self.looked_up.append(ref)
        return self.results.get(ref)

    def recent_inbound(self, since: datetime) -> list[ConversationResult]:
        return self.inbound


class FakeModels:
    """Script answers in order, for example models.script("decide", decision, ModelUnavailable(), function).
    A function is called with the method's own arguments. `calls` holds (method, arguments)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self._scripts: dict[str, list] = {}

    def script(self, method: str, *results: Any) -> None:
        self._scripts.setdefault(method, []).extend(results)

    def _next(self, method: str, *args: Any) -> Any:
        self.calls.append((method, args))
        if not self._scripts.get(method):
            raise AssertionError(f"FakeModels has nothing scripted for {method}")
        return _play(self._scripts[method].pop(0), *args)

    def understand(self, text: str, state: AgentState) -> tuple[list[Item], list[Usage]]:
        return self._next("understand", text, state)

    def read(self, inp: ReadInput) -> Reading:
        return self._next("read", inp)

    def decide(self, state: AgentState, offers: list[ToolOffer]) -> Decision:
        return self._next("decide", state, offers)

    def answer(self, question: str, facts: list[str], language: str) -> tuple[Answer, Usage]:
        return self._next("answer", question, facts, language)


class FakeFinder:
    def __init__(self, *found: Found) -> None:
        self.found = list(found)
        self.searches: list[tuple[str, str | None]] = []

    def find(self, query: str, area: str | None) -> list[Found]:
        self.searches.append((query, area))
        return self.found


class NoFinder:
    def find(self, query: str, area: str | None) -> list[Found]:
        raise FinderUnavailable("no search provider is configured")


def get_finder():
    """Call as `fakes.get_finder()`, so tests can replace it."""
    return NoFinder()
