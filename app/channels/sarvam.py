"""Phone calls through Sarvam Voice Agents: place one, look one up, list incoming ones, read a webhook.

Errors never carry a number, a token or what was said. Provider times are real time, not `clock.now()`.
"""

import csv
import io
import json
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import SecretStr

from app.config import settings
from app.contracts import (
    VOICE_VARIABLES,
    ConversationResult,
    Outgoing,
    SendRefused,
    SendUncertain,
    Turn,
)
from app.numbers import BadNumber, normal_number

RESULTS = ("connected", "no_answer", "busy", "failed")
KNOWN_CALLER_VARIABLES = ("caller_status", "errand_guide")
CALLER_FIELDS = ("caller_status", "speaking_to", "known_facts", "errand_guide")
CALLER_COLUMNS = {
    "phone_number": {"column_name": "phone"},
    "app_variables": {name: {"column_name": name} for name in CALLER_FIELDS},
    "app_overrides": {
        "initial_language_name": {"column_name": "language"},
        "initial_bot_message": {"column_name": "opening"},
    },
}
ROLES = {"agent": "agent", "assistant": "agent", "user": "user"}
NEEDED = (
    "sarvam_voice_api_key",
    "sarvam_org_id",
    "sarvam_workspace_id",
    "sarvam_connection_id",
    "sarvam_phone_number",
    "elder_app_id",
    "elder_app_version",
    "connector_app_id",
    "connector_app_version",
    "public_url",
)


