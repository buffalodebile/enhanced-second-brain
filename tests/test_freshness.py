from datetime import UTC, datetime, timedelta

import pytest

from conftest import write_page
from enhanced_second_brain.checkpoints import _render, complete, turn_path
from enhanced_second_brain.atomic import write_json
from enhanced_second_brain.context import prepare
from enhanced_second_brain.errors import ValidationError
from enhanced_second_brain.freshness import Assessor, review_candidates
from enhanced_second_brain.maintenance import initialize, run_turn
from enhanced_second_brain.okf import audit_vault
from enhanced_second_brain.pages import dump_markdown, parse_markdown
from enhanced_second_brain.service import read_page, search

NOW = datetime(2026, 12, 1, tzinfo=UTC)
RESOURCE = "urn:fiction:test"


def note(settings, path="concepts/topic.md", **kwargs):
    return write_page(settings.vault, path, title="Freshness topic", description="A topic",
                      body="# Topic\n\nOriginal claim", **kwargs)


def update(settings, path, *, when=NOW, policy=None, body=None, verification=None, **extra):
    old = read_page(settings, path, track=False)
    metadata = {"title": old["metadata"]["title"], "description": old["metadata"]["description"], **extra}
    if policy is not None:
        metadata["freshness"] = policy
    proposal = {"path": path, "expected_sha256": old["sha256"], "metadata": metadata,
                "body": old["body"] if body is None else body}
    if verification is not None:
        proposal["verification"] = verification
    rendered = _render(settings, proposal, when.isoformat())
    (settings.vault / path).write_text(rendered["content"], encoding="utf-8")
    return rendered


def verified(settings, path, *, policy=None, when=NOW, evidence=None):
    return update(settings, path, when=when, policy=policy or {"volatility": "high"},
                  verification={"status": "confirmed", "evidence": evidence or [RESOURCE]})


def state(settings, path, when=NOW):
    assessor = Assessor(settings.vault, when)
    return assessor.assess(assessor.read(path))


def test_legacy_and_search_are_not_mistaken_for_verified(settings):
    path = note(settings)
    assert audit_vault(settings.vault)["valid"]
    assert state(settings, "concepts/topic.md")["status"] == "unknown"
    assert search(settings, "Freshness topic")[0]["freshness"]["review_required"]
    assert prepare(settings, "Freshness topic")["context"][0]["freshness"]["status"] == "unknown"
    assert path.exists()


def test_expiration_and_verification_only_does_not_change_knowledge_date(settings):
    path = "concepts/topic.md"
    note(settings)
    before = read_page(settings, path, track=False)["metadata"]["updated"]
    verified(settings, path)
    assert state(settings, path, NOW + timedelta(days=6))["status"] == "fresh"
    assert state(settings, path, NOW + timedelta(days=7))["reason"] == "review_due"
    verified(settings, path, when=NOW + timedelta(days=8))
    assert state(settings, path, NOW + timedelta(days=9))["status"] == "fresh"
    assert read_page(settings, path, track=False)["metadata"]["updated"] == before


def test_manual_and_checkpoint_edits_cannot_reuse_old_verification(settings):
    path = "concepts/topic.md"
    note(settings)
    verified(settings, path)
    update(settings, path, body="# Topic\n\nChanged claim")
    assert state(settings, path)["reason"] == "content_changed"
    verified(settings, path)
    page = parse_markdown(settings.vault / path, settings.vault)
    (settings.vault / path).write_text(dump_markdown(page.metadata, "External edit"), encoding="utf-8")
    assert state(settings, path)["reason"] == "content_changed"


