"""Provider adapters around one end-of-turn capture state machine.

Enforces cheap local relevance gating, strict <= 300 token automatic injection
budget, session-level deduplication, bounded lock waits, and graceful degradation.
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

from filelock import FileLock

from .atomic import read_json, write_json
from .checkpoints import cache_root, digest, load_turn, pending, turn_path
from .config import Settings
from .context import prepare
from .errors import ValidationError
from .gating import (
    budget_tokens,
    classify_prompt,
    load_session_memory,
    save_session_memory,
    truncate_to_tokens,
)
from .lexicon import fold

EVENTS = {"UserPromptSubmit": "begin", "Stop": "end", "SessionEnd": "session_end"}


def _session_path(settings: Settings, provider: str, session_id: str) -> Path:
    return cache_root(settings) / "sessions" / (digest(provider + ":" + session_id) + ".json")


def _short_freshness(status: str | None) -> str:
    s = (status or "unknown").lower()
    return {
        "fresh": "fresh",
        "historical": "hist",
        "stale": "stale",
        "conflict": "conflict",
        "unavailable": "unavail",
    }.get(s, "unk")


def format_compact_context(
    settings: Settings,
    turn_id: str,
    outstanding: dict[str, Any],
    passages: list[dict[str, Any]],
    maintenance: dict[str, Any] | None = None,
    *,
    do_not_remember: bool = False,
    unavailable: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Pack protocol header + 0..3 passages strictly within auto_token_cap (default 300 tokens)."""
    cap = settings.retrieval.auto_token_cap
    header_parts = [f"ESB capture turn: {turn_id}."]
    if do_not_remember:
        header_parts.append("User requested no memory capture (submit empty checkpoint).")
    if outstanding:
        keys = sorted(outstanding.keys())
        latest = keys[-1]
        if len(keys) == 1:
            header_parts.append(f"Pending:1 ({latest}).")
        else:
            header_parts.append(f"Pending:{len(keys)} (latest {latest}).")

    if maintenance:
        arch = maintenance.get("archive_review") or {}
        if arch.get("due") and arch.get("candidates"):
            header_parts.append(f"ArchiveReview:{len(arch['candidates'])} due.")
        rec = maintenance.get("reconcile") or {}
        fresh_cands = (
            (rec.get("result") or {}).get("freshness_review", {}).get("candidates") or []
        )
        if fresh_cands:
            paths = ",".join(str(c["path"]) for c in fresh_cands[:2])
            header_parts.append(f"FreshReview:{paths}.")

    if unavailable:
        header_parts.append("Index unavailable; proceed without memory.")
        return " ".join(header_parts), []

    needs_verify = any(
        _short_freshness(
            (p.get("freshness") or {}).get("status") or p.get("freshness_status")
        )
        in ("unk", "stale", "conflict", "unavail")
        for p in passages
    )
    if needs_verify and passages:
        header_parts.append("Verify stale/unk claims before asserting.")

    header = " ".join(header_parts)
    used = budget_tokens(header)
    if not passages or used >= cap - 12:
        return header, []

    lines = [header]
    included: list[dict[str, Any]] = []
    selected = passages[:3]

    for idx, p in enumerate(selected):
        remaining = cap - used - 2
        if remaining < 18:
            break
        f_status = _short_freshness(
            (p.get("freshness") or {}).get("status") or p.get("freshness_status")
        )
        locator = p.get("locator") or p.get("path") or ""
        l_start = p.get("line_start")
        l_end = p.get("line_end")
        line_tag = f" (L{l_start}-{l_end})" if l_start and l_end else ""
        linked_tag = ",linked" if p.get("expanded_via") else ""
        title = str(p.get("title") or "")
        prefix = f"[{idx + 1}] {locator}{line_tag} [{f_status}{linked_tag}] {title}: "
        prefix_tokens = budget_tokens(prefix)
        if prefix_tokens >= remaining - 4:
            prefix = f"[{idx + 1}] {p.get('path', '')} [{f_status}]: "
            prefix_tokens = budget_tokens(prefix)
            if prefix_tokens >= remaining - 4:
                break
        snip_budget = remaining - prefix_tokens
        slots_left = len(selected) - idx
        if slots_left > 1:
            fair = (remaining // slots_left) - prefix_tokens
            if 18 < fair < snip_budget:
                snip_budget = fair
        raw_snip = str(p.get("snippet") or p.get("description") or "")
        snip = truncate_to_tokens(raw_snip, snip_budget)
        line = prefix + snip
        trial_text = "\n".join([*lines, line])
        if budget_tokens(trial_text) > cap:
            snip = truncate_to_tokens(raw_snip, max(4, snip_budget - 6))
            line = prefix + snip
            trial_text = "\n".join([*lines, line])
            if budget_tokens(trial_text) > cap:
                break
        lines.append(line)
        used = budget_tokens(trial_text)
        included.append(p)

    return "\n".join(lines), included


def _native(provider: str, event: str, result: dict[str, Any]) -> dict[str, Any]:
    if provider == "generic":
        return result
    output: dict[str, Any] = {}
    if result.get("warning"):
        output["systemMessage"] = result["warning"]
    if event == "begin":
        output["hookSpecificOutput"] = {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": result["context"],
        }
    if result.get("action") == "continue":
        output.update(decision="block", reason=result["reason"])
    return output


def run(settings: Settings, provider: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Never decide semantics, read transcripts, or launch a model at Stop."""
    if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str) or not payload["session_id"]:
        raise ValidationError("Hook event requires a nonempty session_id")
    event = payload.get("event") if provider == "generic" else EVENTS.get(payload.get("hook_event_name"))
    if event not in ("begin", "end", "session_end"):
        raise ValidationError("Unsupported hook event")
    session_path = _session_path(settings, provider, payload["session_id"])
    session_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(session_path) + ".lock", timeout=1):
        session = read_json(session_path, {})
        current = session.get("current")
        session_key = digest(provider + ":" + payload["session_id"])
        if event == "begin":
            prompt = payload.get("prompt", "")
            if not isinstance(prompt, str):
                raise ValidationError("prompt must be text")
            technical = current and prompt.startswith(f"ESB capture continuation {current}:")
            event_id = payload.get("event_id") or payload.get("turn_id")
            if provider == "generic" and not event_id:
                raise ValidationError("Generic begin requires event_id or turn_id")
            if not event_id:
                transcript = payload.get("transcript_path")
                position = ""
                if isinstance(transcript, str):
                    try:
                        stat = Path(transcript).expanduser().stat()
                        position = f"{stat.st_size}:{stat.st_mtime_ns}"
                    except OSError:
                        pass
                event_id = digest(prompt + ":" + position) if position else uuid.uuid4().hex
            event_key = digest(str(event_id))
            event_path = cache_root(settings) / "events" / (digest(session_key + event_key) + ".json")
            seen = read_json(event_path)
            decision = classify_prompt(prompt)
            prepared: dict[str, Any] | None = None
            unavailable = False

            if technical or seen:
                token = current if technical else seen["turn_id"]
            else:
                if current and load_turn(settings, current).get("status") != "complete":
                    pending(settings, current, "Interrupted or unfinished capture")
                token = uuid.uuid4().hex
                write_json(
                    turn_path(settings, token),
                    {
                        "turn_id": token,
                        "status": "open",
                        "reminded": False,
                        "session_key": session_key,
                        "do_not_remember": decision["do_not_remember"],
                    },
                )
                session.update(current=token, event_key=event_key)
                write_json(session_path, session)
                write_json(event_path, {"turn_id": token})
                if decision["retrieve"]:
                    sm = load_session_memory(
                        settings,
                        payload["session_id"],
                        turn_id=token,
                        reset=bool(payload.get("compacted", False)),
                        turn_token_cap=settings.retrieval.turn_token_cap,
                    )
                    try:
                        try:
                            prepared = prepare(
                                settings,
                                prompt,
                                limit=3,
                                seen_passages=sm.seen_passages,
                            )
                        except TypeError:
                            prepared = prepare(settings, prompt)
                    except Exception:
                        unavailable = True
                else:
                    prepared = {"context": [], "maintenance": {}}

            outstanding = read_json(cache_root(settings) / "pending.json", {})
            passages = list((prepared or {}).get("context") or [])
            maintenance = (prepared or {}).get("maintenance") or {}
            text, included = format_compact_context(
                settings,
                token,
                outstanding,
                passages,
                maintenance,
                do_not_remember=decision["do_not_remember"],
                unavailable=unavailable,
            )
            if included:
                sm = load_session_memory(
                    settings,
                    payload["session_id"],
                    turn_id=token,
                    turn_token_cap=settings.retrieval.turn_token_cap,
                )
                for p in included:
                    sid = p.get("section_id") or p.get("path")
                    chash = p.get("content_hash") or ""
                    if sid:
                        sm.seen_passages[str(sid)] = str(chash)
                qhash = hashlib.sha256(fold(prompt).encode("utf-8")).hexdigest()
                if qhash not in sm.seen_queries:
                    sm.seen_queries.append(qhash)
                sm.turn_tokens_used = budget_tokens(text)
                save_session_memory(settings, sm)

            return _native(
                provider,
                event,
                {
                    "action": "allow",
                    "turn_id": token,
                    "context": text,
                    "gated": not decision["retrieve"],
                    "tokens": budget_tokens(text),
                },
            )

        if provider == "generic" and payload.get("turn_id"):
            current = payload["turn_id"]
        elif provider == "codex" and payload.get("turn_id"):
            event_path = cache_root(settings) / "events" / (digest(session_key + digest(str(payload["turn_id"]))) + ".json")
            seen = read_json(event_path)
            if seen:
                current = seen["turn_id"]
        if not current:
            return _native(provider, event, {"action": "allow"})
        path = turn_path(settings, current)
        with FileLock(str(path) + ".lock", timeout=1):
            state = load_turn(settings, current)
            if state.get("session_key") != session_key:
                raise ValidationError("Capture turn does not belong to this session")
            if state.get("status") == "complete":
                return _native(provider, event, {"action": "allow", "turn_id": current})
            if event == "end" and not state.get("reminded") and not payload.get("stop_hook_active", False):
                state["reminded"] = True
                write_json(path, state)
                reason = (
                    f"ESB capture continuation {current}: submit checkpoint complete "
                    "(empty updates valid). This is the only reminder; avoid redoing the user task."
                )
                return _native(provider, event, {"action": "continue", "turn_id": current, "reason": reason})
            pending(settings, current, "Capture incomplete after reminder or session closure")
            return _native(
                provider,
                event,
                {
                    "action": "allow",
                    "turn_id": current,
                    "warning": "Enhanced Second Brain: capture remains unfinished; it will be reported at the next prompt.",
                },
            )
