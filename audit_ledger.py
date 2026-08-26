"""
audit_ledger.py — Keyed, Tamper-Evident Audit Ledger
=====================================================

An append-only audit log where each event carries a keyed MAC over its own
contents and the previous event's MAC. Altering, reordering, inserting or
truncating events breaks the chain in a way the holder of the key can detect.

Why keyed
---------
The previous implementation chained plain SHA-256. That detects *corruption*,
but not tampering: anyone who can edit the file can alter an event and
recompute every hash from that point forward, producing a chain that passes
verification perfectly. The threat model for an audit log is specifically an
insider who can write to it, so an unkeyed chain does not do the job the
compliance documentation claims it does.

Events are now MAC'd with HMAC-SHA256 under a key that lives outside the file
(`RECRUITPROOF_LEDGER_KEY`, or a mode-0600 key file). Forging the chain now
requires the key as well as write access.

Anchoring
---------
A keyed chain still cannot stop someone who holds the key. For an external
guarantee, periodically publish the head MAC somewhere you do not control —
`head()` returns it, and `verify()` accepts an `expected_head` to check the
file against a value you recorded earlier.

Unkeyed mode
------------
With no key configured the ledger falls back to plain SHA-256 and marks every
event `"keyed": false`. That keeps local development working, but `verify()`
reports the mode so nothing can present an unkeyed chain as a keyed one.

Concurrency
-----------
Appends take an exclusive `flock` and re-read the tail under it, so multiple
workers (uvicorn runs several) cannot interleave writes and fork the chain.

Usage:
    from audit_ledger import AuditLedger

    ledger = AuditLedger("runs/pilot_001/audit_ledger.jsonl")
    ledger.append("ingest_started", {"zip": "export.zip", "file_count": 5000})
    ledger.append("ingest_complete", {"parsed": 4987, "failed": 13})
    result = ledger.verify()      # VerifyResult(ok=True, keyed=True, ...)

CLI:
    python audit_ledger.py --verify runs/pilot_001/audit_ledger.jsonl
    python audit_ledger.py --read runs/pilot_001/audit_ledger.jsonl
    python audit_ledger.py --head runs/pilot_001/audit_ledger.jsonl
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

GENESIS = "0" * 64

#: Environment variable holding the ledger MAC key (hex or raw text).
KEY_ENV = "RECRUITPROOF_LEDGER_KEY"
#: Fallback key file, used when the env var is unset.
KEY_FILE_ENV = "RECRUITPROOF_LEDGER_KEY_FILE"


def load_key() -> Optional[bytes]:
    """Load the ledger MAC key, or None if the ledger is running unkeyed.

    Checks the environment first, then a key file. The key file must not be
    world- or group-readable — a MAC key sitting in a 0644 file protects
    nothing, and failing loudly is better than silently downgrading.
    """
    raw = os.environ.get(KEY_ENV)
    if raw:
        return raw.encode()

    path = os.environ.get(KEY_FILE_ENV)
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"{KEY_FILE_ENV}={path} does not exist")
    mode = p.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError(
            f"ledger key file {path} is group/world accessible (mode "
            f"{stat.S_IMODE(mode):04o}); chmod 600 it"
        )
    return p.read_bytes().strip()


def _digest(payload: bytes, key: Optional[bytes]) -> str:
    """MAC the payload under `key`, or hash it when running unkeyed."""
    if key:
        return hmac.new(key, payload, hashlib.sha256).hexdigest()
    return hashlib.sha256(payload).hexdigest()


def _canonical(event: Dict[str, Any]) -> bytes:
    """Stable serialization of an event for MAC purposes."""
    return json.dumps(event, sort_keys=True, separators=(",", ":")).encode()


@dataclass
class VerifyResult:
    """Outcome of a chain verification."""

    ok: bool
    keyed: bool
    events_verified: int = 0
    head: str = GENESIS
    errors: List[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


class AuditLedger:
    """An append-only, keyed, tamper-evident audit log."""

    def __init__(self, path: str, key: Optional[bytes] = None):
        self.path = Path(path)
        self.key = key if key is not None else load_key()
        self.keyed = self.key is not None

    # ----------------------------------------------------------------- append

    def append(
        self,
        action: str,
        details: Dict[str, Any],
        actor: str = "system",
        run_id: str = "",
        pii_hashes: Optional[List[str]] = None,
    ) -> Dict:
        """Append an event. Returns the event dict, including its MAC.

        The previous MAC is re-read from disk under the same exclusive lock
        that guards the write, so concurrent writers serialize instead of
        forking the chain from a stale in-memory pointer.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Open for append; "a+" lets us read the existing tail under the lock.
        with open(self.path, "a+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.seek(0)
                previous_hash = self._tail_hash(f)

                event: Dict[str, Any] = {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "run_id": run_id,
                    "actor": actor,
                    "action": action,
                    "details": details,
                    "previous_hash": previous_hash,
                    "keyed": self.keyed,
                }
                if pii_hashes:
                    event["pii_hashes"] = pii_hashes

                event["event_hash"] = _digest(_canonical(event), self.key)

                f.seek(0, os.SEEK_END)
                f.write(json.dumps(event) + "\n")
                f.flush()
                os.fsync(f.fileno())
                return event
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _tail_hash(handle) -> str:
        """Return the last event's MAC, or the genesis value for a new file."""
        last = GENESIS
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                last = json.loads(line).get("event_hash", last)
            except json.JSONDecodeError:
                continue
        return last

    # ----------------------------------------------------------------- verify

    def head(self) -> str:
        """The current head MAC — publish this to anchor the chain externally."""
        if not self.path.exists():
            return GENESIS
        with open(self.path, "r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                return self._tail_hash(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def verify(self, expected_head: Optional[str] = None) -> VerifyResult:
        """Verify the chain. Returns a VerifyResult (truthy when intact).

        `expected_head` compares the final MAC against a value recorded
        elsewhere, which is what catches wholesale truncation of the tail — a
        chain that has had its last N events removed is otherwise internally
        consistent.
        """
        if not self.path.exists():
            return VerifyResult(ok=True, keyed=self.keyed)

        errors: List[str] = []
        previous_hash = GENESIS
        line_num = 0
        saw_unkeyed = False

        with open(self.path, "r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    line_num += 1
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError as e:
                        errors.append(f"line {line_num}: invalid JSON: {e}")
                        break

                    stored_hash = event.pop("event_hash", None)
                    if not stored_hash:
                        errors.append(f"line {line_num}: missing event_hash")
                        break

                    if not event.get("keyed", False):
                        saw_unkeyed = True

                    if event.get("previous_hash", "") != previous_hash:
                        errors.append(
                            f"line {line_num}: previous_hash mismatch "
                            f"(expected {previous_hash[:12]}..., "
                            f"got {str(event.get('previous_hash', ''))[:12]}...)"
                        )
                        break

                    # An event written keyed must be verified keyed, and vice
                    # versa, so a keyed chain cannot be rewritten unkeyed.
                    key = self.key if event.get("keyed", False) else None
                    computed = _digest(_canonical(event), key)
                    if not hmac.compare_digest(computed, stored_hash):
                        errors.append(
                            f"line {line_num}: event_hash mismatch "
                            f"(stored {stored_hash[:12]}..., computed {computed[:12]}...)"
                        )
                        break

                    previous_hash = stored_hash
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

        if expected_head is not None and not errors:
            if not hmac.compare_digest(previous_hash, expected_head):
                errors.append(
                    f"head mismatch: expected {expected_head[:12]}..., "
                    f"found {previous_hash[:12]}... (events may have been truncated)"
                )

        return VerifyResult(
            ok=not errors,
            keyed=self.keyed and not saw_unkeyed,
            events_verified=line_num,
            head=previous_hash,
            errors=errors,
        )

    # ------------------------------------------------------------------- read

    def read_all(self) -> List[Dict]:
        """Read all events from the ledger."""
        events: List[Dict] = []
        if not self.path.exists():
            return events
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return events


def main():
    ap = argparse.ArgumentParser(description="RecruitProof — keyed audit ledger")
    ap.add_argument("path", help="Path to the audit_ledger.jsonl file")
    ap.add_argument("--verify", action="store_true", help="Verify the chain")
    ap.add_argument("--read", action="store_true", help="Print all events")
    ap.add_argument("--head", action="store_true", help="Print the head MAC")
    ap.add_argument(
        "--expected-head",
        help="Compare the head against a previously anchored value",
    )
    args = ap.parse_args()

    ledger = AuditLedger(args.path)

    if args.head:
        print(ledger.head())
        return

    if args.verify:
        result = ledger.verify(expected_head=args.expected_head)
        mode = "keyed (HMAC-SHA256)" if result.keyed else "UNKEYED (SHA-256 only)"
        if result.ok:
            print(
                f"  Chain intact — {result.events_verified} events, {mode}",
                file=sys.stderr,
            )
            if not result.keyed:
                print(
                    f"  WARNING: unkeyed chains detect corruption, not tampering. "
                    f"Set {KEY_ENV} to make the ledger tamper-evident.",
                    file=sys.stderr,
                )
            print(f"  head: {result.head}", file=sys.stderr)
        else:
            for err in result.errors:
                print(f"  FAIL {err}", file=sys.stderr)
        sys.exit(0 if result.ok else 1)
    elif args.read:
        for e in ledger.read_all():
            print(json.dumps(e, indent=2))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
