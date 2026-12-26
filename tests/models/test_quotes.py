"""What a model reports counts only if it was really said, by the right side."""

import pytest

from app.contracts import Turn
from app.models.quotes import find, numbers, said_amount, said_when

TURNS = [
    Turn(role="agent", original="480 രൂപയ്ക്ക് തന്നെയല്ലേ? നാളെ?", english="480 rupees, right? Tomorrow by 5?"),
    Turn(role="user", original="ഒരു ലിറ്റർ പാൽ കൂടി പറയണം", english="Also ask for one more litre of milk"),
    Turn(role="user", original="ഇപ്പൊ അഞ്ഞൂറ്റി ഇരുപത് രൂപയാ", english="Now it is five hundred and twenty rupees"),
    Turn(role="user", original="തിങ്കളാഴ്ച ആറിന്", english="Monday at six"),
]  # fmt: skip


@pytest.mark.parametrize(
    "quote, line",
    [
        ("ഒരു ലിറ്റർ പാൽ കൂടി പറയണം", 2),
        ("ഒരു ലിറ്റർ പാല് കൂടി", 2),  # spelled a little differently
        ("one more litre of milk", 2),
        ("one more liter of milk", 2),
        ("order tablets from the pharmacy", None),
        ("480 rupees, right?", None),  # our own words
        ("", None),
        (None, None),
    ],
)
def test_a_quote_is_found_only_where_she_said_it(quote, line):
    assert find(quote, TURNS, "user") == line


@pytest.mark.parametrize(
    "quote, found",
    [
        ("എന്റെ Telma 40 തീർന്നു", True),  # the brand in the other script
        ("my Telma 40 is over", True),
        ("Telma തീർന്നു, order ചെയ്യണം", False),  # half of it was never said
    ],
)
def test_a_quote_may_mix_the_original_and_the_english(quote, found):
    turn = Turn(role="user", original="എന്റെ ടെൽമ 40 തീർന്നു", english="My Telma 40 is over")
    assert (find(quote, [turn], "user") == 1) == found


def test_a_price_and_a_time_count_only_when_the_service_said_them():
    assert said_amount(520, TURNS, "user") and not said_amount(480, TURNS, "user")
    assert not said_amount(None, TURNS, "user")
    assert said_when("Monday at 6 pm", TURNS, "user")
    assert not said_when("tomorrow by 5", TURNS, "user") and not said_when("Tuesday", TURNS, "user")
    assert not said_when(None, TURNS, "user")


@pytest.mark.parametrize(
    "text, found",
    [
        ("Rs 1,850.50 or 480", {1850.5, 480}),
        ("four hundred and eighty", {480}),
        ("ninety after the discount of ten percent", {90, 10}),
        ("two thousand three hundred", {2300}),
        ("fifty thousand", {50000}),
        ("twenty five lakh", {2500000}),
        ("between five and six, twenty or thirty", {5, 6, 20, 30}),
        ("nothing", set()),
    ],
)
def test_numbers_in_words_and_digits(text, found):
    assert numbers(text) == found


def test_a_wish_said_over_two_of_her_turns_is_found_and_ours_are_not_counted():
    turns = [
        Turn(role="user", original="ഗുളിക തീർന്നു, ഫാർമസീൽ ഒന്ന് ചോദിക്കണേ", english="ask the pharmacy, please"),
        Turn(role="agent", original="എത്രയെണ്ണം വേണം?", english="How many shall I ask for?"),
        Turn(role="user", original="ഒരു മാസത്തേക്ക്, മുപ്പതെണ്ണം", english="For a month, thirty"),
    ]
    assert find("ഫാർമസീൽ ഒന്ന് ചോദിക്കണേ. ഒരു മാസത്തേക്ക്, മുപ്പതെണ്ണം", turns, "user") in (1, 3)
    assert find("ഫാർമസീൽ ചോദിക്കണേ. എത്രയെണ്ണം വേണം, നാളെ തന്നെ വേണം", turns, "user") is None
