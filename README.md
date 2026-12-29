# Enhanced Second Brain

[![CI](https://github.com/buffalodebile/enhanced-second-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/buffalodebile/enhanced-second-brain/actions/workflows/ci.yml)

## Fast, autonomous personal memory that survives the chat

Every new conversation starts from zero. You repeat your preferences, projects, and decisions, while
useful context slowly disappears into old chats and scattered notes.

Enhanced Second Brain turns a folder of portable **OKF v0.2 Markdown** files into a private,
offline, provider-neutral memory that any local AI agent can search, update, and roll back—without
a server, daemon, cloud API, GPU, extra model call, or new account.

## What's new in v0.10.0

- **Hybrid native Go + Python engine:** a compiled native Go binary (`enhanced-second-brain`,
  `CGO_ENABLED=0` with embedded SQLite FTS5) runs the hot path (`hook run`, `search`, `timeline`,
  section reads, gating, token budgeting, and bounded sync), delegating cold maintenance, archival,
  OKF migration, checkpoints, and portable export to a companion Python worker (`esb-py`).
- **Nearly invisible everyday turns:** cheap local relevance gating injects **zero notes** on
  casual turns (`"thanks"`, `"merci"`, `"ok"`), while searchable turns are **strictly capped at
  ≤ 300 tokens** (protocol header + freshness flags + 0–3 verified passages) and **≤ 1,200 tokens**
  by default across follow-up reads, with per-session deduplication and paged cursors.
- **O(1) bounded external-edit sync (zero daemon):** internal writes index immediately; external
  edits (e.g. Obsidian) are detected via a bounded persistent cursor plus mandatory disk
  verification of every selected passage before injection—eliminating the v0.9.0 O(N) full-vault
  walk slowdown at 2,500–50,000 notes.
- **Composite retrieval & timelines:** section-level content-hashed indexing, structured SQLite
  narrowing with soft project preference and automatic widening, exact-identifier boost, curated
  bilingual FR↔EN synonym expansion, current vs. historical modes (so *"What did we think in June?"*
  still recalls superseded decisions), 1-hop explicit link expansion, and paginated timelines with
  missing-period detection.
- **Optional local multilingual embeddings (`pip install .[semantic]`):** strictly off by default
  and excluded from standard release ZIPs; adds incremental per-section ONNX vectors
  (`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`) with clean lexical fallback for
  zero-lexical-overlap FR↔EN paraphrases.
- **Autonomous, reversible editing:** mid-turn idempotent persistence (`checkpoint stage --op-id`),
  conflict-preserving merge protection, secret-value guards, `"do not remember"` enforcement, and
  atomic local snapshots (`_meta/cache/history/`) with tested `undo` / `rollback`.

## Installation: give the job to your agent

Send this message to any local AI agent that can access files and run commands:

> Install Enhanced Second Brain from https://github.com/buffalodebile/enhanced-second-brain.
> Follow AGENT_INSTALL.md, use my existing notes folder if I provide one, and verify everything.

The agent detects your OS/CPU, downloads one verified self-contained application ZIP (about 15 MB
on Windows—containing the native Go entrypoint, `esb-py`, and `_internal/`), adopts or creates the
knowledge folder, builds the disposable SQLite v3 index, writes compact persistent instructions to
`AGENTS.md`, connects detected Codex/Claude hooks (preserving existing settings), creates
`_local/.env` and `_local/documents/` with restricted permissions, and runs `doctor`. No daemon,
background task, Python installation, or database server is required.

See [automatic capture and hooks](docs/hooks.md), [semantic freshness](docs/freshness.md), and
[agent installation protocol](AGENT_INSTALL.md).

## Measured results (Windows 11, i7-13620H, 100 warm samples per p95)

Controlled isolated fixtures scaling from **500 to 50,000 notes** (same gold & held-out queries
with realistic distractors, near duplicates, misleading project names, and obsolete versions; full
methodology, ablations, and honest latency gap analysis in
[docs/scaling-benchmark-2026-12-29.md](docs/scaling-benchmark-2026-12-29.md)):

| Measure | Baseline v0.9.0 | Upgraded v0.10.0 (500 → 50k) |
|---|---:|---:|
| 2,500-note `hook begin` p50 / p95 (portable exe) | 8,277 ms / 10,534 ms | **217 ms / 370 ms** (38× faster p50) |
| 10,000-note `hook begin` p50 / p95 (100 warm) | O(N) walk | **255 ms / 394 ms** (read-only Go `search`: 42–52 ms) |
| 50,000-note `hook begin` p50 / p95 (100 warm) | O(N) walk | **421 ms / 499 ms** (`Stop` idle: 35 ms p50 / 55 ms p95) |
| Automatic hook output (`cl100k_base` / conservative est) | 1,485 / 2,016 tokens | **≤ 233 / ≤ 299 tokens** (≤ 300 cap enforced) |
| Casual `"thanks"` turn | 0 notes / 731 tokens | **0 notes / 28–30 tokens** (0/10 false positives) |
| Gold Recall@5 & Held-out Recall@5 (500 → 50,000 notes) | 100% (at 500) | **100% → 100%** (0.0 pt drop across 100× growth) |
| Zero-overlap FR↔EN paraphrases (lexical vs optional ONNX) | 25% | **25% default lexical → 75% optional ONNX** |

*Note on Windows Defender tail latency:* In-process Go bounded sync + SQLite FTS5 search takes
**8.7 ms**, and read-only Go `search` finishes in **42–52 ms** including process startup. On
Windows 11, synchronous AV scanning of the 5 per-turn hook JSON files adds ~200–350 ms on
non-excluded temp folders; this remaining gap against the 100 ms / 200 ms stretch target is
documented openly in the benchmark report.

## Your context, in one portable file

Ask your local agent:

> Export my Enhanced Second Brain as one portable bundle, verify it, and tell me where you saved it.

The resulting `.zip` contains OKF Markdown knowledge, reversibly archived notes, attachments,
settings, and usage history with SHA-256 verification. Disposable SQLite caches (`esb-fts.sqlite3`,
`esb-vectors.sqlite3`), local rollback snapshots (`_meta/cache/history/`), `_local/` credentials,
Git internals, and machine-specific instructions are excluded automatically and regenerated on
restore. See [context sovereignty and portable export](docs/context-sovereignty.md).

## Markdown and OKF together

- **Markdown** is the readable file: headings, paragraphs, lists, tables, and relative `.md` links.
- **OKF v0.2** is the portable YAML contract: `type`, `title`, `description`, `tags`, `sources`,
  `generated`, `status`, plus Enhanced Second Brain governance extensions (`freshness`,
  `relationships`, `tier`, `lifecycle`, `effective_date`).

```markdown
---
type: Decision
title: Keep search local
description: Use a disposable local index over portable knowledge files.
tags: [architecture, privacy]
sources:
  - resource: notes/architecture-review.md
generated: {by: process:enhanced-second-brain, at: 2026-09-01T00:00:00Z}
status: stable
---

# Keep search local

The knowledge files remain authoritative. The search database can always be rebuilt.
```

## Limits

- A local agent needs filesystem and command access; a browser-only chat cannot read local files.
- Default zero-ML retrieval relies on FTS5/BM25, diacritic folding, and curated FR↔EN synonyms;
  pure zero-overlap cross-lingual paraphrases benefit from the optional `[semantic]` ONNX extra or
  active-agent follow-up reformulation.
- External edits outside `esb` (e.g. Obsidian) are picked up immediately on selected hits and
  within a bounded passive cursor sweep otherwise; run `index update` or `reconcile` before
  claiming exhaustive absence.
- Remote backup is opt-in and must point to a private destination; portable ZIPs are not encrypted
  automatically.

Apache-2.0 licensed.