class SarvamChannel:
    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        values = {name: getattr(settings, name) for name in NEEDED}
        values = {n: v.get_secret_value() if isinstance(v, SecretStr) else v for n, v in values.items()}
        if missing := [name.upper() for name, value in values.items() if not value]:
            raise RuntimeError(f"real calls need these settings: {', '.join(missing)}")
        self.workspace = f"/v1/orgs/{settings.sarvam_org_id}/workspaces/{settings.sarvam_workspace_id}"
        self.http = httpx.Client(
            base_url="https://apps.sarvam.ai/api",
            headers={"X-API-Key": values["sarvam_voice_api_key"]},
            timeout=30,
            transport=transport,
        )

    def start(self, out: Outgoing) -> str:
        elder = out.agent == "elder"
        body = {
            "app_config": {
                "app_id": settings.elder_app_id if elder else settings.connector_app_id,
                "app_version": int(settings.elder_app_version if elder else settings.connector_app_version),
                "connection_config": {
                    "connection_id": settings.sarvam_connection_id,
                    "agent_phone_number": settings.sarvam_phone_number,
                },
                "agent_variables": {name: out.variables.get(name, "") for name in VOICE_VARIABLES}
                | {"ref": out.ref},
                "app_overrides": {"initial_language_name": out.language}
                | ({"initial_bot_message": out.opening} if out.opening else {}),
            },
            "user_config": {"user_phone_number": out.to_number},
            "webhook_config": {
                "url": f"{settings.public_url.rstrip('/')}/hooks/sarvam/outbound/{out.webhook_token}",
                "metadata": {"ref": out.ref},
            },
        }
        try:
            response = self.http.post(f"/outbounds{self.workspace}/outbounds", json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            raise SendRefused("the provider could not be reached") from error
        except httpx.HTTPError as error:
            raise SendUncertain(type(error).__name__) from error
        if 400 <= response.status_code < 500 and response.status_code != 408:
            raise SendRefused(f"HTTP {response.status_code}")
        try:
            return response.raise_for_status().json()["attempt_id"]
        except (httpx.HTTPStatusError, ValueError, KeyError, TypeError) as error:
            raise SendUncertain(f"HTTP {response.status_code}") from error

    def lookup(self, ref: str, since: datetime) -> ConversationResult | None:
        """None until the outcome is certain. Lists are per agent, so both are asked."""
        where = {"field": "initial_agent_variables.ref", "operator": "equals", "value": ref}
        for app_id in (settings.elder_app_id, settings.connector_app_id):
            found = [
                item
                for item in self._list(app_id, "attempts", since, where)
                if (item.get("agent_variables") or {}).get("ref", ref) == ref and _is_final(item)
            ]
            if not found:
                continue
            item = max(
                found, key=lambda a: (a["connectivity_status"] == "connected", a["attempted_at"] or "")
            )
            if item["connectivity_status"] != "connected":
                return _from_analytics(item, ref=ref)
            where = {"field": "interaction_id", "operator": "equals", "value": item["interaction_id"]}
            talks = self._list(app_id, "interactions", since, where, include_transcript=True)
            result = _from_analytics(item | (talks[0] if talks else {}), ref=ref)
            if not any(turn.original for turn in result.turns):
                more = self._transcript(app_id, item["interaction_id"])
                result.turns = join_turns(result.turns, more)
            return result if result.turns else None
        return None

    def recent_inbound(self, since: datetime) -> list[ConversationResult]:
        # shortcut: the first 1000 calls, page through `next_page_uri` when a day can hold more
        where = {"field": "channel_direction", "operator": "equals", "value": "inbound"}
        items = self._list(settings.elder_app_id, "interactions", since, where, include_transcript=True)
        return [
            _from_analytics(item)
            for item in items
            if item.get("end_datetime")
            and str(item.get("is_debug_call")) != "1"
            and (item.get("original_transcript") or item.get("translate_transcript"))  # else: not ready yet
        ]

    def stream_known_callers(self, users: list[dict[str, Any]]) -> list[str]:
        """Adds or refreshes callers of the incoming line. Sarvam works through them later: pass what this
        returns to `known_callers_taken`."""
        response = self.http.get(f"/app-authoring{self.workspace}/deployments", params={"limit": 100})
        lines = [
            line["deployment_id"]
            for line in response.raise_for_status().json()["items"]
            if line["app_id"] == settings.elder_app_id and line.get("status") == "active"
        ]
        if len(lines) != 1:
            raise RuntimeError(f"expected 1 active incoming line for the elder agent, found {len(lines)}")
        name = f"known callers {datetime.now(UTC):%Y-%m-%d %H-%M-%S}"
        path = f"/scheduling{self.workspace}/deployments/{lines[0]}/cohorts"
        batches = []
        for start in range(0, len(users), 1000):
            response = self.http.post(  # not /stream: Sarvam refuses every request there for incoming lines
                f"{path}/upload",
                data={"name": f"{name} {start}"},
                files={
                    "cohort_file": ("callers.csv", _callers_csv(users[start : start + 1000])),
                    "cohort_transformation_file": ("columns.json", json.dumps(CALLER_COLUMNS)),
                },
            )
            batches.append(f"{path}/{response.raise_for_status().json()['cohort_id']}")
        return batches

    def known_callers_taken(self, batches: list[str]) -> bool | None:
        """True: every number was accepted. None: still being worked through. False: send them again."""
        found = [self.http.get(batch).raise_for_status().json() for batch in batches]
        if any(batch["status"] == "processing" for batch in found):
            return None
        return all(
            batch["status"] == "completed" and not (batch.get("result") or {}).get("rejected_records")
            for batch in found
        )

    def _list(self, app_id: str, what: str, since: datetime, where: dict, **more: Any) -> list[dict]:
        params = {
            "start_datetime": since.isoformat(),
            "end_datetime": datetime.now(UTC).isoformat(),
            "limit": 1000,
            "filter_conditions": json.dumps([where]),
        }
        return self._analytics(app_id, what, params | more)["items"]

    def _transcript(self, app_id: str, interaction_id: str) -> list[Turn]:
        messages = self._analytics(app_id, f"transcripts/{interaction_id}")["messages"]
        return [Turn(role=ROLES[m["role"]], original=m["content"]) for m in messages]

    def _analytics(self, app_id: str, what: str, params: dict | None = None) -> dict:
        path = f"/analytics/v1/{settings.sarvam_org_id}/{settings.sarvam_workspace_id}/{app_id}/{what}"
        return self.http.get(path, params=params).raise_for_status().json()


def _callers_csv(users: list[dict[str, Any]]) -> str:
    file = io.StringIO()
    writer = csv.DictWriter(file, ["phone", "language", "opening", *CALLER_FIELDS])
    writer.writeheader()
    for user in users:
        first = user.get("app_overrides", {})
        row = {"language": first.get("initial_language_name"), "opening": first.get("initial_bot_message")}
        writer.writerow({"phone": user["user_phone_number"]} | row | user["app_variables"])
    return file.getvalue()


def read_outbound(payload: dict, number: str) -> ConversationResult:
    """The documented result of a single call. It does not say which number was rung, nor when. ValueError if
    the outcome is unclear: a call that may have connected must never look as if it did not."""
    if payload.get("status") not in RESULTS:
        raise ValueError("no known status")
    return ConversationResult(
        ref=((payload.get("webhook_config") or {}).get("metadata") or {}).get("ref"),
        provider_id=payload["attempt_id"],
        interaction_id=payload.get("interaction_id"),
        other_number=number,
        result=payload["status"],
        turns=_webhook_turns(payload),
        output_variables=_collected(payload.get("final_agent_variables")),
        duration_s=payload.get("duration") or 0,
    )


def read_inbound(payload: dict) -> ConversationResult:
    """The documented result of a call to us. ValueError if it is not one."""
    if not isinstance(payload.get("user_phone_number"), str) or not payload.get("interaction_id"):
        raise ValueError("no phone number or no interaction id")
    return ConversationResult(
        interaction_id=payload["interaction_id"],
        inbound=True,
        other_number=tidy_number(payload["user_phone_number"]),
        result="connected",
        turns=_webhook_turns(payload),
        output_variables=payload.get("output_agent_variables") or {},
        duration_s=payload.get("duration") or 0,
        started_at=payload.get("start_datetime"),
        ended_at=payload.get("end_datetime"),
    )


def _webhook_turns(payload: dict) -> list[Turn]:
    return [
        Turn(role=ROLES[turn["role"]], original=turn.get("indic_text"), english=turn.get("en_text"))
        for turn in payload.get("interaction_transcript") or []
        if turn.get("role") in ROLES
    ]


def _collected(variables: dict | None) -> dict:
    """Without the ones we sent."""
    sent = (*VOICE_VARIABLES, *KNOWN_CALLER_VARIABLES)
    return {name: value for name, value in (variables or {}).items() if name not in sent}


def join_turns(turns: list[Turn], more: list[Turn]) -> list[Turn]:
    """Both texts of each turn when the two lists match, otherwise the longer list alone. A turn is never
    dropped: the last one can be her "no, wait"."""
    if [turn.role for turn in turns] != [turn.role for turn in more]:
        return more if len(more) > len(turns) else turns
    return [
        Turn(role=a.role, original=a.original or b.original, english=a.english or b.english)
        for a, b in zip(turns, more, strict=True)
    ]


def tidy_number(text: str) -> str:
    """+91 and 10 digits when it is an Indian number, otherwise as it came: anybody can ring us."""
    try:
        return normal_number(text)
    except BadNumber:
        return text


def _is_final(item: dict) -> bool:
    status = item.get("connectivity_status")
    if status == "connected":
        return bool(item.get("end_datetime") and item.get("interaction_id"))
    # otherwise the platform rings again by itself, so "not connected" is not the end of it
    return status in RESULTS and item.get("next_action_status") in (None, "", "UNKNOWN")


def _from_analytics(item: dict, ref: str | None = None) -> ConversationResult:
    original = [
        Turn(role=ROLES[t["role"]], original=t["text"]) for t in item.get("original_transcript") or []
    ]
    english = [Turn(role=ROLES[t["role"]], english=t["text"]) for t in item.get("translate_transcript") or []]
    return ConversationResult(
        ref=ref,
        provider_id=item.get("attempt_id") if ref else None,
        interaction_id=item.get("interaction_id"),
        inbound=ref is None,
        other_number=tidy_number(item.get("user_contact") or ""),
        result=item.get("connectivity_status") if ref else "connected",
        turns=join_turns(original, english),
        output_variables=_collected(item.get("agent_variables")),
        duration_s=item.get("duration_in_seconds") or 0,
        started_at=_utc(item.get("start_datetime")),
        ended_at=_utc(item.get("end_datetime")),
    )


def _utc(text: str | None) -> datetime | None:
    """These come in UTC without an offset."""
    if not text:
        return None
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
