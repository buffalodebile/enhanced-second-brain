from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .config import Settings
from .freshness import Assessor
from .lexicon import analyze_query, fold
from .pages import (
    EXCLUDED_FILES,
    Page,
    extract_effective_date,
    iter_dir_entries,
    iter_page_entries,
    iter_page_paths,  # noqa: F401 - re-exported for hook tests
    parse_markdown,
    resolve_link,
    split_sections,
    typed_page_links,
)
from .usage import record_many

INDEX_CONTENT_VERSION = "3"
SYNC_TIME_BUDGET_S = 0.008  # 8 ms bounded sync budget on hot paths


@dataclass
class SearchResult:
    path: str
    title: str
    description: str
    score: float
    snippet: str
    freshness: dict[str, Any] | None = None
    section_id: str | None = None
    locator: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    heading_path: str | None = None
    content_hash: str | None = None
    project: str | None = None
    status: str | None = None
    effective_date: str | None = None
    expanded_via: str | None = None


def database_path(vault: Path) -> Path:
    return vault / "_meta" / "cache" / "esb-fts.sqlite3"


def connect(vault: Path, *, timeout: float = 2.0) -> sqlite3.Connection:
    path = database_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=timeout)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    connection.execute("PRAGMA secure_delete=ON")
    _ensure_schema(connection)
    return connection


