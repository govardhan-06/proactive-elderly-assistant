import pytest

from app.config import settings
from app.guard import BadNumber, may_contact, normal_number

OUR_NUMBER = "+918000000001"

GOOD = {
    "9876500001": "+919876500001",
    "+91 98765 00001": "+919876500001",
    "+91-98765-00001": "+919876500001",
    "919876500001": "+919876500001",
    "09876500001": "+919876500001",
    "0091 98765 00001": "+919876500001",
    "+91 (0) 98765 00001": "+919876500001",
    "6000000001": "+916000000001",
    "080 2000 0001": "+918020000001",
    "(0484) 200-0001": "+914842000001",
    "011 2000 0001": "+911120000001",
    "1120000001": "+911120000001",
}
BAD = [
    "",
    "112",
    "108",
    "100",
    "+91 112",
    "1091",
    "1800 000 0001",
    "18000000001",
    "+91 1800 000 001",
    "1800 00 0001",
    "01800 000 001",
    "1860 000 0001",
    "1860 00 0001",
    "1900 000 0001",
    "1900000001",
    "0987650000",
    "98765 0000",
    "98765 000012",
    "+1 202 555 0100",
    "+44 20 7946 0000",
    "00 98 76500 0012",
    "98765x0001",
    "98765 00001 ext 2",
    "+91+9876500001",
    "\u0968\u0967" * 5,
]


@pytest.mark.parametrize("written, number", GOOD.items())
def test_good_numbers_are_accepted(tx, make, at, written, number):
    at("2027-01-10 11:00")
    assert normal_number(written) == number
    her = make.person()
    make.contact(her, phone=number)
    assert may_contact(tx, her, written, "ask_service").status == "yes"


@pytest.mark.parametrize("written", BAD)
def test_bad_numbers_are_refused(tx, make, at, written):
    at("2027-01-10 11:00")
    with pytest.raises(BadNumber) as refused:
        normal_number(written)
    assert not written or written not in str(refused.value)  # the message may be logged
    verdict = may_contact(tx, make.person(), written, "ask_service")
    assert (verdict.status, verdict.reason) == ("never", str(refused.value))


def test_our_own_number_is_never_called(tx, make, at, monkeypatch):
    at("2027-01-10 11:00")
    monkeypatch.setattr(settings, "sarvam_phone_number", "91 80000 00001")
    her = make.person()
    make.contact(her, phone=OUR_NUMBER)
    verdict = may_contact(tx, her, OUR_NUMBER, "ask_service")
    assert (verdict.status, verdict.reason) == ("never", "that is our own number")
