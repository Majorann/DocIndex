"""Compile explicit Boolean queries to the restricted FTS5 MATCH grammar."""

import re
import unicodedata


_TOKEN = re.compile(r'"(?:[^"]|"")*"\*?|[()]|[^\s"()*]+\*?')
_WORD = re.compile(r"[^\W_]+(?:[-'][^\W_]+)*\*?")
_NEAR = re.compile(r"NEAR(?:/([0-9]{1,4}))?", re.IGNORECASE | re.ASCII)
_OPERATORS = {"AND", "OR", "NOT"}


def _tokens(query: str) -> list[str]:
    tokens = []
    position = 0
    while position < len(query):
        if query[position].isspace():
            position += 1
            continue
        match = _TOKEN.match(query, position)
        if not match:
            raise ValueError(f"Unmatched quote or misplaced '*' at character {position + 1}")
        tokens.append(match.group())
        position = match.end()
    return tokens


class _Expression:
    def __init__(self, query: str):
        self.tokens = iter(_tokens(query))
        self.current = next(self.tokens, "")
        self.operands = 0

    def advance(self) -> str:
        token = self.current
        self.current = next(self.tokens, "")
        return token

    def phrase(self) -> str:
        token = self.advance()
        if not token or token in ("(", ")") or token.upper() in _OPERATORS or _NEAR.fullmatch(token):
            raise ValueError("Expected a word or quoted phrase")
        self.operands += 1
        if self.operands > 64:
            raise ValueError("Search expressions allow up to 64 words or phrases")
        # All literals are quoted. Only the optional final '*' is FTS syntax.
        if token.startswith('"'):
            if not any(unicodedata.category(char)[0] in "LN" for char in token):
                raise ValueError("A phrase must contain a letter or number")
            return token
        if not _WORD.fullmatch(token):
            raise ValueError("Quote phrases containing punctuation or check the NEAR distance")
        word = token.removesuffix("*")
        return f'"{word}"' + ("*" if token.endswith("*") else "")

    def primary(self, depth: int) -> str:
        if self.current == "(":
            if depth >= 16:
                raise ValueError("Search expressions allow up to 16 nested groups")
            self.advance()
            group = self.boolean(depth + 1)
            if self.advance() != ")":
                raise ValueError("Expected ')' after search expression")
            return f"({group})"
        left = self.phrase()
        near = _NEAR.fullmatch(self.current)
        if not near:
            return left
        self.advance()
        distance = int(near.group(1) or "10")
        if distance > 1000:
            raise ValueError("NEAR distance must be between 0 and 1000")
        return f"NEAR({left} {self.phrase()}, {distance})"

    def boolean(self, depth: int = 0) -> str:
        # FTS5 already gives binary NOT higher precedence than AND, then OR.
        parts = [self.primary(depth)]
        while self.current.upper() in _OPERATORS:
            operator = self.advance().upper()
            if operator == "AND" and self.current.upper() == "NOT":
                self.advance()
                operator = "NOT"
            parts.extend((operator, self.primary(depth)))
        return " ".join(parts)


def compile_expression(query: str) -> str:
    """Return a MATCH parameter for an explicit query, raising ValueError on invalid input."""
    if not isinstance(query, str) or "\x00" in query or len(query) > 4096:
        raise ValueError("Expected a search expression of up to 4096 characters without NUL")
    parser = _Expression(query)
    result = parser.boolean()
    if parser.current:
        raise ValueError("Expected an explicit Boolean operator or end of expression")
    return result
