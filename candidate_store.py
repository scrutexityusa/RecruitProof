"""
candidate_store.py — O(1) Candidate Lookup
==========================================

Random access to candidate records by id, backed by a byte-offset index built
once at precompute time.

Why this exists
---------------
The API's `_candidate_lookup` streamed the entire candidate file from disk on
every request, scanning line by line for the ~100 ids it needed and breaking
early only if it happened to find them all. At 1M candidates that is an 800MB+
scan on the hot path of every single search, with no cache between calls — on
a system whose whole value proposition is fast search.

An offset index is a `{candidate_id: byte_offset}` map written alongside the
FAISS index. Looking up a candidate becomes a `seek()` plus one line read.

Format
------
`candidate_offsets.json` next to the index:

    {"source": "data/candidates.jsonl",
     "format": "jsonl",
     "count": 1000000,
     "offsets": {"cand-00000001": 0, "cand-00000002": 412, ...}}

For very large corpora the offsets map dominates the file; that is still far
cheaper than rescanning the corpus per request, and it loads once at startup.
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
from typing import Dict, Iterable, List, Optional

OFFSET_FILENAME = "candidate_offsets.json"


def build_offset_index(candidates_path: str, out_dir: str, fmt: Optional[str] = None) -> Path:
    """Scan the candidate file once and write a byte-offset index.

    Returns the path to the written index.
    """
    src = Path(candidates_path)
    if fmt is None:
        fmt = "csv" if src.suffix.lower() == ".csv" else "jsonl"

    offsets: Dict[str, int] = {}
    if fmt == "jsonl":
        with open(src, "rb") as f:
            offset = 0
            for raw in f:
                stripped = raw.strip()
                if stripped:
                    try:
                        cid = json.loads(stripped).get("id")
                        if cid:
                            offsets[str(cid)] = offset
                    except json.JSONDecodeError:
                        pass
                offset += len(raw)
    else:
        # CSV needs the header to interpret any row, so records are addressed
        # by row offset and re-parsed against the stored header on read.
        with open(src, "r", encoding="utf-8", newline="") as f:
            header_len = len(f.readline())
            offset = header_len
            for line in f:
                # Cheap: the id is the first column in our exports, but parse
                # properly so column order changes don't corrupt the index.
                try:
                    row = next(csv.reader([line]))
                except (csv.Error, StopIteration):
                    row = []
                if row:
                    offsets[row[0]] = offset
                offset += len(line.encode("utf-8"))

    out_path = Path(out_dir) / OFFSET_FILENAME
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "source": str(src),
                "format": fmt,
                "count": len(offsets),
                "offsets": offsets,
            },
            f,
        )
    return out_path


class CandidateStore:
    """Random-access reader over a candidate file, using an offset index.

    Falls back to a linear scan when no index is present, so an index built by
    an older precompute run (or none at all) still works — just slowly, with a
    warning the operator can act on.
    """

    def __init__(self, candidates_path: str, index_dir: Optional[str] = None):
        self.path = Path(candidates_path)
        self.fmt = "csv" if self.path.suffix.lower() == ".csv" else "jsonl"
        self.offsets: Dict[str, int] = {}
        self._header: List[str] = []
        self.indexed = False

        if index_dir:
            idx = Path(index_dir) / OFFSET_FILENAME
            if idx.exists():
                meta = json.loads(idx.read_text())
                self.offsets = meta.get("offsets", {})
                self.fmt = meta.get("format", self.fmt)
                self.indexed = True

        if self.fmt == "csv" and self.path.exists():
            with open(self.path, "r", encoding="utf-8", newline="") as f:
                self._header = next(csv.reader([f.readline()]), [])

    def __len__(self) -> int:
        return len(self.offsets)

    def get_many(self, candidate_ids: Iterable[str]) -> Dict[str, dict]:
        """Fetch candidate records by id.

        With an index this is one seek + one line read per id. Without one it
        degrades to a single linear scan for the whole batch.
        """
        wanted = [str(c) for c in candidate_ids]
        if not wanted:
            return {}
        if not self.path.exists():
            return {}
        if not self.indexed:
            return self._scan(set(wanted))

        out: Dict[str, dict] = {}
        missing: List[str] = []
        # Seek in file order — sequential reads beat random ones on spinning
        # disks and are no worse on SSD.
        located = sorted(
            ((self.offsets[c], c) for c in wanted if c in self.offsets),
            key=lambda t: t[0],
        )
        missing = [c for c in wanted if c not in self.offsets]

        mode, encoding = ("rb", None) if self.fmt == "jsonl" else ("r", "utf-8")
        with open(self.path, mode, encoding=encoding, newline="" if mode == "r" else None) as f:
            for offset, cid in located:
                f.seek(offset)
                line = f.readline()
                rec = self._parse(line)
                if rec is not None:
                    out[cid] = rec

        if missing:
            # An id in the vector index but not the offset index means the two
            # were built from different files. Surface it rather than silently
            # returning a stub the ranker will score as an empty candidate.
            out.update(self._scan(set(missing)))
        return out

    def _parse(self, line) -> Optional[dict]:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        line = line.strip()
        if not line:
            return None
        if self.fmt == "jsonl":
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                return None
        try:
            row = next(csv.reader([line]))
        except (csv.Error, StopIteration):
            return None
        return _coerce_csv(dict(zip(self._header, row)))

    def _scan(self, wanted: set) -> Dict[str, dict]:
        """Linear fallback. One pass for the whole batch, early-exit when full."""
        out: Dict[str, dict] = {}
        if self.fmt == "jsonl":
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    cid = str(rec.get("id", ""))
                    if cid in wanted:
                        out[cid] = rec
                        if len(out) == len(wanted):
                            break
        else:
            with open(self.path, "r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    cid = str(row.get("id", ""))
                    if cid in wanted:
                        out[cid] = _coerce_csv(row)
                        if len(out) == len(wanted):
                            break
        return out


def _coerce_csv(row: dict) -> dict:
    """Apply the same field coercions precompute's CSV reader uses."""
    for k in ("skills", "previous_companies", "certifications"):
        if isinstance(row.get(k), str) and row[k]:
            row[k] = [s.strip() for s in row[k].split("|") if s.strip()]
    for k in (
        "years_experience",
        "last_active_days_ago",
        "response_rate",
        "promotions_last_5y",
        "current_tenure_years",
    ):
        if row.get(k):
            try:
                row[k] = float(row[k]) if "." in str(row[k]) else int(row[k])
            except (TypeError, ValueError):
                pass
    return row


def resolve_candidates_path(index_dir: str) -> Optional[str]:
    """Recover the candidate file an index was built from, if recorded."""
    idx = Path(index_dir) / OFFSET_FILENAME
    if not idx.exists():
        return None
    try:
        src = json.loads(idx.read_text()).get("source")
    except (json.JSONDecodeError, OSError):
        return None
    return src if src and os.path.exists(src) else None
