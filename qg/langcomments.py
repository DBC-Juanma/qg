"""Comments of the sources of the language table (`qg.languages`), by one table-driven lexer."""

import bisect
import re
from functools import cache

from qg.languages import LANGUAGES, Language
from qg.util import die

NESTED, COMMENT, STRING = range(3)
SHEBANG = "#!"
ATTRIBUTE = "#!["
NEWLINE = re.compile("\n")


def language_of(name: str) -> Language:
    """Returns the row of the table whose suffixes path `name` ends with; exits without one."""
    for language in LANGUAGES:
        if name.endswith(language.suffixes):
            return language
    die(f"{name}: no row of qg.languages reads it")


@cache
def _scanner(language: Language) -> tuple[re.Pattern[str], tuple[int, ...]]:
    """Returns the regex of every token start of `language` and the kind of each alternative."""
    found: list[tuple[int, str]] = []
    if language.nested is not None:
        found.append((NESTED, re.escape(language.nested[0])))
    if language.block is not None:
        found.append((COMMENT, language.block))
    found += [(COMMENT, f"{re.escape(token)}[^\\n]*") for token in language.line]
    found += [(STRING, pattern) for pattern in language.strings]
    joined = "|".join(f"(?P<t{index}>{pattern})" for index, (_, pattern) in enumerate(found))
    return re.compile(joined), tuple(kind for kind, _ in found)


@cache
def _delimiters(language: Language) -> re.Pattern[str]:
    """Returns the regex of either delimiter of `language`'s nesting block comment."""
    opening, closing = language.nested or ("", "")
    return re.compile(f"{re.escape(opening)}|{re.escape(closing)}")


def _nested_end(text: str, start: int, language: Language) -> int:
    """Returns the offset after the nesting block comment opened at `start`, or the text's end."""
    opening = language.nested[0] if language.nested else ""
    depth = 0
    for found in _delimiters(language).finditer(text, start):
        depth += 1 if found.group() == opening else -1
        if depth == 0:
            return found.end()
    return len(text)


def comment_spans(text: str, language: Language) -> list[tuple[int, int]]:
    """Returns the (start, end) offsets of every comment of `text`, a line-1 shebang excluded."""
    scanner, kinds = _scanner(language)
    pos = 0
    if text.startswith(SHEBANG) and not text.startswith(ATTRIBUTE):
        newline = text.find("\n")
        pos = len(text) if newline < 0 else newline
    spans: list[tuple[int, int]] = []
    while (found := scanner.search(text, pos)) is not None:
        kind = next(kind for index, kind in enumerate(kinds) if found.start(f"t{index}") >= 0)
        end = _nested_end(text, found.start(), language) if kind == NESTED else found.end()
        if kind != STRING:
            spans.append((found.start(), end))
        pos = max(end, found.start() + 1)
    return spans


def comment_lines(text: str, name: str) -> list[int]:
    """Returns the lines of `text` (path `name`) holding a comment that must not be added."""
    language = language_of(name)
    doc = re.compile(language.doc) if language.doc else None
    pragma = re.compile(language.pragma) if language.pragma else None
    newlines = [found.start() for found in NEWLINE.finditer(text)]
    counted: set[int] = set()
    documented: set[int] = set()
    for start, end in comment_spans(text, language):
        body = text[start:end]
        if pragma is not None and pragma.match(body):
            continue
        first = bisect.bisect_left(newlines, start) + 1
        last = bisect.bisect_left(newlines, max(start, end - 1)) + 1
        lines = documented if doc is not None and doc.match(body) else counted
        lines.update(range(first, last + 1))
    counted.update(line for line in documented if {line - 1, line + 1} & documented)
    return sorted(counted)
