# Technical overview

This page contains the implementation details intentionally omitted from the main README.

## Design goals

Enhanced Second Brain is optimized for a local, daily-use knowledge base that remains portable and
cheap to maintain. Markdown files are authoritative; every database or report can be rebuilt from
them.

## Stack

- **Enhanced OKF v0.2 profile:** consistent metadata and portable knowledge pages. The project keeps
  its governance extensions separate from the official OKF fields. See [OKF profile](okf-profile.md).
- **Hybrid native Go + Python engine:** a compiled native Go binary (`enhanced-second-brain`,
  `CGO_ENABLED=0` with embedded SQLite FTS5 via `modernc.org/sqlite`) executes the hot path
  (`hook run`, `search`, `timeline`, section reads, relevance gating, strict 300-token budgeting,
  and O(1) bounded incremental sync) with sub-50 ms startup on Windows/Linux/macOS. A companion
  Python worker (`esb-py`) handles cold maintenance, OKF migration/audit, archival, portable ZIP
  export/restore, checkpoints, local rollback, and optional ONNX embeddings. Both share the same
  disposable SQLite v3 index.
- **SQLite v3 composite index (FTS5/BM25 + structured narrowing + 1-hop links):** section-level
  content-hashed chunks, structured SQLite filters, diacritic folding, compact FR↔EN bilingual
  synonym expansion, temporal/historical modes, and chronological timelines—zero ML model or
  daemon required by default. Optional local multilingual ONNX embeddings (`pip install .[semantic]`)
  are off by default and strictly opt-in. See [retrieval and benchmarks](retrieval-and-benchmarks.md).
- **Semantic freshness:** per-page review policies, content/dependency-bound receipts and bounded agent-driven reviews; see [semantic freshness](freshness.md).
- **Local usage ledger:** records page injection, opening, and citation without storing prompts or
  answers. See [usage and archival](usage-and-archival.md).
- **Agent-driven maintenance:** a portable prompt counter and timestamps trigger reconciliation,
  backup, and semantic archive review on the next request. Native scheduling is optional. See
  [automation](automation.md).
- **One verified application ZIP:** CI bundles the engine separately for Windows, Linux, Intel Mac,
  and Apple Silicon Mac. The installing agent downloads that single versioned file and verifies its
  checksum. No separate runtime, package manager, plugin, or background database service is needed.

FTS5 is the default because it fits the project's lightweight, zero-daemon constraints. It is not
universally superior to semantic retrieval; paraphrases with no shared vocabulary can be missed.
The included benchmark lets each user test that trade-off on their own corpus.

## Why SQLite rather than libSQL

[libSQL](https://github.com/tursodatabase/libsql) is a SQLite-compatible fork maintained by Turso.
Its differentiating features are embedded replicas and remote database access. It preserves the
SQLite file format and API compatibility, but also inherits SQLite's single-writer model; the project
now directs new feature development toward the separate Turso database engine.

Those features solve a different problem. Enhanced Second Brain keeps its authoritative data in
portable OKF Markdown and treats the FTS5 database as a local cache that can be rebuilt. Replicating
that cache would add a native driver, synchronization state, remote configuration, and a larger
cross-platform test surface without improving FTS5's lexical ranking. The current Python libSQL API
is also marked experimental by its maintainers.

SQLite therefore remains the smaller and more mature default. libSQL would become relevant only if
the product later needed a remotely hosted database or low-latency embedded replicas across several
machines. Even then, the portable OKF files—not the search cache—would remain the source of truth.

The toolkit can package that source of truth into a verified standard ZIP. See
[Context sovereignty and portable export](context-sovereignty.md). The bundle transports knowledge,
archives, attachments, settings, and usage history while leaving the reconstructible FTS5 cache and
machine-specific integration behind.

## Safety and portability

Archival moves eligible pages to a dated folder and never deletes them automatically. Remote backup
is disabled until a private Git destination is explicitly enabled. Read the [threat model](threat-model.md)
and [backup/restore guide](backup-restore.md) before connecting a real vault.

The application has an internal command interface so local AI agents—and optionally an
operating-system scheduler—can operate it. End users do not need to learn it. Maintainers can read the
[engine reference](engine-reference.md).
