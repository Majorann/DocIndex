"""Heuristic assessment of extracted text."""

import re
import unicodedata


_RU_LETTERS = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
_UTF8_AS_CP1251 = frozenset(
    letter.encode("utf-8").decode("cp1251", errors="replace")
    for letter in _RU_LETTERS + _RU_LETTERS.lower()
)
_UTF8_AS_LATIN = re.compile(r"[ÂÃÐÑ][\u0080-\u00bf\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u0192\u02c6\u02dc\u2000-\u206f\u20ac\u2122]")
_TABLE_MARKS = frozenset("-—–_=+|:.,;/\\*#│─┌┐└┘┼├┤┬┴═║╔╗╚╝╬")
_FORMAT_MARKS = frozenset("\ufeff\u200b\u200c\u200d\u200e\u200f\u2060\u00ad")
_LAYOUT_CONTROLS = frozenset("\t\n\r\f\v")


def _language(latin: int, cyrillic: int, letters: int) -> str:
    if not letters or (latin + cyrillic) * 2 < letters:
        return "unknown"
    if latin and cyrillic:
        if min(latin, cyrillic) >= 2 and min(latin, cyrillic) * 10 >= latin + cyrillic:
            return "mixed"
    return "ru" if cyrillic > latin else "en"


def analyze_text(text: str) -> dict:
    """Return heuristic issues, inferred language, a 0–100 score, and counts."""
    visible = letters = latin = cyrillic = digits = replacements = unreadable = 0
    mojibake_pairs = current_pairs = longest_pair_run = 0
    repeated = current_run = 0
    previous = ""
    pair_end = -2
    for index, character in enumerate(text):
        if index and index > pair_end + 1:
            pair = previous + character
            if pair in _UTF8_AS_CP1251 or _UTF8_AS_LATIN.fullmatch(pair):
                current_pairs = current_pairs + 1 if pair_end == index - 2 else 1
                longest_pair_run = max(longest_pair_run, current_pairs)
                mojibake_pairs += 1
                pair_end = index

        category = unicodedata.category(character)
        if character == "\ufffd":
            replacements += 1
        if character not in _LAYOUT_CONTROLS and character not in _FORMAT_MARKS:
            if category in {"Cc", "Cf", "Cs", "Co", "Cn"}:
                unreadable += 1
            if not character.isspace():
                visible += 1

        if character.isalpha():
            letters += 1
            name = unicodedata.name(character, "")
            latin += name.startswith("LATIN ")
            cyrillic += name.startswith("CYRILLIC ")
        elif character.isdigit():
            digits += 1

        if character == previous:
            current_run += 1
        else:
            if (
                current_run >= 8
                and previous not in _TABLE_MARKS
                and not previous.isspace()
                and not previous.isdigit()
            ):
                repeated += current_run
            current_run = 1
        previous = character

    if (
        current_run >= 8
        and previous not in _TABLE_MARKS
        and not previous.isspace()
        and not previous.isdigit()
    ):
        repeated += current_run

    metrics = {
        "characters": len(text),
        "visible_characters": visible,
        "letters": letters,
        "latin_letters": latin,
        "cyrillic_letters": cyrillic,
        "digits": digits,
        "replacement_characters": replacements,
        "unreadable_characters": unreadable,
        "mojibake_pairs": mojibake_pairs,
        "repeated_characters": repeated,
    }
    issues = []
    score = 100
    if not visible and not unreadable:
        issues.append("empty_text")
        score = 0
    elif letters + digits <= 1 and visible <= 4 and not (visible == digits == 1):
        issues.append("suspiciously_short")
        score -= 40
    if replacements or longest_pair_run >= 3:
        issues.append("encoding_damage")
        score -= 50
    if unreadable and (unreadable >= 3 or unreadable * 20 >= visible):
        issues.append("unreadable_characters")
        score -= 35
    if repeated >= 8 and repeated * 4 >= visible:
        issues.append("repetitive_noise")
        score -= 35

    return {
        "issues": issues,
        "language": _language(latin, cyrillic, letters),
        "score": max(0, score),
        "metrics": metrics,
    }