def test_receipt_requires_grounded_evidence_and_cannot_be_forged_in_metadata(settings):
    path = "concepts/topic.md"
    note(settings)
    with pytest.raises(ValidationError, match="source evidence"):
        update(settings, path, verification={"status": "confirmed", "evidence": []})
    with pytest.raises(ValidationError, match="reference resources"):
        update(settings, path, verification={"status": "confirmed", "evidence": ["urn:unlisted"]})
    update(settings, path, policy={"volatility": "high", "last_verified": NOW.isoformat(),
                                   "verification_status": "confirmed", "evidence": [RESOURCE]})
    assert state(settings, path)["status"] == "unknown"
    with pytest.raises(ValidationError, match="review_after_days"):
        update(settings, path, policy={"review_after_days": -1})


def test_conflict_unavailable_keep_previous_verification_and_recover(settings):
    path = "concepts/topic.md"
    note(settings)
    verified(settings, path)
    for result in ("conflict", "unavailable"):
        update(settings, path, when=NOW + timedelta(days=1),
               verification={"status": result, "reason": "Could not confirm", "evidence": [RESOURCE]})
        assert state(settings, path, NOW + timedelta(days=2))["status"] == result
        assert state(settings, path, NOW + timedelta(days=2))["last_verified"] == NOW.isoformat()
    verified(settings, path, when=NOW + timedelta(days=3))
    assert state(settings, path, NOW + timedelta(days=4))["status"] == "fresh"


def test_transitive_dependencies_invalidate_without_rewriting_dependents(settings):
    source, middle, leaf = "concepts/source.md", "concepts/middle.md", "concepts/leaf.md"
    note(settings, source)
    note(settings, middle, relationships=[{"type": "derived_from", "target": "[[concepts/source]]"}])
    note(settings, leaf, relationships=[{"type": "depends_on", "target": "concepts/middle.md"}])
    verified(settings, leaf)
    before = (settings.vault / leaf).read_bytes()
    assert state(settings, leaf)["status"] == "fresh"
    update(settings, source, body="# Changed source")
    assert state(settings, leaf)["reason"] == "dependency_changed"
    assert (settings.vault / leaf).read_bytes() == before


def test_dependency_review_metadata_does_not_trigger_change_but_conflict_does(settings):
    source, leaf = "concepts/source.md", "concepts/leaf.md"
    note(settings, source)
    note(settings, leaf, relationships=[{"type": "based_on", "target": "./source.md"}])
    verified(settings, leaf)
    verified(settings, source)
    assert state(settings, leaf)["status"] == "fresh"
    update(settings, source, verification={"status": "conflict", "reason": "Conflicting evidence"})
    assert state(settings, leaf)["reason"] == "dependency_unavailable_or_limit"


def test_cycles_and_private_missing_dependencies(settings):
    a, b = "concepts/a.md", "concepts/b.md"
    note(settings, a, relationships=[{"type": "depends_on", "target": b}])
    note(settings, b, relationships=[{"type": "depends_on", "target": a}])
    verified(settings, a)
    assert state(settings, a)["status"] == "fresh"
    (settings.vault / b).unlink()
    assert state(settings, a)["reason"] == "dependency_unavailable_or_limit"
    secret = settings.vault / "_local" / "secret.md"
    secret.parent.mkdir()
    secret.write_text("not a knowledge page", encoding="utf-8")
    update(settings, a, relationships=[{"type": "depends_on", "target": "_local/secret.md"}])
    with pytest.raises(ValidationError, match="unresolved local dependencies"):
        verified(settings, a)


def test_historical_and_live_policies(settings):
    historical, live = "concepts/history.md", "concepts/live.md"
    note(settings, historical)
    note(settings, live)
    verified(settings, historical, policy={"volatility": "historical"})
    verified(settings, live, policy={"volatility": "live"})
    assert state(settings, historical, NOW + timedelta(days=1000))["status"] == "historical"
    assert state(settings, live)["reason"] == "review_due"
    assert not review_candidates(settings, now=NOW + timedelta(days=1000))


