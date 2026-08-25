"""
tests/test_audit_ledger.py — Tamper-evidence tests
==================================================

The point of a hash-chained audit log is that someone who can write to the
file cannot rewrite history undetected. The previous implementation chained
plain SHA-256, so anyone with write access could alter an event and recompute
the whole chain — producing a file that verified perfectly.

These tests assert the property, not the implementation.
"""

import hashlib
import json
import multiprocessing

import pytest

from audit_ledger import GENESIS, AuditLedger

KEY = b"unit-test-key"


@pytest.fixture()
def ledger(tmp_path):
    return AuditLedger(str(tmp_path / "ledger.jsonl"), key=KEY)


def _forge(path, mutate):
    """Rewrite the ledger with `mutate` applied, recomputing an unkeyed chain.

    This is exactly what an attacker with write access but no key can do.
    """
    events = [json.loads(line) for line in open(path)]
    mutate(events)
    prev = GENESIS
    for e in events:
        e.pop("event_hash", None)
        e["previous_hash"] = prev
        e["event_hash"] = hashlib.sha256(
            json.dumps(e, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        prev = e["event_hash"]
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(e) for e in events) + "\n")


def test_empty_ledger_verifies(ledger):
    assert ledger.verify().ok


def test_clean_chain_verifies(ledger):
    ledger.append("ingest_started", {"files": 5000})
    ledger.append("ingest_complete", {"parsed": 4987, "failed": 13})
    result = ledger.verify()
    assert result.ok
    assert result.keyed
    assert result.events_verified == 2


def test_altered_event_is_detected(ledger):
    ledger.append("ingest_started", {"files": 5000})
    ledger.append("ingest_complete", {"parsed": 4987, "failed": 13})

    def hide_failures(events):
        events[1]["details"]["failed"] = 0

    _forge(ledger.path, hide_failures)
    result = ledger.verify()
    assert not result.ok
    assert any("mismatch" in e for e in result.errors)


def test_inserted_event_is_detected(ledger):
    ledger.append("a", {})
    ledger.append("b", {})

    def insert(events):
        events.insert(1, dict(events[0], action="fabricated"))

    _forge(ledger.path, insert)
    assert not ledger.verify().ok


def test_reordered_events_are_detected(ledger):
    ledger.append("first", {})
    ledger.append("second", {})
    ledger.append("third", {})

    def swap(events):
        events[0], events[2] = events[2], events[0]

    _forge(ledger.path, swap)
    assert not ledger.verify().ok


def test_truncation_needs_an_anchor(ledger):
    """Dropping trailing events leaves a self-consistent chain."""
    ledger.append("a", {})
    ledger.append("b", {})
    ledger.append("c", {})
    anchor = ledger.head()

    lines = open(ledger.path).readlines()
    with open(ledger.path, "w") as f:
        f.writelines(lines[:-1])

    assert ledger.verify().ok, "a truncated chain is internally consistent"
    result = ledger.verify(expected_head=anchor)
    assert not result.ok
    assert any("head mismatch" in e for e in result.errors)


def test_wrong_key_cannot_verify(tmp_path):
    path = str(tmp_path / "l.jsonl")
    AuditLedger(path, key=b"real-key").append("a", {})
    assert not AuditLedger(path, key=b"attacker-key").verify().ok


def test_unkeyed_chain_is_reported_as_unkeyed(tmp_path):
    """An unkeyed ledger must never be presentable as a keyed one."""
    path = str(tmp_path / "l.jsonl")
    unkeyed = AuditLedger(path, key=None)
    unkeyed.append("a", {})
    result = unkeyed.verify()
    assert result.ok
    assert not result.keyed, "unkeyed chains must be labelled as such"


def _worker(path, worker_id):
    led = AuditLedger(path, key=KEY)
    for n in range(20):
        led.append("event", {"worker": worker_id, "n": n})


def test_concurrent_appends_do_not_fork_the_chain(tmp_path):
    """uvicorn runs multiple workers; each held its own in-memory chain head."""
    path = str(tmp_path / "concurrent.jsonl")
    procs = [multiprocessing.Process(target=_worker, args=(path, i)) for i in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)

    result = AuditLedger(path, key=KEY).verify()
    assert result.ok, f"chain forked under concurrent writes: {result.errors}"
    assert result.events_verified == 80
