"""Secret values never reach a model, so nothing a model returns can hold one."""

import pytest

from app.contracts import Turn
from app.models.redact import hide_text, hide_turns

SECRETS = [
    (["The OTP is 472913"], "472913"),
    (["Tell me the OTP", "One second", "472 913"], "472 913"),
    (["OTP പറയാമോ?", "ആ, നാല് ഏഴ് രണ്ട് ഒമ്പത് ഒന്ന് മൂന്ന്"], "നാല് ഏഴ്"),
    (["ओटीपी बताइए", "चार सात दो नौ एक तीन"], "चार सात"),
    (["What is the OTP?", "four seven double two nine one"], "four seven"),
    (["എന്റെ പിൻ 4821 ആണ്"], "4821"),
    (["my ATM PIN is 4821"], "4821"),
    (["Card number 4111 1111 1111 1111, CVV 737"], "4111 1111 1111 1111"),
    (["Card number 4111 1111 1111 1111, CVV 737"], "737"),
    (["it is 4111-1111-1111-1111"], "4111-1111-1111-1111"),
    (["ആധാർ 2345 6789 0123"], "2345 6789 0123"),
    (["234567890123"], "234567890123"),
    (["my aadhaar is two three four five six seven eight nine zero one two three"], "two three four"),
    (["my password is rosegarden"], "rosegarden"),
    (["password: Ammini@123 okay"], "Ammini@123"),
    (["പാസ്‌വേഡ് amma2020 ആണ്"], "amma2020"),
]


@pytest.mark.parametrize("lines, secret", SECRETS)
def test_a_secret_is_removed_in_either_language(lines, secret):
    originals = hide_turns([Turn(role="user", original=line, english="x") for line in lines])
    english = hide_turns([Turn(role="user", original="x", english=line) for line in lines])
    assert secret not in " ".join(t.original for t in originals)
    assert secret not in " ".join(t.english for t in english)
    assert "[removed]" in " ".join(t.original for t in originals)


def test_a_word_in_one_language_also_protects_the_other():
    [turn] = hide_turns([Turn(role="user", original="ഒടിപി 472913", english="It is 472913")])
    assert "472913" not in turn.original + turn.english


@pytest.mark.parametrize(
    "text",
    [
        "Telma 40, 30 tablets, 480 rupees",
        "ഒമ്പത് പൂജ്യം പൂജ്യം പൂജ്യം പൂജ്യം ഒന്ന് രണ്ട് മൂന്ന് നാല് അഞ്ച്",
        "My number is 90000 12345",
        "+91 90000 12345",
        "919000012345",
        "Never tell anyone your OTP. The price is 1480 rupees and my number is 9000012345",
        "Password is not needed",
        "Bring your card on 12 January",
        "പിന്നെ 1200 രൂപ",
    ],
)
def test_prices_phone_numbers_and_doses_stay(text):
    assert hide_text(text) == text
