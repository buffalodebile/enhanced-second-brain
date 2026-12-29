# Composite retrieval, bounded sync, and benchmarks

## SQLite v3 index & bounded external-edit sync

The disposable cache lives at `_meta/cache/esb-fts.sqlite3` (schema version 3, excluded from Git
and portable exports). It indexes:

- **Structured document metadata:** `project`, `category`, `doc_type`, `status`, `tier`,
  `aliases`, `tags`, `effective_date`, and cached freshness state with B-tree indexes for
  parameterized SQLite narrowing.
- **Content-hashed sections (`sections` + `sections_fts`):** Markdown pages are split by headings
  preserving original wording, lists, table headers, dates, and stable locators (`path#anchor` +
  line range). Only changed section hashes require re-embedding when optional vectors are enabled.
- **Explicit 1-hop links (`links`)** and **chronological timeline index (`timeline_events`)** for
  paginated timelines with conflict markers and missing-period detection.

### Synchronization without a background daemon

- **Internal writes** (`checkpoint stage`, `checkpoint complete`, `page upsert`, `undo`) update
  touched paths immediately in SQLite.
- **External edits** (e.g. edited in Obsidian) use a **hybrid bounded cursor** on the hot path:
  each lookup checks a small time-bounded slice of tracked directories (for created/deleted/renamed
  files) and advances a persistent document cursor (default 24 files / 8 ms budget), **plus**
  verifies the 0–3 selected passages directly on disk (`stat` mtime/size) before returning them,
  immediately re-indexing any selected file that changed on disk.
- **Maximum detection delay & coverage:** A full passive sweep takes at most
  `ceil(N / sync_file_budget)` turns; incomplete coverage is exposed in `index_sync`. Never infer
  absence from an incomplete index—run `index update` (or `index update --verify-hashes` /
  `reconcile`) for an exhaustive full sync. File synchronization stays strictly separate from
  factual freshness verification.

## Composite ranking & optional local embeddings

Default retrieval requires zero ML runtime, GPU, or network:

1. **Query analysis:** detects exact identifiers (`ERR_4091`, file paths, backticked symbols),
   temporal/historical intent (`"in June"`, `"en juin"`, `"previously"`), timeline requests, and
   soft project hints (auto-widened on weak evidence; uncategorized notes always included).
2. **Multi-list RRF fusion:** combines exact-ID matches, section FTS5/BM25 (`AND` precision + `OR`
   recall), page FTS5/BM25, diacritic-normalized bilingual FR↔EN synonym expansion (lower weight,
   distinct from vector search), and temporal date matches.
3. **Mode weighting & anti-popularity guard:** current-state queries down-weight `superseded` /
   `historical` records while historical queries boost matching dates and superseded records. Usage
   counts never overpower direct textual evidence.
4. **1-hop link expansion:** attaches at most 1 explicitly linked evidence passage (`decision →
   supporting experiment`) when budget permits.
5. **Optional local multilingual embeddings (`pip install .[semantic]`):** disabled by default and
   excluded from default startup and standard release ZIPs. When explicitly synced (`semantic sync`)
   and queried (`search --semantic` or `semantic_enabled = true`), uses quantized local ONNX
   (`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`) stored in `_meta/cache/esb-vectors.sqlite3` keyed by
   `(section_id, content_hash)` with automatic lexical fallback.

## Reproducible benchmarks

- Scaling & ablation harness (500 to 50,000 notes + held-out set + E2E demo):
  `python scripts/benchmark_scaling.py --executable <esb> --sizes 500 2500 10000 50000 --warm-samples 100`
- Controlled lexical vs full-scan comparison:
  `python scripts/benchmark_comparison.py --pages 500 --queries 20 --runs 3 --top-k 5`
- Hook latency benchmark:
  `python scripts/benchmark_hooks.py --pages 500 2500 --repeats 30 --executable <esb>`

See [the December 2026 scaling and upgrade report](scaling-benchmark-2026-12-29.md) for the full
before/after results, ablations, optional embedding trade-offs, and limitations.
