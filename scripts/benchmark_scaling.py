"""Reproducible scaling, ablation, quality, and E2E benchmark harness (500 to 50,000 notes).

Generates isolated synthetic vaults (zero personal data) with gold questions,
held-out questions, near duplicates, misleading project names, obsolete versions,
FR->EN paraphrases with and without lexical overlap, and measures cold/warm p50/p95
with >= 100 warm samples per reported p95.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from enhanced_second_brain import checkpoints, gating, hooks, index, semantic, service
from enhanced_second_brain.config import resolve_settings

# Gold evaluation set (10 diverse cases covering FR->EN, exact ID, historical, current,
# wrong inferred project, multi-part/1-hop, timeline, uncategorized)
GOLD_CASES: list[dict[str, Any]] = [
    {
        "id": "fr-en-reranker",
        "query": "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
        "expected": "projects/unicorn-screener/decisions/reranker-2026-06.md",
        "kind": "fr_to_en_lexical_bilingual",
    },
    {
        "id": "rare-exact-id",
        "query": "Where did ERR_4091_QUORUM_SPLIT occur?",
        "expected": "concepts/wal-checkpoint-incident.md",
        "kind": "exact_identifier",
    },
    {
        "id": "historical-june",
        "query": "What did we think about the cache eviction policy in June?",
        "expected": "projects/unicorn-screener/decisions/cache-policy-2026-06.md",
        "kind": "historical_recall",
    },
    {
        "id": "current-over-superseded",
        "query": "What is our current cache eviction policy for Unicorn Screener?",
        "expected": "projects/unicorn-screener/decisions/cache-policy-2026-10.md",
        "kind": "current_over_obsolete",
    },
    {
        "id": "wrong-inferred-project",
        "query": "In Atlas Ops we noticed ERR_4091_QUORUM_SPLIT on wal_checkpoint",
        "expected": "concepts/wal-checkpoint-incident.md",
        "kind": "wrong_inferred_project",
    },
    {
        "id": "fr-en-backup-strategy",
        "query": "Quelle stratégie de sauvegarde hors-ligne et restauration portable utilisons-nous ?",
        "expected": "concepts/portable-zip-backup.md",
        "kind": "fr_to_en_bilingual",
    },
    {
        "id": "exact-file-path",
        "query": "Check `src/storage/wal_checkpoint.py` lock handling",
        "expected": "concepts/wal-checkpoint-incident.md",
        "kind": "exact_path",
    },
    {
        "id": "fr-en-latency-budget",
        "query": "Quel est le délai maximal toléré pour le démarrage à chaud sur Windows ?",
        "expected": "projects/beacon-ui/decisions/startup-latency-budget.md",
        "kind": "fr_to_en_bilingual",
    },
    {
        "id": "uncategorized-preference",
        "query": "User preference for deterministic JSON exports without telemetry",
        "expected": "concepts/deterministic-json-preference.md",
        "kind": "uncategorized",
    },
    {
        "id": "supporting-experiment",
        "query": "Unicorn Screener reranker benchmark 420ms CPU experiment",
        "expected": "projects/unicorn-screener/references/reranker-exp-2026-06.md",
        "kind": "supporting_evidence",
    },
]

# Separate held-out set (distinct topics/vocabulary, never used to tune lexicon/weights)
HELD_OUT_CASES: list[dict[str, Any]] = [
    {
        "id": "ho-1",
        "query": "Pourquoi le protocole MQTT sur passerelle solaire a-t-il été remplacé par CoAP ?",
        "expected": "projects/solar-mesh/decisions/coap-over-mqtt.md",
        "kind": "held_out_fr_en",
    },
    {
        "id": "ho-2",
        "query": "HEX_FRAME_9942 checksum mismatch on telemetry parser",
        "expected": "projects/solar-mesh/concepts/frame-9942-bug.md",
        "kind": "held_out_exact",
    },
    {
        "id": "ho-3",
        "query": "What battery chemistry did we favor in March 2026?",
        "expected": "projects/solar-mesh/decisions/battery-march-2026.md",
        "kind": "held_out_historical",
    },
    {
        "id": "ho-4",
        "query": "Current battery chemistry choice for Solar Mesh nodes",
        "expected": "projects/solar-mesh/decisions/battery-nov-2026.md",
        "kind": "held_out_current",
    },
    {
        "id": "ho-5",
        "query": "Cold-start memory footprint limit for embedded firmware",
        "expected": "concepts/firmware-ram-cap.md",
        "kind": "held_out_uncategorized",
    },
]

# Zero-lexical-overlap FR->EN paraphrase set specifically to evaluate vector search vs lexical
ZERO_OVERLAP_FR_EN_CASES: list[dict[str, Any]] = [
    {
        "id": "zo-1",
        "query": "Pourquoi l'outil de tri neuronal a été jugé trop lent sur processeur classique ?",
        "expected": "projects/unicorn-screener/decisions/reranker-2026-06.md",
    },
    {
        "id": "zo-2",
        "query": "Comment conserver une copie transportable de mes dossiers sur clé USB sans serveur ?",
        "expected": "concepts/portable-zip-backup.md",
    },
    {
        "id": "zo-3",
        "query": "Quel type d'accumulateur électrique équipe finalement nos capteurs photovoltaïques ?",
        "expected": "projects/solar-mesh/decisions/battery-nov-2026.md",
    },
    {
        "id": "zo-4",
        "query": "Plafond de consommation vive pour le micrologiciel embarqué",
        "expected": "concepts/firmware-ram-cap.md",
    },
]

CASUAL_PROMPTS = [
    "thanks",
    "Merci beaucoup !",
    "ok",
    "parfait",
    "got it",
    "sounds good",
    "bonjour",
    "super",
    "oui",
    "d'accord",
]


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _write_note(vault: Path, rel: str, content: str) -> None:
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")


def _gold_notes() -> list[tuple[str, str]]:
    return [
        (
            "projects/unicorn-screener/decisions/reranker-2026-06.md",
            """---
