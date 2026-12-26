"""Reading a photo of a prescription, with the real SDK and a made-up Document AI behind it."""

import json
import zlib
from functools import partial

import httpx
import pytest
from pydantic import SecretStr

from app.config import settings
from app.contracts import ModelUnavailable
from app.models import prescription

JPG = b"\xff\xd8\xff\xe0 a picture"
ROW = {"name": "Zinctab", "strength": "5 mg", "how_often": None, "days": 30, "count": "10 tablets"}


@pytest.fixture
def sarvam(monkeypatch):
    """Answers each job with `found`, after the statuses in `states`. `asked` holds the requests."""

    class Sarvam:
        states, found, sure, refuse = ["running", "completed"], [ROW], {}, None

        def __init__(self):
            self.asked, self.waits = [], []

        def handle(self, request):
            self.asked.append((request.url.path, request.read()))
            if self.refuse:
                return httpx.Response(self.refuse, json={"message": "Zinctab"})
            usage = {"pages_total": 1, "pages_processed": 1, "pages_succeeded": 1, "pages_failed": 0}
            job = {"job_id": "j", "run_id": "r", "status": "pending", "usage": usage}
            if request.url.path.endswith("/status"):
                state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
                return httpx.Response(200, json=job | {"status": state, "created_at": "", "updated_at": ""})
            if request.url.path.endswith("/results"):
                notes = [
                    {k: {"confidence": self.sure.get(k, 0.97)} for k in row}
                    for row in self.found or []
                    if row != "Zinctab"
                ]
                results = {"result": {"medicines": self.found}, "annotations": {"medicines": notes}}
                return httpx.Response(200, json=job | results | {"version": 1, "type": "extract"})
            return httpx.Response(200, json=job)

    fake, now = Sarvam(), [0.0]

    def sleep(seconds):
        fake.waits.append(seconds)
        now[0] += seconds

    client = httpx.Client(transport=httpx.MockTransport(fake.handle))
    monkeypatch.setattr(prescription, "SarvamAI", partial(prescription.SarvamAI, httpx_client=client))
    monkeypatch.setattr(prescription, "sleep", sleep)
    monkeypatch.setattr(prescription, "monotonic", lambda: now[0])
    monkeypatch.setattr(settings, "sarvam_api_key", SecretStr("made-up"))
    return fake


def test_the_medicines_are_read_and_the_unsure_ones_marked(sarvam):
    sarvam.sure = {"strength": 0.4}
    [medicine], usage = prescription.read(JPG)
    assert medicine == {
        "name": "Zinctab",
        "strength": "5 mg",
        "how_often": "",
        "days": "30",
        "count": "10 tablets",
        "check": ["strength"],
    }
    assert (usage.what, usage.cost_paise) == ("read", 100)
    path, sent = sarvam.asked[0]
    assert path == "/doc-ai/v1/job/extract"
    assert JPG in sent and b"image/jpeg" in sent and b"basic" in sent and b'"medicines"' in sent


def test_a_job_that_never_ends_is_given_up_after_a_minute(sarvam):
    sarvam.states = ["running"]
    with pytest.raises(ModelUnavailable):
        prescription.read(JPG)
    assert 50 <= sum(sarvam.waits) <= 60


@pytest.mark.parametrize("state", ["failed", "rejected"])
def test_a_failed_job_is_unavailable(sarvam, state):
    sarvam.states = [state]
    with pytest.raises(ModelUnavailable):
        prescription.read(JPG)


def test_a_refusal_never_repeats_what_was_in_the_picture(sarvam):
    sarvam.refuse = 402
    with pytest.raises(ModelUnavailable) as raised:
        prescription.read(JPG)
    assert "402" in str(raised.value) and "Zinctab" not in str(raised.value)


def test_an_answer_in_another_shape_is_unavailable_and_not_repeated(sarvam):
    sarvam.found = ["Zinctab"]
    with pytest.raises(ModelUnavailable) as raised:
        prescription.read(JPG)
    assert "Zinctab" not in str(raised.value) and raised.value.__suppress_context__


@pytest.mark.parametrize("found", [None, [], [dict.fromkeys(ROW)]])
def test_nothing_on_the_picture_is_an_empty_list(sarvam, found):
    sarvam.found = found
    assert prescription.read(JPG)[0] == []


def test_the_type_is_known_by_the_content():
    assert prescription.mime_type(JPG) == "image/jpeg"
    assert prescription.mime_type(b"\x89PNG\r\n\x1a\n...") == "image/png"
    assert prescription.mime_type(b"%PDF-1.7 ...") == "application/pdf"
    assert prescription.mime_type(b"<html>") is None and prescription.mime_type(b"") is None


def test_pdf_pages_are_counted_also_inside_packed_objects():
    page = b"<</Type /Page /Parent 1 0 R>>"
    plain = b"%PDF-1.4\n1 0 obj <</Type /Pages /Count 2>> endobj\n" + page
    packed = zlib.compress(page * 2)
    packed = b"9 0 obj <</Type /ObjStm /Filter /FlateDecode>> stream\r\n" + packed + b"\nendstream"
    assert prescription.pdf_pages(plain) == 1
    assert prescription.pdf_pages(plain + packed) == 3
    assert prescription.pdf_pages(b"%PDF-1.4 /ObjStm stream\nbroken\nendstream") == 0


def test_the_schema_uses_only_what_extract_accepts():
    schema = json.loads(prescription.SCHEMA)
    fields = schema["properties"]["medicines"]["items"]["properties"]
    assert set(fields) == {"name", "strength", "how_often", "days", "count"}
    assert all(set(field) == {"type", "description"} for field in fields.values())
