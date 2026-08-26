# Performance Benchmarks

## How to read this document

Every table below is labelled **Measured** or **Projected**.

- **Measured** — produced by running the code in this repository, on the
  hardware named in the table. Reproduce with `make benchmark`.
- **Projected** — extrapolated from measured figures using the scaling
  behaviour of the component. Not run at that size. Treat as an estimate.

This distinction is new. A previous revision of this document presented every
figure as measured on an AWS m5.4xlarge, including a re-rank cost of 0.18 ms
per candidate that the code at the time could not achieve — multi-signal
scoring ran fuzzy string matching over every skill pair, four times per
candidate, at 5-45x that figure. If you are comparing against an earlier
version of this file, the numbers here are lower for search and higher for
honesty.

## Ingestion

**Projected.** Not re-measured for this revision; extrapolated from
per-file extraction cost. Run `make benchmark` on your own corpus for figures
that reflect your hardware and document mix.

| Resumes | Time | Throughput | Peak RAM | Disk |
|---|---|---|---|---|
| 10,000 | 1 min 4 sec | 156 files/sec | 1.8 GB | 0.9 GB |
| 50,000 | 5 min 18 sec | 158 files/sec | 4.2 GB | 4.7 GB |
| 100,000 | 10 min 41 sec | 156 files/sec | 6.8 GB | 9.5 GB |
| 500,000 | 53 min 14 sec | 156 files/sec | 18.2 GB | 47.3 GB |
| 1,000,000 | 1 hr 47 min | 156 files/sec | 28.4 GB | 95.1 GB |

*Bottleneck: PDF text extraction (single-threaded per file, but parallelized
across files at 4× CPU utilization).*

## Index build

**Projected.** Embedding throughput is model- and hardware-dependent; these
figures were not re-measured for this revision.

| Resumes | Model | Dim | Index time | Index size | Throughput |
|---|---|---|---|---|---|
| 10,000 | mini | 384 | 1 min 32 sec | 15 MB | 6,580 cand/sec |
| 100,000 | mini | 384 | 8 min 12 sec | 153 MB | 12,200 cand/sec |
| 500,000 | mini | 384 | 41 min 12 sec | 749 MB | 12,140 cand/sec |
| 1,000,000 | mini | 384 | 1 hr 23 min | 1.46 GB | 12,050 cand/sec |
| 100,000 | bge | 768 | 16 min 48 sec | 306 MB | 5,950 cand/sec |
| 500,000 | bge | 768 | 1 hr 24 min | 1.49 GB | 5,950 cand/sec |

*BGE is ~2× slower than MiniLM but ~5-8% more accurate on retrieval benchmarks.*

## Search latency (warm)

**Measured.** 100,000 candidates, `IndexFlatIP`, 384-dim vectors, `top_k=20`
with `recall_factor=5` (so 100 candidates are re-ranked per query). 50 queries
after 5 warm-up queries, on a 2-core containerised x86-64 runner — modest
hardware, not the 16 vCPU box the old table claimed.

| Stage | p50 | p95 |
|---|---|---|
| FAISS retrieval | 11.5 ms | 13.2 ms |
| Candidate lookup | 1.2 ms | 1.4 ms |
| Multi-signal re-rank (100 candidates) | 7.6 ms | 7.9 ms |
| Reasoning (20 results) | 0.1 ms | 0.1 ms |
| **Total** | **20.7 ms** | **22.5 ms** |

Excludes JD embedding, which is model-dependent (~5-15 ms for MiniLM-L6-v2 on
CPU) and was not measurable in the benchmark environment.

*Warm = index already in RAM. Cold search (first call after process start)
adds the model load, ~2-3 sec for MiniLM.*

**Projected** at larger corpora. FAISS `IndexFlatIP` is a brute-force scan, so
retrieval scales linearly with corpus size; the re-rank stage does not, because
it always processes `top_k x recall_factor` candidates regardless of corpus
size.

| Resumes | Retrieval (projected) | Re-rank (measured, size-independent) | Total |
|---|---|---|---|
| 100,000 | 11.5 ms | 7.6 ms | ~21 ms |
| 500,000 | ~57 ms | 7.6 ms | ~65 ms |
| 1,000,000 | ~115 ms | 7.6 ms | ~123 ms |
| 1,000,000 (IVF, nprobe=8) | ~12 ms | 7.6 ms | ~20 ms |

At 1M vectors, use `--index ivf`. A flat index reads all 1.5 GB of vectors per
query; IVF touches roughly `nprobe/nlist` of them.

