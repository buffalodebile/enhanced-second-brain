from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .config import Settings
from .context import prepare as prepare_context
from .freshness import Assessor
from .gating import (
    budget_tokens,
    load_session_memory,
    reset_session_memory,
    save_session_memory,
)
from .index import (
    connect,
    query,
    results_as_dict,
    search_composite,
    status,
    update_paths,
)
from .pages import is_knowledge_path, parse_markdown, safe_relative, split_sections
from .usage import record


def read_page(
    settings: Settings,
    raw_path: str,
    *,
    track: bool = True,
    section: str | None = None,
    lines: str | None = None,
    include_links: bool = False,
) -> dict[str, Any]:
    path, relative = safe_relative(settings.vault, raw_path, must_exist=True)
    if not is_knowledge_path(settings.vault, path):
        raise ValueError("Page must be a knowledge Markdown file")
    snapshot = path.read_bytes()
    page = parse_markdown(path, settings.vault, text=snapshot.decode("utf-8-sig"))
    if track:
        record(settings, "opened", relative)
    from .checkpoints import digest

    result: dict[str, Any] = {
        "path": relative,
        "sha256": digest(snapshot),
        "freshness": Assessor(settings.vault).assess(page),
    }
    if section:
        secs = split_sections(page)
        target = section.lstrip("#").casefold()
        matched = next(
            (
                s
                for s in secs
                if s.section_id.split("#", 1)[-1].casefold() == target
                or s.heading.casefold() == target
                or target in s.heading_path.casefold()
            ),
            None,
        )
        if matched is None:
            raise ValueError(f"Section {section!r} not found in {relative}")
        result.update(
            locator=matched.locator,
            heading_path=matched.heading_path,
            line_start=matched.line_start,
            line_end=matched.line_end,
            section_sha256=matched.content_hash,
            body=matched.body,
            effective_date=matched.effective_date,
        )
    elif lines:
        parts = lines.split(":", 1)
        start = max(1, int(parts[0]))
        end = int(parts[1]) if len(parts) > 1 and parts[1] else start + 60
        body_lines = page.body.splitlines()
        sliced = body_lines[start - 1 : end]
        result.update(
            line_start=start,
            line_end=min(len(body_lines), end),
            total_lines=len(body_lines),
            body="\n".join(sliced),
            truncated=end < len(body_lines),
        )
    else:
        result.update(metadata=page.metadata, body=page.body)

    if include_links:
        conn = connect(settings.vault)
        try:
            lrows = conn.execute(
                "SELECT dst_path, rel_type FROM links WHERE src_path = ? LIMIT 10",
                (relative,),
            ).fetchall()
            result["links"] = [
                {"target": str(r["dst_path"]), "type": str(r["rel_type"])} for r in lrows
            ]
        finally:
            conn.close()
    return result


def upsert_page(
    settings: Settings,
    raw_path: str,
    *,
    title: str,
    description: str,
    body: str,
    tags: list[str] | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    from filelock import FileLock

    from .atomic import write_text
    from .checkpoints import _render, cache_root, digest
    from .history import record_snapshot

    path, relative = safe_relative(settings.vault, raw_path)
    if not is_knowledge_path(settings.vault, path):
        raise ValueError("Page must be a knowledge Markdown file")
    with FileLock(str(cache_root(settings) / "writer.lock"), timeout=5):
        exists = path.exists()
        before_bytes = path.read_bytes() if exists else None
        metadata: dict[str, Any] = {"title": title, "description": description}
        if tags is not None:
            metadata["tags"] = tags
        if source:
            metadata["sources"] = [{"resource": source}]
        item = _render(
            settings,
            {
                "path": relative,
                "expected_sha256": digest(before_bytes) if before_bytes is not None else None,
                "metadata": metadata,
                "body": body,
            },
            datetime.now(UTC).isoformat(timespec="seconds"),
        )
        history_id = None
        if item["changed"]:
            snap = record_snapshot(
                settings,
                path=relative,
                before_bytes=before_bytes,
                after_bytes=item["content"].encode("utf-8"),
                reason="upsert",
            )
            history_id = snap["history_id"]
            write_text(path, item["content"])
            update_paths(settings, [relative])
        return {
            "path": relative,
            "created": not exists,
            "changed": item["changed"],
            "history_id": history_id,
        }


def search(
    settings: Settings, text: str, *, limit: int | None = None
) -> list[dict[str, Any]]:
    return results_as_dict(query(settings, text, limit=limit, track=True))


def search_compact(
    settings: Settings,
    text: str,
    *,
    limit: int = 5,
    project: str | None = None,
    doc_type: str | None = None,
    mode: str | None = None,
    cursor: int = 0,
    budget: int | None = None,
    session_id: str | None = None,
    reset_session: bool = False,
    use_semantic: bool | None = None,
) -> dict[str, Any]:
    """Token-budgeted, session-deduplicated, paged compact search for active-model follow-up."""
    sm = None
    seen: dict[str, str] | None = None
    if session_id:
        if reset_session:
            reset_session_memory(settings, session_id)
        sm = load_session_memory(
            settings, session_id, turn_token_cap=budget or settings.retrieval.turn_token_cap
        )
        seen = sm.seen_passages

    resp = search_composite(
        settings,
        text,
        limit=limit,
        project=project,
        doc_type=doc_type,
        mode=mode,
        cursor=cursor,
        max_per_page=2 if mode == "deep" else 1,
        include_1hop=True,
        seen_passages=seen,
        use_semantic=use_semantic,
        assess_freshness=True,
        track=True,
    )

    cap = budget if budget is not None else settings.retrieval.turn_token_cap
    if mode != "deep" and cap > 0:
        already = sm.turn_tokens_used if sm else 0
        remaining = max(0, cap - already)
        used = 30
        kept: list[dict[str, Any]] = []
        for item in resp["results"]:
            cost = budget_tokens(
                f"{item['locator']} {item['title']} {item['snippet']}"
            )
            if used + cost > remaining and kept:
                resp["truncated"] = True
                resp["next_cursor"] = cursor + len(kept)
                break
            used += cost
            kept.append(item)
        resp["results"] = kept
        resp["tokens_used"] = used
        resp["turn_token_budget"] = cap
        if sm:
            for item in kept:
                sm.seen_passages[item["section_id"]] = item["content_hash"]
            sm.turn_tokens_used = already + used
            save_session_memory(settings, sm)
    return resp


def cite(settings: Settings, path: str) -> dict[str, Any]:
    return record(settings, "cited", path)


def system_status(settings: Settings) -> dict[str, Any]:
    return {"vault": str(settings.vault), "index": status(settings)}


def agent_context(
    settings: Settings, text: str, *, limit: int | None = None
) -> dict[str, Any]:
    return prepare_context(settings, text, limit=limit)
