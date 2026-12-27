"""What the phone provider posts to us: checked, saved to `inbox`, answered, then processed."""

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ValidationError

from app import db, delivery, tasks
from app.channels import sarvam
from app.config import settings
from app.contracts import ConversationResult

log = logging.getLogger(__name__)
router = APIRouter()

MAX_BODY_BYTES = 2_000_000
MAX_AGE_S = 300


class _HideTokens(logging.Filter):
    """The web server logs every path, and the outbound path holds a token."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"(/hooks/sarvam/outbound/)[^\s?]+", r"\1***", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


logging.getLogger("uvicorn.access").addFilter(_HideTokens())


async def _raw_body(request: Request) -> bytes:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413)
    return body


Body = Annotated[bytes, Depends(_raw_body)]


@router.post("/hooks/sarvam/inbound")
def inbound(
    body: Body,
    sarvam_signature: Annotated[str, Header()] = "",
    sarvam_timestamp: Annotated[str, Header()] = "",
) -> dict:
    _check_signature(body, sarvam_signature, sarvam_timestamp)
    payload = _json(body)
    result = _read(sarvam.read_inbound, payload)
    _save("webhook", f"inbound:{result.interaction_id}", None, payload)
    return {"ok": True}


@router.post("/hooks/sarvam/outbound/{token}")
def outbound(token: str, body: Body) -> dict:
    with db.transaction() as tx:
        call = tx.execute(
            "select id, ref::text, purpose, other_number, provider_id from conversations"
            " where token_hash = %s",
            [hashlib.sha256(token.encode()).hexdigest()],
        ).fetchone()
    if call is None:
        raise HTTPException(401)
    payload = _json(body)
    app_id = settings.connector_app_id if call["purpose"] in delivery.TO_SERVICES else settings.elder_app_id
    line = payload.get("channel_info")
    ours = sarvam.tidy_number(str(line.get("agent_phone_number"))) if isinstance(line, dict) else None
    attempt_id = call["provider_id"] or payload.get("attempt_id")  # empty until our send was answered
    if (payload.get("app_id"), ours, payload.get("attempt_id")) != (
        app_id,
        settings.sarvam_phone_number,
        attempt_id,
    ):
        log.warning("an outbound result does not match its call; it has the fields %s", sorted(payload))
        raise HTTPException(401)
    _read(sarvam.read_outbound, payload, call["other_number"])
    _save("webhook", f"outbound:{call['ref']}", call["id"], payload)
    return {"ok": True}


class Alert(BaseModel):
    kind: Literal["emergency", "fraud"]
    ref: str = ""  # on calls we placed
    caller_number: str = ""  # on calls to us
    interaction_id: str = ""


@router.post("/voice/alert")
def alert(body: Body, authorization: Annotated[str, Header()] = "") -> dict:
    secret = settings.voice_tool_secret.get_secret_value()
    if not secret or not hmac.compare_digest(f"Bearer {secret}".encode(), authorization.encode()):
        raise HTTPException(401)
    try:
        got = Alert.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422) from None
    with db.transaction() as tx:
        call = tx.execute("select id from conversations where ref::text = %s", [got.ref]).fetchone()
    payload = {
        "kind": got.kind,
        "ref": got.ref or None,
        "number": sarvam.tidy_number(got.caller_number) or None,
        "interaction_id": got.interaction_id or None,
    }
    key = f"alert:{got.kind}:{got.ref or got.interaction_id or uuid4()}"
    _save("alert", key, call and call["id"], payload)
    return {"ok": True}


def _check_signature(body: bytes, signature: str, stamp: str) -> None:
    secret = settings.inbound_webhook_secret.get_secret_value()
    if not secret or not stamp.isascii() or not stamp.isdigit() or abs(time.time() - int(stamp)) > MAX_AGE_S:
        raise HTTPException(401)
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(f"sha256={digest}".encode(), signature.encode()):
        raise HTTPException(401)


def _json(body: bytes) -> dict:
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(422) from None
    if not isinstance(payload, dict):
        raise HTTPException(422)
    return payload


def _read(reader: Callable[..., ConversationResult], payload: dict, *more: str) -> ConversationResult:
    try:
        return reader(payload, *more)
    except (ValueError, TypeError, AttributeError, KeyError):  # its message could quote what was said
        log.warning("could not read a call result with the fields %s", sorted(payload))
        raise HTTPException(422) from None


def _save(source: str, key: str, conversation_id: int | None, payload: dict) -> None:
    with db.transaction() as tx:
        inbox_id = delivery.receive(tx, source, key, conversation_id, payload)
    if inbox_id is None:
        return
    try:
        tasks.process_inbox.delay(inbox_id)
    except Exception as error:  # it is saved; the scan picks it up
        log.warning("could not queue inbox row %s: %s", inbox_id, type(error).__name__)
