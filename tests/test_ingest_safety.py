"""
tests/test_ingest_safety.py — Archive safety + backup safety
=============================================================

The ZIP is untrusted third-party input — the product's pitch is literally
"give me one zipped folder" — and it was read with no size limits at all.
"""

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from ingest_encore import (
    MAX_COMPRESSION_RATIO,
    MAX_MEMBER_BYTES,
    _archive_guard,
    ingest,
)

REPO = Path(__file__).resolve().parent.parent

CV_TEXT = """Jane Smith
jane.smith@example.com | +1 555 123 4567

Senior Backend Engineer at Stripe
Jan 2019 - Present

Required skills: Python, Go, Kubernetes, PostgreSQL. Built distributed
payment systems handling millions of transactions daily. Previously at
Square working on platform reliability and infrastructure.
"""


def test_oversized_member_is_rejected(tmp_path):
    """A ~500KB archive expanding to 500MB must not be decompressed."""
    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr("huge.txt", b"\0" * (200 * 1024 * 1024))

    assert bomb.stat().st_size < 1024 * 1024, "the bomb should be small on disk"

    stats = ingest(str(bomb), str(tmp_path / "out"))
    assert stats["files_failed"] == 1
    assert stats["failed_breakdown"].get("rejected_unsafe") == 1
    assert stats["files_parsed"] == 0


def test_guard_rejects_by_size():
    info = zipfile.ZipInfo("big.pdf")
    info.file_size = MAX_MEMBER_BYTES + 1
    info.compress_size = MAX_MEMBER_BYTES
    assert "exceeds" in _archive_guard(info, 0)


def test_guard_rejects_by_compression_ratio():
    info = zipfile.ZipInfo("bomb.txt")
    info.compress_size = 1000
    info.file_size = 1000 * (MAX_COMPRESSION_RATIO + 10)
    reason = _archive_guard(info, 0)
    assert reason is not None and "ratio" in reason


def test_guard_allows_a_normal_resume():
    info = zipfile.ZipInfo("cv.pdf")
    info.file_size = 180 * 1024
    info.compress_size = 90 * 1024
    assert _archive_guard(info, 0) is None


def test_normal_archive_still_ingests(tmp_path):
    archive = tmp_path / "normal.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("cv_0.txt", CV_TEXT)

    stats = ingest(str(archive), str(tmp_path / "out"))
    assert stats["files_parsed"] == 1
    assert stats["files_failed"] == 0

    import json

    records = [
        json.loads(line)
        for line in (tmp_path / "out" / "candidates.jsonl").read_text().splitlines()
    ]
    assert records[0]["skills"] == ["python", "go", "kubernetes", "postgresql"]


# ------------------------------------------------------------------- backup


def _run_backup(args, env=None):
    import os

    full_env = dict(os.environ)
    full_env.pop("BACKUP_ENCRYPTION_KEY", None)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, str(REPO / "backup.py"), *args],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=str(REPO),
    )


@pytest.fixture()
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "candidates.jsonl").write_text('{"id": "c1", "name": "Jane"}\n')
    return d


def test_encrypt_without_a_key_refuses_and_leaves_no_plaintext(tmp_path, data_dir):
    """It used to warn, write a plaintext tarball of all candidate PII, exit 0."""
    out = tmp_path / "bk"
    result = _run_backup(["--data-dir", str(data_dir), "--output", str(out), "--encrypt"])
    assert result.returncode != 0
    assert "Refusing" in result.stderr
    assert not list(out.glob("*.tar.gz")), "a plaintext backup was left on disk"


def test_encrypt_roundtrip_streams(tmp_path, data_dir):
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()
    out = tmp_path / "bk"
    # Something larger than one 8MB frame, so the framing is exercised.
    (data_dir / "big.bin").write_bytes(b"x" * (20 * 1024 * 1024))

    made = _run_backup(
        ["--data-dir", str(data_dir), "--output", str(out), "--encrypt"],
        env={"BACKUP_ENCRYPTION_KEY": key},
    )
    assert made.returncode == 0, made.stderr
    assert list(out.glob("*.tar.gz.enc"))

    restored = _run_backup(
        [
            "--restore",
            "latest",
            "--output",
            str(out),
            "--data-dir",
            str(data_dir),
        ],
        env={"BACKUP_ENCRYPTION_KEY": key},
    )
    assert restored.returncode == 0, restored.stderr
    assert (data_dir / "candidates.jsonl").read_text().startswith('{"id": "c1"')
    assert (data_dir / "big.bin").stat().st_size == 20 * 1024 * 1024


def test_failed_restore_rolls_back(tmp_path, data_dir):
    """A failed restore used to leave no data directory at all."""
    out = tmp_path / "bk"
    out.mkdir()
    (out / "recruitproof_2026-01-01_000000.tar.gz").write_text("not a tarball")
    (data_dir / "important.txt").write_text("ORIGINAL")

    result = _run_backup(["--restore", "latest", "--output", str(out), "--data-dir", str(data_dir)])
    assert result.returncode != 0
    assert "rolled back" in result.stderr
    assert data_dir.exists(), "the data directory was destroyed by a failed restore"
    assert (data_dir / "important.txt").read_text() == "ORIGINAL"
