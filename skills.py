"""
skills.py — Canonical Skill Vocabulary
======================================

One place that knows what a skill is called, so the parser and the ranker
never disagree about whether a candidate has Go.

Why this module exists
----------------------
Skill matching used to run `difflib.SequenceMatcher` over every
(JD skill x candidate skill) pair, four separate times per candidate — 900
comparisons on a typical profile where 330 unique ones would do. That cost
~7 ms per candidate, so the default search path (top_k=20, recall_factor=5 →
100 candidates re-ranked) spent ~650 ms in fuzzy string matching alone.

Skills are a closed vocabulary. We already ship a gazetteer, so there is no
reason to guess at string similarity: normalize both sides to a canonical
form once, then use set membership. That is ~1.4 us per candidate, and it is
also *more* accurate — `SequenceMatcher("sql", "mysql")` returns exactly 0.75,
so the old threshold silently treated MySQL as a match for SQL.

Matching is exact-after-normalization. Aliases are explicit and reviewable
rather than emergent from a similarity score, which matters for a product
that has to explain why a candidate was ranked where they were.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Set, Tuple

# ---------------------------------------------------------------------------
# Canonical vocabulary
# ---------------------------------------------------------------------------
# Each entry is (canonical_name, [aliases]). The canonical name is what gets
# reported to the user; aliases are what we accept from JD text and resumes.

_SKILL_DEFS: List[Tuple[str, List[str]]] = [
    # ---- languages ----
    ("python", ["python3", "py"]),
    ("go", ["golang", "go lang"]),
    ("rust", []),
    ("java", []),
    ("kotlin", []),
    ("swift", []),
    ("typescript", ["ts"]),
    ("javascript", ["js", "ecmascript"]),
    ("c++", ["cpp", "cplusplus", "c plus plus"]),
    ("c#", ["csharp", "c sharp", "dotnet", ".net"]),
    ("c", []),
    ("ruby", []),
    ("php", []),
    ("scala", []),
    ("elixir", []),
    ("clojure", []),
    ("r", []),
    # ---- frontend ----
    ("react", ["react.js", "reactjs"]),
    ("react native", ["react-native"]),
    ("next.js", ["nextjs", "next js"]),
    ("vue", ["vue.js", "vuejs"]),
    ("angular", ["angular.js", "angularjs"]),
    ("svelte", ["sveltekit"]),
    ("tailwind css", ["tailwind", "tailwindcss"]),
    ("redux", []),
    ("graphql", []),
    ("html", ["html5"]),
    ("css", ["css3"]),
    ("sass", ["scss"]),
    ("storybook", []),
    # ---- backend ----
    ("node.js", ["nodejs", "node"]),
    ("express", ["express.js", "expressjs"]),
    ("django", []),
    ("flask", []),
    ("fastapi", []),
    ("spring", ["spring boot", "springboot"]),
    ("rails", ["ruby on rails", "ror"]),
    ("laravel", []),
    ("gin", []),
    ("echo", []),
    ("fiber", []),
    # ---- data / ml ----
    ("pytorch", ["torch"]),
    ("tensorflow", ["tf"]),
    ("keras", []),
    ("scikit-learn", ["sklearn", "scikit learn"]),
    ("pandas", []),
    ("numpy", []),
    ("spark", ["apache spark", "pyspark"]),
    ("airflow", ["apache airflow"]),
    ("dbt", []),
    ("llms", ["llm", "large language models", "large language model"]),
    ("rag", ["retrieval augmented generation", "retrieval-augmented generation"]),
    ("machine learning", ["ml"]),
    ("deep learning", ["dl"]),
    ("nlp", ["natural language processing"]),
    ("computer vision", ["cv"]),
    ("reinforcement learning", ["rl"]),
    ("mlops", ["ml ops"]),
    ("vector databases", ["vector database", "vector db", "vector search"]),
    # ---- infra / cloud ----
    ("aws", ["amazon web services"]),
    ("gcp", ["google cloud", "google cloud platform"]),
    ("azure", ["microsoft azure"]),
    ("kubernetes", ["k8s"]),
    ("docker", []),
    ("terraform", []),
    ("ansible", []),
    ("linux", ["unix"]),
    ("nginx", []),
    ("prometheus", []),
    ("grafana", []),
    ("elasticsearch", ["elastic search", "elastic"]),
    ("kafka", ["apache kafka"]),
    ("redis", []),
    ("postgresql", ["postgres", "psql"]),
    ("mysql", []),
    ("mongodb", ["mongo"]),
    ("cassandra", []),
    ("clickhouse", []),
    ("microservices", ["microservice"]),
    ("distributed systems", ["distributed system"]),
    ("ci/cd", ["cicd", "ci cd", "continuous integration"]),
    ("gitops", []),
    ("argocd", ["argo cd"]),
    # ---- dev practices ----
    ("agile", []),
    ("scrum", []),
    ("tdd", ["test driven development", "test-driven development"]),
    ("ddd", ["domain driven design", "domain-driven design"]),
    ("open source", ["oss", "open-source"]),
]

#: Canonical names, in declaration order.
CANONICAL_SKILLS: List[str] = [name for name, _ in _SKILL_DEFS]

#: alias (lowercased) -> canonical name. Includes each canonical name itself.
ALIAS_TO_CANONICAL: Dict[str, str] = {}
for _name, _aliases in _SKILL_DEFS:
    ALIAS_TO_CANONICAL[_name] = _name
    for _a in _aliases:
        ALIAS_TO_CANONICAL[_a] = _name

# ---------------------------------------------------------------------------
# Ambiguous surface forms
# ---------------------------------------------------------------------------
# These spellings are also ordinary English words or very common substrings.
# Matching them bare produces constant false positives — `\bgo\b` fires on
# "go the extra mile", "go-to-market" and "we go fast", which then made Go a
# required skill on most job descriptions and listed it under missing_skills
# for every candidate who didn't have it.
#
# A surface form listed here only counts as a skill when the surrounding text
# looks technical: it appears in a skills list, is capitalized as a proper
# noun mid-sentence, or sits near a technical co-occurrence term.
AMBIGUOUS_SURFACE_FORMS: Set[str] = {
    "go",
    "r",
    "c",
    "echo",
    "gin",
    "fiber",
    "spring",
    "swift",
    "rust",
    "node",
    "express",
    "keras",
    "dl",
    "ml",
    "cv",
    "rl",
    "ts",
    "js",
    "tf",
    "elastic",
    "torch",
    "mongo",
    "py",
}

#: Line-level cues that the text is enumerating skills rather than prose.
_SKILL_LABEL = re.compile(
    r"\b(?:skills?|requirements?|qualifications?|stack|tech(?:nolog\w+)?|"
    r"proficien\w*|experience\s+(?:with|in)|familiar\s+with|expertise\s+in|"
    r"knowledge\s+of|must\s+have|nice[- ]to[- ]have|written\s+in|using)\b",
    re.IGNORECASE,
)

#: Words that, following an ambiguous token, mark it as an ordinary verb or
#: adjective: "go the extra mile", "go deep", "spring into action".
_VERB_CONTINUATION = re.compile(
    r"^\s*(?:the|a|an|to|into|deep|fast|further|beyond|above|below|through|"
    r"back|forward|out|up|down|over|on|off|live|home|wrong|right|ahead|"
    r"along|around|away|straight|all[- ]in|hand[- ]in[- ]hand|extra)\b",
    re.IGNORECASE,
)

#: Characters that mark a list entry boundary.
_LIST_NEIGHBOUR = re.compile(r"[,;|/\u2022\u00b7\-\]\[()]")


def _build_pattern(surface: str) -> re.Pattern:
    """Word-boundary matcher that tolerates symbol-bearing skill names.

    `\\b` cannot be used to close a token ending in a non-word character: in
    "C++ developer" the position after "++" sits between two non-word
    characters, which is not a boundary, so `\\bc\\+\\+\\b` never matches.
    Both `c++` and `c#` were therefore undetectable in the gazetteer that
    listed them. Explicit lookarounds fix that.
    """
    return re.compile(
        r"(?<![\w+#.])" + re.escape(surface) + r"(?![\w+#]|\.\w)",
        re.IGNORECASE,
    )


#: surface form -> compiled pattern. Longest first so "react native" wins
#: over "react" and "machine learning" over "ml".
_SURFACE_PATTERNS: List[Tuple[str, re.Pattern, str]] = [
    (surface, _build_pattern(surface), canonical)
    for surface, canonical in sorted(ALIAS_TO_CANONICAL.items(), key=lambda kv: -len(kv[0]))
]


def canonicalize(skill: str) -> str:
    """Map any known spelling of a skill to its canonical name.

    Unknown skills are returned lowercased and stripped, so free-text skills
    from a resume still compare consistently against each other.
    """
    if not skill:
        return ""
    s = skill.strip().lower()
    s = re.sub(r"\s+", " ", s)
    return ALIAS_TO_CANONICAL.get(s, s)


def canonicalize_all(skills: Iterable[str]) -> List[str]:
    """Canonicalize a list of skills, de-duplicated, order preserved."""
    out: List[str] = []
    seen: Set[str] = set()
    for s in skills or []:
        c = canonicalize(s)
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _is_technical_context(text: str, start: int, end: int) -> bool:
    """Decide whether an ambiguous match looks like a skill mention.

    Scoped to the token's own line. A wider window picks up the job title —
    "Frontend Engineer" one line above makes every sentence below it look
    technical, which is how "we move fast and go the extra mile" was still
    yielding Go as a required skill.
    """
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    before = text[line_start:start]
    after = text[end:line_end]
    token = text[start:end]

    # "go the extra mile", "spring into action" — ordinary verb usage.
    if _VERB_CONTINUATION.match(after):
        return False

    # "Required skills: Go, Kubernetes" — the line announces a skill list.
    if _SKILL_LABEL.search(line):
        return True

    # Sitting between list separators: "Python, Go, Rust".
    near_before = before[-2:]
    near_after = after[:2]
    if _LIST_NEIGHBOUR.search(near_before) or _LIST_NEIGHBOUR.search(near_after):
        return True

    # Capitalized mid-sentence reads as a proper noun ("writing Go and Rust"),
    # whereas a sentence-initial capital carries no information.
    sentence_initial = not before.strip() or before.rstrip().endswith((".", "!", "?", ":"))
    if token[:1].isupper() and not sentence_initial:
        return True

    return False


def extract_skills(text: str) -> List[str]:
    """Find canonical skills mentioned in free text.

    Returns canonical names in order of first appearance. Ambiguous surface
    forms (see AMBIGUOUS_SURFACE_FORMS) are only reported when the surrounding
    text looks technical.
    """
    if not text:
        return []
    found: List[Tuple[int, str]] = []
    claimed: List[Tuple[int, int]] = []  # spans already consumed by a longer match

    for surface, pattern, canonical in _SURFACE_PATTERNS:
        for m in pattern.finditer(text):
            span = (m.start(), m.end())
            if any(span[0] < e and s < span[1] for s, e in claimed):
                continue  # overlaps a longer skill we already matched
            if surface in AMBIGUOUS_SURFACE_FORMS and not _is_technical_context(
                text, span[0], span[1]
            ):
                continue
            claimed.append(span)
            found.append((span[0], canonical))

    out: List[str] = []
    seen: Set[str] = set()
    for _pos, canonical in sorted(found):
        if canonical not in seen:
            seen.add(canonical)
            out.append(canonical)
    return out


def match_skills(
    required: Iterable[str],
    candidate_skills: Iterable[str],
) -> Tuple[List[str], List[str]]:
    """Split `required` into (matched, missing) against a candidate's skills.

    Canonical set membership — O(len(required)) with no string similarity.
    Input order and original spelling of `required` are preserved in the
    output, since those are what gets shown to a recruiter.
    """
    have: Set[str] = set(canonicalize_all(candidate_skills))
    matched: List[str] = []
    missing: List[str] = []
    for skill in required or []:
        (matched if canonicalize(skill) in have else missing).append(skill)
    return matched, missing
