"""The languages whose comments `qg.langcomments` reads, data only; Python and TS/JS lex apart."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Language:
    """One language: its suffixes, comment tokens and regexes, literal regexes, doc and pragma."""

    name: str
    suffixes: tuple[str, ...]
    line: tuple[str, ...]
    block: str | None
    nested: tuple[str, str] | None
    strings: tuple[str, ...]
    doc: str | None
    pragma: str | None


LANGUAGES = (
    Language(
        name="rust",
        suffixes=(".rs",),
        line=("//",),
        block=None,
        nested=("/*", "*/"),
        strings=(
            r'(?<![\w])[bc]?r(?P<hashes>#*)"[\s\S]*?(?:"(?P=hashes)|\Z)',
            r'"(?:[^"\\]|\\[\s\S])*"?',
            r"'(?:\\.[^'\n]{0,9}|[^'\\\n])'",
        ),
        doc=r"///(?!/)|//!|/\*\*(?![*/])|/\*!",
        pragma=None,
    ),
    Language(
        name="luau",
        suffixes=(".luau", ".lua"),
        line=("--",),
        block=r"--\[(?P<level>=*)\[[\s\S]*?(?:\](?P=level)\]|\Z)",
        nested=None,
        strings=(
            r"\[(?P<text>=*)\[[\s\S]*?(?:\](?P=text)\]|\Z)",
            r'"(?:[^"\\\n]|\\[\s\S])*"?',
            r"'(?:[^'\\\n]|\\[\s\S])*'?",
            r"`(?:[^`\\]|\\[\s\S])*`?",
        ),
        doc=r"---(?!-)",
        pragma=r"--!(?:strict|nonstrict|nocheck|native)\b",
    ),
    Language(
        name="go",
        suffixes=(".go",),
        line=("//",),
        block=r"/\*[\s\S]*?(?:\*/|\Z)",
        nested=None,
        strings=(
            r"`[^`]*`?",
            r'"(?:[^"\\\n]|\\.)*"?',
            r"'(?:[^'\\\n]|\\.)*'?",
        ),
        doc=None,
        pragma=r"//(?:go:|nolint\b)",
    ),
)

SUFFIXES = tuple(suffix for language in LANGUAGES for suffix in language.suffixes)

UNREAD = (
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hpp",
    ".hh",
    ".m",
    ".mm",
    ".java",
    ".kt",
    ".kts",
    ".scala",
    ".swift",
    ".cs",
    ".fs",
    ".rb",
    ".php",
    ".pl",
    ".sh",
    ".bash",
    ".zsh",
    ".ps1",
    ".zig",
    ".nim",
    ".dart",
    ".ex",
    ".exs",
    ".erl",
    ".hs",
    ".ml",
    ".clj",
    ".r",
    ".jl",
    ".vue",
    ".svelte",
    ".sql",
    ".tf",
)
