"""
delete_raw_files.py — Signed Deletion Receipt
=============================================

Hashes every file in a directory, deletes the directory, and writes a receipt
signed with the operator's Ed25519 key so the customer can verify it
independently.

Two-phase by design
-------------------
The receipt is written twice: once as `status: "pending"` before any file is
touched, and again as `status: "deleted"` (or `"failed"` / `"partial"`) once
the removal has actually happened and been confirmed.

The previous version wrote the receipt *before* deleting, with
`"status": "deleted"` hardcoded. If `shutil.rmtree` then failed — permissions,
an open handle, a full disk — you were left holding a receipt attesting to a
deletion that had not happened. The two-phase write means a receipt can never
claim more than what actually occurred.

What "deleted" means here
-------------------------
This unlinks files. On a journaling filesystem or an SSD with wear levelling,
unlinked data remains physically recoverable until those blocks are reused, so
this is not a secure wipe and the receipt does not claim to be one — it
records `deletion_method: "unlink"`.

For a guarantee that survives forensic recovery, run the pilot's data
directory on an encrypted volume and destroy the key (crypto-shredding). That
is both stronger than overwriting and the only approach that actually holds on
modern SSDs. Pass `crypto_shredded=True` to record that this was done.

Usage:
    from delete_raw_files import generate_deletion_receipt
    generate_deletion_receipt(Path("./ingested"), Path("./receipt.json"))
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from receipt_signing import sign_receipt

#: Read files in chunks — a resume is small, but a manifest run should not
#: assume every file fits comfortably in memory.
_CHUNK = 1024 * 1024


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def generate_deletion_receipt(
    raw_dir: Path,
    receipt_path: Path,
    customer: str = "",
    crypto_shredded: bool = False,
) -> Path:
    """Hash every file in *raw_dir*, delete it, and write a signed receipt.

    Parameters
    ----------
    raw_dir : Path
        Directory containing raw resume files to delete.
    receipt_path : Path
        Where to write the JSON deletion receipt (parent dir created
        automatically if it doesn't exist).
    customer : str
        Customer name to record on the receipt.
    crypto_shredded : bool
        Set when the underlying volume is encrypted and its key has been
        destroyed, which is the only claim that survives forensic recovery
        on an SSD.

    Returns
    -------
    Path
        The receipt_path that was written.

    Raises
    ------
    FileNotFoundError
        If *raw_dir* does not exist.
    """
    if not raw_dir.exists():
        raise FileNotFoundError(f"Directory not found: {raw_dir}")

    # ── Hash every file ────────────────────────────────────────────
    file_hashes: Dict[str, str] = {}
    total_bytes = 0
    unreadable: List[Dict[str, str]] = []
    for f in sorted(raw_dir.rglob("*")):
        if not f.is_file():
            continue
        relative = str(f.relative_to(raw_dir))
        try:
            file_hashes[relative] = _sha256_file(f)
            total_bytes += f.stat().st_size
        except OSError as e:
            # Record rather than abort: a receipt that silently omits files it
            # could not read would overstate what was accounted for.
            unreadable.append({"file": relative, "error": str(e)})

    # ── Chain proof: hash of all hashes ────────────────────────────
    chain_proof = hashlib.sha256(json.dumps(file_hashes, sort_keys=True).encode()).hexdigest()

    receipt: Dict[str, object] = {
        # uuid4, not `int(time.time()) % 10000`, which collided every 2.8 hours
        "receipt_id": f"RCPT-{time.strftime('%Y%m%d', time.gmtime())}-{uuid.uuid4().hex[:12]}",
        "customer": customer,
        "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "deleted_path": str(raw_dir.resolve()),
        "file_count": len(file_hashes),
        "total_bytes": total_bytes,
        "file_hashes": file_hashes,
        "unreadable_files": unreadable,
        "chain_proof": chain_proof,
        "method": "SHA-256 per file + hash-of-hashes chain proof",
        "deletion_method": "crypto-shred" if crypto_shredded else "unlink",
        "deletion_caveat": (
            "Encrypted volume key destroyed; data is unrecoverable."
            if crypto_shredded
            else "Files were unlinked. On journaling filesystems and SSDs, "
            "unlinked data may remain physically recoverable until those "
            "blocks are reused. For an unrecoverable guarantee, run on an "
            "encrypted volume and destroy the key."
        ),
        "status": "pending",
        "completed_at": None,
    }

    receipt_path.parent.mkdir(parents=True, exist_ok=True)

    # ── Phase 1: record intent, before touching anything ───────────
    _write(receipt_path, sign_receipt(dict(receipt)))

    # ── Delete ─────────────────────────────────────────────────────
    errors: List[str] = []

    # rmtree's `onerror` is deprecated from Python 3.12 in favour of `onexc`,
    # which passes the exception directly. CI covers 3.10-3.12, so support both.
    if sys.version_info >= (3, 12):
        shutil.rmtree(raw_dir, onexc=lambda _f, path, exc: errors.append(f"{path}: {exc}"))
    else:  # pragma: no cover - exercised on 3.10/3.11
        shutil.rmtree(
            raw_dir,
            onerror=lambda _f, path, info: errors.append(f"{path}: {info[1]}"),
        )

    # ── Phase 2: record what actually happened ─────────────────────
    still_there = raw_dir.exists()
    if errors or still_there:
        receipt["status"] = "partial" if still_there else "failed"
        receipt["errors"] = errors or ["directory still present after rmtree"]
    else:
        receipt["status"] = "deleted"
    receipt["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    _write(receipt_path, sign_receipt(dict(receipt)))
    return receipt_path


def _write(path: Path, receipt: Dict[str, object]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(receipt, f, indent=2)


def verify_receipt_file(
    receipt_path: Path, public_key_b64: Optional[str] = None
) -> tuple[bool, str]:
    """Convenience wrapper: verify a receipt on disk."""
    from receipt_signing import verify_receipt

    return verify_receipt(json.loads(Path(receipt_path).read_text()), public_key_b64)