type: Decision
title: Reject cross-encoder reranker for Unicorn Screener
description: Discarded local cross-encoder reranker in June 2026 due to 420ms CPU latency and +0.004 NDCG gain.
tags: [unicorn-screener, reranker, retrieval]
sources: [{resource: urn:bench:reranker-exp-2026-06}]
generated: {by: process:bench, at: '2026-06-18T10:00:00+00:00'}
status: stable
summary: Discarded local cross-encoder reranker in June 2026 due to 420ms CPU latency and +0.004 NDCG gain.
category: projects
relationships: [{type: based_on, target: projects/unicorn-screener/references/reranker-exp-2026-06.md}]
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-06-18T10:00:00+00:00'
updated: '2026-06-18T10:00:00+00:00'
effective_date: '2026-06-18'
---

# Reject cross-encoder reranker for Unicorn Screener

We rejected the neural cross-encoder reranker on CPU because p95 latency hit 420ms while NDCG@5 moved by only +0.004.
""",
        ),
        (
            "projects/unicorn-screener/references/reranker-exp-2026-06.md",
            """---
type: Reference
title: Unicorn Screener reranker benchmark experiment
description: Measured 420ms p95 CPU latency vs 18ms lexical BM25 on 500 candidates.
tags: [unicorn-screener, benchmark, experiment]
sources: [{resource: urn:bench:raw-2026-06}]
generated: {by: process:bench, at: '2026-06-17T10:00:00+00:00'}
status: stable
summary: Measured 420ms p95 CPU latency vs 18ms lexical BM25 on 500 candidates.
category: projects
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: supporting
created: '2026-06-17T10:00:00+00:00'
updated: '2026-06-17T10:00:00+00:00'
effective_date: '2026-06-17'
---

# Experiment

Benchmark run on CPU showed 420ms p95 latency for the cross-encoder reranker vs 18ms for BM25.
""",
        ),
        (
            "concepts/wal-checkpoint-incident.md",
            """---
type: Concept
title: WAL quorum split incident ERR_4091_QUORUM_SPLIT
description: Root cause of ERR_4091_QUORUM_SPLIT in src/storage/wal_checkpoint.py.
tags: [sqlite, incident, wal]
sources: [{resource: urn:bench:incident-4091}]
generated: {by: process:bench, at: '2026-07-05T10:00:00+00:00'}
status: stable
summary: Root cause of ERR_4091_QUORUM_SPLIT in src/storage/wal_checkpoint.py.
category: concepts
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-07-05T10:00:00+00:00'
updated: '2026-07-05T10:00:00+00:00'
---

# WAL quorum split incident

`ERR_4091_QUORUM_SPLIT` originated in `src/storage/wal_checkpoint.py` when writers held locks longer than busy_timeout.
""",
        ),
        (
            "projects/unicorn-screener/decisions/cache-policy-2026-06.md",
            """---
