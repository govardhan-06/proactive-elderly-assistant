"""Phone numbers in one form."""

import re


class BadNumber(ValueError):
    """Not an Indian mobile or landline number. The message never holds the number."""


def normal_number(text: str) -> str:
    """+91 and 10 digits, or BadNumber. Emergency, toll-free and premium numbers are refused."""
    digits = re.sub(r"[\s().-]", "", text)
    digits = re.sub(r"^00", "+", digits)
    if digits.startswith("+"):
        if not digits.startswith("+91"):
            raise BadNumber("only Indian phone numbers can be used")
        digits = digits[3:]
    elif len(digits) == 12:
        digits = digits.removeprefix("91")
    if len(digits) == 11:
        digits = digits.removeprefix("0")
    if not re.fullmatch(r"(11|[2-9][0-9])[0-9]{8}", digits):
        raise BadNumber("not a 10-digit Indian mobile or landline number")
    return f"+91{digits}"
