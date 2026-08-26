"""
tests/test_skills_and_scoring.py — Regression tests for the audit findings
==========================================================================

One test per bug found in the audit, asserting the behaviour rather than the
implementation, so a future refactor that reintroduces the bug fails here.
"""

import pytest

from jd_parser import parse_jd
from ranker import WEIGHTS, MultiSignalRanker, normalize_semantic_scores
from seniority import detect_seniority
from skills import canonicalize, extract_skills, match_skills

# --------------------------------------------------------------- skills (F-04, F-09)


def test_cpp_and_csharp_are_detectable():
    """A trailing \\b cannot close a token ending in a non-word character.

    `\\bc\\+\\+\\b` never matched, so c++ and c# were dead entries in the
    gazetteer that listed them.
    """
    found = extract_skills("Senior Systems Engineer. We need strong C++ and C# skills.")
    assert "c++" in found
    assert "c#" in found


def test_bare_go_verb_is_not_a_skill():
    """`\\bgo\\b` fired on "go the extra mile", making Go required on most JDs."""
    found = extract_skills("We move fast and go the extra mile. You will go deep on React.")
    assert "go" not in found


def test_real_go_is_still_found():
    assert "go" in extract_skills("Required skills: Go, Kubernetes, Postgres.")
    assert "go" in extract_skills("You will be writing Go and Rust every day.")
    assert "go" in extract_skills("Our stack: Python, Go, Postgres.")


@pytest.mark.parametrize(
    "text",
    [
        "Spring into action and join a team that moves fast.",
        "We echo the values of our customers.",
    ],
)
def test_other_ambiguous_words_are_not_skills(text):
    assert extract_skills(text) == []


def test_ambiguous_words_are_skills_in_a_technical_context():
    assert "spring" in extract_skills("Experience with Spring Boot and Java.")
    assert set(extract_skills("Built with Echo, Gin, and Fiber.")) == {
        "echo",
        "gin",
        "fiber",
    }


@pytest.mark.parametrize(
    "alias,canonical",
    [
        ("Golang", "go"),
        ("k8s", "kubernetes"),
        ("Postgres", "postgresql"),
        ("ReactJS", "react"),
        ("C Plus Plus", "c++"),
        ("sklearn", "scikit-learn"),
    ],
)
def test_aliases_canonicalize(alias, canonical):
    assert canonicalize(alias) == canonical


def test_mysql_is_not_a_match_for_postgresql():
    """SequenceMatcher("sql", "mysql") is exactly 0.75 — the old threshold."""
    matched, missing = match_skills(["postgresql"], ["mysql"])
    assert matched == []
    assert missing == ["postgresql"]


def test_longer_skill_beats_its_substring():
    found = extract_skills("Experience with React Native and Machine Learning.")
    assert "react native" in found
    assert "machine learning" in found


# ------------------------------------------------------------- seniority (F-10)


@pytest.mark.parametrize(
    "title,band",
    [
        ("Sr. Staff Engineer", "staff"),  # matched `sr` first, resolved to senior
        ("Staff Engineer", "staff"),
        ("Principal Engineer", "principal"),
        ("Lead Engineer", "senior"),  # ranker had no `lead` at all
        ("Head of Engineering", "director"),
        ("VP of Engineering", "vp"),
        ("Engineer II", "mid"),
        ("Engineer III", "senior"),
        ("", "mid"),
    ],
)
def test_highest_band_in_a_title_wins(title, band):
    assert detect_seniority(title) == band


def test_parser_and_ranker_agree_on_seniority():
    """Two divergent SENIORITY_KEYWORDS tables used to disagree."""
    jd = parse_jd("Sr. Staff Engineer\nRequirements: python\n7+ years of experience.")
    ranker = MultiSignalRanker(jd)
    assert ranker.jd_seniority == jd["seniority"] == "staff"


# ----------------------------------------------------------- negation (F-09)


def test_remote_negation_is_understood():
    jd = parse_jd("Backend Engineer\nLocation: NY\nThis role is NOT remote.")
    assert jd["remote_ok"] is False


def test_genuine_remote_still_detected():
    assert parse_jd("Backend Engineer\nThis is a fully remote role.")["remote_ok"] is True


def test_remote_flag_no_longer_erases_location_scoring():
    """A truthy remote_ok short-circuits loc_score to 1.0 for everyone."""
    jd = parse_jd("Backend Engineer\nLocation: New York\nThis role is NOT remote.")
    ranker = MultiSignalRanker(jd)
    local = ranker._role_fit_signal({"current_title": "Backend Engineer", "location": "New York"})
    remote = ranker._role_fit_signal({"current_title": "Backend Engineer", "location": "Berlin"})
    assert local > remote, "location must still differentiate candidates"


def test_min_yoe_is_actually_scored():
    """min_yoe was parsed, returned and displayed but never used."""
    jd = parse_jd("Senior Engineer\nRequirements: python\n10+ years of experience.")
    assert jd["min_yoe"] == 10
    ranker = MultiSignalRanker(jd)
    experienced = ranker.score(
        {
            "id": "a",
            "current_title": "Senior Engineer",
            "years_experience": 12,
            "skills": ["python"],
        },
        0.8,
        semantic_prenormalized=True,
    )
    junior = ranker.score(
        {
            "id": "b",
            "current_title": "Senior Engineer",
            "years_experience": 2,
            "skills": ["python"],
        },
        0.8,
        semantic_prenormalized=True,
    )
    assert experienced.score_10 > junior.score_10


# ------------------------------------------------- semantic normalization (F-07)


