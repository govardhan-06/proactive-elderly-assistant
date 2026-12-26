"""Reads a photo of a prescription or a medicine strip with Sarvam's Document AI (Extract).

What comes back is a stranger's text: it only ever goes into a form that the family checks.
"""

import json
import re
import zlib
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

import httpx
from sarvamai import SarvamAI
from sarvamai.core.api_error import ApiError

from app.config import settings
from app.contracts import ModelUnavailable, Usage

MODEL = "sarvam-vision-v1"
PAISE_PER_PAGE = 100  # basic mode
PATIENCE, EVERY = 60, 3  # seconds
SURE = 0.8  # shortcut: our own guess, the docs name no threshold; set it from real photos
TYPES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG\r\n\x1a\n": "image/png", b"%PDF-": "application/pdf"}
UNPACKED = 20_000_000  # bytes, in all, while counting the pages of a PDF
FIELDS = {
    "name": ("string", "Medicine or brand name as printed, without the strength. Null if it cannot be read."),
    "strength": ("string", "Strength as printed with its unit, such as 5 mg. Null if not printed."),
    "how_often": (
        "string",
        "How often it is taken, in short plain English, such as twice a day after food. A pattern like 1-0-1"
        " means morning, noon and night. Null if not written.",
    ),
    "days": ("integer", "For how many days it is prescribed. Null if not written. Never work it out."),
    "count": (
        "string",
        "How many to buy, or how many are in the pack, with the unit, such as 10 tablets. Null if not"
        " written. Never work it out.",
    ),
}
SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "medicines": {
                "type": "array",
                "description": "Every medicine on the prescription, strip or box, one row each."
                " Not tests, advice, or names of people and clinics.",
                "items": {
                    "type": "object",
                    "properties": {k: {"type": t, "description": d} for k, (t, d) in FIELDS.items()},
                },
            }
        },
    }
)


def mime_type(data: bytes) -> str | None:
    """By the content, whatever the file is called. None: not a type we take."""
    return next((kind for start, kind in TYPES.items() if data.startswith(start)), None)


def pdf_pages(data: bytes) -> int:
    """Each page costs money, so they are counted before it is sent. 0: locked or broken."""
    texts, left = [data], UNPACKED
    for part in data.split(b"endstream"):
        head, _, packed = part.partition(b"stream")
        if b"/ObjStm" in head and left > 0:
            try:
                texts.append(zlib.decompressobj().decompress(packed.lstrip(b"\r\n"), left))
            except zlib.error:
                continue
            left -= len(texts[-1])
    if left <= 0:
        return 0
    return sum(len(re.findall(rb"/Type\s*/Page(?![A-Za-z])", text)) for text in texts)


def read(data: bytes) -> tuple[list[dict[str, Any]], Usage]:
    """The medicines as text by field, "" when not found; `check` names the fields it was not sure of.
    Raises ModelUnavailable, also when it takes longer than a minute."""
    if not settings.sarvam_api_key.get_secret_value():
        raise ModelUnavailable("SARVAM_API_KEY is not set")
    try:
        return _read(data)
    except (ApiError, httpx.HTTPError, ValueError, TypeError, AttributeError) as error:
        # the last three: an answer in another shape. Its text may repeat what is in the picture
        reason = getattr(error, "status_code", None) or type(error).__name__
        raise ModelUnavailable(f"Document AI: {reason}") from None


def _read(data: bytes) -> tuple[list[dict[str, Any]], Usage]:
    api = SarvamAI(api_subscription_key=settings.sarvam_api_key.get_secret_value()).doc_ai
    started, kind = monotonic(), mime_type(data)
    job = api.extract(
        file=[(f"photo.{kind.split('/')[1]}", data, kind)],
        schema=SCHEMA,
        language="en-IN",  # medicine names are printed in English
        mode="basic",
        idempotency_key=str(uuid4()),
        request_options={"timeout_in_seconds": 30, "max_retries": 0},
    )
    quick = {"timeout_in_seconds": 10, "max_retries": 1}
    while True:
        status = api.get_status(job.job_id, request_options=quick).status
        if status in ("completed", "partially_completed"):
            break
        if status in ("failed", "rejected"):
            raise ModelUnavailable(f"Document AI: {status}")
        if monotonic() + EVERY - started > PATIENCE:
            raise ModelUnavailable(f"Document AI: not ready after {PATIENCE} s")
        sleep(EVERY)
    results = api.get_results(job.job_id, request_options=quick)
    rows = results.result.get("medicines") or []
    notes = results.annotations.get("medicines") or []
    notes += [{}] * (len(rows) - len(notes))
    medicines = [_medicine(row, note) for row, note in zip(rows, notes, strict=False)]
    usage = Usage(
        what="read",
        model=MODEL,
        latency_ms=round((monotonic() - started) * 1000),
        cost_paise=PAISE_PER_PAGE * max(1, results.usage.pages_processed or 0),
    )
    return [one for one in medicines if any(one[field] for field in FIELDS)], usage


def _medicine(row: dict[str, Any], note: dict[str, Any]) -> dict[str, Any]:
    texts = {k: "" if row.get(k) is None else " ".join(str(row[k]).split()) for k in FIELDS}
    unsure = [k for k in FIELDS if texts[k] and ((note.get(k) or {}).get("confidence") or 0) < SURE]
    return texts | {"check": unsure}
