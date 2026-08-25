"""
receipt_signing.py — Ed25519 Receipt Signing
============================================

Signs deletion receipts so a customer can verify one without trusting the
party that produced it.

Why this exists
---------------
The deletion receipt is the artifact the pilot pitch rests on: proof that raw
CVs were destroyed. It was titled "Cryptographically Signed Deletion Receipt"
and contained a SHA-256 manifest plus a hash-of-hashes, with no signature
anywhere. Anyone could fabricate a byte-identical receipt, so it proved
nothing to the customer it was addressed to — a hash manifest only attests
that whoever wrote the file also wrote the hashes.

An Ed25519 signature over the canonical receipt body fixes that. Publish the
public key once (it is not a secret); the customer verifies every receipt you
ever send them against it, with no access to your systems.

Key management
--------------
    # generate once, keep the private key offline / in a secrets manager
    python receipt_signing.py --generate-key --out deletion_signing

    # point the pilot at it
    export RECRUITPROOF_SIGNING_KEY_FILE=/secure/deletion_signing.key

    # the customer verifies with the public half
    python receipt_signing.py --verify receipt.json --public-key deletion_signing.pub

Unsigned mode
-------------
With no key configured, receipts are written with `"signature": null` and
`"signed": false`. `verify_receipt` reports that honestly rather than
returning a pass, so an unsigned receipt can never be presented as a signed
one.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

SIGNING_KEY_ENV = "RECRUITPROOF_SIGNING_KEY"
SIGNING_KEY_FILE_ENV = "RECRUITPROOF_SIGNING_KEY_FILE"

#: Keys excluded from the signed payload — they are the signature envelope
#: itself, so they cannot be inside what the signature covers.
_ENVELOPE_KEYS = ("signature", "signed", "public_key", "signature_algorithm")


def canonical_payload(receipt: Dict[str, Any]) -> bytes:
    """Deterministic bytes for the signable part of a receipt."""
    body = {k: v for k, v in receipt.items() if k not in _ENVELOPE_KEYS}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def load_private_key():
    """Load the Ed25519 private key, or None when signing is not configured."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    raw = os.environ.get(SIGNING_KEY_ENV)
    if raw:
        return Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw))

    path = os.environ.get(SIGNING_KEY_FILE_ENV)
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"{SIGNING_KEY_FILE_ENV}={path} does not exist")
    mode = p.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError(
            f"signing key {path} is group/world accessible "
            f"(mode {stat.S_IMODE(mode):04o}); chmod 600 it"
        )
    return Ed25519PrivateKey.from_private_bytes(base64.b64decode(p.read_bytes().strip()))


def generate_keypair() -> Tuple[str, str]:
    """Generate a new Ed25519 keypair as (private_b64, public_b64)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
        PublicFormat,
    )

    private = Ed25519PrivateKey.generate()
    priv_bytes = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_bytes = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return (
        base64.b64encode(priv_bytes).decode(),
        base64.b64encode(pub_bytes).decode(),
    )


def sign_receipt(receipt: Dict[str, Any]) -> Dict[str, Any]:
    """Attach a signature envelope to a receipt.

    Returns the receipt with `signed`, `signature_algorithm`, `public_key` and
    `signature` set. When no key is configured, `signed` is False and
    `signature` is None — the caller decides whether that is acceptable.
    """
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = load_private_key()
    if private is None:
        receipt["signed"] = False
        receipt["signature_algorithm"] = None
        receipt["public_key"] = None
        receipt["signature"] = None
        return receipt

    public_b64 = base64.b64encode(
        private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()

    receipt["signed"] = True
    receipt["signature_algorithm"] = "Ed25519"
    receipt["public_key"] = public_b64
    receipt["signature"] = base64.b64encode(private.sign(canonical_payload(receipt))).decode()
    return receipt


def verify_receipt(
    receipt: Dict[str, Any], public_key_b64: Optional[str] = None
) -> Tuple[bool, str]:
    """Verify a signed receipt. Returns (ok, human-readable reason).

    `public_key_b64` should be the key the customer holds out of band. If
    omitted, the key embedded in the receipt is used — which proves the
    receipt is internally consistent but NOT who produced it, so the reason
    string says so explicitly.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not receipt.get("signed"):
        return False, "receipt is unsigned — it attests to nothing verifiable"

    signature = receipt.get("signature")
    if not signature:
        return False, "receipt claims to be signed but carries no signature"

    trusted = public_key_b64 is not None
    key_b64 = public_key_b64 or receipt.get("public_key")
    if not key_b64:
        return False, "no public key supplied and none embedded in the receipt"

    if trusted and receipt.get("public_key") and receipt["public_key"] != key_b64:
        return False, "receipt was signed by a different key than the one supplied"

    try:
        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64))
        public.verify(base64.b64decode(signature), canonical_payload(receipt))
    except InvalidSignature:
        return False, "signature does not match the receipt contents (tampered)"
    except Exception as e:  # malformed key/signature material
        return False, f"could not verify: {e}"

    if trusted:
        return True, "signature valid against the supplied public key"
    return True, (
        "signature is internally consistent, but was checked against the key "
        "embedded in the receipt — supply the issuer's published key to prove "
        "who produced it"
    )


def main():
    ap = argparse.ArgumentParser(description="RecruitProof — receipt signing")
    ap.add_argument("--generate-key", action="store_true", help="Generate a new keypair")
    ap.add_argument("--out", help="Basename for generated .key/.pub files")
    ap.add_argument("--verify", metavar="RECEIPT_JSON", help="Verify a signed receipt")
    ap.add_argument("--public-key", help="Path to the issuer's published public key")
    args = ap.parse_args()

    if args.generate_key:
        priv, pub = generate_keypair()
        if args.out:
            key_path = Path(f"{args.out}.key")
            pub_path = Path(f"{args.out}.pub")
            key_path.write_text(priv + "\n")
            key_path.chmod(0o600)
            pub_path.write_text(pub + "\n")
            print(f"private key -> {key_path} (mode 600; keep it offline)")
            print(f"public key  -> {pub_path} (publish this)")
            print(f"\nexport {SIGNING_KEY_FILE_ENV}={key_path.resolve()}")
        else:
            print(f"private: {priv}")
            print(f"public:  {pub}")
        return

    if args.verify:
        receipt = json.loads(Path(args.verify).read_text())
        pub = None
        if args.public_key:
            pub = Path(args.public_key).read_text().strip()
        ok, reason = verify_receipt(receipt, pub)
        print(f"  {'VALID' if ok else 'INVALID'} — {reason}", file=sys.stderr)
        sys.exit(0 if ok else 1)

    ap.print_help()


if __name__ == "__main__":
    main()
