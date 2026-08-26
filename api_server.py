"""
api_server.py — RecruitProof REST API (FastAPI)
================================================

Wraps the RecruitProof engine in a production-ready HTTP API. This is what
the Next.js dashboard and any custom integration talks to.

Endpoints
---------
  GET  /health                — liveness + version + index status
  GET  /metrics               — Prometheus-format metrics
  POST /search                — multi-signal ranked search (the killer endpoint)
  GET  /candidates/{id}       — full candidate record
  GET  /candidates/{id}/explain  — per-candidate signal breakdown + reasoning
  GET  /shortlists            — list saved shortlists
  POST /shortlists            — save a shortlist from a search
  GET  /audit/logs            — audit trail (paginated)
  GET  /openapi.json          — OpenAPI 3.1 spec

Auth
----
All endpoints except /health, /metrics and /openapi.json require an `x-api-key`
header matching the `RECRUITPROOF_API_KEY` env var.

The server refuses to start when that variable is unset or still holds the
placeholder value. It previously fell back to the literal
"change-me-in-production" — and because docker-compose mounted `.env` as a
volume without ever loading it, that fallback was the *normal* state of a
deployment that looked correctly configured.

Keys are never written to the audit log. The log records a stable key
identifier (`key:<sha256 prefix>`) instead, since /audit/logs is readable by
anyone holding a key — including the read-only Auditor role in SECURITY.md.

Audit
-----
Events go to the hash-chained AuditLedger on disk, not an in-memory list.
The previous in-memory log was capped at 10k events and lost on every restart,
which does not support the "every search is recorded" claim in the README.

Usage
-----
  uvicorn api_server:app --host 0.0.0.0 --port 8000 --reload

Or via Docker / Make:
  make dev
  make docker-run
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

# Make the engine modules importable when running from the repo root
sys.path.insert(0, str(Path(__file__).parent))

from audit_ledger import AuditLedger
from candidate_store import CandidateStore, resolve_candidates_path
from embedder import ResumeEmbedder
from faiss_index import FAISSIndex
from jd_parser import parse_jd
from ranker import MultiSignalRanker, generate_reasoning, normalize_semantic_scores

# Optional hybrid retrieval
try:
    from hybrid_retrieval import BM25Index, HybridRetriever

    _HAS_HYBRID = True
except ImportError:
    _HAS_HYBRID = False

# Optional: version metadata
try:
    from __version__ import __brand__, __version__
except ImportError:
    __version__ = "0.3.0"
    __brand__ = "RecruitProof"


# ============================================================================
# Configuration
# ============================================================================

DATA_DIR = Path(os.environ.get("RECRUITPROOF_DATA_DIR", "/data"))
INDEX_DIR = Path(os.environ.get("RECRUITPROOF_INDEX_DIR", "output"))
CANDIDATES_PATH = os.environ.get("RECRUITPROOF_CANDIDATES_PATH")
MODEL_KEY = os.environ.get("RECRUITPROOF_MODEL", "mini")

#: Placeholder values shipped in .env.example. Serving on one of these means
#: the deployment is effectively unauthenticated.
_PLACEHOLDER_KEYS = {"change-me-in-production", "change-me", "your-api-key", ""}


def _require_api_key_config() -> str:
    """Read RECRUITPROOF_API_KEY, refusing to run on a placeholder.

    Failing to start is the right behaviour here: the alternative is an API
    that looks healthy while accepting a key printed in a public repository.
    Set RECRUITPROOF_ALLOW_INSECURE_KEY=1 to override for local development.
    """
    key = os.environ.get("RECRUITPROOF_API_KEY", "")
    if key.strip().lower() in _PLACEHOLDER_KEYS:
        if os.environ.get("RECRUITPROOF_ALLOW_INSECURE_KEY") == "1":
            print(
                "[api] WARNING: running with a placeholder API key because "
                "RECRUITPROOF_ALLOW_INSECURE_KEY=1. Never do this in production.",
                file=sys.stderr,
            )
            return key or "change-me-in-production"
        raise RuntimeError(
            "RECRUITPROOF_API_KEY is unset or still a placeholder. Set it to a "
            "strong secret before starting the server (docker-compose reads it "
            "via env_file). For local development only, set "
            "RECRUITPROOF_ALLOW_INSECURE_KEY=1."
        )
    return key


API_KEY = _require_api_key_config()


def key_id(key: str) -> str:
    """Stable, non-reversible identifier for an API key.

    The audit log records this instead of the key itself. /audit/logs is
    readable by anyone holding a valid key, so writing the credential into the
    log handed it to every reader of the log.
    """
    return "key:" + hashlib.sha256(key.encode()).hexdigest()[:12]


# CORS — explicit origins plus an optional regex for preview deployments.
# Starlette matches allow_origins by exact string equality, so the previous
# "https://*.vercel.app" entry never matched anything; wildcards need
# allow_origin_regex.
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "RECRUITPROOF_CORS_ORIGINS", "http://localhost:3000,http://localhost:8000"
    ).split(",")
    if o.strip() and "*" not in o
]
_wildcard_origins = [
    o.strip()
    for o in os.environ.get("RECRUITPROOF_CORS_ORIGINS", "https://*.vercel.app").split(",")
    if "*" in o
]
ALLOWED_ORIGIN_REGEX = (
    "|".join(re.escape(o).replace(r"\*", r"[^.]+") for o in _wildcard_origins)
    if _wildcard_origins
    else None
)


# ============================================================================
# App + state
# ============================================================================


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Load the index and embedder once, at startup.

    Replaces @app.on_event("startup"), which is deprecated in current FastAPI.
    """
    STATE.load()
    yield