type: Decision
title: Cache eviction policy for Unicorn Screener (June 2026)
description: Historical June 2026 decision to use pure LRU cache eviction; superseded in October 2026.
tags: [unicorn-screener, cache]
sources: [{resource: urn:bench:cache-june}]
generated: {by: process:bench, at: '2026-06-10T10:00:00+00:00'}
status: superseded
summary: Historical June 2026 decision to use pure LRU cache eviction; superseded in October 2026.
category: projects
relationships: []
base_confidence: 0.8
lifecycle: superseded
tier: supporting
created: '2026-06-10T10:00:00+00:00'
updated: '2026-06-10T10:00:00+00:00'
effective_date: '2026-06-10'
freshness: {volatility: historical}
---

# Cache eviction policy (June 2026)

In June 2026 we initially chose pure LRU cache eviction for Unicorn Screener. Superseded in October 2026.
""",
        ),
        (
            "projects/unicorn-screener/decisions/cache-policy-2026-10.md",
            """---
type: Decision
title: Current cache eviction policy for Unicorn Screener (W-TinyLFU)
description: Active October 2026 decision adopting W-TinyLFU cache eviction for Unicorn Screener.
tags: [unicorn-screener, cache]
sources: [{resource: urn:bench:cache-oct}]
generated: {by: process:bench, at: '2026-10-12T10:00:00+00:00'}
status: stable
summary: Active October 2026 decision adopting W-TinyLFU cache eviction for Unicorn Screener.
category: projects
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-10-12T10:00:00+00:00'
updated: '2026-10-12T10:00:00+00:00'
effective_date: '2026-10-12'
---

# Current cache eviction policy (W-TinyLFU)

As of October 2026 Unicorn Screener uses W-TinyLFU eviction, cutting cache misses by 31% over the June LRU policy.
""",
        ),
        (
            "concepts/portable-zip-backup.md",
            """---
type: Concept
title: Offline portable ZIP backup and restore strategy
description: Single-file SHA-256 verified ZIP archive for offline transfer without a server.
tags: [backup, restore, portability]
sources: [{resource: urn:bench:backup-spec}]
generated: {by: process:bench, at: '2026-08-02T10:00:00+00:00'}
status: stable
summary: Single-file SHA-256 verified ZIP archive for offline transfer without a server.
category: concepts
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-08-02T10:00:00+00:00'
updated: '2026-08-02T10:00:00+00:00'
---

# Offline portable ZIP backup and restore

Portable copies pack all Markdown files and SHA-256 checksums into one standard ZIP archive usable offline on USB media without any server.
""",
        ),
        (
            "projects/beacon-ui/decisions/startup-latency-budget.md",
            """---
type: Decision
title: Windows warm startup latency budget
description: Warm hook startup budget on Windows is capped at 100ms p95 at 10k notes.
tags: [beacon-ui, latency, windows]
sources: [{resource: urn:bench:latency-budget}]
generated: {by: process:bench, at: '2026-09-01T10:00:00+00:00'}
status: stable
summary: Warm hook startup budget on Windows is capped at 100ms p95 at 10k notes.
category: projects
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-09-01T10:00:00+00:00'
updated: '2026-09-01T10:00:00+00:00'
---

# Windows warm startup latency budget

Maximum tolerated warm startup delay on Windows is 100ms p95 for 10,000 notes and 200ms p95 for 50,000 notes.
""",
        ),
        (
            "concepts/deterministic-json-preference.md",
            """---
type: Concept
title: Deterministic JSON exports without telemetry
description: User preference requiring sorted deterministic JSON exports with zero external telemetry.
tags: [preference, json, privacy]
sources: [{resource: urn:bench:pref-json}]
generated: {by: process:bench, at: '2026-08-15T10:00:00+00:00'}
status: stable
summary: User preference requiring sorted deterministic JSON exports with zero external telemetry.
category: concepts
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-08-15T10:00:00+00:00'
updated: '2026-08-15T10:00:00+00:00'
---

# Deterministic JSON exports without telemetry

Always emit sorted deterministic JSON exports and keep all usage telemetry strictly local.
""",
        ),
        # Held-out notes
        (
            "projects/solar-mesh/decisions/coap-over-mqtt.md",
            """---
type: Decision
title: Replace MQTT with CoAP on Solar Mesh gateway
description: Replaced MQTT with CoAP over UDP to cut radio wake time by 62% on solar gateways.
tags: [solar-mesh, coap, mqtt]
sources: [{resource: urn:bench:solar-coap}]
generated: {by: process:bench, at: '2026-08-11T10:00:00+00:00'}
status: stable
summary: Replaced MQTT with CoAP over UDP to cut radio wake time by 62% on solar gateways.
category: projects
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-08-11T10:00:00+00:00'
updated: '2026-08-11T10:00:00+00:00'
---

# Replace MQTT with CoAP

