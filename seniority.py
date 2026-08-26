"""
seniority.py — Shared Seniority Detection
=========================================

One seniority ladder, used by both `jd_parser` (to band a job description)
and `ranker` (to band a candidate's current title).

Why this module exists
----------------------
`ranker.py` and `jd_parser.py` each carried their own SENIORITY_KEYWORDS, and
they disagreed: the parser mapped `lead -> senior` and `head of -> director`;
the ranker had neither but added `ii -> mid`, `iii -> senior` and
`head -> director`. The same title could be assigned two different bands
depending on which module asked.

Both also scanned their keyword list in declaration order and returned the
first hit rather than the most specific one, so "Sr. Staff Engineer" matched
`sr` and resolved to senior (band 5) instead of staff (band 6). Since
seniority is 30% of role-fit and a two-band gap drops that sub-score from 1.0
to 0.3, a mis-banded staff engineer lost ~0.14 of final score against an exact
match — enough to reorder a tight shortlist.

Matching here is highest-band-first, so the most senior signal in a title wins.
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

#: Canonical band -> ordinal. Higher is more senior.
SENIORITY_BANDS: Dict[str, int] = {
    "intern": 1,
    "junior": 2,
    "associate": 3,
    "mid": 4,
    "senior": 5,
    "staff": 6,
    "principal": 7,
    "director": 8,
    "vp": 9,
    "cto": 10,
}

DEFAULT_BAND = "mid"

# Surface forms mapped to bands. Order in this list does not matter — lookup
# sorts by band descending, then by pattern length descending, so the most
# senior and most specific signal in a title wins.
_KEYWORDS: List[Tuple[str, str]] = [
    ("intern", "intern"),
    ("internship", "intern"),
    ("junior", "junior"),
    ("jr", "junior"),
    ("entry level", "junior"),
    ("associate", "associate"),
    ("mid", "mid"),
    ("mid level", "mid"),
    ("ii", "mid"),
    ("senior", "senior"),
    ("sr", "senior"),
    ("iii", "senior"),
    ("lead", "senior"),
    ("tech lead", "senior"),
    ("team lead", "senior"),
    ("staff", "staff"),
    ("principal", "principal"),
    ("distinguished", "principal"),
    ("fellow", "principal"),
    ("director", "director"),
    ("head of", "director"),
    ("head", "director"),
    ("vp", "vp"),
    ("vice president", "vp"),
    ("svp", "vp"),
    ("cto", "cto"),
    ("chief", "cto"),
    ("cpo", "cto"),
    ("ceo", "cto"),
]

# Sort once: highest band first, then longest surface form first so
# "head of" is tried before "head" and "vice president" before "vp".
_ORDERED: List[Tuple[re.Pattern, str]] = [
    (re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE), band)
    for kw, band in sorted(
        _KEYWORDS,
        key=lambda kb: (-SENIORITY_BANDS[kb[1]], -len(kb[0])),
    )
]


def detect_seniority(title: str) -> str:
    """Return the seniority band for a job or candidate title.

    Highest band wins: "Sr. Staff Engineer" is staff, not senior. Titles with
    no recognizable signal return DEFAULT_BAND.
    """
    if not title:
        return DEFAULT_BAND
    for pattern, band in _ORDERED:
        if pattern.search(title):
            return band
    return DEFAULT_BAND


def band_ordinal(band: str) -> int:
    """Ordinal for a band name, defaulting to the mid rung."""
    return SENIORITY_BANDS.get(band, SENIORITY_BANDS[DEFAULT_BAND])


def band_proximity(a: str, b: str) -> float:
    """Score how close two bands are, in [0, 1]. 1.0 is an exact match."""
    delta = abs(band_ordinal(a) - band_ordinal(b))
    if delta == 0:
        return 1.0
    if delta == 1:
        return 0.7
    if delta == 2:
        return 0.3
    return 0.0