def _ensure_schema(connection: sqlite3.Connection) -> None:
    # Check if documents table has legacy schema (missing structured v3 columns)
    cols = {
        row[1]
        for row in connection.execute("PRAGMA table_info(documents)").fetchall()
    }
    if cols and "project" not in cols:
        connection.executescript(
            """
            DROP TABLE IF EXISTS documents;
            DROP TABLE IF EXISTS sections;
            DROP TABLE IF EXISTS pages;
            DROP TABLE IF EXISTS sections_fts;
            DROP TABLE IF EXISTS links;
            DROP TABLE IF EXISTS dir_state;
            DROP TABLE IF EXISTS timeline_events;
            DELETE FROM index_metadata WHERE key = 'content_version';
            """
        )
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS index_metadata (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS documents (
          path TEXT PRIMARY KEY,
          content_hash TEXT NOT NULL,
          mtime_ns INTEGER NOT NULL,
          size INTEGER NOT NULL,
          title TEXT NOT NULL DEFAULT '',
          description TEXT NOT NULL DEFAULT '',
          project TEXT NOT NULL DEFAULT '',
          category TEXT NOT NULL DEFAULT '',
          doc_type TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT '',
          lifecycle TEXT NOT NULL DEFAULT '',
          tier TEXT NOT NULL DEFAULT 'supporting',
          aliases TEXT NOT NULL DEFAULT '',
          tags TEXT NOT NULL DEFAULT '',
          effective_date TEXT NOT NULL DEFAULT '',
          updated_at TEXT NOT NULL DEFAULT '',
          freshness_status TEXT NOT NULL DEFAULT 'unknown',
          freshness_volatility TEXT NOT NULL DEFAULT 'unknown',
          sources_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_documents_project ON documents(project);
        CREATE INDEX IF NOT EXISTS idx_documents_type ON documents(doc_type);
        CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
        CREATE INDEX IF NOT EXISTS idx_documents_date ON documents(effective_date);
        CREATE INDEX IF NOT EXISTS idx_documents_category ON documents(category);

        CREATE TABLE IF NOT EXISTS sections (
          section_id TEXT PRIMARY KEY,
          path TEXT NOT NULL,
          section_index INTEGER NOT NULL,
          heading TEXT NOT NULL,
          heading_path TEXT NOT NULL,
          locator TEXT NOT NULL,
          line_start INTEGER NOT NULL,
          line_end INTEGER NOT NULL,
          content_hash TEXT NOT NULL,
          body TEXT NOT NULL,
          effective_date TEXT NOT NULL DEFAULT '',
          is_historical INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_sections_path ON sections(path);
        CREATE INDEX IF NOT EXISTS idx_sections_date ON sections(effective_date);

        CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5(
          path UNINDEXED,
          title,
          tags,
          description,
          headings,
          body,
          tokenize='unicode61 remove_diacritics 2'
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
          section_id UNINDEXED,
          path UNINDEXED,
          project,
          doc_type,
          aliases,
          heading_path,
          body,
          tokenize='unicode61 remove_diacritics 2'
        );
        CREATE TABLE IF NOT EXISTS links (
          src_path TEXT NOT NULL,
          dst_path TEXT NOT NULL,
          rel_type TEXT NOT NULL,
          PRIMARY KEY (src_path, dst_path, rel_type)
        );
        CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_path);
        CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst_path);

        CREATE TABLE IF NOT EXISTS dir_state (
          dir_path TEXT PRIMARY KEY,
          mtime_ns INTEGER NOT NULL,
          checked_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS timeline_events (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT,
          event_date TEXT NOT NULL,
          path TEXT NOT NULL,
          section_id TEXT NOT NULL,
          project TEXT NOT NULL DEFAULT '',
          summary TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_timeline_date ON timeline_events(event_date);
        CREATE INDEX IF NOT EXISTS idx_timeline_project_date ON timeline_events(project, event_date);
        """
    )


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash(path: Path) -> str:
    return _hash_bytes(path.read_bytes())


def _project_for(relative: str, metadata: dict[str, Any]) -> str:
    explicit = metadata.get("project")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if relative.startswith("projects/"):
        parts = relative.split("/")
        if len(parts) >= 2:
            return parts[1]
    return ""


def _quick_freshness_summary(page: Page) -> tuple[str, str]:
    policy = page.metadata.get("freshness")
    if not isinstance(policy, dict) or not policy:
        return "unknown", "unknown"
    vol = str(policy.get("volatility") or "unknown")
    vs = str(policy.get("verification_status") or "")
    if vs in ("conflict", "unavailable"):
        return vs, vol
    if vs == "confirmed" and policy.get("last_verified") and policy.get("evidence"):
        return ("historical" if vol == "historical" else "fresh"), vol
    return "unknown", vol


def _delete_doc(connection: sqlite3.Connection, relative: str) -> None:
    connection.execute("DELETE FROM documents WHERE path = ?", (relative,))
    connection.execute("DELETE FROM sections WHERE path = ?", (relative,))
    connection.execute("DELETE FROM pages WHERE path = ?", (relative,))
    connection.execute("DELETE FROM sections_fts WHERE path = ?", (relative,))
    connection.execute("DELETE FROM links WHERE src_path = ?", (relative,))
    connection.execute("DELETE FROM timeline_events WHERE path = ?", (relative,))


def _index_page(
    connection: sqlite3.Connection,
    vault: Path,
    relative: str,
    path: Path,
    *,
    stat_res: os.stat_result | None = None,
    known_lookup: dict[str, str] | None = None,
    existed: bool = True,
) -> tuple[Page, list[tuple[str, str]]]:
    raw_bytes = path.read_bytes()
    digest = _hash_bytes(raw_bytes)
    st = stat_res or path.stat()
    page = parse_markdown(
        path, vault, text=raw_bytes.decode("utf-8-sig"), relative_path=relative
    )
    meta = page.metadata
    title = str(meta.get("title") or path.stem)
    desc = str(meta.get("description") or meta.get("summary") or "")
    tags_list = meta.get("tags") or []
    tags = " ".join(str(t) for t in tags_list) if isinstance(tags_list, list) else str(tags_list)
    aliases_raw = meta.get("aliases") or []
    if isinstance(aliases_raw, str):
        aliases_raw = [aliases_raw]
    aliases_str = " ".join(str(a) for a in aliases_raw)
    project = _project_for(relative, meta)
    category = str(meta.get("category") or "")
    doc_type = str(meta.get("type") or "")
    status = str(meta.get("status") or meta.get("lifecycle") or "")
    lifecycle = str(meta.get("lifecycle") or status)
    tier = str(meta.get("tier") or "supporting")
    eff_date = extract_effective_date(meta)
    updated_at = str(meta.get("updated") or "")
    fresh_status, fresh_vol = _quick_freshness_summary(page)
    sources = meta.get("sources") or []
    sources_json = json.dumps(
        [str(s.get("resource")) for s in sources if isinstance(s, dict) and s.get("resource")],
        ensure_ascii=False,
    )

    sections = split_sections(page)
    headings = "\n".join([str(a) for a in aliases_raw] + [sec.heading for sec in sections])

    if existed:
        _delete_doc(connection, relative)
    connection.execute(
        """
        INSERT INTO documents(
          path, content_hash, mtime_ns, size, title, description, project, category,
          doc_type, status, lifecycle, tier, aliases, tags, effective_date, updated_at,
          freshness_status, freshness_volatility, sources_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            relative, digest, st.st_mtime_ns, st.st_size, title, desc, project, category,
            doc_type, status, lifecycle, tier, aliases_str, tags, eff_date, updated_at,
            fresh_status, fresh_vol, sources_json,
        ),
    )
    connection.execute(
        "INSERT INTO pages(path,title,tags,description,headings,body) VALUES(?,?,?,?,?,?)",
        (relative, title, tags, desc, headings, page.body),
    )
    sec_rows = []
    sec_fts_rows = []
    tl_rows = []
    alias_blob = " ".join(part for part in (aliases_str, tags, title) if part)
    for sec in sections:
        sec_rows.append(
            (
                sec.section_id, relative, sec.section_index, sec.heading, sec.heading_path,
                sec.locator, sec.line_start, sec.line_end, sec.content_hash, sec.body,
                sec.effective_date, 1 if sec.is_historical else 0,
            )
        )
        sec_fts_rows.append(
            (
                sec.section_id, relative, project, doc_type, alias_blob,
                sec.heading_path, sec.body,
            )
        )
        if sec.effective_date:
            summary = sec.heading[:140]
            tl_rows.append((sec.effective_date, relative, sec.section_id, project, summary, status))

    connection.executemany(
        """
        INSERT INTO sections(
          section_id, path, section_index, heading, heading_path, locator,
          line_start, line_end, content_hash, body, effective_date, is_historical
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        sec_rows,
    )
    connection.executemany(
        """
        INSERT INTO sections_fts(
          section_id, path, project, doc_type, aliases, heading_path, body
        ) VALUES(?,?,?,?,?,?,?)
        """,
        sec_fts_rows,
    )
    if tl_rows:
        connection.executemany(
            "INSERT INTO timeline_events(event_date, path, section_id, project, summary, status) VALUES(?,?,?,?,?,?)",
            tl_rows,
        )

    raw_links = typed_page_links(page)
    if known_lookup is not None and raw_links:
        link_rows = set()
        for target_raw, rel_type in raw_links:
            dst = resolve_link(page, target_raw, known_lookup)
            if dst and dst != relative:
                link_rows.add((relative, dst, rel_type))
        if link_rows:
            connection.executemany(
                "INSERT OR IGNORE INTO links(src_path, dst_path, rel_type) VALUES(?,?,?)",
                sorted(link_rows),
            )
    return page, raw_links


def _known_lookup_from_db(connection: sqlite3.Connection) -> dict[str, str]:
    known: dict[str, str] = {}
    for row in connection.execute("SELECT path, title FROM documents"):
        rel = str(row["path"])
        stem = PurePosixPath(rel).with_suffix("").as_posix().lower()
        known[stem] = rel
        known[PurePosixPath(stem).name] = rel
        title = str(row["title"] or "").lower()
        if title:
            known[title] = rel
    return known


def _update_connection(
    settings: Settings,
    connection: sqlite3.Connection,
    *,
    verify_hashes: bool = False,
) -> dict[str, int]:
    """Full exhaustive vault sync (used by `index update`, `rebuild`, `reconcile`)."""
    vault = settings.vault
    current: dict[str, tuple[Path, os.stat_result]] = {}
    for rel, path, st in iter_page_entries(vault):
        current[rel] = (path, st)
    added = changed = removed = unchanged = 0
    indexed = {
        row["path"]: row for row in connection.execute("SELECT path, content_hash, mtime_ns, size FROM documents")
    }
    version = connection.execute(
        "SELECT value FROM index_metadata WHERE key = 'content_version'"
    ).fetchone()
    reindex = version is None or version["value"] != INDEX_CONTENT_VERSION
    for relative in sorted(indexed.keys() - current.keys()):
        _delete_doc(connection, relative)
        removed += 1

    touched_pages: list[tuple[Page, list[tuple[str, str]]]] = []
    for relative, (path, st) in current.items():
        previous = indexed.get(relative)
        quick_same = (
            previous is not None
            and previous["mtime_ns"] == st.st_mtime_ns
            and previous["size"] == st.st_size
        )
        if previous is not None and quick_same and not verify_hashes and not reindex:
            unchanged += 1
            continue
        if previous is not None and quick_same and verify_hashes and not reindex:
            if _hash(path) == previous["content_hash"]:
                unchanged += 1
                continue
        page, raw_links = _index_page(
            connection, vault, relative, path, stat_res=st, existed=(previous is not None)
        )
        touched_pages.append((page, raw_links))
        if previous is not None:
            changed += 1
        else:
            added += 1

    # Populate/update explicit links for touched pages once all documents exist in DB
    if touched_pages:
        known = _known_lookup_from_db(connection)
        link_rows: set[tuple[str, str, str]] = set()
        for page, raw_links in touched_pages:
            for target_raw, rel_type in raw_links:
                dst = resolve_link(page, target_raw, known)
                if dst and dst != page.relative_path:
                    link_rows.add((page.relative_path, dst, rel_type))
        if link_rows:
            connection.executemany(
                "INSERT OR IGNORE INTO links(src_path, dst_path, rel_type) VALUES(?,?,?)",
                sorted(link_rows),
            )

    # Refresh directory mtime table for cheap external-edit detection
    now_stamp = datetime.now(UTC).isoformat(timespec="seconds")
    connection.execute("DELETE FROM dir_state")
    connection.executemany(
        "INSERT OR REPLACE INTO dir_state(dir_path, mtime_ns, checked_at) VALUES(?,?,?)",
        [(rel_dir, mtime_ns, now_stamp) for rel_dir, _, mtime_ns in iter_dir_entries(vault)],
    )
    connection.executemany(
        "INSERT OR REPLACE INTO index_metadata(key, value) VALUES(?, ?)",
        [
            ("content_version", INDEX_CONTENT_VERSION),
            ("cursor_last_path", ""),
            ("cursor_last_full_sync_at", now_stamp),
            ("cursor_coverage_complete", "1"),
        ],
    )
    connection.commit()
    return {
        "added": added,
        "changed": changed,
        "removed": removed,
        "unchanged": unchanged,
    }


def _get_meta(connection: sqlite3.Connection, key: str, default: str = "") -> str:
    row = connection.execute(
        "SELECT value FROM index_metadata WHERE key = ?", (key,)
    ).fetchone()
    return str(row["value"]) if row else default


def _set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO index_metadata(key, value) VALUES(?, ?)", (key, value)
    )


def bounded_sync(
    settings: Settings, connection: sqlite3.Connection
) -> dict[str, Any]:
    """O(1) bounded external-edit detection with persistent cursor (zero full-vault walk)."""
    version = _get_meta(connection, "content_version")
    if version != INDEX_CONTENT_VERSION:
        stats = _update_connection(settings, connection)
        return {
            "complete": True,
            "last_full_sync_at": _get_meta(connection, "cursor_last_full_sync_at"),
            "scanned_files": stats["added"] + stats["changed"] + stats["unchanged"],
            "refreshed_files": stats["added"] + stats["changed"] + stats["removed"],
            "max_delay_note": "initial full v3 sync performed",
        }

    vault = settings.vault
    t0 = time.perf_counter()
    file_budget = settings.retrieval.sync_file_budget
    dir_budget = settings.retrieval.sync_dir_budget
    cursor = _get_meta(connection, "cursor_last_path")
    last_full = _get_meta(connection, "cursor_last_full_sync_at")
    complete = _get_meta(connection, "cursor_coverage_complete") == "1"
    total_docs = int(connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0])

    # If the index has zero documents, check if vault has files (first-time sync on new vault)
    if total_docs == 0:
        has_any = next(iter(iter_page_entries(vault)), None) is not None
        if has_any:
            stats = _update_connection(settings, connection)
            return {
                "complete": True,
                "last_full_sync_at": _get_meta(connection, "cursor_last_full_sync_at"),
                "scanned_files": stats["added"],
                "refreshed_files": stats["added"],
                "max_delay_note": "initial sync performed",
            }

    scanned = 0
    refreshed = 0
    now_stamp = datetime.now(UTC).isoformat(timespec="seconds")
    known: dict[str, str] | None = None

    # 1. Check bounded slice of directories for newly created / renamed / deleted files.
    dir_rows = connection.execute(
        "SELECT dir_path, mtime_ns FROM dir_state ORDER BY checked_at ASC LIMIT ?",
        (dir_budget,),
    ).fetchall()
    for drow in dir_rows:
        if time.perf_counter() - t0 > SYNC_TIME_BUDGET_S:
            break
        drel = str(drow["dir_path"])
        full_dir = vault if drel in ("", ".") else (vault / drel)
        try:
            st = full_dir.stat()
        except OSError:
            continue
        if st.st_mtime_ns != drow["mtime_ns"]:
            try:
                with os.scandir(full_dir) as it:
                    for entry in it:
                        if entry.is_symlink() or entry.is_dir(follow_symlinks=False):
                            continue
                        name = entry.name
                        if (
                            not name.casefold().endswith(".md")
                            or name.lower() in EXCLUDED_FILES
                            or name.startswith(".")
                        ):
                            continue
                        rel = name if drel in ("", ".") else f"{drel}/{name}"
                        est = entry.stat(follow_symlinks=False)
                        prev = connection.execute(
                            "SELECT mtime_ns, size FROM documents WHERE path = ?", (rel,)
                        ).fetchone()
                        if prev is None or prev["mtime_ns"] != est.st_mtime_ns or prev["size"] != est.st_size:
                            if known is None:
                                known = _known_lookup_from_db(connection)
                            _index_page(connection, vault, rel, Path(entry.path), stat_res=est, known_lookup=known)
                            refreshed += 1
            except OSError:
                pass
            connection.execute(
                "UPDATE dir_state SET mtime_ns = ?, checked_at = ? WHERE dir_path = ?",
                (st.st_mtime_ns, now_stamp, drel),
            )

    # 2. Advance bounded file cursor across documents (detects in-place edits & deletions).
    doc_rows = connection.execute(
        "SELECT path, mtime_ns, size, content_hash FROM documents WHERE path > ? ORDER BY path ASC LIMIT ?",
        (cursor, file_budget),
    ).fetchall()
    last_seen = cursor
    for row in doc_rows:
        if time.perf_counter() - t0 > SYNC_TIME_BUDGET_S:
            break
        rel = str(row["path"])
        scanned += 1
        last_seen = rel
        full = vault / rel
        try:
            st = full.stat()
        except FileNotFoundError:
            _delete_doc(connection, rel)
            refreshed += 1
            continue
        except OSError:
            continue
        if st.st_mtime_ns != row["mtime_ns"] or st.st_size != row["size"]:
            if known is None:
                known = _known_lookup_from_db(connection)
            _index_page(connection, vault, rel, full, stat_res=st, known_lookup=known)
            refreshed += 1

    if len(doc_rows) < file_budget:
        _set_meta(connection, "cursor_last_path", "")
        _set_meta(connection, "cursor_last_full_sync_at", now_stamp)
        _set_meta(connection, "cursor_coverage_complete", "1")
        last_full = now_stamp
        complete = True
    elif last_seen != cursor:
        _set_meta(connection, "cursor_last_path", last_seen)

    if refreshed > 0 or scanned > 0:
        connection.commit()

    turns_per_sweep = max(1, math.ceil(total_docs / max(1, file_budget)))
    return {
        "complete": complete,
        "last_full_sync_at": last_full,
        "scanned_files": scanned,
        "refreshed_files": refreshed,
        "max_delay_note": f"bounded cursor (~{turns_per_sweep} turns for full sweep of {total_docs} notes; selected hits verified on disk)",
    }


def update(settings: Settings, *, verify_hashes: bool = False) -> dict[str, int]:
    connection = connect(settings.vault)
    try:
        return _update_connection(settings, connection, verify_hashes=verify_hashes)
    finally:
        connection.close()


def update_paths(settings: Settings, paths: list[str]) -> None:
    """Refresh one validated capture batch immediately without walking unrelated pages."""
    from .pages import is_knowledge_path, safe_relative

    connection = connect(settings.vault)
    try:
        with connection:
            known = _known_lookup_from_db(connection)
            now_stamp = datetime.now(UTC).isoformat(timespec="seconds")
            for relative in paths:
                path, normalized = safe_relative(settings.vault, relative, must_exist=True)
                if not is_knowledge_path(settings.vault, path):
                    raise ValueError("Only knowledge pages can be indexed")
                _index_page(connection, settings.vault, normalized, path, known_lookup=known)
                # Ensure parent directory is tracked in dir_state
                parent_rel = PurePosixPath(normalized).parent.as_posix()
                try:
                    p_mtime = path.parent.stat().st_mtime_ns
                    connection.execute(
                        "INSERT OR REPLACE INTO dir_state(dir_path, mtime_ns, checked_at) VALUES(?,?,?)",
                        (parent_rel, p_mtime, now_stamp),
                    )
                except OSError:
                    pass
            _set_meta(connection, "content_version", INDEX_CONTENT_VERSION)
    finally:
        connection.close()


def remove_paths(settings: Settings, paths: list[str]) -> None:
    connection = connect(settings.vault)
    try:
        with connection:
            for relative in paths:
                _delete_doc(connection, relative)
    finally:
        connection.close()


def rebuild(settings: Settings) -> dict[str, int]:
    path = database_path(settings.vault)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()
    return update(settings, verify_hashes=True)


def _fts_query(query_text: str, op: str = "OR") -> str:
    tokens = re.findall(r"[^\W_]+", query_text, flags=re.UNICODE)
    return f" {op} ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in tokens)


def _fts_terms(terms: list[str], op: str = "OR") -> str:
    cleaned = [t.strip() for t in terms if t.strip()]
    return f" {op} ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in cleaned)


def _compact_snippet(body: str, query_terms: list[str], max_chars: int = 240) -> str:
    clean = body.strip()
    lines = clean.split("\n")
    if len(lines) > 1 and lines[0].strip().startswith("#"):
        clean = " ".join(lines[1:]).strip()
    else:
        clean = " ".join(lines)
    clean = " ".join(clean.split())
    if len(clean) <= max_chars:
        return clean
    folded = fold(clean)
    best_pos = -1
    for t in query_terms:
        if len(t) < 3:
            continue
        pos = folded.find(t)
        if pos >= 0 and (best_pos == -1 or pos < best_pos):
            best_pos = pos
    if best_pos > 40:
        start = max(0, best_pos - 30)
        if start + max_chars < len(clean):
            return "…" + clean[start : start + max_chars].strip() + "…"
        return "…" + clean[start:].strip()
    return clean[:max_chars].strip() + "…"


def _verify_candidate_on_disk(
    settings: Settings,
    connection: sqlite3.Connection,
    cand: dict[str, Any],
    terms: list[str],
) -> bool:
    """Check selected passage against disk before returning it; refresh immediately if changed."""
    full = settings.vault / cand["path"]
    try:
        st = full.stat()
    except FileNotFoundError:
        _delete_doc(connection, cand["path"])
        connection.commit()
        return False
    except OSError:
        return False

    row = connection.execute(
        "SELECT mtime_ns, size, content_hash FROM documents WHERE path = ?",
        (cand["path"],),
    ).fetchone()
    if row is None:
        return False
    if st.st_mtime_ns == row["mtime_ns"] and st.st_size == row["size"]:
        return True

    # External edit detected on selected passage! Reindex immediately.
    known = _known_lookup_from_db(connection)
    _index_page(connection, settings.vault, cand["path"], full, stat_res=st, known_lookup=known)
    connection.commit()
    sec = connection.execute(
        """
        SELECT s.section_id, s.locator, s.line_start, s.line_end, d.title,
               s.heading_path, s.body, s.content_hash, d.freshness_status
        FROM sections s JOIN documents d ON d.path = s.path
        WHERE s.section_id = ?
        """,
        (cand["section_id"],),
    ).fetchone()
    if sec is None:
        sec = connection.execute(
            """
            SELECT s.section_id, s.locator, s.line_start, s.line_end, d.title,
                   s.heading_path, s.body, s.content_hash, d.freshness_status
            FROM sections s JOIN documents d ON d.path = s.path
            WHERE s.path = ? ORDER BY s.section_index ASC LIMIT 1
            """,
            (cand["path"],),
        ).fetchone()
    if sec is None:
        return False
    cand.update(
        section_id=str(sec["section_id"]),
        locator=str(sec["locator"]),
        line_start=int(sec["line_start"]),
        line_end=int(sec["line_end"]),
        title=str(sec["title"]),
        heading_path=str(sec["heading_path"]),
        content_hash=str(sec["content_hash"]),
        freshness_status=str(sec["freshness_status"]),
        snippet=_compact_snippet(str(sec["body"]), terms, 240),
    )
    return True


def search_composite(
    settings: Settings,
    text: str,
    *,
    limit: int | None = None,
    project: str | None = None,
    doc_type: str | None = None,
    mode: str | None = None,
    cursor: int = 0,
    max_per_page: int = 1,
    include_1hop: bool = True,
    seen_passages: dict[str, str] | None = None,
    use_semantic: bool | None = None,
    skip_sync: bool = False,
    assess_freshness: bool = True,
    track: bool = False,
) -> dict[str, Any]:
    """Composite retrieval: SQLite narrowing, FTS5/BM25, bilingual aliases, optional vectors, RRF, 1-hop links."""
    requested = limit or settings.max_results
    connection = connect(settings.vault)
    try:
        sync_info = (
            {
                "complete": _get_meta(connection, "cursor_coverage_complete") == "1",
                "last_full_sync_at": _get_meta(connection, "cursor_last_full_sync_at"),
                "scanned_files": 0,
                "refreshed_files": 0,
            }
            if skip_sync
            else bounded_sync(settings, connection)
        )
        known_projects = {
            str(r[0])
            for r in connection.execute(
                "SELECT DISTINCT project FROM documents WHERE project != ''"
            ).fetchall()
        }
        qa = analyze_query(text, known_projects)
        effective_mode = mode or qa.mode

        rrf_k = 40.0
        scores: dict[str, float] = {}

        def add_rank(sec_id: str, rank: int, weight: float) -> None:
            scores[sec_id] = scores.get(sec_id, 0.0) + weight / (rrf_k + rank + 1.0)

        filter_sql = ""
        filter_args: list[Any] = []
        if project:
            filter_sql += " AND d.project = ?"
            filter_args.append(project)
        if doc_type:
            filter_sql += " AND lower(d.doc_type) = lower(?)"
            filter_args.append(doc_type)

        # List A: Exact identifiers
        for eid in qa.exact_identifiers:
            like = f"%{eid}%"
            rows = connection.execute(
                f"""
                SELECT s.section_id FROM sections s JOIN documents d ON d.path = s.path
                WHERE (s.body LIKE ? OR s.heading_path LIKE ? OR d.path LIKE ?) {filter_sql}
                LIMIT 20
                """,
                [like, like, like, *filter_args],
            ).fetchall()
            for idx, r in enumerate(rows):
                add_rank(str(r["section_id"]), idx, 3.2)

        # List B: Section FTS5/BM25 (AND precision + OR recall)
        if qa.content_terms:
            if 2 <= len(qa.content_terms) <= 6:
                and_expr = _fts_terms(qa.content_terms, "AND")
                rows = connection.execute(
                    f"""
                    SELECT sf.section_id FROM sections_fts sf JOIN documents d ON d.path = sf.path
                    WHERE sections_fts MATCH ? {filter_sql}
                    ORDER BY bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0)
                    LIMIT 30
                    """,
                    [and_expr, *filter_args],
                ).fetchall()
                for idx, r in enumerate(rows):
                    add_rank(str(r["section_id"]), idx, 2.6)

            or_expr = _fts_terms(qa.content_terms, "OR")
            rows = connection.execute(
                f"""
                SELECT sf.section_id FROM sections_fts sf JOIN documents d ON d.path = sf.path
                WHERE sections_fts MATCH ? {filter_sql}
                ORDER BY bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0)
                LIMIT 40
                """,
                [or_expr, *filter_args],
            ).fetchall()
            for idx, r in enumerate(rows):
                add_rank(str(r["section_id"]), idx, 2.0)

            # List C: Page FTS5 mapped to primary section
            p_rows = connection.execute(
                f"""
                SELECT p.path FROM pages p JOIN documents d ON d.path = p.path
                WHERE pages MATCH ? {filter_sql}
                ORDER BY bm25(pages, 0.0, 8.0, 3.0, 5.0, 2.0, 1.0)
                LIMIT 25
                """,
                [or_expr, *filter_args],
            ).fetchall()
            for idx, r in enumerate(p_rows):
                first_sec = connection.execute(
                    "SELECT section_id FROM sections WHERE path = ? ORDER BY section_index ASC LIMIT 1",
                    (str(r["path"]),),
                ).fetchone()
                if first_sec:
                    add_rank(str(first_sec["section_id"]), idx, 1.3)

        # List D: Bilingual FR<->EN synonym/alias expansion (distinct from vector search)
        if qa.expanded_terms:
            exp_expr = _fts_terms([*qa.content_terms, *qa.expanded_terms], "OR")
            rows = connection.execute(
                f"""
                SELECT sf.section_id FROM sections_fts sf JOIN documents d ON d.path = sf.path
                WHERE sections_fts MATCH ? {filter_sql}
                ORDER BY bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0)
                LIMIT 40
                """,
                [exp_expr, *filter_args],
            ).fetchall()
            for idx, r in enumerate(rows):
                add_rank(str(r["section_id"]), idx, 1.25)

        # List E: Temporal / Historical narrowing
        for tm in qa.temporal_months:
            pattern = f"%-{tm}%" if len(tm) == 2 else f"%{tm}%"
            rows = connection.execute(
                f"""
                SELECT s.section_id FROM sections s JOIN documents d ON d.path = s.path
                WHERE s.effective_date LIKE ? {filter_sql}
                ORDER BY s.effective_date DESC LIMIT 30
                """,
                [pattern, *filter_args],
            ).fetchall()
            w = 2.1 if effective_mode == "historical" else 1.4
            for idx, r in enumerate(rows):
                add_rank(str(r["section_id"]), idx, w)

        # List F: Optional local multilingual embedding index (off by default!)
        semantic_used = False
        semantic_on = (
            settings.retrieval.semantic_enabled if use_semantic is None else use_semantic
        )
        if semantic_on:
            from .semantic import vector_search

            cand_paths = None
            if project or doc_type:
                cand_paths = {
                    str(r[0])
                    for r in connection.execute(
                        f"SELECT d.path FROM documents d WHERE 1=1 {filter_sql}",
                        filter_args,
                    ).fetchall()
                }
            vec_hits = vector_search(
                settings,
                text,
                limit=25,
                model_name=settings.retrieval.semantic_model,
                candidate_paths=cand_paths,
            )
            if vec_hits:
                semantic_used = True
                for idx, (sec_id, _, cos_sim) in enumerate(vec_hits):
                    # Reward strong multilingual vector hits while preserving exact lexical precision
                    add_rank(sec_id, idx, 3.6 * min(1.3, max(0.5, cos_sim)))

        if not scores:
            return {
                "query": text,
                "mode": effective_mode,
                "inferred_project": qa.inferred_project,
                "semantic_used": semantic_used,
                "results": [],
                "truncated": False,
                "next_cursor": None,
                "index_sync": sync_info,
            }

        top_pool = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:45]
        all_terms = [*qa.content_terms, *qa.expanded_terms]
        hydrated: list[dict[str, Any]] = []
        for sec_id, base_score in top_pool:
            row = connection.execute(
                """
                SELECT s.section_id, s.path, s.locator, s.line_start, s.line_end,
                       d.title, d.description, d.aliases, d.tags, s.heading_path, s.body, s.content_hash,
                       d.project, d.doc_type, d.status, s.effective_date,
                       d.freshness_status, s.is_historical
                FROM sections s JOIN documents d ON d.path = s.path
                WHERE s.section_id = ?
                """,
                (sec_id,),
            ).fetchone()
            if row is None:
                continue
            body = str(row["body"])
            sc = base_score
            if qa.inferred_project and not project and row["project"] == qa.inferred_project:
                sc *= 1.18
            folded_text = fold(f"{row['title']} {row['description']} {row['aliases']} {row['tags']} {row['heading_path']} {body}")
            direct_hits = sum(1 for t in qa.content_terms if t in folded_text)
            exp_hits = sum(1 for t in qa.expanded_terms if t in folded_text)
            if qa.content_terms:
                coverage = direct_hits / len(qa.content_terms)
                sc *= 0.75 + 0.55 * coverage
            if exp_hits > 0 and direct_hits == 0:
                sc *= 1.05
            for eid in qa.exact_identifiers:
                if eid in body or eid in str(row["heading_path"]) or eid in str(row["path"]):
                    sc += 0.25

            lower_status = str(row["status"] or "").lower()
            is_hist = bool(row["is_historical"])
            if effective_mode == "historical":
                if is_hist or lower_status in ("superseded", "historical"):
                    sc *= 1.28
                for tm in qa.temporal_months:
                    ed = str(row["effective_date"] or "")
                    if (len(tm) == 2 and f"-{tm}" in ed) or (len(tm) > 2 and ed.startswith(tm)):
                        sc *= 1.35
            elif effective_mode == "current":
                if is_hist or lower_status in ("superseded", "obsolete", "archived"):
                    sc *= 0.55
                elif lower_status == "rejected" and not qa.wants_rejected:
                    sc *= 0.85
                elif lower_status in ("stable", "active"):
                    sc *= 1.06

            # Omit weak hits with zero overlap unless vector search explicitly surfaced it
            if (
                direct_hits == 0
                and exp_hits == 0
                and not qa.exact_identifiers
                and not qa.temporal_months
                and not semantic_used
            ):
                continue

            hydrated.append(
                {
                    "section_id": str(row["section_id"]),
                    "path": str(row["path"]),
                    "locator": str(row["locator"]),
                    "line_start": int(row["line_start"]),
                    "line_end": int(row["line_end"]),
                    "title": str(row["title"]),
                    "description": str(row["description"]),
                    "heading_path": str(row["heading_path"]),
                    "snippet": _compact_snippet(body, all_terms, 240),
                    "score": round(sc, 4),
                    "content_hash": str(row["content_hash"]),
                    "project": str(row["project"]),
                    "type": str(row["doc_type"]),
                    "status": str(row["status"]),
                    "effective_date": str(row["effective_date"]),
                    "freshness_status": str(row["freshness_status"]),
                    "is_historical": is_hist,
                    "expanded_via": None,
                }
            )

        hydrated.sort(key=lambda item: (-item["score"], item["section_id"]))

        per_page: dict[str, int] = {}
        filtered: list[dict[str, Any]] = []
        for cand in hydrated:
            if seen_passages and seen_passages.get(cand["section_id"]) == cand["content_hash"]:
                continue
            if per_page.get(cand["path"], 0) >= max_per_page:
                continue
            if not _verify_candidate_on_disk(settings, connection, cand, all_terms):
                continue
            per_page[cand["path"]] = per_page.get(cand["path"], 0) + 1
            filtered.append(cand)
            if len(filtered) >= cursor + requested + 1:
                break

        # Bounded 1-hop relationship expansion (at most 1 linked evidence passage)
        if include_1hop and filtered and len(filtered) < cursor + requested:
            top_path = filtered[0]["path"]
            link_rows = connection.execute(
                """
                SELECT dst_path, rel_type FROM links
                WHERE src_path = ? AND dst_path != ?
                ORDER BY CASE rel_type
                  WHEN 'based_on' THEN 1
                  WHEN 'derived_from' THEN 2
                  WHEN 'depends_on' THEN 3
                  WHEN 'supports' THEN 4
                  ELSE 5
                END
                LIMIT 2
                """,
                (top_path, top_path),
            ).fetchall()
            for lrow in link_rows:
                dst = str(lrow["dst_path"])
                if per_page.get(dst, 0) > 0:
                    continue
                sec = connection.execute(
                    """
                    SELECT s.section_id, s.path, s.locator, s.line_start, s.line_end,
                           d.title, d.description, s.heading_path, s.body, s.content_hash,
                           d.project, d.doc_type, d.status, s.effective_date,
                           d.freshness_status, s.is_historical
                    FROM sections s JOIN documents d ON d.path = s.path
                    WHERE s.path = ? ORDER BY s.section_index ASC LIMIT 1
                    """,
                    (dst,),
                ).fetchone()
                if sec is None:
                    continue
                if seen_passages and seen_passages.get(str(sec["section_id"])) == str(sec["content_hash"]):
                    continue
                linked_cand = {
                    "section_id": str(sec["section_id"]),
                    "path": str(sec["path"]),
                    "locator": str(sec["locator"]),
                    "line_start": int(sec["line_start"]),
                    "line_end": int(sec["line_end"]),
                    "title": str(sec["title"]),
                    "description": str(sec["description"]),
                    "heading_path": str(sec["heading_path"]),
                    "snippet": _compact_snippet(str(sec["body"]), all_terms, 200),
                    "score": round(filtered[0]["score"] * 0.65, 4),
                    "content_hash": str(sec["content_hash"]),
                    "project": str(sec["project"]),
                    "type": str(sec["doc_type"]),
                    "status": str(sec["status"]),
                    "effective_date": str(sec["effective_date"]),
                    "freshness_status": str(sec["freshness_status"]),
                    "is_historical": bool(sec["is_historical"]),
                    "expanded_via": f"{lrow['rel_type']}:{top_path}",
                }
                if _verify_candidate_on_disk(settings, connection, linked_cand, all_terms):
                    filtered.append(linked_cand)
                    per_page[dst] = 1
                    break

        page_slice = filtered[cursor : cursor + requested]
        truncated = len(filtered) > cursor + requested
        next_cursor = (cursor + requested) if truncated else None

        if assess_freshness and page_slice:
            assessor = Assessor(settings.vault)
            for item in page_slice:
                f_res = assessor.assess(assessor.read(item["path"]))
                item["freshness"] = f_res
                item["freshness_status"] = f_res["status"]

        if track and page_slice:
            record_many(settings, "injected", [item["path"] for item in page_slice])

        return {
            "query": text,
            "mode": effective_mode,
            "inferred_project": qa.inferred_project,
            "semantic_used": semantic_used,
            "results": page_slice,
            "truncated": truncated,
            "next_cursor": next_cursor,
            "index_sync": sync_info,
        }
    finally:
        connection.close()


def query(
    settings: Settings, text: str, *, limit: int | None = None, track: bool = True
) -> list[SearchResult]:
    """Backward-compatible search entry point returning SearchResult objects."""
    resp = search_composite(
        settings,
        text,
        limit=limit,
        max_per_page=1,
        include_1hop=True,
        assess_freshness=True,
        track=track,
    )
    return [
        SearchResult(
            path=item["path"],
            title=item["title"],
            description=item["description"],
            score=float(item["score"]),
            snippet=item["snippet"],
            freshness=item.get("freshness"),
            section_id=item["section_id"],
            locator=item["locator"],
            line_start=item["line_start"],
            line_end=item["line_end"],
            heading_path=item["heading_path"],
            content_hash=item["content_hash"],
            project=item["project"],
            status=item["status"],
            effective_date=item["effective_date"],
            expanded_via=item["expanded_via"],
        )
        for item in resp["results"]
    ]


def _detect_month_gaps(months: list[str]) -> list[str]:
    if len(months) < 2:
        return []
    gaps: list[str] = []
    for prev, cur in zip(months, months[1:]):
        try:
            y1, m1 = int(prev[:4]), int(prev[5:7])
            y2, m2 = int(cur[:4]), int(cur[5:7])
        except ValueError:
            continue
        diff = (y2 - y1) * 12 + (m2 - m1)
        if 1 < diff <= 24:
            ny, nm = (y1 + 1, 1) if m1 == 12 else (y1, m1 + 1)
            py, pm = (y2 - 1, 12) if m2 == 1 else (y2, m2 - 1)
            s1, s2 = f"{ny:04d}-{nm:02d}", f"{py:04d}-{pm:02d}"
            gaps.append(s1 if s1 == s2 else f"{s1}..{s2}")
    return gaps


def timeline(
    settings: Settings,
    *,
    project: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 15,
    cursor: int = 0,
) -> dict[str, Any]:
    """Chronological timeline enumeration using indexed dates and section pointers."""
    connection = connect(settings.vault)
    try:
        sync_info = bounded_sync(settings, connection)
        where = "WHERE 1=1"
        args: list[Any] = []
        if project:
            where += " AND t.project = ?"
            args.append(project)
        if from_date:
            where += " AND t.event_date >= ?"
            args.append(from_date)
        if to_date:
            where += " AND t.event_date <= ?"
            args.append(to_date)

        total = int(
            connection.execute(f"SELECT COUNT(*) FROM timeline_events t {where}", args).fetchone()[0]
        )
        if total == 0:
            return {
                "supported": False,
                "total_matched": 0,
                "events": [],
                "missing_periods": [],
                "truncated": False,
                "next_cursor": None,
                "index_sync": sync_info,
            }

        months = [
            str(r[0])
            for r in connection.execute(
                f"SELECT DISTINCT substr(t.event_date, 1, 7) AS ym FROM timeline_events t {where} ORDER BY ym ASC",
                args,
            ).fetchall()
            if r[0] and len(str(r[0])) == 7
        ]
        rows = connection.execute(
            f"""
            SELECT t.event_date, t.path, t.section_id, COALESCE(s.locator, t.section_id) AS locator,
                   t.project, t.summary, t.status
            FROM timeline_events t
            LEFT JOIN sections s ON s.section_id = t.section_id
            {where}
            ORDER BY t.event_date ASC, t.path ASC
            LIMIT ? OFFSET ?
            """,
            [*args, limit + 1, cursor],
        ).fetchall()
        events = [
            {
                "date": str(r["event_date"]),
                "path": str(r["path"]),
                "section_id": str(r["section_id"]),
                "locator": str(r["locator"]),
                "project": str(r["project"]),
                "summary": str(r["summary"]),
                "status": str(r["status"]),
                "conflict": str(r["status"]).lower() == "conflict",
            }
            for r in rows[:limit]
        ]
        truncated = len(rows) > limit
        return {
            "supported": True,
            "total_matched": total,
            "events": events,
            "missing_periods": _detect_month_gaps(months),
            "truncated": truncated,
            "next_cursor": (cursor + limit) if truncated else None,
            "index_sync": sync_info,
        }
    finally:
        connection.close()


def status(settings: Settings) -> dict[str, Any]:
    path = database_path(settings.vault)
    if not path.exists():
        return {"exists": False, "path": str(path), "documents": 0, "sections": 0, "bytes": 0}
    connection = connect(settings.vault)
    try:
        count = int(connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        sec_count = int(connection.execute("SELECT COUNT(*) FROM sections").fetchone()[0])
        version = _get_meta(connection, "content_version")
        complete = _get_meta(connection, "cursor_coverage_complete") == "1"
        last_full = _get_meta(connection, "cursor_last_full_sync_at")
    finally:
        connection.close()
    return {
        "exists": True,
        "path": str(path),
        "version": version,
        "documents": count,
        "sections": sec_count,
        "coverage_complete": complete,
        "last_full_sync_at": last_full,
        "bytes": path.stat().st_size,
    }


def results_as_dict(results: list[SearchResult]) -> list[dict[str, Any]]:
    return [asdict(item) for item in results]
