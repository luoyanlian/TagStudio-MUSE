# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePath

_TAG_TERM = re.compile(r'"((?:[^"\\]|\\.)*)"(?=\s|$)|(\S+)')
_ESCAPE = re.compile(r'\\(["\\])')


def _tag_terms(query: str) -> str:
    return query[1:-1] if query.startswith("[") and query.endswith("]") else query


def exact_tag_names(query: str) -> set[str]:
    return {
        name.casefold()
        for quoted, plain in _TAG_TERM.findall(_tag_terms(query))
        if (name := plain or _ESCAPE.sub(r"\1", quoted))
    }


def _format_tag_term(name: str) -> str:
    if any(character.isspace() for character in name) or name.startswith(('"', "[")):
        escaped = name.replace("\\", "\\\\").replace('"', r"\"")
        return f'"{escaped}"'
    return name


def toggle_search_tag(query: str, name: str, checked: bool) -> str:
    """Add or remove a literal tag term while preserving the other terms."""
    if not name:
        return query

    stripped = query.strip()
    terms = _tag_terms(stripped)
    offset = len(query) - len(query.lstrip()) + int(terms != stripped)
    folded = name.casefold()
    matches = [
        match
        for match in _TAG_TERM.finditer(terms)
        if (match[2] or _ESCAPE.sub(r"\1", match[1])).casefold() == folded
    ]
    if checked:
        if matches:
            return query
        updated = f"{terms.rstrip()} {_format_tag_term(name)}".lstrip()
    else:
        if not matches:
            return query
        parts: list[str] = []
        start = 0
        for match in matches:
            parts.append(terms[start : match.start()])
            start = match.end()
            while start < len(terms) and terms[start].isspace():
                start += 1
        parts.append(terms[start:])
        updated = "".join(parts).strip()
    return f"{query[:offset]}{updated}{query[offset + len(terms) :]}"


def highlight_spans(text: str, terms: Iterable[str]) -> list[tuple[int, int]]:
    """Return merged, half-open character spans of the case-insensitive literal matches."""
    folded = text.casefold()
    original_positions = [
        index for index, character in enumerate(text) for _ in character.casefold()
    ]
    matches: list[tuple[int, int]] = []
    for term in {term.casefold() for term in terms if term}:
        start = folded.find(term)
        while start >= 0:
            end = start + len(term) - 1
            matches.append((original_positions[start], original_positions[end] + 1))
            start = folded.find(term, start + 1)

    merged: list[tuple[int, int]] = []
    for start, end in sorted(matches):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


@lru_cache(maxsize=16)
def _term_counts(term: str) -> Counter[str]:
    return Counter(term)


def filename_search_rank(filename: str, term: str, exact: bool) -> int:
    """Rank a filename against a case-folded, nonempty search term."""
    folded = filename.casefold()
    if term in folded:
        path = PurePath(folded)
        if term == path.stem or (exact and term in (path.suffix, path.suffix.lstrip("."))):
            return len(term) + 3
        return len(term) + 2
    if exact:
        return 0

    position = -1
    for character in term:
        position = folded.find(character, position + 1)
        if position < 0:
            break
    else:
        return len(term) + 1

    # A character in the name can satisfy only one occurrence in the query.
    return (_term_counts(term) & Counter(folded)).total()


@dataclass(frozen=True)
class TagSearchEdit:
    prefix: str
    term: str
    suffix: str
    selected: set[str]

    def complete(self, name: str) -> str:
        suffix = self.suffix.lstrip()
        return f"{self.prefix}{_format_tag_term(name)} {suffix}"


def tag_search_edit(query: str, cursor: int) -> TagSearchEdit:
    terms = _tag_terms(query)
    offset = int(terms != query)
    active = min(max(0, cursor - offset), len(terms))
    start = end = active
    term = ""
    for match in _TAG_TERM.finditer(terms):
        if match.start() <= active <= match.end():
            start, end = match.span()
            if match[1] is not None:
                term = _ESCAPE.sub(r"\1", match[1])
            elif match[2].startswith('"') and '"' not in match[2][1:]:
                end = len(terms)
                term = _ESCAPE.sub(r"\1", terms[start + 1 : end])
            else:
                term = match[2]
            break

    selected = exact_tag_names(f"{terms[:start]} {terms[end:]}")
    return TagSearchEdit(query[: start + offset], term, query[end + offset :], selected)


def valid_user_tag_name(name: str) -> bool:
    return bool(name) and not any(character.isspace() for character in name)