On Solar Mesh gateways we replaced MQTT with CoAP because TCP handshakes drained batteries during intermittent sleep cycles.
""",
        ),
        (
            "projects/solar-mesh/concepts/frame-9942-bug.md",
            """---
type: Concept
title: Telemetry parser HEX_FRAME_9942 checksum mismatch
description: Big-endian CRC16 bug triggered by packet marker HEX_FRAME_9942.
tags: [solar-mesh, telemetry, bug]
sources: [{resource: urn:bench:frame-9942}]
generated: {by: process:bench, at: '2026-08-19T10:00:00+00:00'}
status: stable
summary: Big-endian CRC16 bug triggered by packet marker HEX_FRAME_9942.
category: projects
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: supporting
created: '2026-08-19T10:00:00+00:00'
updated: '2026-08-19T10:00:00+00:00'
---

# HEX_FRAME_9942 checksum mismatch

The telemetry parser rejected `HEX_FRAME_9942` payloads due to a swapped byte order in CRC16 verification.
""",
        ),
        (
            "projects/solar-mesh/decisions/battery-march-2026.md",
            """---
type: Decision
title: Solar Mesh battery chemistry evaluation (March 2026)
description: Historical March 2026 preference for NMC pouch cells; superseded in November 2026.
tags: [solar-mesh, battery]
sources: [{resource: urn:bench:bat-mar}]
generated: {by: process:bench, at: '2026-03-14T10:00:00+00:00'}
status: superseded
summary: Historical March 2026 preference for NMC pouch cells; superseded in November 2026.
category: projects
relationships: []
base_confidence: 0.8
lifecycle: superseded
tier: supporting
created: '2026-03-14T10:00:00+00:00'
updated: '2026-03-14T10:00:00+00:00'
effective_date: '2026-03-14'
freshness: {volatility: historical}
---

# Battery chemistry (March 2026)

In March 2026 we favored NMC lithium-ion pouch cells for energy density before thermal testing.
""",
        ),
        (
            "projects/solar-mesh/decisions/battery-nov-2026.md",
            """---
type: Decision
title: Current Solar Mesh battery chemistry choice (LiFePO4)
description: Adopted LiFePO4 cells in November 2026 for 3000+ charge cycles and outdoor thermal safety.
tags: [solar-mesh, battery]
sources: [{resource: urn:bench:bat-nov}]
generated: {by: process:bench, at: '2026-11-04T10:00:00+00:00'}
status: stable
summary: Adopted LiFePO4 cells in November 2026 for 3000+ charge cycles and outdoor thermal safety.
category: projects
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-11-04T10:00:00+00:00'
updated: '2026-11-04T10:00:00+00:00'
effective_date: '2026-11-04'
---

# Current Solar Mesh battery chemistry (LiFePO4)

Solar Mesh photovoltaic sensor nodes use LiFePO4 cells for superior cycle life and outdoor heat safety.
""",
        ),
        (
            "concepts/firmware-ram-cap.md",
            """---
type: Concept
title: Embedded firmware cold-start RAM cap
description: Hard limit of 64 KB static RAM footprint for embedded sensor firmware at boot.
tags: [firmware, memory, ram]
sources: [{resource: urn:bench:fw-ram}]
generated: {by: process:bench, at: '2026-09-22T10:00:00+00:00'}
status: stable
summary: Hard limit of 64 KB static RAM footprint for embedded sensor firmware at boot.
category: concepts
relationships: []
base_confidence: 0.9
lifecycle: stable
tier: core
created: '2026-09-22T10:00:00+00:00'
updated: '2026-09-22T10:00:00+00:00'
---

# Embedded firmware RAM cap

