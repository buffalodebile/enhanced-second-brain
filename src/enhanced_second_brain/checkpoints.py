"""Validated, resumable batches with mid-turn idempotent staging and reversible local snapshots."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock

from .atomic import read_json, write_json, write_text
from .config import Settings
from .errors import SafetyError, ValidationError
from .freshness import apply_review
from .history import record_snapshot
from .index import update_paths
from .okf import audit_page, migrated_metadata
from .pages import (
    Page,
    dump_markdown,
    is_knowledge_path,
    normalize_newlines,
    parse_markdown,
    safe_relative,
)

_SECRET_VALUE_RE = re.compile(
    r"(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|"
    r"AIza[0-9A-Za-z_-]{35}|AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def cache_root(settings: Settings) -> Path:
    root = settings.vault / "_meta" / "cache" / "hooks"
    root.mkdir(parents=True, exist_ok=True)
    return root


def turn_path(settings: Settings, turn_id: str) -> Path:
    return cache_root(settings) / "turns" / (digest(turn_id) + ".json")


def load_turn(settings: Settings, turn_id: str) -> dict[str, Any]:
    result = read_json(turn_path(settings, turn_id))
    if not isinstance(result, dict) or result.get("turn_id") != turn_id:
        raise ValidationError("Unknown capture turn; use the turn id injected by the hook")
    return result


def pending(settings: Settings, turn_id: str, reason: str | None) -> None:
    path = cache_root(settings) / "pending.json"
    with FileLock(str(path) + ".lock", timeout=1):
        entries = read_json(path, {})
        if reason is None:
            entries.pop(turn_id, None)
        else:
            entries[turn_id] = reason
        write_json(path, entries)


def _preserve_conflict(settings: Settings, label: str, payload: dict[str, Any], detail: str) -> str:
    cdir = cache_root(settings) / "conflicts"
    cdir.mkdir(parents=True, exist_ok=True)
    cpath = cdir / f"{digest(label)[:16]}.json"
    write_json(
        cpath,
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "detail": detail,
            "payload": payload,
        },
    )
    return str(cpath)


def _reject_secrets(body: str, metadata: dict[str, Any], relative: str) -> None:
    blob = body + "\n" + json.dumps(metadata, ensure_ascii=False, default=str)
    if _SECRET_VALUE_RE.search(blob):
        raise SafetyError(
            f"Refusing to write secret/credential-like material into knowledge page {relative}"
        )


def _render(settings: Settings, item: dict[str, Any], now: str) -> dict[str, Any]:
    raw_path = item.get("path")
    if not isinstance(raw_path, str):
        raise ValidationError("Each update requires a relative path")
    path, relative = safe_relative(settings.vault, raw_path)
    if Path(raw_path).is_absolute() or not is_knowledge_path(settings.vault, path):
        raise SafetyError("Updates require relative knowledge Markdown paths")
    if "expected_sha256" not in item:
        raise ValidationError("Each update requires expected_sha256 (null for a new page)")
    snapshot = path.read_bytes() if path.exists() else None
    actual = digest(snapshot) if snapshot is not None else None
    if item["expected_sha256"] != actual:
        raise SafetyError(
            f"Concurrent modification: {relative} (expected {item['expected_sha256']}, "
            f"disk {actual}); read and merge the page again"
        )
    old = parse_markdown(path, settings.vault, text=snapshot.decode("utf-8-sig")) if snapshot is not None else None
    proposed = item.get("metadata")
    body = item.get("body")
    if not isinstance(proposed, dict) or not isinstance(body, str):
        raise ValidationError("Each update requires metadata and a complete Markdown body")
    body = normalize_newlines(body)
    for field in ("title", "description"):
        if not isinstance(proposed.get(field), str) or not proposed[field].strip():
            raise ValidationError(f"Update metadata requires a nonempty {field}")
    _reject_secrets(body, proposed, relative)
    seed = old or Page(path, relative, {}, body)
    metadata = migrated_metadata(seed, now=now)
    metadata.update(proposed)
    metadata["summary"] = metadata["description"]
    sources = list(old.metadata.get("sources", [])) if old else []
    supplied = proposed.get("sources", [])
    if not isinstance(supplied, list) or any(
        not isinstance(source, dict) or not source.get("resource") for source in supplied
    ):
        raise ValidationError("sources must be a list of objects with resource")
    for source in supplied:
        if source not in sources:
            sources.append(source)
    metadata["sources"] = sources
    if old:
        metadata["created"] = old.metadata.get("created", metadata["created"])
    if "verification" in item and item["verification"] is None:
        raise ValidationError("verification must be a review object")
    apply_review(
        settings.vault,
        Page(path, relative, metadata, body),
        old,
        proposed,
        item.get("verification"),
        datetime.fromisoformat(now),
    )
    comparable = dict(metadata)
    for field in ("updated", "generated"):
        comparable.pop(field, None)
    previous = dict(old.metadata) if old else None
    if previous is not None:
        for field in ("updated", "generated"):
            previous.pop(field, None)
    unchanged = old is not None and previous == comparable and old.body.rstrip() == body.rstrip()
    if unchanged:
        content = snapshot.decode("utf-8")
    else:
        semantic_unchanged = old is not None and old.body.rstrip() == body.rstrip() and (
            {k: v for k, v in comparable.items() if k != "freshness"}
            == {k: v for k, v in previous.items() if k != "freshness"}
        )
        if semantic_unchanged and "updated" in old.metadata and "generated" in old.metadata:
            metadata["updated"] = old.metadata["updated"]
            metadata["generated"] = old.metadata["generated"]
        else:
            metadata["updated"] = now
            metadata["generated"] = {"by": "process:enhanced-second-brain", "at": now}
        content = dump_markdown(metadata, body)
    errors = audit_page(Page(path, relative, metadata, body), strict=True)
    if errors:
        raise ValidationError(f"{relative}: {'; '.join(errors)}")
    return {
        "path": relative,
        "before": actual,
        "after": digest(content),
        "content": content,
        "changed": not unchanged,
    }


def stage(
    settings: Settings, turn_id: str, op_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Mid-turn idempotent persistence compatible with the final checkpoint and local undo."""
    if not op_id or not isinstance(op_id, str):
        raise ValidationError("Mid-turn stage requires a nonempty op_id")
    if not isinstance(payload, dict) or not isinstance(payload.get("updates"), list):
        raise ValidationError('Stage payload must be an object with an "updates" list')
    updates = payload["updates"]
    if not updates or any(not isinstance(item, dict) for item in updates):
        raise ValidationError("Stage requires at least one update object")

    fingerprint = digest(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    state_path = turn_path(settings, turn_id)
    with FileLock(str(state_path) + ".lock", timeout=2):
        state = load_turn(settings, turn_id)
        if state.get("do_not_remember"):
            raise SafetyError("Turn is marked do_not_remember; refusing to persist memory edits")
        if state.get("status") == "complete":
            raise ValidationError("Cannot stage edits on an already completed capture turn")
        staged = dict(state.get("staged_ops") or {})
        if op_id in staged:
            prev = staged[op_id]
            if prev.get("fingerprint") != fingerprint:
                raise ValidationError(f"op_id {op_id} already used with a different payload")
            return {
                "staged": True,
                "duplicate": True,
                "op_id": op_id,
                "changed": prev.get("changed", []),
                "history_ids": prev.get("history_ids", []),
            }
        with FileLock(str(cache_root(settings) / "writer.lock"), timeout=5):
            now = datetime.now(UTC).isoformat(timespec="seconds")
            try:
                journal = [_render(settings, item, now) for item in updates]
            except SafetyError as exc:
                conflict_path = _preserve_conflict(settings, f"{turn_id}:{op_id}", payload, str(exc))
                raise SafetyError(f"{exc} (pending patch preserved at {conflict_path})") from exc
            paths = [item["path"].casefold() for item in journal]
            if len(paths) != len(set(paths)):
                raise ValidationError("Duplicate page paths in staged batch")
            changed: list[str] = []
            history_ids: list[str] = []
            for item in journal:
                path, _ = safe_relative(settings.vault, item["path"])
                before_bytes = path.read_bytes() if path.exists() else None
                if item["changed"]:
                    after_bytes = item["content"].encode("utf-8")
                    snap = record_snapshot(
                        settings,
                        path=item["path"],
                        before_bytes=before_bytes,
                        after_bytes=after_bytes,
                        turn_id=turn_id,
                        op_id=op_id,
                        reason="stage",
                    )
                    write_text(path, item["content"])
                    changed.append(item["path"])
                    history_ids.append(snap["history_id"])
            if changed:
                update_paths(settings, changed)
            staged[op_id] = {
                "fingerprint": fingerprint,
                "changed": sorted(changed),
                "history_ids": history_ids,
            }
            state["staged_ops"] = staged
            write_json(state_path, state)
            return {
                "staged": True,
                "duplicate": False,
                "op_id": op_id,
                "changed": sorted(changed),
                "history_ids": history_ids,
            }


def complete(settings: Settings, turn_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("updates"), list):
        raise ValidationError('Checkpoint must be an object with an "updates" list')
    updates = payload["updates"]
    if any(not isinstance(item, dict) for item in updates):
        raise ValidationError("Updates must be objects")
    fingerprint = digest(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    state_path = turn_path(settings, turn_id)
    with FileLock(str(state_path) + ".lock", timeout=1):
        state = load_turn(settings, turn_id)
        if state.get("status") == "complete":
            if state.get("checkpoint_hash") != fingerprint:
                raise ValidationError("This turn already has a different completed checkpoint")
            pending(settings, turn_id, None)
            return {"complete": True, "duplicate": True, "changed": state.get("changed", [])}
        staged_changed = sorted(
            {p for op in (state.get("staged_ops") or {}).values() for p in op.get("changed", [])}
        )
        if updates and state.get("do_not_remember"):
            raise SafetyError("Turn is marked do_not_remember; submit an empty checkpoint")
        # Empty receipts don't open SQLite or acquire the knowledge writer lock.
        if not updates:
            if state.get("journal"):
                raise ValidationError("An applying checkpoint must be recovered before an empty receipt")
            state.update(status="complete", checkpoint_hash=fingerprint, changed=staged_changed)
            write_json(state_path, state)
            pending(settings, turn_id, None)
            return {"complete": True, "changed": staged_changed}
        try:
            with FileLock(str(cache_root(settings) / "writer.lock"), timeout=5):
                journal = state.get("journal")
                if journal and state.get("checkpoint_hash") != fingerprint:
                    prior_paths = {item["path"] for item in journal}
                    if not prior_paths.issubset({item.get("path") for item in updates}):
                        raise ValidationError("A revised applying checkpoint must include every prior page")
                    state["repair_paths"] = sorted(prior_paths)
                    journal = None
                if journal is None:
                    now = datetime.now(UTC).isoformat(timespec="seconds")
                    try:
                        journal = [_render(settings, item, now) for item in updates]
                    except SafetyError as exc:
                        conflict_path = _preserve_conflict(settings, f"{turn_id}:complete", payload, str(exc))
                        raise SafetyError(f"{exc} (pending patch preserved at {conflict_path})") from exc
                    paths = [item["path"].casefold() for item in journal]
                    if len(paths) != len(set(paths)):
                        raise ValidationError("Duplicate page paths in checkpoint")
                    state.update(journal=journal, checkpoint_hash=fingerprint, status="applying")
                    write_json(state_path, state)
                for item in journal:
                    path, _ = safe_relative(settings.vault, item["path"])
                    actual = digest(path.read_bytes()) if path.exists() else None
                    if actual not in (item["before"], item["after"]):
                        conflict_path = _preserve_conflict(settings, f"{turn_id}:preflight", payload, f"Concurrent modification: {item['path']}")
                        raise SafetyError(
                            f"Concurrent modification: {item['path']}; read and merge again "
                            f"(pending patch preserved at {conflict_path})"
                        )
                changed = sorted(
                    set(state.get("repair_paths", []))
                    | set(staged_changed)
                    | {item["path"] for item in journal if item["changed"]}
                )
                history_ids: list[str] = []
                for item in journal:
                    path, _ = safe_relative(settings.vault, item["path"])
                    if item["changed"] and (not path.exists() or digest(path.read_bytes()) != item["after"]):
                        before_bytes = path.read_bytes() if path.exists() else None
                        snap = record_snapshot(
                            settings,
                            path=item["path"],
                            before_bytes=before_bytes,
                            after_bytes=item["content"].encode("utf-8"),
                            turn_id=turn_id,
                            reason="checkpoint",
                        )
                        history_ids.append(snap["history_id"])
                        write_text(path, item["content"])
                touched_now = sorted(
                    set(state.get("repair_paths", []))
                    | {item["path"] for item in journal if item["changed"]}
                )
                if touched_now:
                    update_paths(settings, touched_now)
                state.update(status="complete", changed=changed, history_ids=history_ids)
                state.pop("journal", None)
                state.pop("repair_paths", None)
                write_json(state_path, state)
                pending(settings, turn_id, None)
                return {"complete": True, "changed": changed, "history_ids": history_ids}
        except Exception:
            pending(settings, turn_id, "Checkpoint failed; reread affected pages and retry")
            raise