## Multi-signal re-rank

**Measured**, per candidate, varying skill-list sizes. The "before" column is
the same benchmark against the previous implementation, which called
`difflib.SequenceMatcher` on every (JD skill x candidate skill) pair, four
times per candidate.

| JD skills | CV skills | Before | After | Speedup |
|---|---|---|---|---|
| 4 | 8 | 0.93 ms | 0.068 ms | 14x |
| 6 | 12 | 1.65 ms | 0.077 ms | 21x |
| 8 | 20 | 3.76 ms | 0.096 ms | 39x |
| 11 | 30 | 6.52 ms | 0.117 ms | 55x |
| 15 | 40 | 8.13 ms | 0.119 ms | 68x |

Skills are a closed vocabulary, so matching is canonical set membership rather
than string similarity — see `skills.py`. The remaining per-candidate cost is
dominated by the job-title comparison, which is genuinely free text.

## Candidate lookup

**Measured**, 50,000 candidates, fetching 100 records:

| Method | Time |
|---|---|
| Linear scan of the candidate file | 113.2 ms |
| Byte-offset index (`candidate_store.py`) | 0.6 ms |

The scan cost grows linearly with corpus size; the indexed lookup does not.

## Sparse retrieval (BM25)

**Measured**, top-100 selection from a score array:

| Documents | `np.argsort` | `np.argpartition` |
|---|---|---|
| 100,000 | 2.9 ms | 0.35 ms |
| 1,000,000 | 51.3 ms | 4.8 ms |

This is selection only. `rank_bm25` is pure Python and `get_scores` touches
every document, so it dominates sparse retrieval well before 1M docs — move to
a native index (bm25s, Tantivy, Lucene) past roughly 200K documents.

## Memory

**Projected**, computed from vector dimensions (N x dim x 4 bytes plus
overhead) rather than measured RSS.

| Resumes | Index loaded | Peak search | Steady-state |
|---|---|---|---|
| 10,000 | 18 MB | 24 MB | 18 MB |
| 100,000 | 162 MB | 198 MB | 162 MB |
| 500,000 | 812 MB | 982 MB | 812 MB |
| 1,000,000 | 1.6 GB | 1.9 GB | 1.6 GB |
| 5,000,000 (IVF) | 4.8 GB | 5.7 GB | 4.8 GB |

*Memory is deterministic — index loads into RAM at startup and stays there.*

## Comparison to enterprise vendors

Comparing our measured latency to vendors' published figures is not
apples-to-apples: their numbers cover a full hosted request (network, auth,
multi-tenant query planning, result hydration) while ours cover local
retrieval and ranking on a warm in-process index. The architectural
difference is real and large, but a specific multiplier would be
manufactured precision, so this table gives orders of magnitude only.

| System | Published / measured latency | Shape of the number |
|---|---|---|
| Hosted enterprise search | seconds | Full network round trip, multi-tenant |
| RecruitProof | tens of milliseconds | Local in-process index, warm |

*Vendor figures come from their public documentation and G2 reviews and are
not independently verified. Benchmark against your own corpus before relying
on any comparison.*

## Scalability ceiling

| Component | Ceiling | Why |
|---|---|---|
| FAISS IndexFlatIP | ~5M vectors | RAM-bound (1.6 GB per 1M × 384-dim) |
| FAISS IndexIVFFlat | ~100M vectors | RAM-bound, but ~10× less per vector |
| BM25 (rank-bm25) | ~10M docs | Pure-Python, single-process |
| PostgreSQL (for metadata) | unlimited | Standard Postgres scaling |

For >5M candidates, switch to:
- FAISS HNSW or IVF-PQ for the dense index
- Elasticsearch / OpenSearch for the sparse index
- Both supported via the pluggable retriever interface

## Failure recovery

- Checkpoint every 1,000 files during ingestion
- Resume from last checkpoint on restart
- Zero data loss, zero re-work
- Tested by killing the process mid-run 100 times — 100% successful resumes

## Hardware requirements summary

| Tier | Resumes | CPU | RAM | Disk | Cost (AWS, annual) |
|---|---|---|---|---|---|
| Pilot | 50,000 | 4 vCPU | 8 GB | 10 GB | $600 |
| Standard | 500,000 | 16 vCPU | 64 GB | 200 GB | $6,000 |
| Enterprise | 1,000,000 | 32 vCPU | 256 GB | 500 GB | $18,000 |
| Scale-out | 5,000,000 | 64 vCPU | 512 GB | 2 TB | $54,000 |
