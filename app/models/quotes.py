"""Did somebody really say this? 105B sometimes invents, so what it reports must be found in what was said."""

import re
import unicodedata
from difflib import SequenceMatcher

from app.contracts import Turn

ENOUGH = 0.75  # of the quote's letters must be found in one turn: speech is spelled in many ways
SMALL = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen"
    " seventeen eighteen nineteen"
).split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
WORDS = {word: n for n, word in enumerate(SMALL)} | {word: 10 * n for n, word in enumerate(TENS, 2)}
SCALES = {"hundred": 100, "thousand": 1000, "lakh": 100_000}
DAYS = set("monday tuesday wednesday thursday friday saturday sunday today tomorrow".split())


def find(quote: str | None, turns: list[Turn], role: str) -> int | None:
    """The number (from 1) of the turn that holds most of the quote, in either language."""
    wanted = _plain(quote or "")
    if len(wanted) < 2:
        return None
    best, where = 0.0, None
    for number, turn in enumerate(turns, 1):
        if turn.role != role:
            continue
        texts = [_plain(text) for text in (turn.original, turn.english) if text]
        share = max([_share(wanted, text) for text in texts] + [_share_by_word(quote, texts)])
        if share > best:
            best, where = share, number
    if best < ENOUGH:  # what she wants in one turn, how many in the next
        both = [[turn.original or "", turn.english or ""] for turn in turns if turn.role == role]
        whole = [_plain("".join(texts)) for texts in zip(*both, strict=True)]
        best = max((_share(wanted, text) for text in whole), default=0)
    return where if best >= ENOUGH else None


def is_whole(quote: str, turn: Turn) -> bool:
    """The quote holds the turn from start to end, not a part of it."""
    return any(
        _share(_plain(text), _plain(quote)) >= ENOUGH for text in (turn.original, turn.english) if text
    )


def same_thing(new: str, old: str) -> bool:
    """The new text only repeats the old one: the same words, and no other number."""
    return numbers(new) <= numbers(old) and _share(_plain(new), _plain(old)) >= ENOUGH


def said_amount(rupees: float | None, turns: list[Turn], role: str) -> bool:
    return rupees is not None and rupees in numbers(_everything(turns, role))


def said_when(when: str | None, turns: list[Turn], role: str) -> bool:
    """Every day and number in it was said. "tomorrow by 5 pm" needs "tomorrow" and 5."""
    if not when:
        return False
    said = _everything(turns, role)
    days = DAYS & set(re.findall(r"[a-z]+", when.lower()))
    return days <= set(re.findall(r"[a-z]+", said.lower())) and numbers(when) <= numbers(said)


def numbers(text: str) -> set[float]:
    """Numbers in digits, with or without commas, and in English words: "four hundred and eighty"."""
    found = {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
    total = part = 0
    open_number = False
    for word in [*re.findall(r"[a-z]+", text.lower()), "."]:
        if word in WORDS:
            if open_number and (part % 10 or not part or WORDS[word] >= 10) and part % 100:
                found.add(float(total + part))  # "five, six": two numbers
                total = part = 0
            part, open_number = part + WORDS[word], True
        elif word in SCALES and open_number:
            if SCALES[word] == 100:
                part *= 100
            else:
                total, part = total + part * SCALES[word], 0
        elif word != "and" and open_number:
            found.add(float(total + part))
            total, part, open_number = 0, 0, False
    return found


def _everything(turns: list[Turn], role: str) -> str:
    return "\n".join(f"{turn.original or ''}\n{turn.english or ''}" for turn in turns if turn.role == role)


def _plain(text: str) -> str:
    """Letters, marks and digits only."""
    text = unicodedata.normalize("NFC", text.casefold())
    return "".join(c for c in text if unicodedata.category(c)[0] in "LMN")


def _share_by_word(quote: str, texts: list[str]) -> float:
    """For a quote that writes some words in the other script: "എന്റെ Telma" where she said "എന്റെ ടെൽമ"."""
    words = [word for word in map(_plain, quote.split()) if word]
    found = [word for word in words if any(_share(word, text) >= ENOUGH for text in texts)]
    return sum(map(len, found)) / max(1, sum(map(len, words)))


def _share(wanted: str, text: str) -> float:
    if wanted in text:
        return 1.0
    blocks = SequenceMatcher(None, wanted, text, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size >= 3) / len(wanted)
