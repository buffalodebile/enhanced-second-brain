# Automatic durable-knowledge capture

The portable application ships a native Go hot-path binary (`enhanced-second-brain`) paired with a
companion Python worker (`esb-py`). It adds no model API, scheduled task, background worker, or
daemon. The current agent selects useful knowledge, reads relevant sections, and supplies merged
content. The hook stays fast and compact while verifying that capture was considered before the
turn ends. Conversations are never copied blindly.

## Native installation

`install` detects existing Codex and Claude Code applications/configuration directories and
adds `UserPromptSubmit`, `Stop` and `SessionEnd` handlers pointing at the fast native entrypoint.
It preserves unrelated settings, existing hooks and integrations belonging to another vault.

```text
esb --vault <vault> hooks install --provider auto
esb --vault <vault> hooks status
esb --vault <vault> hooks uninstall --provider auto
esb --vault <vault> install --no-hooks
```

**Review new or changed Codex hooks through `/hooks`.** Installation never changes trust
records or bypasses native review. `doctor` and `hooks status` distinguish detection,
configuration and activation still requiring native review/runtime verification.

## Everyday budget & relevance gating

- **Cheap local relevance gating:** Clearly casual or phatic turns (`"thanks"`, `"merci"`, `"ok"`,
  `"parfait"`, etc.) skip retrieval completely while preserving the capture turn token, any
  pending warnings, and `do not remember` flags. Uncertain queries always remain searchable.
- **Strict ≤ 300 token automatic injection:** On searchable turns, the hook reserves protocol
  header space first (`ESB capture turn: <id>.`, compact `Pending:N` count, and essential freshness
  flags) and packs **0 to 3 distinct verified passages** strictly within 300 tokens total
  (measured with `tiktoken cl100k_base` when available and enforced via a conservative multilingual
  upper bound in both Go and Python). Detailed protocol instructions live once in persistent agent
  instructions (`AGENTS.md` / `CLAUDE.md`) rather than repeating on every turn.
- **Session deduplication & 1,200-token turn default:** Shown `(section_id, content_hash)` pairs
  are tracked per session so unchanged passages are not reprinted; modified passages are
  automatically re-allowed, and `--reset-session` (or a compaction signal) resets session state.
  Follow-up reads (`search`, `page read --section`, `timeline`) default to 1,200 memory tokens per
  ordinary turn with paged continuation cursors (`truncated: true, next_cursor: N`).
- **Bounded lock waits & graceful degradation:** If the index is locked or unavailable, the hook
  returns a compact availability warning (`Index unavailable; proceed without memory.`) and allows
  the conversation to continue.

## Capture lifecycle, mid-turn staging & local rollback

```text
esb --vault <vault> search "<query>" [--project P] [--mode current|historical|exact|deep] [--cursor N]
esb --vault <vault> page read <path> [--section <anchor>] [--links]
esb --vault <vault> checkpoint stage --turn-id <id> --op-id <key> --input <tmp.json>
esb --vault <vault> checkpoint complete --turn-id <id> --input <tmp.json>
esb --vault <vault> checkpoint status --turn-id <id>
esb --vault <vault> history list [--path <path>]
esb --vault <vault> undo [--id <history_id>]
```

- **Mid-turn idempotent persistence (`checkpoint stage`):** Agents can persist corrections or
  decisions mid-turn as soon as they occur. Each staged operation takes a stable `--op-id`
  (idempotent on retries), validates OKF strict + `expected_sha256` + secret guards, records a
  reversible local snapshot under `_meta/cache/history/`, writes atomically, and updates SQLite
  immediately so subsequent searches in the same turn find the edit.
- **Concurrent-edit safety:** On an `expected_sha256` mismatch, the rejected proposal is preserved
  under `_meta/cache/hooks/conflicts/` and the error reports the disk hash so the agent can
  re-read and merge without losing edits.
- **Local rollback (`undo` / `rollback`):** Every knowledge write records pre/post bytes in
  `_meta/cache/history/` (excluded from Git, retrieval, and portable ZIP exports). `undo` restores
  exact prior bytes (or removes a newly created page), updates SQLite immediately, and verifies the
  restored SHA-256.
- **End-of-turn receipt (`checkpoint complete`):** Required even for trivial turns or `"do not
  remember"` turns (`{"updates": []}`). Empty receipts never open SQLite or acquire the writer lock.
  `Stop` reads only small turn-state files, requests at most one continuation reminder, and never
  scans the vault or launches a model.

## Generic contract for other applications

Call `hook run --provider generic` with JSON on stdin:

```json
{"event":"begin","session_id":"stable-session","event_id":"stable-user-event","prompt":"The user request"}
```

The result contains `action: "allow"`, `turn_id`, and compact `context` (≤ 300 tokens). Replaying
the same `(session_id, event_id)` returns the same token without repeating lookup or maintenance.

```json
{"event":"end","session_id":"stable-session","turn_id":"returned-token","stop_hook_active":false}
```

An end returns `action: "allow"` (with optional `warning`) or `action: "continue"` (with `reason`).
`session_end` preserves incomplete turns without running semantic work after closure.
