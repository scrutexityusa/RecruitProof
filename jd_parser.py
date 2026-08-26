"""
jd_parser.py — Lightweight Job Description Parser
=================================================

Extracts structured fields from free-form JD text so the MultiSignalRanker
has clean inputs. Uses regex + the shared canonical skill vocabulary — no LLM
call required for the base search.

Extracts:
  * title                 (first non-empty line that looks like a job title)
  * seniority             (intern|junior|mid|senior|staff|principal|director|...)
  * required_skills       (canonical names, from the requirements section)
  * nice_to_have
  * min_yoe               (from "X+ years" patterns)
  * location              (from "Location:" line)
  * remote_ok             (negation-aware)
  * sponsorship_available ("yes" | "no" | None — see below)

Negation handling
-----------------
The flag extractors used to detect *mention* rather than meaning, so
"This role is NOT remote" set `remote_ok = True`, and "We are unable to offer
visa sponsorship" set `visa_required = True`. The remote case had real ranking
impact: a truthy `remote_ok` short-circuits the location component of role-fit
to 1.0 for every candidate, silently deleting location from the score on any
JD that merely contained the word "remote".

Both now scan a window before the match for negation cues.

`visa_required` is gone. It was a boolean trying to express a three-state
fact, and nothing consumed it. `sponsorship_available` replaces it with
"yes" / "no" / None (unstated).

Skill extraction lives in `skills.py`, which knows that `c++` cannot be
matched with a trailing `\\b` and that the bare word "go" is usually a verb.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

from seniority import detect_seniority
from skills import CANONICAL_SKILLS, extract_skills

# Kept as a module-level name because external callers and docs reference it.
SKILL_GAZETTEER = CANONICAL_SKILLS

NICE_TO_HAVE_PATTERNS = [
    r"\bnice[- ]to[- ]have\b",
    r"\bbonus\b",
    r"\bpluses?\b",
    r"\bpreferred\b",
    r"\bideally\b",
    r"\bwill be a plus\b",
]

YOE_PATTERNS = [
    r"(\d+)\s*\+?\s*years?\s+(?:of\s+)?(?:professional\s+)?experience",
    r"(\d+)\s*\+?\s*years?\s+(?:of\s+)?(?:relevant\s+)?experience",
    r"(\d+)\s*\+?\s*yrs?\s+(?:of\s+)?experience",
    r"minimum\s+(?:of\s+)?(\d+)\s*\+?\s*years?",
    r"at least\s+(\d+)\s*\+?\s*years?",
]

REMOTE_PATTERNS = [r"\bremote\b", r"\bwork from home\b", r"\bwfh\b", r"\bfully distributed\b"]
SPONSORSHIP_PATTERNS = [r"\bvisa sponsorship\b", r"\bsponsor(?:ship)?\b", r"\bh1b\b", r"\bh-1b\b"]

#: Cues that invert the meaning of a match appearing shortly after them.
_NEGATION = re.compile(
    r"\b(?:not|no|non|never|cannot|can't|cant|unable|without|unfortunately|"
    r"don't|dont|does not|doesn't|doesnt|are not|aren't|is not|isn't|"
    r"ineligible|excluded?|precluded?)\b",
    re.IGNORECASE,
)

#: How far back to look for a negation cue, in characters.
_NEGATION_WINDOW = 45


def _is_negated(text: str, match_start: int) -> bool:
    """True if a negation cue appears shortly before `match_start`.

    The window stops at the previous sentence boundary so a negation in an
    unrelated earlier sentence doesn't leak forward.
    """
    left = text[max(0, match_start - _NEGATION_WINDOW) : match_start]
    # Trim to the current sentence/clause.
    for boundary in (". ", "! ", "? ", "\n"):
        idx = left.rfind(boundary)
        if idx != -1:
            left = left[idx + len(boundary) :]
    return bool(_NEGATION.search(left))


def _flag_with_negation(text: str, patterns: List[str]) -> Optional[bool]:
    """Detect a flag, honouring negation.

    Returns True if affirmed, False if explicitly negated, None if unstated.
    An explicit negation anywhere wins over an affirmative mention, since
    "Remote friendly, but this role is not remote" should not read as remote.
    """
    saw_affirmative = False
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            if _is_negated(text, m.start()):
                return False
            saw_affirmative = True
    return True if saw_affirmative else None


def _find_skills(text: str, gazetteer: Optional[List[str]] = None) -> List[str]:
    """Find canonical skills in text.

    `gazetteer` is accepted for backwards compatibility and ignored — the
    vocabulary lives in `skills.py` so the parser and the ranker cannot
    disagree about what a skill is called.
    """
    return extract_skills(text)


def parse_jd(jd_text: str) -> Dict:
    """Parse free-form JD text into a structured dict.

    Returns keys: title, seniority, required_skills, nice_to_have, min_yoe,
    location, remote_ok, sponsorship_available.
    """
    text = jd_text.strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    # --- title: first non-empty line that doesn't start with a label
    title = ""
    for line in lines:
        ll = line.lower()
        if any(
            ll.startswith(p)
            for p in (
                "about",
                "we are",
                "we're",
                "job description",
                "responsibilities",
                "requirements",
                "what you",
                "you will",
                "location:",
                "company:",
                "team:",
            )
        ):
            continue
        title = line.rstrip(":").strip()
        break

    # --- seniority (shared ladder; highest band in the title wins)
    seniority = detect_seniority(title)

    # --- skills (whole JD)
    all_skills = extract_skills(text)

    # --- split required vs nice-to-have by section
    nice_section_start = None
    for pat in NICE_TO_HAVE_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            nice_section_start = m.start()
            break
    if nice_section_start is not None:
        req_text = text[:nice_section_start]
        nice_text = text[nice_section_start:]
        required_skills = extract_skills(req_text)
        nice_to_have = extract_skills(nice_text)
        nice_to_have = [s for s in nice_to_have if s not in required_skills]
    else:
        # No nice-to-have section: top-N skills by appearance become required
        required_skills = all_skills[:8]
        nice_to_have = all_skills[8:]

    # --- min YoE
    min_yoe = None
    for pat in YOE_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            min_yoe = int(m.group(1))
            break

    # --- location
    location = ""
    loc_match = re.search(r"location\s*[:\-]\s*([^\n]+)", text, re.IGNORECASE)
    if loc_match:
        location = loc_match.group(1).strip()

    # --- remote / sponsorship flags (negation-aware)
    remote_flag = _flag_with_negation(text, REMOTE_PATTERNS)
    sponsorship_flag = _flag_with_negation(text, SPONSORSHIP_PATTERNS)
    sponsorship_available = (
        None if sponsorship_flag is None else ("yes" if sponsorship_flag else "no")
    )

    return {
        "title": title,
        "seniority": seniority,
        "required_skills": required_skills,
        "nice_to_have": nice_to_have,
        "min_yoe": min_yoe,
        "location": location,
        "remote_ok": bool(remote_flag),
        "sponsorship_available": sponsorship_available,
        "raw_text": text,
    }
