"""Optional, bounded query expansion for the unicode61 chunk index."""

from __future__ import annotations

import itertools
import re
import sqlite3

# Inflectional endings only. Keep the unmodified word as a possible stem too.
_RU_ENDINGS = """
иями иях иям ием ией ию ия ии
ами ями ах ях ам ям ом ем ей ой ов ев
ого его ому ему ыми ими ую юю ая яя ое ее ый ий ые ие ых их ым им
ать ять ить еть ал ял ил ел ала яла ила ела али яли или ели
ает яет ают яют аем яем аешь яешь аете яете ит ят ишь ите
а я е и ы о у ю ь
""".split()
_WORD = re.compile(r"[^\W_]+(?:[-'][^\W_]+)*")
_MAX_ADDITIONS = 60
_SCAN_LIMIT = 1024


def _stems(word: str) -> set[str]:
    stems = {word}
    if re.fullmatch("[а-я]+", word):
        stems.update(word[:-len(end)] for end in _RU_ENDINGS
                     if word.endswith(end) and len(word) - len(end) >= 3)
        # Genitive plurals with a fleeting vowel, e.g. поставки / поставок.
        if len(word) >= 6 and word.endswith(("ок", "ек")):
            stems.add(word[:-2] + "к")
    elif re.fullmatch("[a-z]+", word):
        if word.endswith("ies"):
            stems.add(word[:-3] + "y")
        for end in ("s", "es", "ed", "ing"):
            if not word.endswith(end):
                continue
            base = word[:-len(end)]
            if len(base) >= 3:
                stems.add(base)
                if end in ("ed", "ing"):
                    stems.add(base + "e")
                    if len(base) >= 4 and base[-1] == base[-2]:
                        stems.add(base[:-1])
    return stems


def _one_edit(a: str, b: str) -> bool:
    """Single insertion, deletion, substitution or adjacent transposition."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    for i, char in enumerate(a):
        if char != b[i]:
            if len(a) < len(b):
                return a[i:] == b[i + 1:]
            return (a[i + 1:] == b[i + 1:] or
                    (a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:]))
    return len(a) != len(b)


def _synonym_map(data: dict) -> dict[str, list[str]]:
    if not isinstance(data, dict) or len(data) > 5000:
        raise ValueError("Synonyms must be a JSON object with up to 5000 entries.")
    result = {}
    for key, values in data.items():
        if not isinstance(key, str) or len(key) > 128 or not _WORD.fullmatch(key):
            raise ValueError("Each synonym key must be a single term of up to 128 characters.")
        if not isinstance(values, list) or not 1 <= len(values) <= 16:
            raise ValueError("Each synonym value must be an array of 1 to 16 phrases.")
        for phrase in values:
            if (not isinstance(phrase, str) or len(phrase) > 128 or
                    not _WORD.search(phrase) or '"' in phrase or "\x00" in phrase):
                raise ValueError("Synonyms must contain words and be at most 128 characters, without double quotes or NUL.")
        result[key.casefold()] = values
    return result


def _matches(connection: sqlite3.Connection, word: str, morphology: bool, fuzzy: bool) -> list[str]:
    if len(word) > 64 or not re.fullmatch("[а-яё]+|[a-z]+", word):
        return []
    normalized = word.replace("ё", "е")
    stems = _stems(normalized) if morphology else set()
    fuzzy = fuzzy and len(word) >= 5
    if not stems and not fuzzy:
        return []
    width = min(len(word), 2 if fuzzy else min(map(len, stems)), 4)
    starts = itertools.product(*("её" if c == "е" else c for c in normalized[:width]))
    candidates = []
    for chars in starts:
        prefix = "".join(chars)
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        rows = connection.execute(
            "SELECT term, doc FROM temp.doc_index_vocab WHERE term >= ? AND term < ? LIMIT ?",
            (prefix, upper, _SCAN_LIMIT),
        )
        for candidate, count in rows:
            if candidate == word or len(candidate) > 70 or not candidate.isalpha():
                continue
            other = candidate.replace("ё", "е")
            if stems and (normalized == other or stems.intersection(_stems(other))):
                priority = 0 if normalized == other else 1
            elif fuzzy and _one_edit(normalized, other):
                priority = 2
            else:
                continue
            candidates.append((priority, -count, candidate))
    return [term for _, _, term in sorted(candidates)[:12]]


def expand_terms(connection: sqlite3.Connection, terms: list[str], *,
                 morphology: bool, fuzzy: bool, synonyms: dict) -> list[str]:
    """Return original terms followed by literal alternatives for an OR query."""
    mapping = _synonym_map(synonyms)
    if len(terms) > 20:
        raise ValueError("Query expansion accepts up to 20 terms.")
    result = {term.casefold(): term for term in terms}
    originals = list(result)
    try:
        if morphology or fuzzy:
            connection.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS temp.doc_index_vocab "
                "USING fts5vocab(main, chunks_fts, 'row')"
            )
        alternatives = []
        for word in originals:
            matches = _matches(connection, word, morphology, fuzzy) if morphology or fuzzy else []
            alternatives.append([*mapping.get(word, []), *matches])
        # Round-robin so one common term cannot consume the entire budget.
        for group in itertools.zip_longest(*alternatives):
            for value in group:
                if value:
                    result.setdefault(value.casefold(), value)
                    if len(result) >= len(originals) + _MAX_ADDITIONS:
                        return list(result.values())
    except sqlite3.Error as exc:
        raise ValueError(f"Unable to read FTS5 vocabulary for query expansion: {exc}") from exc
    return list(result.values())

