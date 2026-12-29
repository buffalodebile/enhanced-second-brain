"""Recoverable local edit history and tested undo/rollback under _meta/cache/history/."""

from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock

from .atomic import read_json, write_json, write_text
from .config import Settings
from .errors import SafetyError, ValidationError
from .pages import is_knowledge_path, safe_relative

MAX_HISTORY_ENTRIES = 500


def _digest(data: bytes | None) -> str | None:
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def history_root(settings: Settings) -> Path:
    root = settings.vault / "_meta" / "cache" / "history"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _index_path(settings: Settings) -> Path:
    return history_root(settings) / "index.json"


def record_snapshot(
    settings: Settings,
    *,
    path: str,
    before_bytes: bytes | None,
    after_bytes: bytes | None,
    turn_id: str | None = None,
    op_id: str | None = None,
    reason: str = "edit",
) -> dict[str, Any]:
    """Persist an atomic reversible snapshot before/after a knowledge write."""
    root = history_root(settings)
    history_id = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:10]}"
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    record = {
        "history_id": history_id,
        "at": stamp,
        "path": path,
        "turn_id": turn_id,
        "op_id": op_id,
        "reason": reason,
        "before_sha256": _digest(before_bytes),
        "after_sha256": _digest(after_bytes),
        "before_b64": base64.b64encode(before_bytes).decode("ascii") if before_bytes is not None else None,
        "after_b64": base64.b64encode(after_bytes).decode("ascii") if after_bytes is not None else None,
    }
    write_json(root / f"{history_id}.json", record)
    idx_path = _index_path(settings)
    with FileLock(str(idx_path) + ".lock", timeout=2):
        entries = read_json(idx_path, [])
        if not isinstance(entries, list):
            entries = []
        entries.append(
            {
                "history_id": history_id,
                "at": stamp,
                "path": path,
                "turn_id": turn_id,
                "op_id": op_id,
                "reason": reason,
                "before_sha256": record["before_sha256"],
                "after_sha256": record["after_sha256"],
                "reverted": False,
            }
        )
        if len(entries) > MAX_HISTORY_ENTRIES:
            trimmed = entries[:-MAX_HISTORY_ENTRIES]
            entries = entries[-MAX_HISTORY_ENTRIES:]
            for old in trimmed:
                old_id = old.get("history_id")
                if old_id:
                    (root / f"{old_id}.json").unlink(missing_ok=True)
        write_json(idx_path, entries)
    return {
        "history_id": history_id,
        "at": stamp,
        "path": path,
        "before_sha256": record["before_sha256"],
        "after_sha256": record["after_sha256"],
    }


def list_history(
    settings: Settings, *, path: str | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    entries = read_json(_index_path(settings), [])
    if not isinstance(entries, list):
        return []
    if path:
        entries = [item for item in entries if item.get("path") == path]
    return list(reversed(entries))[: max(1, limit)]


def rollback(
    settings: Settings, history_id: str | None = None, *, force: bool = False
) -> dict[str, Any]:
    """Atomically restore the prior file bytes for a recorded snapshot and reindex."""
    from .checkpoints import cache_root
    from .index import remove_paths, update_paths

    idx_path = _index_path(settings)
    with FileLock(str(cache_root(settings) / "writer.lock"), timeout=5):
        entries = read_json(idx_path, [])
        if not isinstance(entries, list) or not entries:
            raise ValidationError("No local edit history available to roll back")
        target_entry = None
        if history_id is None:
            for item in reversed(entries):
                if not item.get("reverted") and item.get("reason") != "rollback":
                    target_entry = item
                    break
        else:
            for item in entries:
                if item.get("history_id") == history_id:
                    target_entry = item
                    break
        if target_entry is None:
            raise ValidationError(f"Unknown or already reverted history entry: {history_id}")
        hid = target_entry["history_id"]
        record_path = history_root(settings) / f"{hid}.json"
        record = read_json(record_path)
        if not isinstance(record, dict):
            raise ValidationError(f"History snapshot file missing: {hid}")
        relative = str(record["path"])
        file_path, normalized = safe_relative(settings.vault, relative)
        if not is_knowledge_path(settings.vault, file_path):
            raise SafetyError(f"Refusing to roll back non-knowledge path: {relative}")
        current_bytes = file_path.read_bytes() if file_path.exists() else None
        current_sha = _digest(current_bytes)
        expected_after = record.get("after_sha256")
        if not force and current_sha != expected_after:
            raise SafetyError(
                f"Cannot roll back {normalized}: file was modified since {hid} "
                f"(expected {expected_after}, found {current_sha}); pass --force to override"
            )
        before_b64 = record.get("before_b64")
        before_bytes = base64.b64decode(before_b64) if before_b64 is not None else None
        if before_bytes is None:
            file_path.unlink(missing_ok=True)
            remove_paths(settings, [normalized])
            action = "deleted_created_file"
        else:
            write_text(file_path, before_bytes.decode("utf-8"))
            update_paths(settings, [normalized])
            action = "restored_prior_content"
        target_entry["reverted"] = True
        with FileLock(str(idx_path) + ".lock", timeout=2):
            write_json(idx_path, entries)
        reverse = record_snapshot(
            settings,
            path=normalized,
            before_bytes=current_bytes,
            after_bytes=before_bytes,
            reason="rollback",
        )
        restored_sha = _digest(file_path.read_bytes()) if file_path.exists() else None
        if restored_sha != record.get("before_sha256"):
            raise SafetyError(f"Rollback verification failed for {normalized}")
        return {
            "rolled_back": hid,
            "path": normalized,
            "action": action,
            "restored_sha256": restored_sha,
            "rollback_history_id": reverse["history_id"],
        }