def test_periodic_review_is_bounded_and_retry_is_throttled(settings):
    for i in range(5):
        note(settings, f"concepts/{i}.md")
    # Recently failed source is not continually handed to the agent.
    update(settings, "concepts/0.md", when=NOW,
           verification={"status": "unavailable", "reason": "No access"})
    initialize(settings, now=NOW)
    first = run_turn(settings, now=NOW + timedelta(minutes=5))
    assert not first["reconcile"]["ran"]
    due = run_turn(settings, now=NOW + timedelta(days=1))
    candidates = due["reconcile"]["result"]["freshness_review"]["candidates"]
    assert len(candidates) == 2
    assert "concepts/0.md" not in {item["path"] for item in candidates}


def test_real_checkpoint_updates_review_then_reindexes(settings):
    path = "concepts/topic.md"
    note(settings)
    old = read_page(settings, path, track=False)
    token = "freshness-turn"
    write_json(turn_path(settings, token), {"turn_id": token, "status": "open"})
    result = complete(settings, token, {"updates": [{
        "path": path, "expected_sha256": old["sha256"], "body": old["body"],
        "metadata": {"title": old["metadata"]["title"], "description": old["metadata"]["description"],
                     "freshness": {"volatility": "medium"}},
        "verification": {"status": "confirmed", "evidence": [RESOURCE]},
    }]})
    assert result["changed"] == [path]
    assert search(settings, "Freshness topic")[0]["freshness"]["status"] == "fresh"


def test_local_source_resource_triggers_invalidation(settings):
    source, target = "concepts/source.md", "concepts/topic.md"
    note(settings, source)
    note(settings, target)
    update(settings, target, sources=[{"resource": source}])
    verified(settings, target, evidence=[source])
    assert state(settings, target)["status"] == "fresh"
    update(settings, source, body="# Source changed")
    assert state(settings, target)["reason"] == "dependency_changed"


def test_hook_injects_freshness_state_and_review_protocol(settings, monkeypatch):
    from enhanced_second_brain import hooks
    from enhanced_second_brain.installer import _instruction_block
    note(settings)
    monkeypatch.setattr("enhanced_second_brain.automation._executable", lambda: "/tools/esb")
    result = hooks.run(settings, "generic", {
        "event": "begin", "session_id": "freshness-session",
        "event_id": "freshness-event", "prompt": "Freshness topic",
    })
    assert "[unk]" in result["context"]
    assert "Verify stale/unk claims" in result["context"]
    assert result["tokens"] <= 300
    persistent = _instruction_block(settings.vault, "/tools/esb")
    assert "Before relying on a current factual claim" in persistent
    assert "verification" in persistent


def test_windows_crlf_round_trip_keeps_verification_and_content(settings):
    """Simulate Windows editor and text-mode writes on every CI platform."""
    relative = "concepts/topic.md"
    path = note(settings)
    original = path.read_text(encoding="utf-8")
    path.write_text(original, encoding="utf-8", newline="\r\n")
    before = read_page(settings, relative, track=False)
    assert before["body"] == "# Topic\n\nOriginal claim\n"
    original_updated = before["metadata"]["updated"]
    for when in (NOW, NOW + timedelta(days=8)):
        snapshot = read_page(settings, relative, track=False)
        rendered = _render(settings, {
            "path": relative, "expected_sha256": snapshot["sha256"],
            "metadata": {"title": snapshot["metadata"]["title"],
                         "description": snapshot["metadata"]["description"],
                         "freshness": {"volatility": "high"}},
            "body": snapshot["body"],
            "verification": {"status": "confirmed", "evidence": [RESOURCE]},
        }, when.isoformat())
        path.write_text(rendered["content"], encoding="utf-8", newline="\r\n")
        assert b"\r\r\n" not in path.read_bytes()
        assert state(settings, relative, when + timedelta(days=1))["status"] == "fresh"
        assert read_page(settings, relative, track=False)["body"] == before["body"]
        assert read_page(settings, relative, track=False)["metadata"]["updated"] == original_updated
    assert parse_markdown(path, settings.vault).body == before["body"]
