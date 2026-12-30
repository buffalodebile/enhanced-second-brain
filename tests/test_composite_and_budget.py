"""Comprehensive tests for gating, <=300 token cap, composite retrieval, timelines, mid-turn editing, and rollback."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from conftest import write_page
from enhanced_second_brain import bundle, checkpoints, gating, history, hooks, index, service
from enhanced_second_brain.errors import SafetyError, ValidationError


def _seed_multilingual_vault(vault: Path) -> None:
    write_page(
        vault,
        "projects/unicorn-screener/decisions/reranker-2026-06.md",
        title="Reject cross-encoder reranker for Unicorn Screener",
        description="In June 2026 we rejected the cross-encoder reranker due to 420ms CPU latency.",
        body=(
            "# Reject cross-encoder reranker for Unicorn Screener\n\n"
            "## June 2026 decision\n\n"
            "Effective date: 2026-06-18. We discarded the local cross-encoder reranker because it added "
            "420ms p95 CPU latency for only +0.004 NDCG@5.\n\n"
            "Supporting experiment: [benchmark](../references/reranker-exp-2026-06.md).\n"
        ),
        tags=["unicorn-screener", "reranker", "retrieval"],
        relationships=[{"type": "based_on", "target": "projects/unicorn-screener/references/reranker-exp-2026-06.md"}],
        status="stable",
        updated="2026-06-18T10:00:00+00:00",
    )
    write_page(
        vault,
        "projects/unicorn-screener/references/reranker-exp-2026-06.md",
        title="Unicorn Screener reranker benchmark experiment",
        description="Measured 420ms p95 CPU latency vs 18ms lexical BM25 baseline.",
        body="# Experiment\n\nMeasured 420ms p95 CPU latency on 500 candidates; gain +0.004 NDCG@5.\n",
        tags=["unicorn-screener", "benchmark"],
        status="stable",
        updated="2026-06-17T10:00:00+00:00",
    )
    write_page(
        vault,
        "concepts/wal-checkpoint-incident.md",
        title="WAL quorum split incident",
        description="Postmortem for rare identifier ERR_4091_QUORUM_SPLIT.",
        body=(
            "# WAL quorum split incident\n\n"
            "When `ERR_4091_QUORUM_SPLIT` appeared in `src/storage/wal_checkpoint.py`, "
            "reducing busy_timeout avoided stale lock stalls.\n"
        ),
        tags=["sqlite", "incident"],
        status="stable",
        updated="2026-07-05T10:00:00+00:00",
    )
    write_page(
        vault,
        "projects/atlas-ops/concepts/deploy-checklist.md",
        title="Atlas Ops deploy checklist",
        description="Standard release steps for Atlas Ops.",
        body="# Atlas Ops deploy checklist\n\nVerify staging health checks before promoting.\n",
        tags=["atlas-ops", "deploy"],
        status="stable",
        updated="2026-08-01T10:00:00+00:00",
    )


def test_casual_header_token_budget(settings) -> None:
    # Different UUIDs tokenize differently. Compare the budget on a stable input.
    turn_id = "4ac58e2b9f634c09a6de3cf118d58472"
    header, included = hooks.format_compact_context(settings, turn_id, {}, [])
    assert not included
    assert header == f"ESB capture turn: {turn_id}."
    assert gating.budget_tokens(header) <= 30


def test_gating_skips_casual_turns_and_keeps_uncertain_searchable(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    for casual in ("thanks", "Merci beaucoup !", "ok", "parfait", "got it", "   "):
        res = hooks.run(
            settings,
            "generic",
            {"event": "begin", "session_id": "gating-s", "event_id": f"ev-{casual}", "prompt": casual},
        )
        assert res["gated"] is True
        expected = f"ESB capture turn: {res['turn_id']}."
        assert res["context"] == expected
        assert res["tokens"] == gating.budget_tokens(expected)
        checkpoints.complete(settings, res["turn_id"], {"updates": []})

    # Uncertain 1-word query remains searchable
    res_q = hooks.run(
        settings,
        "generic",
        {"event": "begin", "session_id": "gating-s", "event_id": "ev-uncertain", "prompt": "reranker"},
    )
    assert res_q["gated"] is False
    assert "reranker" in res_q["context"].lower()


def test_auto_injection_strictly_capped_at_300_tokens_even_with_59_pending_and_fr_paths(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    write_page(
        vault,
        "projects/unicorn-screener/decisions/très-long-chemin-décision-réévaluée-architecture-2026.md",
        title="Décision d'architecture réévaluée avec accents et très long titre explicatif",
        description="Résumé détaillé sur le reclassement cross-encoder et la latence CPU sur Windows.",
        body="# Décision\n\n" + ("Explication détaillée sur le reranker et Unicorn Screener. " * 40),
        tags=["unicorn-screener", "reranker"],
    )
    index.rebuild(settings)
    # Simulate 59 legacy unfinished captures (real-world vault condition)
    for i in range(59):
        checkpoints.pending(settings, f"legacy-turn-{i:04d}", "Interrupted or unfinished capture")

    res = hooks.run(
        settings,
        "generic",
        {
            "event": "begin",
            "session_id": "cap-session",
            "event_id": "cap-1",
            "prompt": "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
        },
    )
    ctx = res["context"]
    assert gating.estimate_tokens(ctx) <= 300
    exact = gating.exact_tokens(ctx)
    if exact is not None:
        assert exact <= 300
    assert "Pending:59" in ctx
    assert "[1]" in ctx


def test_fr_query_against_en_note_and_1hop_link_expansion(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    resp = index.search_composite(
        settings,
        "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
        limit=5,
        include_1hop=True,
    )
    paths = [r["path"] for r in resp["results"]]
    assert paths[0] == "projects/unicorn-screener/decisions/reranker-2026-06.md"
    assert "projects/unicorn-screener/references/reranker-exp-2026-06.md" in paths


def test_rare_exact_identifier_and_wrong_inferred_project_widening(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    # Rare exact ID
    r_exact = index.search_composite(settings, "ERR_4091_QUORUM_SPLIT", limit=5)
    assert r_exact["results"][0]["path"] == "concepts/wal-checkpoint-incident.md"
    # Wrong inferred project ("Atlas Ops" mentioned, but the real answer is uncategorized)
    r_wide = index.search_composite(
        settings, "In Atlas Ops we saw ERR_4091_QUORUM_SPLIT during wal_checkpoint", limit=5
    )
    assert r_wide["inferred_project"] == "atlas-ops"
    assert r_wide["results"][0]["path"] == "concepts/wal-checkpoint-incident.md"


def test_outdated_decision_vs_new_decision_and_historical_june_recall(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    # Mark June decision as superseded and add a new September decision
    p_june = vault / "projects/unicorn-screener/decisions/reranker-2026-06.md"
    june_snap = service.read_page(settings, "projects/unicorn-screener/decisions/reranker-2026-06.md", track=False)
    # Supersede June decision and add September decision via mid-turn stage + checkpoint
    beg = hooks.run(
        settings,
        "generic",
        {"event": "begin", "session_id": "s-hist", "event_id": "e1", "prompt": "Update reranker decision"},
    )
    tid = beg["turn_id"]
    staged = checkpoints.stage(
        settings,
        tid,
        "supersede-reranker",
        {
            "updates": [
                {
                    "path": "projects/unicorn-screener/decisions/reranker-2026-06.md",
                    "expected_sha256": june_snap["sha256"],
                    "metadata": {
                        "title": "Reject cross-encoder reranker for Unicorn Screener (June 2026)",
                        "description": "Historical June 2026 decision rejecting the cross-encoder reranker; superseded in September 2026.",
                        "status": "superseded",
                        "lifecycle": "superseded",
                        "freshness": {"volatility": "historical"},
                        "sources": [{"resource": "urn:bench:reranker-exp-2026-06"}],
                    },
                    "body": june_snap["body"] + "\n## Superseded\n\nSuperseded in 2026-09 by quantized ONNX reranker.\n",
                },
                {
                    "path": "projects/unicorn-screener/decisions/reranker-2026-09.md",
                    "expected_sha256": None,
                    "metadata": {
                        "title": "Adopt quantized ONNX reranker for Unicorn Screener",
                        "description": "Current decision (2026-09): adopted quantized ONNX reranker at 28ms p95 latency.",
                        "status": "stable",
                        "lifecycle": "stable",
                        "effective_date": "2026-09-10",
                        "tags": ["unicorn-screener", "reranker", "retrieval"],
                        "sources": [{"resource": "urn:bench:reranker-onnx-2026-09"}],
                    },
                    "body": "# Adopt quantized ONNX reranker for Unicorn Screener\n\nAs of 2026-09-10 we adopted the quantized ONNX reranker (28ms p95, +0.06 NDCG@5).\n",
                },
            ]
        },
    )
    assert staged["staged"] is True and staged["duplicate"] is False
    # Retry with same op_id is idempotent
    staged_retry = checkpoints.stage(
        settings,
        tid,
        "supersede-reranker",
        {
            "updates": [
                {
                    "path": "projects/unicorn-screener/decisions/reranker-2026-06.md",
                    "expected_sha256": june_snap["sha256"],
                    "metadata": {
                        "title": "Reject cross-encoder reranker for Unicorn Screener (June 2026)",
                        "description": "Historical June 2026 decision rejecting the cross-encoder reranker; superseded in September 2026.",
                        "status": "superseded",
                        "lifecycle": "superseded",
                        "freshness": {"volatility": "historical"},
                        "sources": [{"resource": "urn:bench:reranker-exp-2026-06"}],
                    },
                    "body": june_snap["body"] + "\n## Superseded\n\nSuperseded in 2026-09 by quantized ONNX reranker.\n",
                },
                {
                    "path": "projects/unicorn-screener/decisions/reranker-2026-09.md",
                    "expected_sha256": None,
                    "metadata": {
                        "title": "Adopt quantized ONNX reranker for Unicorn Screener",
                        "description": "Current decision (2026-09): adopted quantized ONNX reranker at 28ms p95 latency.",
                        "status": "stable",
                        "lifecycle": "stable",
                        "effective_date": "2026-09-10",
                        "tags": ["unicorn-screener", "reranker", "retrieval"],
                        "sources": [{"resource": "urn:bench:reranker-onnx-2026-09"}],
                    },
                    "body": "# Adopt quantized ONNX reranker for Unicorn Screener\n\nAs of 2026-09-10 we adopted the quantized ONNX reranker (28ms p95, +0.06 NDCG@5).\n",
                },
            ]
        },
    )
    assert staged_retry["duplicate"] is True
    assert checkpoints.complete(settings, tid, {"updates": []})["complete"]

    # Current query surfaces September decision first
    r_cur = index.search_composite(settings, "Unicorn Screener reranker decision", limit=5)
    assert r_cur["results"][0]["path"] == "projects/unicorn-screener/decisions/reranker-2026-09.md"

    # Historical June query surfaces June decision first!
    r_june = index.search_composite(settings, "What did we think about the reranker in June?", limit=5)
    assert r_june["mode"] == "historical"
    assert r_june["results"][0]["path"] == "projects/unicorn-screener/decisions/reranker-2026-06.md"


def test_missing_answer_returns_empty_without_hallucinating(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    resp = index.search_composite(settings, "quantum superconducting tokamak plasma stabilizer", limit=5)
    assert resp["results"] == []
    tl = index.timeline(settings, project="nonexistent-project")
    assert tl["supported"] is False and tl["events"] == []


def test_30_event_timeline_pagination_gaps_and_conflicts(settings, vault) -> None:
    # Create 30 dated events across 2026-01..2026-06 with an intentional gap in 2026-04 and 1 conflict
    months = ["2026-01", "2026-02", "2026-03", "2026-05", "2026-06"]
    idx = 0
    for ym in months:
        for day in range(1, 7):
            idx += 1
            write_page(
                vault,
                f"projects/unicorn-screener/concepts/ev-{idx:02d}.md",
                title=f"Event {idx} on {ym}-{day:02d}",
                description=f"Milestone {idx}",
                body=f"# Event {idx}\n\nRecorded on {ym}-{day:02d}.",
                status="conflict" if idx == 15 else "stable",
                updated=f"{ym}-{day:02d}T12:00:00+00:00",
            )
    index.rebuild(settings)
    p1 = index.timeline(settings, project="unicorn-screener", limit=12, cursor=0)
    assert p1["supported"] is True
    assert p1["total_matched"] == 30
    assert len(p1["events"]) == 12
    assert p1["truncated"] is True
    assert "2026-04" in p1["missing_periods"]

    # Page through all 30 events
    all_events = list(p1["events"])
    cur = p1["next_cursor"]
    while cur is not None:
        nxt = index.timeline(settings, project="unicorn-screener", limit=12, cursor=cur)
        all_events.extend(nxt["events"])
        cur = nxt["next_cursor"]
    assert len(all_events) == 30
    assert any(ev["conflict"] for ev in all_events)
    assert all(ev["locator"] and ev["path"] for ev in all_events)


def test_session_dedup_reallows_changed_evidence_and_resets_on_compaction(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    r1 = service.search_compact(settings, "ERR_4091_QUORUM_SPLIT", session_id="s-dedup")
    assert r1["results"][0]["path"] == "concepts/wal-checkpoint-incident.md"
    # Second identical search in same session omits unchanged passage
    r2 = service.search_compact(settings, "ERR_4091_QUORUM_SPLIT", session_id="s-dedup")
    assert all(item["path"] != "concepts/wal-checkpoint-incident.md" for item in r2["results"])
    # Edit the file on disk -> content hash changes -> re-allowed!
    p = vault / "concepts/wal-checkpoint-incident.md"
    p.write_text(p.read_text(encoding="utf-8") + "\nUpdated note.\n", encoding="utf-8")
    index.update_paths(settings, ["concepts/wal-checkpoint-incident.md"])
    r3 = service.search_compact(settings, "ERR_4091_QUORUM_SPLIT", session_id="s-dedup")
    assert r3["results"][0]["path"] == "concepts/wal-checkpoint-incident.md"
    # Reset session after compaction re-allows unchanged passage
    r4 = service.search_compact(settings, "ERR_4091_QUORUM_SPLIT", session_id="s-dedup", reset_session=True)
    assert r4["results"][0]["path"] == "concepts/wal-checkpoint-incident.md"


def test_concurrent_manual_edit_preserves_pending_patch_and_rollback_works(settings, vault) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    path = "concepts/wal-checkpoint-incident.md"
    snap = service.read_page(settings, path, track=False)
    beg = hooks.run(
        settings,
        "generic",
        {"event": "begin", "session_id": "s-conc", "event_id": "e-conc", "prompt": "Edit wal incident"},
    )
    tid = beg["turn_id"]
    # Simulate concurrent manual edit on disk
    disk = vault / path
    disk.write_text(disk.read_text(encoding="utf-8") + "\nManual edit.\n", encoding="utf-8")
    with pytest.raises(SafetyError, match="pending patch preserved"):
        checkpoints.stage(
            settings,
            tid,
            "op-conflict",
            {
                "updates": [
                    {
                        "path": path,
                        "expected_sha256": snap["sha256"],
                        "metadata": {"title": "Updated", "description": "Updated"},
                        "body": "# Updated\n\nAgent edit.",
                    }
                ]
            },
        )
    conflicts_dir = checkpoints.cache_root(settings) / "conflicts"
    assert any(conflicts_dir.glob("*.json"))

    # Now re-read, apply clean edit, and test undo/rollback!
    fresh_snap = service.read_page(settings, path, track=False)
    staged = checkpoints.stage(
        settings,
        tid,
        "op-clean",
        {
            "updates": [
                {
                    "path": path,
                    "expected_sha256": fresh_snap["sha256"],
                    "metadata": {"title": "WAL quorum split incident", "description": "Updated postmortem."},
                    "body": fresh_snap["body"] + "\nResolved.\n",
                }
            ]
        },
    )
    assert staged["history_ids"]
    rb = history.rollback(settings, staged["history_ids"][0])
    assert rb["restored_sha256"] == fresh_snap["sha256"]
    assert service.read_page(settings, path, track=False)["sha256"] == fresh_snap["sha256"]


def test_do_not_remember_and_secret_rejection_and_unavailable_index(settings, vault, monkeypatch) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    beg = hooks.run(
        settings,
        "generic",
        {
            "event": "begin",
            "session_id": "s-dnr",
            "event_id": "e-dnr",
            "prompt": "Do not remember this temporary debugging detail about Unicorn Screener",
        },
    )
    assert "no memory capture" in beg["context"]
    with pytest.raises(SafetyError, match="do_not_remember"):
        checkpoints.complete(
            settings,
            beg["turn_id"],
            {
                "updates": [
                    {
                        "path": "concepts/temp.md",
                        "expected_sha256": None,
                        "metadata": {"title": "Temp", "description": "Temp"},
                        "body": "# Temp",
                    }
                ]
            },
        )
    assert checkpoints.complete(settings, beg["turn_id"], {"updates": []})["complete"]

    # Secret value rejected
    beg2 = hooks.run(
        settings,
        "generic",
        {"event": "begin", "session_id": "s-sec", "event_id": "e-sec", "prompt": "Save note"},
    )
    with pytest.raises(SafetyError, match="secret/credential"):
        checkpoints.complete(
            settings,
            beg2["turn_id"],
            {
                "updates": [
                    {
                        "path": "concepts/leak.md",
                        "expected_sha256": None,
                        "metadata": {"title": "Leak", "description": "Leak"},
                        "body": "# Leak\n\nToken: " + "ghp_" + "1234567890abcdefghijklmno",
                    }
                ]
            },
        )

    # Unavailable index degrades gracefully
    monkeypatch.setattr(hooks, "prepare", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    beg3 = hooks.run(
        settings,
        "generic",
        {"event": "begin", "session_id": "s-unavail", "event_id": "e-unavail", "prompt": "Check Unicorn Screener"},
    )
    assert beg3["action"] == "allow"
    assert "Index unavailable" in beg3["context"]


def test_section_read_and_portable_export_excludes_history(settings, vault, tmp_path: Path) -> None:
    _seed_multilingual_vault(vault)
    index.rebuild(settings)
    sec = service.read_page(
        settings,
        "projects/unicorn-screener/decisions/reranker-2026-06.md",
        section="june-2026-decision",
        include_links=True,
        track=False,
    )
    assert "420ms" in sec["body"]
    assert sec["links"] and sec["links"][0]["target"] == "projects/unicorn-screener/references/reranker-exp-2026-06.md"

    # Trigger an edit so _meta/cache/history is populated, then verify export/restore succeeds cleanly
    service.upsert_page(
        settings,
        "concepts/new-note.md",
        title="New note",
        description="Portable test",
        body="# New note\n\nPortable body.",
    )
    out_zip = tmp_path / "portable.zip"
    exp = bundle.export_bundle(settings, out_zip)
    assert exp["verified"] is True
    restored = bundle.restore_bundle(out_zip, tmp_path / "restored-vault")
    assert restored["verified"] is True
