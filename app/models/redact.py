"""Takes card, OTP, PIN, password and Aadhaar values out of text before any model sees it, in English,
Malayalam and Hindi. What a model never saw it cannot repeat, so everything returned is clean too."""

import re

from app.contracts import Turn

REMOVED = "[removed]"

DIGIT_WORDS = (
    "zero oh one two three four five six seven eight nine double triple "
    "പൂജ്യം സീറോ ഒന്ന് രണ്ട് മൂന്ന് നാല് അഞ്ച് ആറ് ഏഴ് എട്ട് ഒമ്പത് ഒൻപത് ഡബിൾ ട്രിപ്പിൾ "
    "शून्य ज़ीरो जीरो एक दो तीन चार पाँच पांच छह छः छे सात आठ नौ डबल ट्रिपल"
).split()
_word = "(?:" + "|".join(sorted(DIGIT_WORDS, key=len, reverse=True)) + ")"
SPOKEN = re.compile(rf"(?<!\S){_word}(?:[\s,.-]+{_word}){{2,}}(?![^\s,.!?])", re.IGNORECASE)
NUMBER = re.compile(r"\+?\d(?:[ -]?\d){2,}")
NOT_LETTER_BEFORE, NOT_LETTER_AFTER = r"(?<![A-Za-z\u0900-\u0D7F])", r"(?![A-Za-z\u0900-\u0D7F])"
CUE = re.compile(
    NOT_LETTER_BEFORE
    + r"(?:o\.?t\.?p|pin|cvv|passcode|password|aadhaar|aadhar|adhar|card|"
    + r"ഒ\.?ടി\.?പി|പിൻ|സിവിവി|പാസ്\u200c?വേ[ഡർ]\S*|ആധാർ|കാർഡ്|ओटीपी|पिन|सीवीवी|पासवर्ड|आधार|कार्ड)"
    + NOT_LETTER_AFTER,
    re.IGNORECASE,
)
PASSWORD = re.compile(
    r"((?:password|passcode|പാസ്\u200c?വേ[ഡർ]\S*|पासवर्ड)\s*(?:is\b|:|=|എന്നത്|है)\s*)"
    r"(?!(?:not|never|no|a|the|very|wrong|needed|required)\b)(\S+)",
    re.IGNORECASE,
)
MIXED = re.compile(r"(?<!\S)(?=\S*[A-Za-z])(?=\S*\d)\S{5,}")  # amma2020
PHONE = re.compile(r"(?:\+?91|0)?[6-9]\d{9}")
PRICE_BEFORE, PRICE_AFTER = (
    re.compile(r"(?:₹|rs\.?)\s*$", re.I),
    re.compile(r"\s*(?:rupees|rs\b|രൂപ|रुप|mg\b)", re.I),
)
REMEMBER_FOR = 2  # turns: "Tell me the OTP." "One second." "472913"


def hide_text(text: str) -> str:
    return _hide(text, bool(CUE.search(text)))


def hide_turns(turns: list[Turn]) -> list[Turn]:
    clean, since = [], REMEMBER_FOR + 1
    for turn in turns:
        since = 0 if CUE.search(f"{turn.original or ''}\n{turn.english or ''}") else since + 1
        near = since <= REMEMBER_FOR
        texts = {name: text and _hide(text, near) for name, text in turn if name != "role"}
        clean.append(turn.model_copy(update=texts))
    return clean


def _hide(text: str, near_a_cue: bool) -> str:
    def number(match: re.Match) -> str:
        digits = re.sub(r"\D", "", match[0])
        if PHONE.fullmatch(digits) and not (len(digits) == 12 and near_a_cue and "+" not in match[0]):
            return match[0]
        if len(digits) >= 12:
            return REMOVED
        price = PRICE_BEFORE.search(text[: match.start()]) or PRICE_AFTER.match(text, match.end())
        return REMOVED if near_a_cue and not price else match[0]

    def spoken(match: re.Match) -> str:
        length = 0
        for word in re.split(r"[\s,.-]+", match[0].lower()):
            length += {"double": 1, "ഡബിൾ": 1, "डबल": 1, "triple": 2, "ട്രിപ്പിൾ": 2, "ट्रिपल": 2}.get(word, 1)
        return REMOVED if length >= 12 or (near_a_cue and length != 10) else match[0]

    text = PASSWORD.sub(rf"\1{REMOVED}", text)
    text = SPOKEN.sub(spoken, NUMBER.sub(number, text))
    return MIXED.sub(REMOVED, text) if near_a_cue else text