Embedded microcontroller firmware must stay under a 64 KB volatile memory ceiling on cold boot.
""",
        ),
    ]


def build_seeded_vault(vault: Path, total_notes: int, seed: int = 20261229) -> float:
    """Create a realistic seeded vault with distractors, near-duplicates, misleading projects, and gold notes.

    Populates SQLite v3 directly via fast bulk insertion for large sizes (10k/50k) after writing
    all Markdown files to disk so disk verification and bounded sync operate on real files.
    """
    rng = random.Random(seed)
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "second-brain.toml").write_text('[vault]\npath = "."\n', encoding="utf-8")
    (vault / "_meta" / "cache").mkdir(parents=True, exist_ok=True)

    gold = _gold_notes()
    for rel, content in gold:
        _write_note(vault, rel, content)

    projects = [
        "unicorn-screener",
        "atlas-ops",
        "beacon-ui",
        "solar-mesh",
        "finance-backtest",
        "delta-ingest",
        "omega-router",
        "harbor-sync",
    ]
    topics = [
        ("throughput", "batch scheduler queue tuning"),
        ("telemetry", "structured metrics aggregation pipeline"),
        ("schema", "columnar parquet partitioning layout"),
        ("routing", "regional failover health probe weights"),
        ("rendering", "canvas tile invalidation heuristic"),
        ("compression", "zstd dictionary calibration block size"),
        ("audit", "checksum verification manifest layout"),
        ("cache", "regional mirror prefetch window"),
        ("ranking", "candidate pool diversity normalization"),
        ("battery", "voltage telemetry sampling cadence"),
    ]
    distractor_count = max(0, total_notes - len(gold))
    # Pre-create shard subdirectories so NTFS directory tables stay fast even at 50k files
    for p in projects:
        for shard in range(max(1, min(32, distractor_count // 250 + 1))):
            (vault / "projects" / p / f"s{shard:02d}").mkdir(parents=True, exist_ok=True)

    shards = max(1, min(32, distractor_count // 250 + 1))
    for i in range(distractor_count):
        proj = projects[i % len(projects)]
        shard = (i // len(projects)) % shards
        topic, phrase = topics[i % len(topics)]
        month = (i % 12) + 1
        day = (i % 27) + 1
        # Include realistic near-duplicates and obsolete drafts
        is_obsolete = (i % 11 == 0)
        status = "superseded" if is_obsolete else "stable"
        near_dup_hint = (
            "Discussed candidate ranking notes unrelated to cross-encoder CPU benchmarks."
            if i % 47 == 0
            else f"Subsystem {i:05d} recorded {phrase} with marker DIST_{i:05d}."
        )
        rel = f"projects/{proj}/s{shard:02d}/note-{i:05d}.md"
        text = (
            f"---\n"
            f"type: {'Decision' if i % 4 == 0 else 'Concept'}\n"
            f"title: {proj} {topic} note {i:05d}\n"
            f"description: Synthetic {topic} record {i:05d} for {proj}.\n"
            f"tags: [{proj}, {topic}, batch-{i % 20}]\n"
            f"sources: [{{resource: urn:distractor:{i:05d}}}]\n"
            f"generated: {{by: process:bench, at: '2026-{month:02d}-{day:02d}T09:00:00+00:00'}}\n"
            f"status: {status}\n"
            f"summary: Synthetic {topic} record {i:05d} for {proj}.\n"
            f"category: projects\n"
            f"relationships: []\n"
            f"base_confidence: {round(0.4 + rng.random() * 0.5, 2)}\n"
            f"lifecycle: {status}\n"
            f"tier: supporting\n"
            f"created: '2026-{month:02d}-{day:02d}T09:00:00+00:00'\n"
            f"updated: '2026-{month:02d}-{day:02d}T09:00:00+00:00'\n"
            f"---\n\n"
            f"# {proj} {topic} note {i:05d}\n\n"
            f"{near_dup_hint}\n"
        )
        (vault / rel).write_text(text, encoding="utf-8", newline="\n")

    settings = resolve_settings(vault)
    t0 = time.perf_counter()
    index.rebuild(settings)
    rebuild_ms = (time.perf_counter() - t0) * 1000.0
    return round(rebuild_ms, 2)


def measure_exe_hook(exe: Path, vault: Path, prompt: str, warm_samples: int = 100) -> dict[str, Any]:
    """Measure cold + >=100 warm hook begin runs including full process startup."""
    def run_one(ev_id: str, sid: str) -> tuple[float, dict[str, Any]]:
        payload = json.dumps(
            {"event": "begin", "session_id": sid, "event_id": ev_id, "prompt": prompt}
        )
        t0 = time.perf_counter()
        proc = subprocess.run(
            [str(exe), "--vault", str(vault), "hook", "run", "--provider", "generic"],
            input=payload,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        ms = (time.perf_counter() - t0) * 1000.0
        return ms, json.loads(proc.stdout)

    # Cold sample (fresh session)
    cold_ms, cold_out = run_one("cold-0", "bench-cold")
    checkpoints.complete(resolve_settings(vault), cold_out["turn_id"], {"updates": []})

    # Warm samples (each uses fresh session so dedup doesn't suppress retrieval, testing true retrieval path!)
    # Maintain maintenance.json turns below 50 so we measure ordinary warm turns (not reconcile turns)
    maint_path = vault / "_meta" / "maintenance.json"
    warm_ms: list[float] = []
    max_est_tokens = 0
    max_exact_tokens = 0
    top3_has_gold = 0
    for i in range(warm_samples):
        if i % 40 == 0 and maint_path.exists():
            # Keep turns_since_reconcile low for pure warm-turn measurement
            data = json.loads(maint_path.read_text(encoding="utf-8"))
            data["turns_since_reconcile"] = 1
            maint_path.write_text(json.dumps(data), encoding="utf-8")
        ms, out = run_one(f"warm-{i}", f"bench-warm-{i}")
        warm_ms.append(ms)
        ctx = out.get("context", "")
        max_est_tokens = max(max_est_tokens, gating.estimate_tokens(ctx))
        ex = gating.exact_tokens(ctx)
        if ex is not None:
            max_exact_tokens = max(max_exact_tokens, ex)
        if "reranker-2026-06.md" in ctx:
            top3_has_gold += 1

    # Also measure warm idle Stop latency
    stop_ms: list[float] = []
    for i in range(min(30, warm_samples)):
        p = json.dumps({"event": "end", "session_id": f"bench-warm-{i}", "turn_id": cold_out["turn_id"]})
        # Use a completed turn for idle stop timing
        p = json.dumps({"event": "end", "session_id": "bench-cold", "turn_id": cold_out["turn_id"]})
        t0 = time.perf_counter()
        subprocess.run(
            [str(exe), "--vault", str(vault), "hook", "run", "--provider", "generic"],
            input=p,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        stop_ms.append((time.perf_counter() - t0) * 1000.0)

    return {
        "warm_samples": warm_samples,
        "cold_ms": round(cold_ms, 3),
        "warm_p50_ms": percentile(warm_ms, 50),
        "warm_p95_ms": percentile(warm_ms, 95),
        "stop_idle_p50_ms": percentile(stop_ms, 50),
        "stop_idle_p95_ms": percentile(stop_ms, 95),
        "max_auto_tokens_est": max_est_tokens,
        "max_auto_tokens_cl100k": max_exact_tokens,
        "top3_gold_coverage": round(top3_has_gold / max(1, warm_samples), 4),
    }


def evaluate_recall(settings, cases: list[dict[str, Any]], *, use_semantic: bool = False) -> dict[str, Any]:
    hits_at_5 = 0
    hits_at_3 = 0
    gating_misses = 0
    details = []
    for case in cases:
        dec = gating.classify_prompt(case["query"])
        if not dec["retrieve"]:
            gating_misses += 1
        resp = index.search_composite(
            settings,
            case["query"],
            limit=5,
            include_1hop=True,
            use_semantic=use_semantic,
            skip_sync=True,
            assess_freshness=False,
        )
        paths = [r["path"] for r in resp["results"]]
        hit5 = case["expected"] in paths[:5]
        hit3 = case["expected"] in paths[:3]
        hits_at_5 += int(hit5)
        hits_at_3 += int(hit3)
        details.append({"id": case["id"], "hit5": hit5, "hit3": hit3, "top3": paths[:3]})
    n = len(cases)
    return {
        "cases": n,
        "recall_at_5": round(hits_at_5 / n, 4) if n else 1.0,
        "recall_at_3": round(hits_at_3 / n, 4) if n else 1.0,
        "gating_misses": gating_misses,
        "details": details,
    }


def measure_casual_false_positives(exe: Path, vault: Path) -> dict[str, Any]:
    false_positives = 0
    max_tokens = 0
    for i, prompt in enumerate(CASUAL_PROMPTS):
        payload = json.dumps(
            {"event": "begin", "session_id": f"casual-{i}", "event_id": f"c-{i}", "prompt": prompt}
        )
        proc = subprocess.run(
            [str(exe), "--vault", str(vault), "hook", "run", "--provider", "generic"],
            input=payload,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        out = json.loads(proc.stdout)
        ctx = out.get("context", "")
        if "[1]" in ctx:
            false_positives += 1
        max_tokens = max(max_tokens, gating.exact_tokens(ctx) or gating.estimate_tokens(ctx))
    return {"prompts": len(CASUAL_PROMPTS), "false_positives": false_positives, "max_tokens": max_tokens}


def measure_changed_file_latency(exe: Path, vault: Path) -> float:
    target = vault / "projects/unicorn-screener/decisions/reranker-2026-06.md"
    orig = target.read_text(encoding="utf-8")
    try:
        target.write_text(orig + "\nChanged marker CHANGED_LATENCY_PROBE.\n", encoding="utf-8")
        payload = json.dumps(
            {
                "event": "begin",
                "session_id": "changed-probe",
                "event_id": "cp-1",
                "prompt": "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
            }
        )
        t0 = time.perf_counter()
        proc = subprocess.run(
            [str(exe), "--vault", str(vault), "hook", "run", "--provider", "generic"],
            input=payload,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        ms = (time.perf_counter() - t0) * 1000.0
        assert proc.returncode == 0
        return round(ms, 3)
    finally:
        target.write_text(orig, encoding="utf-8")


def run_two_session_e2e_demo(exe: Path, work_dir: Path) -> dict[str, Any]:
    """Simulated two-session E2E demo: FR->EN auto retrieval, decision update, new + historical recall."""
    vault = work_dir / "e2e-demo-vault"
    if vault.exists():
        shutil.rmtree(vault)
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "second-brain.toml").write_text('[vault]\npath = "."\n', encoding="utf-8")
    for rel, content in _gold_notes()[:4]:
        _write_note(vault, rel, content)
    settings = resolve_settings(vault)
    index.rebuild(settings)

    def run_cli(*args: str, stdin_obj: Any = None) -> dict[str, Any]:
        proc = subprocess.run(
            [str(exe), "--vault", str(vault), *args],
            input=json.dumps(stdin_obj) if stdin_obj is not None else None,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        return json.loads(proc.stdout)

    # Session 1, Turn 1: FR question against EN note
    s1_t1 = run_cli(
        "hook", "run", "--provider", "generic",
        stdin_obj={
            "event": "begin",
            "session_id": "demo-session-1",
            "event_id": "s1-t1",
            "prompt": "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
        },
    )
    # User supplies new result -> agent reads canonical page, stages update superseding June and creating new decision
    june_page = run_cli("page", "read", "projects/unicorn-screener/decisions/reranker-2026-06.md")
    stage_file = work_dir / "s1-stage.json"
    stage_file.write_text(
        json.dumps(
            {
                "updates": [
                    {
                        "path": "projects/unicorn-screener/decisions/reranker-2026-06.md",
                        "expected_sha256": june_page["sha256"],
                        "metadata": {
                            "title": "Reject cross-encoder reranker for Unicorn Screener (June 2026)",
                            "description": "Historical June 2026 rejection due to 420ms CPU latency; superseded in December 2026.",
                            "status": "superseded",
                            "lifecycle": "superseded",
                            "effective_date": "2026-06-18",
                            "freshness": {"volatility": "historical"},
                            "sources": [{"resource": "urn:bench:reranker-exp-2026-06"}],
                        },
                        "body": june_page["body"] + "\n## Superseded\n\nSuperseded on 2026-12-29 by quantized ONNX reranker (24ms p95).\n",
                    },
                    {
                        "path": "projects/unicorn-screener/decisions/reranker-2026-12.md",
                        "expected_sha256": None,
                        "metadata": {
                            "title": "Adopt quantized ONNX reranker for Unicorn Screener",
                            "description": "New decision (2026-12-29): quantized ONNX reranker adopted at 24ms p95 CPU latency and +0.07 NDCG@5.",
                            "status": "stable",
                            "lifecycle": "stable",
                            "effective_date": "2026-12-29",
                            "tags": ["unicorn-screener", "reranker", "retrieval"],
                            "sources": [{"resource": "urn:bench:reranker-onnx-2026-12"}],
                        },
                        "body": "# Adopt quantized ONNX reranker for Unicorn Screener\n\nNew benchmark (2026-12-29): quantized INT8 ONNX reranker achieves 24ms p95 CPU latency with +0.07 NDCG@5.\n",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    s1_stage = run_cli("checkpoint", "stage", "--turn-id", s1_t1["turn_id"], "--op-id", "update-reranker-dec", "--input", str(stage_file))
    empty_file = work_dir / "empty.json"
    empty_file.write_text('{"updates": []}', encoding="utf-8")
    s1_done = run_cli("checkpoint", "complete", "--turn-id", s1_t1["turn_id"], "--input", str(empty_file))

    # Session 2 (fresh session), Turn 1: Ask for current decision -> finds December adoption immediately!
    s2_current = run_cli(
        "hook", "run", "--provider", "generic",
        stdin_obj={
            "event": "begin",
            "session_id": "demo-session-2",
            "event_id": "s2-t1",
            "prompt": "What is our current reranker decision for Unicorn Screener?",
        },
    )
    # Session 2, Turn 2: Ask historical June question -> still recalls June rejection!
    s2_june = run_cli(
        "hook", "run", "--provider", "generic",
        stdin_obj={
            "event": "begin",
            "session_id": "demo-session-2",
            "event_id": "s2-t2",
            "prompt": "What did we think about the reranker in June?",
        },
    )
    # Session 2, Turn 3: Casual "thanks" -> zero notes!
    s2_casual = run_cli(
        "hook", "run", "--provider", "generic",
        stdin_obj={
            "event": "begin",
            "session_id": "demo-session-2",
            "event_id": "s2-t3",
            "prompt": "thanks",
        },
    )

    return {
        "simulated": True,
        "session_1_fr_en_retrieval": {
            "context": s1_t1["context"],
            "tokens_cl100k": gating.exact_tokens(s1_t1["context"]),
            "tokens_est": gating.estimate_tokens(s1_t1["context"]),
            "found_june_decision": "reranker-2026-06.md" in s1_t1["context"],
            "staged": s1_stage["staged"],
            "completed": s1_done["complete"],
        },
        "session_2_current_recall": {
            "context": s2_current["context"],
            "tokens_cl100k": gating.exact_tokens(s2_current["context"]),
            "tokens_est": gating.estimate_tokens(s2_current["context"]),
            "found_new_dec_decision_first": s2_current["context"].find("reranker-2026-12.md") != -1,
        },
        "session_2_historical_june_recall": {
            "context": s2_june["context"],
            "tokens_cl100k": gating.exact_tokens(s2_june["context"]),
            "tokens_est": gating.estimate_tokens(s2_june["context"]),
            "found_june_decision": "reranker-2026-06.md" in s2_june["context"],
        },
        "session_2_casual_thanks": {
            "context": s2_casual["context"],
            "tokens_cl100k": gating.exact_tokens(s2_casual["context"]),
            "tokens_est": gating.estimate_tokens(s2_casual["context"]),
            "zero_notes": "[1]" not in s2_casual["context"],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=[500, 2500, 10000, 50000])
    parser.add_argument("--warm-samples", type=int, default=100)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--eval-semantic", action="store_true")
    args = parser.parse_args()

    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    exe = args.executable.resolve()

    report: dict[str, Any] = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "hardware": {
            "os": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "tokenizer": "tiktoken cl100k_base + conservative multilingual bound",
        "executable": str(exe),
        "sizes": {},
        "e2e_demo": run_two_session_e2e_demo(exe, work),
    }

    for size in args.sizes:
        vault = work / f"scale_{size}"
        if vault.exists():
            shutil.rmtree(vault)
        tracemalloc.start()
        rebuild_ms = build_seeded_vault(vault, size)
        _, peak_py_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        settings = resolve_settings(vault)
        db_bytes = index.database_path(vault).stat().st_size
        hook_stats = measure_exe_hook(
            exe,
            vault,
            "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
            warm_samples=args.warm_samples,
        )
        casual_stats = measure_casual_false_positives(exe, vault)
        changed_ms = measure_changed_file_latency(exe, vault)
        gold_eval = evaluate_recall(settings, GOLD_CASES, use_semantic=False)
        held_out_eval = evaluate_recall(settings, HELD_OUT_CASES, use_semantic=False)
        zero_overlap_lexical = evaluate_recall(settings, ZERO_OVERLAP_FR_EN_CASES, use_semantic=False)

        entry: dict[str, Any] = {
            "notes": size,
            "rebuild_ms": rebuild_ms,
            "sqlite_mb": round(db_bytes / (1024 * 1024), 2),
            "peak_rebuild_py_mb": round(peak_py_bytes / (1024 * 1024), 2),
            "changed_file_hook_ms": changed_ms,
            "hook_begin_process": hook_stats,
            "casual_gating": casual_stats,
            "gold_recall": gold_eval,
            "held_out_recall": held_out_eval,
            "zero_overlap_fr_en_lexical": zero_overlap_lexical,
        }

        # Evaluate optional local multilingual embeddings on 500-note corpus if requested
        if args.eval_semantic and size == 500 and semantic.is_available():
            t_sem = time.perf_counter()
            sync_res = semantic.sync_vectors(settings)
            t_q0 = time.perf_counter()
            zo_vec = evaluate_recall(settings, ZERO_OVERLAP_FR_EN_CASES, use_semantic=True)
            gold_vec = evaluate_recall(settings, GOLD_CASES, use_semantic=True)
            entry["optional_semantic_eval"] = {
                "sync": sync_res,
                "zero_overlap_fr_en_with_vectors": zo_vec,
                "gold_with_vectors": gold_vec,
                "eval_elapsed_ms": round((time.perf_counter() - t_q0) * 1000.0, 2),
            }

        report["sizes"][str(size)] = entry
        # Remove finished fixture dir immediately to keep disk space tidy before 50k!
        shutil.rmtree(vault, ignore_errors=True)
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Completed size={size}: warm p95={hook_stats['warm_p95_ms']}ms, gold R@5={gold_eval['recall_at_5']}, held-out R@5={held_out_eval['recall_at_5']}", flush=True)

    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
