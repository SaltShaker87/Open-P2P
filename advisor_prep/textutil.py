"""Small text helpers shared by the extractor, the rule engine and search."""

from __future__ import annotations

import functools
import itertools
import re
from collections.abc import Iterable, Sequence

_WS = re.compile(r"\s+")
_NUM = re.compile(r"(?<![A-Za-z])\d+(?:\.\d+)?")
_DAY_REF = re.compile(r"\b(?:hospital\s+)?day\s*#?\s*(\d+)\b|\bD(\d+)\b|\bHD\s*#?\s*(\d+)\b", re.IGNORECASE)
# Letters re.IGNORECASE matches against ASCII ones although lower() does not turn them into that letter: İ ı ſ.
# (The Kelvin sign also matches "k", but lower() already maps it there.)
_ODD_FOLDS = re.compile("[\u0130\u0131\u017f]")


def norm(text: str) -> str:
    return _WS.sub(" ", text).strip()


def norm_lower(text: str) -> str:
    return norm(text).lower()


def find_quote(quote: str, text: str) -> tuple[int, int] | None:
    """Locate a quote in source text, tolerant only of whitespace and case differences.

    Returns (start, end) offsets in the original text, or None if the quote is not verbatim.
    """
    q = norm_lower(quote)
    if not q:
        return None
    # Build a whitespace-collapsed copy of the text with an index map back to the original.
    chars: list[str] = []
    index: list[int] = []
    prev_space = True
    for i, ch in enumerate(text):
        if ch.isspace():
            if prev_space:
                continue
            chars.append(" ")
            index.append(i)
            prev_space = True
        else:
            chars.append(ch.lower())
            index.append(i)
            prev_space = False
    collapsed = "".join(chars)
    pos = collapsed.find(q)
    if pos < 0:
        return None
    start = index[pos]
    end = index[pos + len(q) - 1] + 1
    return start, end


# Bounded: most terms come from config, but the draft checker also passes names the agent wrote.
@functools.lru_cache(maxsize=4096)
def term_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term.lower()).replace(r"\ ", r"\s+")
    left = r"(?<![a-z0-9])" if term[:1].isalnum() else ""
    right = r"(?![a-z0-9])" if term[-1:].isalnum() else ""
    return re.compile(left + escaped + right, re.IGNORECASE)


@functools.lru_cache(maxsize=4096)
def _first_word(term: str) -> str | None:
    """The literal text term_pattern(term) cannot match without; None if it is not plain ASCII."""
    head = term.lower().split(" ", 1)[0]
    return head if head.isascii() else None


def _may_match(text: str, low: str, term: str) -> bool:
    """Cheap test before running term_pattern(term) over text: False only when it cannot possibly match.

    low is text.lower(). A non-ASCII first word, or text holding one of the odd case folds, goes to the regex.
    """
    head = _first_word(term)
    return head is None or head in low or (not text.isascii() and _ODD_FOLDS.search(text) is not None)


def contains_term(text: str, term: str) -> bool:
    return _may_match(text, text.lower(), term) and term_pattern(term).search(text) is not None


def contains_any(text: str, terms: Iterable[str]) -> bool:
    return any(contains_term(text, t) for t in terms)


def prefix_match(text: str, terms: Iterable[str]) -> bool:
    """Terms match as word prefixes ("transfus" matches "transfusion")."""
    low = text.lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(t.lower()), low) for t in terms)


def numbers_in(text: str) -> set[str]:
    out = set()
    for m in _NUM.finditer(text):
        v = m.group(0)
        out.add(v.rstrip("0").rstrip(".") if "." in v else v)
    return out


def day_refs(text: str) -> list[int]:
    days = []
    for m in _DAY_REF.finditer(text):
        g = next(x for x in m.groups() if x)
        days.append(int(g))
    return days


def strip_day_refs(text: str) -> str:
    return _DAY_REF.sub(" ", text)


@functools.lru_cache(maxsize=1024)
def _longest_first(terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted({t.lower() for t in terms}, key=len, reverse=True))


def found_terms(text: str, terms: Iterable[str], negation_cues: Iterable[str] = ()) -> set[str]:
    """Return terms present in text. Longer terms win; negated mentions are skipped."""
    low = text.lower()
    taken: list[tuple[int, int]] = []
    out: set[str] = set()
    cues = _longest_first(tuple(negation_cues))
    for term in _longest_first(tuple(terms)):
        if not _may_match(low, low, term):
            continue
        for m in term_pattern(term).finditer(low):
            s, e = m.span()
            if any(s < te and e > ts for ts, te in taken):
                continue
            taken.append((s, e))
            if cues and _negated(low, s, cues):
                continue
            out.add(term)
    return out


def _negated(low: str, start: int, cues: Sequence[str]) -> bool:
    # Look back within the same clause (up to 6 words).
    window = low[max(0, start - 60) : start]
    window = re.split(r"[.;:\n]|\bbut\b|\bwith\b", window)[-1]
    words = window.split()[-6:]
    tail = " ".join(words)
    for cue in cues:
        if cue == "?":
            if "?" in tail:
                return True
            continue
        if re.search(r"(?<![a-z])" + re.escape(cue) + r"(?![a-z])", tail):
            return True
    return False


def split_sentences(text: str) -> list[tuple[int, int, str]]:
    """Split note text into sentence-like spans: by line, then at ". " / "! " / "? " boundaries."""
    spans: list[tuple[int, int, str]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        line_start = offset
        offset += len(line)
        body = line.rstrip("\n")
        cuts = [0] + [m.end() for m in re.finditer(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'])", body)] + [len(body)]
        for a, b in itertools.pairwise(cuts):
            piece = body[a:b]
            stripped = piece.strip()
            if not stripped:
                continue
            s = line_start + a + (len(piece) - len(piece.lstrip()))
            spans.append((s, s + len(stripped), stripped))
    return _merge_abbrev(spans, text)


_ABBREV_END = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|vs|approx|e\.g|i\.e|No|St)\.$", re.IGNORECASE)


def _merge_abbrev(spans: list[tuple[int, int, str]], text: str) -> list[tuple[int, int, str]]:
    merged: list[tuple[int, int, str]] = []
    for s, e, t in spans:
        if merged:
            ps, pe, pt = merged[-1]
            if "\n" not in text[pe:s] and _ABBREV_END.search(pt):
                merged[-1] = (ps, e, text[ps:e])
                continue
        merged.append((s, e, t))
    return merged
