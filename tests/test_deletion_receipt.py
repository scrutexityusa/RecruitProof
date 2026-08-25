"""
tests/test_deletion_receipt.py — Signed deletion receipt tests
==============================================================

The deletion receipt is the artifact the pilot pitch rests on. It was titled
"Cryptographically Signed" while carrying no signature, and it was written
before the deletion with status hardcoded to "deleted".
"""

import json
import shutil

import pytest

from delete_raw_files import generate_deletion_receipt, verify_receipt_file
from receipt_signing import generate_keypair, sign_receipt, verify_receipt


@pytest.fixture()
def signing_key(tmp_path, monkeypatch):
    priv, pub = generate_keypair()
    key_file = tmp_path / "signing.key"
    key_file.write_text(priv)
    key_file.chmod(0o600)
    monkeypatch.setenv("RECRUITPROOF_SIGNING_KEY_FILE", str(key_file))
    return pub


@pytest.fixture()
def raw_dir(tmp_path):
    d = tmp_path / "raw"
    d.mkdir()
    for i in range(3):
        (d / f"cv{i}.txt").write_text(f"resume {i}")
    return d


def test_receipt_is_signed_and_verifies(tmp_path, raw_dir, signing_key):
    receipt_path = tmp_path / "receipt.json"
    generate_deletion_receipt(raw_dir, receipt_path, customer="Acme")

    receipt = json.loads(receipt_path.read_text())
    assert receipt["signed"] is True
    assert receipt["signature_algorithm"] == "Ed25519"

    ok, reason = verify_receipt_file(receipt_path, signing_key)
    assert ok, reason


def test_tampered_receipt_fails_verification(tmp_path, raw_dir, signing_key):
    receipt_path = tmp_path / "receipt.json"
    generate_deletion_receipt(raw_dir, receipt_path)

    receipt = json.loads(receipt_path.read_text())
    receipt["file_count"] = 0  # claim we never held any files
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(receipt))

    ok, reason = verify_receipt_file(tampered, signing_key)
    assert not ok
    assert "tampered" in reason


def test_receipt_signed_by_another_key_is_rejected(tmp_path, raw_dir, signing_key):
    """A forged receipt signed with the attacker's own key must not pass."""
    receipt_path = tmp_path / "receipt.json"
    generate_deletion_receipt(raw_dir, receipt_path)
    receipt = json.loads(receipt_path.read_text())

    other_priv, other_pub = generate_keypair()
    receipt["file_count"] = 0
    receipt["public_key"] = other_pub
    # Re-sign with the attacker key so the receipt is self-consistent.
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from receipt_signing import canonical_payload

    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(other_priv))
    receipt["signature"] = base64.b64encode(key.sign(canonical_payload(receipt))).decode()

    ok, _ = verify_receipt(receipt, other_pub)
    assert ok, "self-consistent under the attacker's own key"

    ok, reason = verify_receipt(receipt, signing_key)
    assert not ok, "must fail against the issuer's published key"
    assert "different key" in reason


def test_unsigned_receipt_does_not_pass(tmp_path, raw_dir, monkeypatch):
    monkeypatch.delenv("RECRUITPROOF_SIGNING_KEY_FILE", raising=False)
    monkeypatch.delenv("RECRUITPROOF_SIGNING_KEY", raising=False)
    receipt_path = tmp_path / "receipt.json"
    generate_deletion_receipt(raw_dir, receipt_path)

    receipt = json.loads(receipt_path.read_text())
    assert receipt["signed"] is False
    ok, reason = verify_receipt(receipt)
    assert not ok
    assert "unsigned" in reason


def test_receipt_records_deletion_actually_happening(tmp_path, raw_dir, signing_key):
    receipt_path = tmp_path / "receipt.json"
    generate_deletion_receipt(raw_dir, receipt_path)

    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "deleted"
    assert receipt["completed_at"] is not None
    assert not raw_dir.exists()


def test_failed_deletion_does_not_claim_success(tmp_path, raw_dir, signing_key, monkeypatch):
    """The old code wrote status="deleted" before calling rmtree."""
    receipt_path = tmp_path / "receipt.json"

    def boom(*args, **kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(shutil, "rmtree", boom)
    with pytest.raises(OSError):
        generate_deletion_receipt(raw_dir, receipt_path)

    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "pending", "must not claim a deletion that failed"
    assert receipt["completed_at"] is None
    assert raw_dir.exists()


def test_receipt_is_honest_about_what_deletion_means(tmp_path, raw_dir, signing_key):
    receipt_path = tmp_path / "receipt.json"
    generate_deletion_receipt(raw_dir, receipt_path)
    receipt = json.loads(receipt_path.read_text())
    assert receipt["deletion_method"] == "unlink"
    assert "recoverable" in receipt["deletion_caveat"]


def test_receipt_ids_are_unique(tmp_path, signing_key):
    """`int(time.time()) % 10000` collided every 2.8 hours."""
    ids = set()
    for i in range(50):
        d = tmp_path / f"raw{i}"
        d.mkdir()
        (d / "a.txt").write_text("x")
        rp = tmp_path / f"r{i}.json"
        generate_deletion_receipt(d, rp)
        ids.add(json.loads(rp.read_text())["receipt_id"])
    assert len(ids) == 50


def test_signature_covers_the_whole_body(tmp_path):
    """Every field except the signature envelope must be covered."""
    priv, pub = generate_keypair()
    import os

    os.environ["RECRUITPROOF_SIGNING_KEY"] = priv
    try:
        receipt = sign_receipt({"a": 1, "nested": {"b": [1, 2, 3]}})
        assert verify_receipt(receipt, pub)[0]
        receipt["nested"]["b"].append(4)
        assert not verify_receipt(receipt, pub)[0]
    finally:
        del os.environ["RECRUITPROOF_SIGNING_KEY"]