app = FastAPI(
    title=f"{__brand__} API",
    version=__version__,
    description="Open-source, local-first enterprise candidate intelligence.",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    # No cookies are involved — auth is an x-api-key header — so credentialed
    # requests are not needed, and allowing them widens the surface for free.
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["x-api-key", "content-type"],
)


class AppState:
    """Singleton-style state. The index/embedder are loaded once on startup."""

    def __init__(self):
        self.index: Optional[FAISSIndex] = None
        self.bm25: Optional[Any] = None
        self.embedder: Optional[ResumeEmbedder] = None
        self.store: Optional[CandidateStore] = None
        self.shortlists: Dict[str, Dict] = {}
        self.ledger = AuditLedger(str(DATA_DIR / "audit_ledger.jsonl"))
        self.search_count = 0

    def load(self):
        """Load the FAISS index (+ optional BM25 + candidate store) on startup."""
        try:
            if (INDEX_DIR / "candidates.faiss").exists():
                self.index = FAISSIndex.load(str(INDEX_DIR))
                print(
                    f"[api] FAISS index loaded: {len(self.index.candidate_ids):,} candidates",
                    file=sys.stderr,
                )
            if _HAS_HYBRID and (INDEX_DIR / "bm25_corpus.json").exists():
                self.bm25 = BM25Index.load(str(INDEX_DIR))
                print(
                    f"[api] BM25 index loaded: {len(self.bm25.candidate_ids):,} docs",
                    file=sys.stderr,
                )

            # Candidate store: O(1) lookups via the precomputed offset index.
            path = CANDIDATES_PATH or resolve_candidates_path(str(INDEX_DIR))
            if path and os.path.exists(path):
                self.store = CandidateStore(path, str(INDEX_DIR))
                if self.store.indexed:
                    print(
                        f"[api] Candidate store: {len(self.store):,} indexed " f"({path})",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"[api] WARN: no {path} offset index found; candidate "
                        "lookups will scan the file on every request. Re-run "
                        "precompute.py to build one.",
                        file=sys.stderr,
                    )

            self.embedder = ResumeEmbedder(model_key=MODEL_KEY)
            print(f"[api] Embedder loaded: {self.embedder.cfg['hf_name']}", file=sys.stderr)
            _ = self.embedder.encode_one("warmup", is_query=True)
            print("[api] Embedder warmed", file=sys.stderr)

            # Guard against an index built with a different model. Mismatched
            # dimensions otherwise fail deep inside FAISS with an opaque assert.
            if self.index is not None and self.index.dim != self.embedder.dim:
                raise RuntimeError(
                    f"index dimension {self.index.dim} does not match model "
                    f"{MODEL_KEY} ({self.embedder.dim}). Rebuild the index with "
                    f"the same model, or set RECRUITPROOF_MODEL to match."
                )
            if (
                self.index is not None
                and self.index.model_key
                and self.index.model_key != MODEL_KEY
            ):
                # Same dimension, different model still means the query and the
                # stored vectors live in different embedding spaces.
                raise RuntimeError(
                    f"index was built with model {self.index.model_key!r} but "
                    f"RECRUITPROOF_MODEL is {MODEL_KEY!r}. Vectors are not "
                    f"comparable across models; rebuild or change the setting."
                )
        except Exception as e:
            print(f"[api] WARN: could not load index on startup: {e}", file=sys.stderr)

    def audit(self, action: str, detail: str, user: str = "api", ip: str = "") -> Dict:
        """Append to the hash-chained ledger on disk.

        `user` must be a key *identifier*, never a raw API key — /audit/logs
        returns these records to anyone holding a key.
        """
        try:
            return self.ledger.append(action, {"detail": detail, "ip": ip}, actor=user)
        except OSError as e:
            # An audit failure must be visible, but must not take the API down.
            print(f"[api] ERROR: audit write failed: {e}", file=sys.stderr)
            return {}

    def audit_events(self) -> List[Dict]:
        return self.ledger.read_all()


