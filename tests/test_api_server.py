"""
tests/test_api_server.py — API surface tests
============================================

The API is the deployed surface and previously had zero test coverage.

These tests use a stub embedder and a tiny FAISS index so they run without
downloading a model, which keeps them in the fast (non-slow) suite.
"""

import importlib
import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

TEST_KEY = "test-key-not-a-placeholder"


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """Build a real index on disk, then boot the app against it."""
    import candidate_store
    import faiss_index

    candidates = [
        {
            "id": f"cand-{i:04d}",
            "name": f"Person {i}",
            "current_title": "Senior Backend Engineer" if i % 2 else "Frontend Engineer",
            "current_company": "Acme",
            "location": "Remote",
            "years_experience": 5 + (i % 10),
            "skills": ["python", "kubernetes", "postgresql"] if i % 2 else ["react", "typescript"],
        }
        for i in range(20)
    ]
    cand_path = tmp_path / "candidates.jsonl"
    cand_path.write_text("\n".join(json.dumps(c) for c in candidates) + "\n")

    index_dir = tmp_path / "output"
    index_dir.mkdir()

    rng = np.random.default_rng(1234)
    vectors = rng.random((len(candidates), 384), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    idx = faiss_index.FAISSIndex.build_flat(
        vectors, [c["id"] for c in candidates], model_key="mini"
    )
    idx.save(str(index_dir))
    candidate_store.build_offset_index(str(cand_path), str(index_dir))

    monkeypatch.setenv("RECRUITPROOF_API_KEY", TEST_KEY)
    monkeypatch.setenv("RECRUITPROOF_INDEX_DIR", str(index_dir))
    monkeypatch.setenv("RECRUITPROOF_CANDIDATES_PATH", str(cand_path))
    monkeypatch.setenv("RECRUITPROOF_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RECRUITPROOF_LEDGER_KEY", "unit-test-ledger-key")

    import api_server

    importlib.reload(api_server)

    # Stub the embedder so no model download is needed.
    class StubEmbedder:
        dim = 384
        cfg = {"hf_name": "stub"}

        def encode_one(self, text, is_query=False):
            h = abs(hash(text)) % (2**32)
            v = np.random.default_rng(h).random(384, dtype=np.float32)
            return v / np.linalg.norm(v)

    # Patch before the client starts: lifespan calls STATE.load(), which
    # constructs the embedder.
    monkeypatch.setattr(api_server, "ResumeEmbedder", lambda **kw: StubEmbedder())

    with TestClient(api_server.app) as client:
        yield client, api_server


def auth(headers=None):
    h = {"x-api-key": TEST_KEY}
    if headers:
        h.update(headers)
    return h


# --------------------------------------------------------------------- auth


def test_health_is_public(api):
    client, _ = api
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_search_requires_a_key(api):
    client, _ = api
    r = client.post("/search", json={"job_description": "Senior Backend Engineer with Python"})
    assert r.status_code == 401


def test_search_rejects_a_wrong_key(api):
    client, _ = api
    r = client.post(
        "/search",
        json={"job_description": "Senior Backend Engineer with Python"},
        headers={"x-api-key": "wrong"},
    )
    assert r.status_code == 401


def test_server_refuses_to_start_on_a_placeholder_key(monkeypatch):
    """The default key used to be the normal state of a deployment.

    docker-compose mounted .env as a volume without loading it, so
    RECRUITPROOF_API_KEY never reached the process and the fallback
    "change-me-in-production" was live.
    """
    import api_server

    monkeypatch.setenv("RECRUITPROOF_API_KEY", "change-me-in-production")
    monkeypatch.delenv("RECRUITPROOF_ALLOW_INSECURE_KEY", raising=False)
    with pytest.raises(RuntimeError, match="placeholder"):
        importlib.reload(api_server)
    # Restore a usable module for any later import in this session.
    monkeypatch.setenv("RECRUITPROOF_API_KEY", TEST_KEY)
    importlib.reload(api_server)


def test_placeholder_key_allowed_with_explicit_override(monkeypatch):
    import api_server

    monkeypatch.setenv("RECRUITPROOF_API_KEY", "change-me-in-production")
    monkeypatch.setenv("RECRUITPROOF_ALLOW_INSECURE_KEY", "1")
    importlib.reload(api_server)  # must not raise
    monkeypatch.delenv("RECRUITPROOF_ALLOW_INSECURE_KEY")
    monkeypatch.setenv("RECRUITPROOF_API_KEY", TEST_KEY)
    importlib.reload(api_server)


# ------------------------------------------------------------------- search


def test_search_returns_ranked_results(api):
    client, _ = api
    r = client.post(
        "/search",
        json={"job_description": "Senior Backend Engineer. Required skills: Python, Kubernetes."},
        headers=auth(),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["results"], "expected at least one result"
    scores = [c["score_10"] for c in body["results"]]
    assert scores == sorted(scores, reverse=True), "results must be ranked"


def test_search_reports_signal_coverage(api):
    """Candidates without engagement fields are scored on 3 of 5 signals."""
    client, _ = api
    r = client.post(
        "/search",
        json={"job_description": "Senior Backend Engineer. Required skills: Python."},
        headers=auth(),
    )
    top = r.json()["results"][0]
    assert top["signals_scored"] == 3
    assert set(top["signal_coverage"]) == {"semantic", "role_fit", "skills"}
    assert abs(sum(top["signal_coverage"].values()) - 1.0) < 1e-6


def test_search_validates_input(api):
    client, _ = api
    r = client.post("/search", json={"job_description": "short"}, headers=auth())
    assert r.status_code == 422


# ---------------------------------------------------------------- candidates


def test_get_candidate(api):
    client, _ = api
    r = client.get("/candidates/cand-0001", headers=auth())
    assert r.status_code == 200
    assert r.json()["name"] == "Person 1"


def test_unknown_candidate_is_404(api):
    client, _ = api
    assert client.get("/candidates/nope", headers=auth()).status_code == 404


def test_explain_candidate(api):
    client, _ = api
    r = client.get(
        "/candidates/cand-0001/explain",
        params={"jd": "Senior Backend Engineer. Required skills: Python, Kubernetes."},
        headers=auth(),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["in_index"] is True
    assert "python" in [s.lower() for s in body["matched_skills"]]


# --------------------------------------------------------------------- audit


def test_audit_log_never_contains_the_api_key(api):
    """/audit/logs is readable by any key holder, including the Auditor role."""
    client, _ = api
    client.post(
        "/search",
        json={"job_description": "Senior Backend Engineer with Python"},
        headers=auth(),
    )
    r = client.get("/audit/logs", headers=auth())
    assert r.status_code == 200
    body = r.json()
    assert body["events"], "search should have been audited"
    assert TEST_KEY not in json.dumps(body), "the raw API key leaked into the audit log"
    assert body["events"][0]["actor"].startswith("key:")


def test_audit_log_survives_restart(api, tmp_path):
    """The old in-memory log was lost on every restart."""
    client, api_server = api
    client.post(
        "/search",
        json={"job_description": "Senior Backend Engineer with Python"},
        headers=auth(),
    )
    from audit_ledger import AuditLedger

    ledger = AuditLedger(str(tmp_path / "audit_ledger.jsonl"))
    assert len(ledger.read_all()) >= 1
    assert ledger.verify().ok


def test_audit_chain_is_reported_as_verified(api):
    client, _ = api
    client.post(
        "/search",
        json={"job_description": "Senior Backend Engineer with Python"},
        headers=auth(),
    )
    body = client.get("/audit/logs", headers=auth()).json()
    assert body["chain_verified"] is True
    assert body["chain_keyed"] is True


def test_audit_pagination(api):
    client, _ = api
    for i in range(5):
        client.post(
            "/search",
            json={"job_description": f"Senior Backend Engineer number {i} with Python"},
            headers=auth(),
        )
    first = client.get("/audit/logs", params={"limit": 2, "offset": 0}, headers=auth()).json()
    second = client.get("/audit/logs", params={"limit": 2, "offset": 2}, headers=auth()).json()
    assert len(first["events"]) == 2
    assert len(second["events"]) == 2
    assert first["events"][0] != second["events"][0]
    # Past the end returns empty rather than wrapping around, which the old
    # negative-slice pagination did.
    beyond = client.get("/audit/logs", params={"limit": 10, "offset": 9999}, headers=auth()).json()
    assert beyond["events"] == []


# ---------------------------------------------------------------- shortlists


def test_create_and_list_shortlist(api):
    client, _ = api
    r = client.post(
        "/shortlists",
        json={"name": "Q3 backend", "jd_text": "Senior Backend", "candidate_ids": ["cand-0001"]},
        headers=auth(),
    )
    assert r.status_code == 200
    sid = r.json()["id"]
    listed = client.get("/shortlists", headers=auth()).json()["shortlists"]
    assert any(s["id"] == sid for s in listed)


# ----------------------------------------------------------------- ops/CORS


def test_metrics_is_prometheus_text(api):
    client, _ = api
    r = client.get("/metrics")
    assert r.status_code == 200
    assert "recruitproof_index_size" in r.text


def test_cors_wildcard_origin_matches(api):
    """https://*.vercel.app never matched: Starlette compares exact strings."""
    client, _ = api
    r = client.get("/health", headers={"Origin": "https://preview-abc.vercel.app"})
    assert r.headers.get("access-control-allow-origin") == "https://preview-abc.vercel.app"


def test_cors_rejects_unknown_origin(api):
    client, _ = api
    r = client.get("/health", headers={"Origin": "https://evil.example.com"})
    assert r.headers.get("access-control-allow-origin") is None