def test_semantic_signal_spans_the_full_range():
    """(sim + 1) / 2 compressed real cosines into the top third of the scale."""
    norm = normalize_semantic_scores([0.15, 0.30, 0.45, 0.60, 0.75])
    assert norm[0] == pytest.approx(0.0)
    assert norm[-1] == pytest.approx(1.0)
    spread = 10 * WEIGHTS["semantic"] * (max(norm) - min(norm))
    assert spread == pytest.approx(4.0), "the 40% signal must be able to move 4 points"


def test_degenerate_similarity_set_does_not_zero_the_signal():
    assert normalize_semantic_scores([0.5]) == [1.0]
    assert normalize_semantic_scores([0.5, 0.5, 0.5]) == [1.0, 1.0, 1.0]
    assert normalize_semantic_scores([]) == []


# ------------------------------------------- weight renormalization (F-08)


@pytest.fixture()
def jd():
    return parse_jd(
        "Senior Backend Engineer\nLocation: Remote\n"
        "Requirements: python, kubernetes, postgresql\n7+ years of experience."
    )


def test_pdf_candidate_is_scored_on_available_signals_only(jd):
    """Behavioral + career were 25% of the budget and constant for PDF resumes."""
    cs = MultiSignalRanker(jd).score(
        {
            "id": "c1",
            "current_title": "Senior Backend Engineer",
            "years_experience": 8,
            "skills": ["python", "kubernetes", "postgresql"],
        },
        0.9,
        semantic_prenormalized=True,
    )
    assert cs.signals_scored == 3
    assert set(cs.signal_coverage) == {"semantic", "role_fit", "skills"}
    assert sum(cs.signal_coverage.values()) == pytest.approx(1.0)


def test_ats_candidate_is_scored_on_all_five(jd):
    cs = MultiSignalRanker(jd).score(
        {
            "id": "c1",
            "current_title": "Senior Backend Engineer",
            "years_experience": 8,
            "skills": ["python", "kubernetes", "postgresql"],
            "last_active_days_ago": 3,
            "response_rate": 80,
            "promotions_last_5y": 2,
            "current_tenure_years": 3,
            "title_progressed": True,
        },
        0.9,
        semantic_prenormalized=True,
    )
    assert cs.signals_scored == 5
    assert cs.signal_coverage["semantic"] == pytest.approx(WEIGHTS["semantic"])


@pytest.fixture()
def career_base():
    return {
        "id": "c1",
        "current_title": "Senior Backend Engineer",
        "years_experience": 8,
        "skills": ["python", "kubernetes", "postgresql"],
        "last_active_days_ago": 10,
    }


def test_career_signal_orders_candidates_that_have_the_data(jd, career_base):
    """Among candidates with tenure data, the ordering must be sensible."""
    ranker = MultiSignalRanker(jd)

    def score(tenure):
        return ranker.score(
            dict(career_base, current_tenure_years=tenure), 0.9, semantic_prenormalized=True
        ).score_10

    assert score(0.2) < score(10) < score(3), "hopper < stagnant < stable"


def test_missing_tenure_is_not_scored_as_job_hopper_risk(jd, career_base):
    """Absent data used to score 0.4, commented in the old code as "job hopper risk".

    A candidate with no career data must not be scored as though they had *bad*
    career data. With renormalization they are scored on the signals that do
    have data, so their score sits above the job-hopper case rather than being
    lumped in with it.
    """
    ranker = MultiSignalRanker(jd)
    unknown = ranker.score(
        dict(career_base, current_tenure_years=None), 0.9, semantic_prenormalized=True
    )
    hopper = ranker.score(
        dict(career_base, current_tenure_years=0.2), 0.9, semantic_prenormalized=True
    )
    assert "career" not in unknown.signal_coverage, "career must be dropped, not defaulted"
    assert unknown.score_10 > hopper.score_10


def test_coverage_is_reported_so_scores_are_comparable(jd, career_base):
    """Renormalization means scores across different coverage aren't directly
    comparable, so the score must always carry its coverage."""
    ranker = MultiSignalRanker(jd)
    unknown = ranker.score(
        dict(career_base, current_tenure_years=None), 0.9, semantic_prenormalized=True
    )
    full = ranker.score(dict(career_base, current_tenure_years=3), 0.9, semantic_prenormalized=True)
    assert unknown.signals_scored == 4
    assert full.signals_scored == 5


def test_reasoning_discloses_partial_coverage(jd):
    from ranker import generate_reasoning

    cand = {
        "id": "c1",
        "name": "Jane",
        "current_title": "Senior Backend Engineer",
        "years_experience": 8,
        "skills": ["python", "kubernetes", "postgresql"],
    }
    cs = MultiSignalRanker(jd).score(cand, 0.9, semantic_prenormalized=True)
    text = generate_reasoning(cs, cand, jd)
    assert "Scored on 3 of 5 signals" in text


# ---------------------------------------------------------------- misc (F-18)


def test_llm_reasoning_handles_a_candidate_with_no_skills(jd):
    """candidate.get('skills')[:8] raised TypeError when skills was absent."""
    from ranker import _llm_reasoning

    class FakeClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    class R:
                        choices = [
                            type(
                                "C",
                                (),
                                {"message": type("M", (), {"content": "Looks fine."})()},
                            )()
                        ]

                    return R()

    cs = MultiSignalRanker(jd).score({"id": "c1", "name": "Jane"}, 0.5, semantic_prenormalized=True)
    assert _llm_reasoning(cs, {"id": "c1", "name": "Jane"}, jd, FakeClient()) == "Looks fine."


def test_score_does_not_crash_without_an_id(jd):
    cs = MultiSignalRanker(jd).score({"name": "No id"}, 0.5, semantic_prenormalized=True)
    assert cs.candidate_id == ""