STATE = AppState()


# ============================================================================
# Auth dependency
# ============================================================================


async def require_api_key(
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
) -> str:
    """Validate the x-api-key header and return a log-safe key identifier.

    Returns an identifier, not the key: callers pass this straight into the
    audit log, and the previous version passed the credential itself.

    The comparison is constant-time. A plain `!=` on a secret is a
    byte-at-a-time timing oracle, and there is no rate limiting in front of it.
    """
    if not x_api_key or not hmac.compare_digest(x_api_key, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing x-api-key header")
    return key_id(x_api_key)


# ============================================================================
# Models
# ============================================================================


class SearchRequest(BaseModel):
    job_description: str = Field(..., min_length=10, description="Free-form job description text")
    top_k: int = Field(20, ge=1, le=500, description="Number of top candidates to return")
    hybrid: bool = Field(
        True, description="Use hybrid retrieval (FAISS dense + BM25 sparse via RRF)"
    )
    recall_factor: int = Field(
        5, ge=1, le=20, description="FAISS fetches recall_factor*top_k before re-ranking"
    )
    dense_weight: float = Field(1.0, ge=0.0, le=10.0)
    sparse_weight: float = Field(1.0, ge=0.0, le=10.0)


class CandidateResult(BaseModel):
    rank: int
    candidate_id: str
    name: str
    current_title: str = ""
    current_company: str = ""
    years_experience: Optional[int] = None
    location: str = ""
    score_10: float
    signals: Dict[str, float]
    #: Realized weight per signal. Signals the candidate had no data for are
    #: absent, and their weight was redistributed across the rest.
    signal_coverage: Dict[str, float] = {}
    signals_scored: int = 0
    matched_skills: List[str]
    missing_skills: List[str]
    reasoning: str


class SearchResponse(BaseModel):
    query_jd_summary: str
    parsed_jd: Dict[str, Any]
    timing_ms: Dict[str, float]
    results: List[CandidateResult]


class ShortlistCreate(BaseModel):
    name: str
    jd_text: str
    candidate_ids: List[str]


# ============================================================================
# Helpers
# ============================================================================


def _candidate_lookup(candidate_ids: List[str], fill_missing: bool = False) -> Dict[str, Dict]:
    """Bulk-load candidate metadata for the given ids.

    Backed by the precomputed byte-offset index: one seek per id instead of
    streaming the entire candidate file on every request.

    `fill_missing=True` substitutes a stub for ids the store doesn't have, so
    the search path still ranks a candidate the vector index returned rather
    than dropping it silently. Endpoints that address a single candidate leave
    it False so a genuinely unknown id can 404.
    """
    if STATE.store is None:
        return {cid: {"id": cid, "name": cid} for cid in candidate_ids} if fill_missing else {}
    found = STATE.store.get_many(candidate_ids)
    if fill_missing:
        for cid in candidate_ids:
            found.setdefault(cid, {"id": cid, "name": cid})
    return found


def _do_search(
    jd_text: str,
    top_k: int,
    hybrid: bool,
    recall_factor: int,
    dense_weight: float,
    sparse_weight: float,
) -> tuple[list, dict, dict]:
    """Run the search pipeline. Returns (results, jd, timing)."""
    if STATE.index is None:
        raise HTTPException(
            status_code=503,
            detail="FAISS index not loaded. POST /admin/reload or check server logs.",
        )
    t_total = time.time()
    timing = {}

    # 1) Parse JD
    t = time.time()
    jd = parse_jd(jd_text)
    timing["parse_ms"] = (time.time() - t) * 1000

    # 2) Embed JD
    t = time.time()
    jd_vec = STATE.embedder.encode_one(jd_text, is_query=True)
    timing["embed_ms"] = (time.time() - t) * 1000

    # 3) Retrieval (hybrid or dense-only)
    t = time.time()
    fetch_k = min(top_k * recall_factor, len(STATE.index.candidate_ids))
    if hybrid and STATE.bm25 is not None:
        retriever = HybridRetriever(STATE.index, STATE.bm25, embedder=STATE.embedder)
        fused, debug = retriever.search(
            jd_text, top_k=fetch_k, dense_weight=dense_weight, sparse_weight=sparse_weight
        )
        timing["faiss_ms"] = debug["dense_ms"]
        timing["sparse_ms"] = debug["sparse_ms"]
        timing["fuse_ms"] = debug["fuse_ms"]
        # Recover dense sims for the fused set
        dense_sims, dense_idxs = STATE.index.search(jd_vec, top_k=fetch_k)
        sim_by_id = {
            STATE.index.candidate_ids[i]: float(s) for s, i in zip(dense_sims, dense_idxs) if i >= 0
        }
        fetched_ids = [cid for cid, _, _ in fused]
        fetched_sims = [sim_by_id.get(cid, 0.0) for cid in fetched_ids]
    else:
        sims, idxs = STATE.index.search(jd_vec, top_k=fetch_k)
        timing["faiss_ms"] = (time.time() - t) * 1000
        fetched_ids = [STATE.index.candidate_ids[i] for i in idxs if i >= 0]
        fetched_sims = [float(s) for s, i in zip(sims, idxs) if i >= 0]
    timing["retrieval_ms"] = (time.time() - t) * 1000

    # 4) Multi-signal re-rank
    t = time.time()
    ranker = MultiSignalRanker(jd)
    lookup = _candidate_lookup(fetched_ids, fill_missing=True)
    scored = []
    # Normalize across the retrieved set so the semantic signal spans its full
    # range rather than being compressed into the top third of the scale.
    norm_sims = normalize_semantic_scores(fetched_sims)
    for cid, norm_sim in zip(fetched_ids, norm_sims):
        cand = lookup.get(cid, {"id": cid, "name": cid, "skills": [], "years_experience": 0})
        cs = ranker.score(cand, norm_sim, semantic_prenormalized=True)
        scored.append(cs)
    scored.sort(key=lambda c: (-c.score_10, -c.semantic))
    for i, cs in enumerate(scored):
        cs.rank = i + 1
    top_n = scored[:top_k]
    timing["rank_ms"] = (time.time() - t) * 1000

    # 5) Reasoning (local template — LLM is opt-in via env var)
    for cs in top_n:
        cand = lookup.get(cs.candidate_id, {"id": cs.candidate_id, "name": cs.candidate_id})
        cs.reasoning = generate_reasoning(cs, cand, jd, use_llm=False, llm_client=None)

    timing["total_ms"] = (time.time() - t_total) * 1000

    results = []
    for cs in top_n:
        cand = lookup.get(cs.candidate_id, {})
        results.append(
            CandidateResult(
                rank=cs.rank,
                candidate_id=cs.candidate_id,
                name=cand.get("name", cs.candidate_id),
                current_title=cand.get("current_title", ""),
                current_company=cand.get("current_company", ""),
                years_experience=cand.get("years_experience"),
                location=cand.get("location", ""),
                score_10=cs.score_10,
                signals=cs.signals,
                signal_coverage=cs.signal_coverage,
                signals_scored=cs.signals_scored,
                matched_skills=cs.matched_skills,
                missing_skills=cs.missing_skills,
                reasoning=cs.reasoning,
            )
        )
    return results, jd, timing


# ============================================================================
# Endpoints
# ============================================================================


@app.get("/health", tags=["ops"])
async def health():
    """Liveness probe. Returns 200 if the server is up."""
    return {
        "status": "ok",
        "version": __version__,
        "brand": __brand__,
        "index_loaded": STATE.index is not None,
        "index_size": len(STATE.index.candidate_ids) if STATE.index else 0,
        "hybrid_enabled": STATE.bm25 is not None,
        "model": MODEL_KEY,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@app.get("/metrics", tags=["ops"])
async def metrics():
    """Prometheus-format metrics."""
    lines = [
        "# TYPE recruitproof_index_size gauge",
        f"recruitproof_index_size {len(STATE.index.candidate_ids) if STATE.index else 0}",
        "# TYPE recruitproof_hybrid_enabled gauge",
        f"recruitproof_hybrid_enabled {1 if STATE.bm25 else 0}",
        "# TYPE recruitproof_searches_total counter",
        f"recruitproof_searches_total {STATE.search_count}",
        "# TYPE recruitproof_shortlists_total counter",
        f"recruitproof_shortlists_total {len(STATE.shortlists)}",
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain")


@app.post("/search", response_model=SearchResponse, tags=["search"])
async def search(req: SearchRequest, _api_key: str = Depends(require_api_key)):
    """The killer endpoint: multi-signal ranked candidate search."""
    results, jd, timing = _do_search(
        req.job_description,
        req.top_k,
        req.hybrid,
        req.recall_factor,
        req.dense_weight,
        req.sparse_weight,
    )
    STATE.search_count += 1
    STATE.audit(
        "search", f"top-{req.top_k} hybrid={req.hybrid} → {len(results)} results", user=_api_key
    )
    return SearchResponse(
        query_jd_summary=req.job_description[:200],
        parsed_jd={k: v for k, v in jd.items() if k != "raw_text"},
        timing_ms=timing,
        results=results,
    )


@app.get("/candidates/{candidate_id}", tags=["candidates"])
async def get_candidate(candidate_id: str, _api_key: str = Depends(require_api_key)):
    """Full candidate record by id."""
    lookup = _candidate_lookup([candidate_id])
    if candidate_id not in lookup:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id} not found")
    STATE.audit("view_candidate", candidate_id, user=_api_key)
    return lookup[candidate_id]


@app.get("/candidates/{candidate_id}/explain", tags=["candidates"])
async def explain_candidate(
    candidate_id: str,
    jd: str = Query(..., description="JD text to explain against"),
    _api_key: str = Depends(require_api_key),
):
    """Per-candidate signal breakdown + reasoning."""
    lookup = _candidate_lookup([candidate_id])
    if candidate_id not in lookup:
        raise HTTPException(status_code=404, detail=f"Candidate {candidate_id} not found")
    cand = lookup[candidate_id]
    parsed_jd = parse_jd(jd)
    ranker = MultiSignalRanker(parsed_jd)
    # Cosine similarity for this one candidate against the JD.
    #
    # An earlier fix here replaced a positional-index bug by searching the
    # entire index and building a {candidate_id: similarity} map — correct, but
    # it allocated a 1M-entry dict per call to read a single float out of it.
    # Reconstructing the stored vector and taking one dot product is O(1).
    sim = None
    if STATE.index is not None:
        row = STATE.index.row_of(candidate_id)
        if row is not None:
            jd_vec = STATE.embedder.encode_one(jd, is_query=True)
            sim = STATE.index.similarity_to(jd_vec, row)

    if sim is None:
        # Not in the index: score without a semantic component rather than
        # inventing a 0.5 that silently reads as an average match.
        cs = ranker.score(cand, 0.0, semantic_prenormalized=True)
    else:
        cs = ranker.score(cand, sim)
    cs.reasoning = generate_reasoning(cs, cand, parsed_jd, use_llm=False, llm_client=None)
    STATE.audit("explain_candidate", candidate_id, user=_api_key)
    return {
        "candidate_id": candidate_id,
        "name": cand.get("name", candidate_id),
        "score_10": cs.score_10,
        "signals": cs.signals,
        "signal_coverage": cs.signal_coverage,
        "signals_scored": cs.signals_scored,
        "in_index": sim is not None,
        "matched_skills": cs.matched_skills,
        "missing_skills": cs.missing_skills,
        "reasoning": cs.reasoning,
        "parsed_jd": {k: v for k, v in parsed_jd.items() if k != "raw_text"},
    }


@app.get("/shortlists", tags=["shortlists"])
async def list_shortlists(_api_key: str = Depends(require_api_key)):
    """List saved shortlists."""
    return {"shortlists": list(STATE.shortlists.values())}


@app.post("/shortlists", tags=["shortlists"])
async def create_shortlist(req: ShortlistCreate, _api_key: str = Depends(require_api_key)):
    """Save a shortlist."""
    sid = str(uuid.uuid4())[:8]
    STATE.shortlists[sid] = {
        "id": sid,
        "name": req.name,
        "jd_text": req.jd_text,
        "candidate_ids": req.candidate_ids,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    STATE.audit(
        "create_shortlist", f"{req.name} ({len(req.candidate_ids)} candidates)", user=_api_key
    )
    return STATE.shortlists[sid]


@app.get("/audit/logs", tags=["audit"])
async def audit_logs(
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    _api_key: str = Depends(require_api_key),
):
    """Audit trail, newest first, from the hash-chained ledger on disk.

    `chain_verified` reports whether the ledger still verifies, so a reader can
    tell an intact trail from a tampered one without a separate call.
    """
    events = STATE.audit_events()
    total = len(events)
    newest_first = list(reversed(events))
    page = newest_first[offset : offset + limit]
    result = STATE.ledger.verify()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "chain_verified": result.ok,
        "chain_keyed": result.keyed,
        "events": page,
    }


@app.post("/admin/reload", tags=["admin"])
async def reload_index(_api_key: str = Depends(require_api_key)):
    """Force-reload the FAISS + BM25 index from disk. Use after `precompute.py`."""
    STATE.load()
    STATE.audit("reload_index", "manual reload", user=_api_key)
    return {
        "status": "reloaded",
        "index_size": len(STATE.index.candidate_ids) if STATE.index else 0,
    }


# ============================================================================
# Run
# ============================================================================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api_server:app", host="0.0.0.0", port=8000, reload=True)
