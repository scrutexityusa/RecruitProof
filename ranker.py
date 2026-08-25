"""
ranker.py — Multi-Signal Ranking Layer
=====================================

The single most important file in the system. Cosine similarity alone is not
enough to rank 1M candidates — keyword-stuffed resumes win. Instead we layer
five orthogonal signals and rescale to a 0-10 score so the recruiter sees a
familiar rubric.

Signals (each in [0, 1]):
  1. Semantic   40%  — similarity between the JD and the resume embedding
  2. Role-Fit   20%  — title match + seniority band + location + years
  3. Skills     15%  — canonical skill overlap with the JD's requirements
  4. Behavioral 15%  — recency of activity, response rate, engagement warmth
  5. Career     10%  — trajectory velocity, stability, promotion cadence

Weights are *nominal*. The realized weight of a signal depends on whether the
candidate has the data it needs — see "Weight renormalization" below.

This module also derives:
  * `missing_skills` — JD skills the candidate does NOT have (explains "why
    not 10/10").
  * `signals` — a dict of the raw 0-1 signal scores (for transparency).
  * `signal_coverage` — which signals actually had data, and the weight each
    one ended up carrying.

Semantic normalization
----------------------
Cosine similarity used to be mapped to [0, 1] with `(sim + 1) / 2`. That is
arithmetically correct and practically wrong: normalized sentence-transformer
embeddings never produce negative similarities in this domain, so real
JD-to-resume cosines land in roughly [0.15, 0.75] and the transform compressed
the entire useful range into the top third of the scale. Every candidate
collected a free floor of 2.0/10, and an 0.8-wide spread in similarity moved
the final score by only 1.6 points — so the signal weighted at 40% contributed
less *variance* than role-fit at 20%.

We now normalize within the retrieved set (see `normalize_semantic_scores`),
so the signal spans the full [0, 1] for every query and the nominal weight is
the realized one.

Weight renormalization
----------------------
The behavioral and career signals read fields that only exist in ATS exports
with engagement data: `last_active_days_ago`, `response_rate`,
`previously_applied`, `referral`, `promotions_last_5y`,
`current_tenure_years`, `title_progressed`. A resume parsed out of a PDF — the
flagship ingestion path — has none of them.

Previously those signals fell back to fixed constants, so 25% of the weight
budget resolved to the same number for every candidate: it contributed nothing
to ordering while still diluting the signals that did. Worse, the fallbacks
treated absence as a *negative* (no tenure data scored 0.4, commented in the
old code as "job hopper risk"; no promotion data scored velocity 0.0, a full
penalty), so candidates whose PDFs parsed less cleanly ranked lower for
reasons unrelated to their fitness.

That is not a defensible basis for ranking people, and it is the kind of thing
a bias audit under NYC Local Law 144 or the EU AI Act's high-risk provisions
looks for directly. Signals without data are now *dropped* and their weight is
redistributed across the signals that do have data, rather than scored at a
constant. `signal_coverage` reports what happened so it can be surfaced.

The trade-off this introduces, stated plainly: a candidate with no career data
is scored purely on what is known, so if their other signals are strong they
can outscore a candidate whose known career signal is merely average. That is
the correct posture for a hiring tool — absence of evidence is not evidence of
absence, and the alternative is the original bug — but it does mean scores are
only strictly comparable between candidates with the same coverage. Always show
`signals_scored` alongside the score; the API returns both, and the template
reasoning appends "Scored on N of 5 signals" whenever the rubric was partial.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Dict, Iterable, List, Sequence

from seniority import SENIORITY_BANDS, band_proximity, detect_seniority
from skills import match_skills

# Re-exported for callers that historically imported these from ranker
# (agents.py, resume_enricher.py). The definitions live in seniority.py now.
__all__ = [
    "WEIGHTS",
    "CandidateScore",
    "MultiSignalRanker",
    "generate_reasoning",
    "normalize_semantic_scores",
    "fuzzy_ratio",
    "SENIORITY_BANDS",
    "detect_seniority",
]

# ---- Nominal signal weights ---------------------------------------------
WEIGHTS = {
    "semantic": 0.40,
    "role_fit": 0.20,
    "skills": 0.15,
    "behavioral": 0.15,
    "career": 0.10,
}

# A plain `assert` is stripped under `python -O`, which is not where you want
# the weight budget of a scoring engine to be validated.
if abs(sum(WEIGHTS.values()) - 1.0) > 1e-6:
    raise ValueError(f"signal weights must sum to 1.0, got {sum(WEIGHTS.values())}")

#: Candidate fields the behavioral signal needs to say anything useful.
_BEHAVIORAL_FIELDS = (
    "last_active_days_ago",
    "response_rate",
    "previously_applied",
    "referral",
)
#: Candidate fields the career signal needs.
_CAREER_FIELDS = (
    "promotions_last_5y",
    "current_tenure_years",
    "title_progressed",
)


def fuzzy_ratio(a: str, b: str) -> float:
    """difflib-based similarity in [0, 1].

    Retained for title comparison, which is genuinely free text. Skill
    matching no longer uses it — see `skills.match_skills`.
    """
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def normalize_semantic_scores(sims: Sequence[float]) -> List[float]:
    """Min-max normalize raw cosine similarities across the retrieved set.

    Retrieval hands us a set of candidates that are already plausible, so the
    question a recruiter cares about is "how do these compare to each other",
    not "how do these compare to a theoretical -1". Normalizing in-set makes
    the semantic signal span the full [0, 1] on every query.

    A degenerate set (one candidate, or all identical scores) maps to 1.0 —
    there is no spread to express, and scoring them all 0.0 would silently
    zero out 40% of the rubric.
    """
    if not sims:
        return []
    lo, hi = min(sims), max(sims)
    if hi - lo < 1e-9:
        return [1.0] * len(sims)
    span = hi - lo
    return [(s - lo) / span for s in sims]


@dataclass
class CandidateScore:
    candidate_id: str
    rank: int = 0
    score_10: float = 0.0  # final 0-10 score
    semantic: float = 0.0  # 0-1 per-signal
    role_fit: float = 0.0
    skills_match: float = 0.0
    behavioral: float = 0.0
    career: float = 0.0
    missing_skills: List[str] = field(default_factory=list)
    matched_skills: List[str] = field(default_factory=list)
    signals: Dict[str, float] = field(default_factory=dict)
    #: Realized weight per signal after renormalization. Signals with no data
    #: are absent from this dict entirely.
    signal_coverage: Dict[str, float] = field(default_factory=dict)
    reasoning: str = ""

    @property
    def signals_scored(self) -> int:
        """How many of the five signals actually had data."""
        return len(self.signal_coverage)


# ===========================================================================
# MultiSignalRanker
# ===========================================================================


class MultiSignalRanker:
    """Re-ranks retrieved candidates against a parsed job description.

    The ranker is stateless apart from the parsed JD, so it's safe to call
    from `search.py` per query.
    """

    def __init__(self, jd: Dict):
        """
        jd is a parsed dict with:
          title, required_skills (list[str]), nice_to_have (list[str]),
          seniority (str), min_yoe (int), location (str),
          remote_ok (bool), sponsorship_available (str|None)
        """
        self.jd = jd
        # Prefer the band the parser already derived; fall back to the title
        # only when it's absent. The old code ignored jd["seniority"] entirely
        # and re-derived it, which is how the two modules drifted apart.
        self.jd_seniority = jd.get("seniority") or detect_seniority(jd.get("title", ""))

    # ---------------------------------------------------------------- public

    def score(
        self,
        candidate: Dict,
        semantic_sim: float,
        semantic_prenormalized: bool = False,
    ) -> CandidateScore:
        """Score one candidate.

        `semantic_sim` should be a value already normalized across the
        retrieved set (see `normalize_semantic_scores`), with
        `semantic_prenormalized=True`. When called with a raw cosine and the
        flag left False, a conservative clamp is applied so a single
        out-of-band call still produces a sane number.
        """
        sem = (
            max(0.0, min(1.0, semantic_sim))
            if semantic_prenormalized
            else self._semantic_fallback(semantic_sim)
        )
        role = self._role_fit_signal(candidate)
        skill, matched, missing = self._skills_signal(candidate)

        # Available signals carry weight; unavailable ones are dropped and
        # their share is redistributed, rather than scored at a constant.
        available: Dict[str, float] = {
            "semantic": sem,
            "role_fit": role,
            "skills": skill,
        }
        if self._has_any(candidate, _BEHAVIORAL_FIELDS):
            available["behavioral"] = self._behavioral_signal(candidate)
        if self._has_any(candidate, _CAREER_FIELDS):
            available["career"] = self._career_signal(candidate)

        total_weight = sum(WEIGHTS[name] for name in available)
        coverage = {name: WEIGHTS[name] / total_weight for name in available}
        final = 10.0 * sum(coverage[name] * value for name, value in available.items())
        final = max(0.0, min(10.0, final))

        return CandidateScore(
            candidate_id=candidate.get("id", ""),
            score_10=round(final, 2),
            semantic=round(sem, 3),
            role_fit=round(role, 3),
            skills_match=round(skill, 3),
            behavioral=round(available.get("behavioral", 0.0), 3),
            career=round(available.get("career", 0.0), 3),
            missing_skills=missing,
            matched_skills=matched,
            signals={name: round(value, 3) for name, value in available.items()},
            signal_coverage={name: round(w, 3) for name, w in coverage.items()},
        )

    # ---------------------------------------------------------------- signals

    @staticmethod
    def _has_any(candidate: Dict, fields: Iterable[str]) -> bool:
        """True if the candidate carries at least one of these fields."""
        return any(candidate.get(f) is not None for f in fields)

    @staticmethod
    def _semantic_fallback(sim: float) -> float:
        """Clamp a raw cosine into [0, 1] for out-of-band single-candidate use.

        Real cosines in this domain sit in roughly [0.0, 0.85]; anything above
        that is effectively a perfect match. This is deliberately *not* the old
        `(sim + 1) / 2`, which floored every candidate at 0.5.
        """
        return max(0.0, min(1.0, sim / 0.85))

    def _role_fit_signal(self, c: Dict) -> float:
        """Title match (40%) + seniority (25%) + location (20%) + years (15%)."""
        # --- title fuzzy (free text on both sides, so similarity is right here)
        jd_title = (self.jd.get("title") or "").lower()
        c_title = (c.get("current_title") or c.get("headline") or "").lower()
        title_sim = fuzzy_ratio(jd_title, c_title) if jd_title and c_title else 0.0

        # --- seniority band proximity (shared ladder, highest band wins)
        c_band = detect_seniority(c.get("current_title") or "")
        seniority_score = band_proximity(c_band, self.jd_seniority)

        # --- location
        jd_loc = (self.jd.get("location") or "").lower()
        c_loc = (c.get("location") or "").lower()
        if self.jd.get("remote_ok") or c.get("open_to_remote"):
            loc_score = 1.0
        elif not jd_loc or not c_loc:
            loc_score = 0.5
        elif jd_loc in c_loc or c_loc in jd_loc:
            loc_score = 1.0
        else:
            loc_score = 0.2

        # --- years of experience against the JD's stated minimum
        # The docstring has always advertised YoE as part of role-fit; it was
        # parsed, returned and displayed but never actually scored.
        yoe_score = self._yoe_score(c)

        return 0.40 * title_sim + 0.25 * seniority_score + 0.20 * loc_score + 0.15 * yoe_score

    def _yoe_score(self, c: Dict) -> float:
        """Score years of experience against the JD's minimum.

        Neutral (0.5) when either side is unstated — an unparsed resume must
        not be penalized for what the extractor failed to find.
        """
        min_yoe = self.jd.get("min_yoe")
        yoe = c.get("years_experience")
        if min_yoe is None or yoe is None:
            return 0.5
        try:
            yoe = float(yoe)
            min_yoe = float(min_yoe)
        except (TypeError, ValueError):
            return 0.5
        if yoe >= min_yoe:
            # Meeting the bar is full marks; being far over it is not better.
            return 1.0
        if min_yoe <= 0:
            return 1.0
        # Partial credit, scaled by how close they are to the requirement.
        return max(0.0, min(1.0, yoe / min_yoe))

    def _skills_signal(self, c: Dict) -> tuple[float, List[str], List[str]]:
        """Canonical skill overlap. Required skills count double; nice-to-haves
        count single. Returns (score 0-1, matched, missing_required).

        This used to run difflib.SequenceMatcher over every (JD skill x
        candidate skill) pair, four separate times, at ~7 ms per candidate.
        Canonical set membership is ~1.4 us and does not conflate MySQL with
        SQL the way a 0.75 similarity threshold did.
        """
        required = list(self.jd.get("required_skills") or [])
        nice = list(self.jd.get("nice_to_have") or [])
        cand_skills = c.get("skills") or []

        req_matched, req_missing = match_skills(required, cand_skills)
        nice_matched, _ = match_skills(nice, cand_skills)

        req_frac = len(req_matched) / len(required) if required else 0.0
        nice_frac = len(nice_matched) / len(nice) if nice else 0.0

        if required and nice:
            score = 0.75 * req_frac + 0.25 * nice_frac
        elif required:
            score = req_frac
        elif nice:
            score = nice_frac
        else:
            # No skills stated in the JD — neutral rather than zero, so a
            # skill-less JD doesn't drag every candidate down equally.
            score = 0.5

        return score, req_matched + nice_matched, req_missing

    def _behavioral_signal(self, c: Dict) -> float:
        """Recency (50%) + response rate (30%) + warmth (20%).

        Only called when at least one behavioral field is present. Individual
        missing sub-fields score a neutral 0.5, never a penalty.
        """
        # --- recency
        days = c.get("last_active_days_ago")
        if days is None:
            recency = 0.5
        elif days <= 7:
            recency = 1.0
        elif days <= 30:
            recency = 0.8
        elif days <= 90:
            recency = 0.5
        else:
            recency = 0.2
        score = 0.5 * recency

        # --- response rate
        rr = c.get("response_rate")
        if rr is None:
            score += 0.3 * 0.5
        else:
            score += 0.3 * max(0.0, min(1.0, float(rr) / 100.0))

        # --- warmth (prior engagement). Absence of a referral is not evidence
        # against a candidate, so unknown warmth is neutral, not zero.
        if c.get("previously_applied") is None and c.get("referral") is None:
            score += 0.2 * 0.5
        else:
            warm = 0.0
            if c.get("previously_applied"):
                warm += 0.5
            if c.get("referral"):
                warm += 0.5
            score += 0.2 * min(1.0, warm)

        return score

    def _career_signal(self, c: Dict) -> float:
        """Velocity (40%) + stability (30%) + progression (30%).

        Only called when at least one career field is present. Each missing
        sub-field scores a neutral 0.5 rather than the old defaults, which
        treated "we couldn't parse a tenure" as "job hopper risk".
        """
        # --- velocity: promotions per year, capped at 1/yr
        promos = c.get("promotions_last_5y")
        yoe = c.get("years_experience")
        if promos is None or yoe is None:
            velocity = 0.5
        else:
            yoe_f = float(yoe or 0)
            velocity = min(1.0, float(promos) / max(1.0, min(5.0, yoe_f)))

        # --- stability: tenure at current company (sweet spot 2-5 years)
        tenure = c.get("current_tenure_years")
        if tenure is None:
            stability = 0.5
        else:
            tenure = float(tenure)
            if tenure < 0.5:
                stability = 0.4
            elif tenure <= 5:
                stability = 1.0
            elif tenure <= 8:
                stability = 0.8
            else:
                stability = 0.6

        # --- progression: did their title advance?
        progressed = c.get("title_progressed")
        progression = 0.5 if progressed is None else (1.0 if progressed else 0.4)

        return 0.4 * velocity + 0.3 * stability + 0.3 * progression


# ===========================================================================
# Reasoning generator — "why is this candidate #1?"
# ===========================================================================


def generate_reasoning(
    cs: CandidateScore,
    candidate: Dict,
    jd: Dict,
    use_llm: bool = False,
    llm_client=None,
) -> str:
    """Produce a 1-sentence explanation of why this candidate ranks here.

    Local-first by default — pure template reasoning. If `use_llm=True`
    and an `llm_client` (OpenAI) is supplied, calls the LLM for a richer
    one-liner. Note that the LLM path sends candidate details off-box; see
    SECURITY.md.
    """
    if use_llm and llm_client is not None:
        try:
            return _llm_reasoning(cs, candidate, jd, llm_client)
        except Exception:
            pass  # fall through to local template

    # ---- local template reasoning ----
    name = candidate.get("name", "Candidate")
    yoe = candidate.get("years_experience", "?")
    matched = cs.matched_skills[:3]
    matched_str = ", ".join(matched) if matched else "transferable skills"

    reasons = []
    if cs.semantic >= 0.8:
        reasons.append("strong semantic match")
    elif cs.semantic >= 0.6:
        reasons.append("solid semantic alignment")
    if cs.role_fit >= 0.7:
        reasons.append(f"{yoe} years as a {candidate.get('current_title', 'professional')}")
    if cs.skills_match >= 0.7 and matched:
        reasons.append(f"covers {matched_str}")
    if cs.career >= 0.7:
        reasons.append("upward career trajectory")
    if cs.behavioral >= 0.7:
        reasons.append("recently active and engaged")

    if not reasons:
        reasons = ["partial overlap with the role profile"]

    why_top = (
        f"Top pick because of {' and '.join(reasons[:3])}"
        if cs.rank == 1
        else f"Matches on {' and '.join(reasons[:3])}"
    )
    sentence = f"{name} — {cs.score_10}/10 — {why_top}."

    # Be explicit when part of the rubric had no data to work with, rather
    # than presenting a 3-signal score as if it were a 5-signal one.
    if cs.signals_scored < len(WEIGHTS):
        sentence += f" (Scored on {cs.signals_scored} of {len(WEIGHTS)} signals.)"
    return sentence


def _llm_reasoning(cs: CandidateScore, candidate: Dict, jd: Dict, client) -> str:
    """OpenAI-backed one-sentence reasoning (optional path)."""
    # `.get('skills')` returns None for a candidate with no skills, and
    # slicing None raises TypeError — this crashed the whole reasoning call.
    cand_skills = (candidate.get("skills") or [])[:8]
    prompt = (
        f"Write ONE sentence (≤30 words) explaining why this candidate is a "
        f"strong match for the job. Be specific.\n\n"
        f"Job: {jd.get('title')} at unknown company. Required skills: "
        f"{jd.get('required_skills')}. Seniority: {jd.get('seniority')}.\n\n"
        f"Candidate: {candidate.get('name')}, {candidate.get('years_experience')} yrs, "
        f"{candidate.get('current_title')} at {candidate.get('current_company')}. "
        f"Skills: {cand_skills}.\n\n"
        f"Signal scores (0-1): semantic={cs.semantic}, role_fit={cs.role_fit}, "
        f"skills={cs.skills_match}, behavioral={cs.behavioral}, career={cs.career}.\n"
        f"Matched skills: {cs.matched_skills[:5]}. Missing required skills: {cs.missing_skills[:3]}.\n\n"
        f"One sentence:"
    )
    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=60,
        temperature=0.3,
    )
    return resp.choices[0].message.content.strip().strip('"')
