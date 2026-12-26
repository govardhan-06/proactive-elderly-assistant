"""The calls to Sarvam: 105B through tool calls, Prism for probabilities, Mayura for translation.

105B's response_format=json_schema loops on whitespace and is not shown the schema, so replies are tool calls.
"""

import json
import random
import time
from collections.abc import Callable
from typing import Any

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_sarvam import ChatSarvam
from langchain_sarvam.chat_models import ChatSarvamError
from pydantic import BaseModel, SecretStr, ValidationError
from sarvamai import SarvamAI
from sarvamai.core.api_error import ApiError

from app.contracts import ModelUnavailable, Usage

CHAT, JUDGE, TRANSLATE = "sarvam-105b", "sarvam-prism", "mayura:v1"
PAISE = {CHAT: (0.001, 0.0025), JUDGE: (0.0004, 0)}  # a token in, a token out; Rs 10 and Rs 25 a million
PAISE_PER_CHARACTER = 0.2
RETRY = {"max_retries": 2, "timeout_in_seconds": 120}  # by the SDK, for 5xx and short bursts
TEMPERATURES = (0.1, 0.5, 0.8)  # a try each: at times 105B only writes spaces, and a cool retry repeats it
PATIENCE = 90  # seconds to wait in all when over 60 requests a minute


class Sarvam:
    def __init__(self, key: SecretStr):
        self.chat = ChatSarvam(
            model=CHAT, temperature=0.1, max_tokens=2000, max_retries=2, timeout=120, api_key=key,
            reasoning_effort="none",
        )  # fmt: skip
        self.api = SarvamAI(api_subscription_key=key.get_secret_value())

    def fill[T: BaseModel](self, what: str, system: str, user: str, shape: type[T]) -> tuple[T, Usage]:
        """One reply in that shape."""

        def check(_: str, arguments: dict[str, Any]) -> T:
            return shape.model_validate(_parsed(arguments))

        return self._ask(what, system, user, [_form(shape)], check)

    def choose(self, system: str, user: str, tools: list[Any]) -> tuple[str, dict[str, Any], Usage]:
        """One of the tools, and its arguments."""
        (name, arguments), usage = self._ask("decide", system, user, tools, lambda *reply: reply, 400)
        return name, arguments, usage

    def _ask(
        self, what: str, system: str, user: str, tools: list[Any], check: Callable, max_tokens: int = 2000
    ) -> tuple[Any, Usage]:
        spent = None
        for temperature in TEMPERATURES:
            llm = self.chat.bind_tools(
                tools,
                tool_choice="required",
                parallel_tool_calls=False,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            started = time.monotonic()
            reply = _patiently("105B", llm.invoke, [SystemMessage(system), HumanMessage(user)])
            tokens = reply.usage_metadata or {}
            used = _usage(what, CHAT, started, tokens.get("input_tokens", 0), tokens.get("output_tokens", 0))
            spent = add_usage(spent, used)
            if reply.tool_calls:
                try:
                    return check(reply.tool_calls[0]["name"], reply.tool_calls[0]["args"]), spent
                except ValidationError:
                    continue
        raise ModelUnavailable("105B gave no usable reply")

    def judge(self, state: str, questions: dict[str, dict]) -> tuple[dict[str, float], Usage]:
        """The probability of a yes to each question."""
        started = time.monotonic()
        reply = _patiently(
            "Prism", self.api.decisions.create,
            model=JUDGE, state=state, questions=questions, request_options=RETRY,
        )  # fmt: skip
        if missing := questions.keys() - reply.answers.keys():
            raise ModelUnavailable(f"Prism did not answer {', '.join(sorted(missing))}")
        usage = _usage("judge", JUDGE, started, reply.usage.input_tokens, 0)
        return {name: reply.answers[name].noul for name in questions}, usage

    def translate(self, text: str) -> tuple[str, Usage]:
        """To English. Mayura takes at most 1,000 characters."""
        started, text = time.monotonic(), text[:1000]
        reply = _patiently(
            "Mayura", self.api.text.translate,
            input=text, source_language_code="auto", target_language_code="en-IN", model=TRANSLATE,
            request_options=RETRY,
        )  # fmt: skip
        usage = _usage("translate", TRANSLATE, started, 0, 0)
        return reply.translated_text, usage.model_copy(update={"cost_paise": len(text) * PAISE_PER_CHARACTER})


def _form(shape: type[BaseModel]) -> dict[str, Any]:
    """The shape as a tool. Every field is required, or 105B leaves out the ones that matter, such as ids."""

    def require(schema: Any) -> None:
        if isinstance(schema, dict):
            if isinstance(schema.get("properties"), dict):
                schema["required"] = list(schema["properties"])
            for part in schema.values():
                require(part)
        elif isinstance(schema, list):
            for part in schema:
                require(part)

    tool = convert_to_openai_tool(shape)
    parameters = tool["function"]["parameters"]
    fields = parameters["properties"]
    # right after thinking comes what this form is about; the fields it shares with other forms come last
    order = dict.fromkeys(["think", *shape.__annotations__, *reversed(fields)])
    parameters["properties"] = {name: fields[name] for name in order if name in fields}
    require(parameters)
    return tool


def _patiently(model: str, call: Callable, /, *args: Any, **kwargs: Any) -> Any:
    """Waits as long as the API asks when it is too busy for us; any other failure is ModelUnavailable."""
    give_up = time.monotonic() + PATIENCE
    while True:
        try:
            return call(*args, **kwargs)
        except (ChatSarvamError, ApiError, httpx.HTTPError) as error:
            cause = error if isinstance(error, ApiError) else error.__cause__
            wait = _wait_asked(cause) + random.random()
            if getattr(cause, "status_code", None) != 429 or time.monotonic() + wait > give_up:
                reason = getattr(cause, "status_code", None) or type(cause or error).__name__
                raise ModelUnavailable(f"{model}: {reason}") from error
            time.sleep(wait)


def _wait_asked(error: Any) -> float:
    headers = {name.lower(): value for name, value in (getattr(error, "headers", None) or {}).items()}
    try:
        return float(headers["retry-after"])
    except (KeyError, ValueError):
        return 3


def _usage(what: str, model: str, started: float, tokens_in: int, tokens_out: int) -> Usage:
    paise_in, paise_out = PAISE.get(model, (0, 0))
    return Usage(
        what=what, model=model, tokens_in=tokens_in, tokens_out=tokens_out,
        latency_ms=round((time.monotonic() - started) * 1000),
        cost_paise=tokens_in * paise_in + tokens_out * paise_out,
    )  # fmt: skip


def add_usage(first: Usage | None, second: Usage) -> Usage:
    if first is None:
        return second
    names = ("tokens_in", "tokens_out", "latency_ms", "cost_paise")
    return first.model_copy(update={name: getattr(first, name) + getattr(second, name) for name in names})


def _parsed(arguments: dict[str, Any]) -> dict[str, Any]:
    """105B sometimes sends a nested object as a JSON string."""
    parsed = {}
    for name, value in arguments.items():
        if isinstance(value, str) and value[:1] in "[{":
            try:
                value = json.loads(value)
            except ValueError:
                pass
        parsed[name] = value
    return parsed
