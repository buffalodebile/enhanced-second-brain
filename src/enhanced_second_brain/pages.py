from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

from .errors import SafetyError, ValidationError
from .lexicon import fold

EXCLUDED_PARTS = {
    "_local",
    "_raw",
    "_archives",
    "_archived",
    "_bootstrap",
    "_generated-skills",
    "_meta",
    "_readouts",
    "_staging",
    ".git",
    ".obsidian",
    "exports",
    "wiki-export",
    "journal",
}
EXCLUDED_FILES = {
    "index.md",
    "hot.md",
    "log.md",
    "agents.md",
    "claude.md",
    "copilot-instructions.md",
}
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)#]+\.md)(?:#[^)]+)?\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
ISO_DATE_RE = re.compile(r"\b((?:19|20)\d{2}-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?)\b")
NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class Page:
    path: Path
    relative_path: str
    metadata: dict[str, Any]
    body: str


@dataclass
class Section:
    section_id: str
    path: str
    section_index: int
    heading: str
    heading_path: str
    locator: str
    line_start: int
    line_end: int
    content_hash: str
    body: str
    effective_date: str
    is_historical: bool


def safe_relative(
    vault: Path, raw: str | Path, *, must_exist: bool = False
) -> tuple[Path, str]:
    root = vault.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=must_exist)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise SafetyError(f"Path escapes the vault: {raw}") from exc
    return resolved, PurePosixPath(relative).as_posix()


def is_knowledge_path(vault: Path, path: Path) -> bool:
    try:
        rel = path.resolve().relative_to(vault.resolve())
    except ValueError:
        return False
    if (
        path.suffix.lower() != ".md"
        or path.name.lower() in EXCLUDED_FILES
        or path.name.startswith(".")
    ):
        return False
    return not any(
        part.casefold() in EXCLUDED_PARTS or part.startswith(".")
        for part in rel.parts[:-1]
    )


def iter_page_entries(vault: Path) -> Iterable[tuple[str, Path, os.stat_result]]:
    """Fast scandir traversal avoiding per-file Path.resolve() Win32 syscalls."""
    root = vault.resolve()

    def _walk(dir_path: Path, rel_prefix: str) -> Iterable[tuple[str, Path, os.stat_result]]:
        try:
            with os.scandir(dir_path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        dirs: list[tuple[str, Path]] = []
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if name.casefold() not in EXCLUDED_PARTS:
                        sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                        dirs.append((sub_rel, Path(entry.path)))
                    continue
                if not name.casefold().endswith(".md"):
                    continue
                if name.lower() in EXCLUDED_FILES:
                    continue
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                yield rel, Path(entry.path), entry.stat(follow_symlinks=False)
            except OSError:
                continue
        for sub_rel, sub_path in dirs:
            yield from _walk(sub_path, sub_rel)

    yield from _walk(root, "")


def iter_dir_entries(vault: Path) -> Iterable[tuple[str, Path, int]]:
    """Enumerate non-excluded knowledge directories and their mtime_ns."""
    root = vault.resolve()
    try:
        yield ".", root, root.stat().st_mtime_ns
    except OSError:
        return

    def _walk_dirs(dir_path: Path, rel_prefix: str) -> Iterable[tuple[str, Path, int]]:
        try:
            with os.scandir(dir_path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name.casefold() in EXCLUDED_PARTS:
                continue
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                st = entry.stat(follow_symlinks=False)
                yield sub_rel, Path(entry.path), st.st_mtime_ns
                yield from _walk_dirs(Path(entry.path), sub_rel)
            except OSError:
                continue

    yield from _walk_dirs(root, "")


def iter_page_paths(vault: Path) -> Iterable[Path]:
    for _, path, _ in iter_page_entries(vault):
        yield path


def normalize_newlines(text: str) -> str:
    """Canonical text independent of the platform's text-mode newline translation."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_markdown(
    path: Path,
    vault: Path | None = None,
    *,
    text: str | None = None,
    relative_path: str | None = None,
) -> Page:
    # Accept ordinary UTF-8 and strip the BOM commonly emitted by Windows
    # editors so a valid frontmatter fence is never mistaken for body text.
    text = path.read_text(encoding="utf-8-sig") if text is None else text.lstrip("\ufeff")
    # Raw byte snapshots bypass the universal-newline conversion of read_text.
    # Normalize both paths identically before parsing, hashing, or rendering.
    text = normalize_newlines(text)
    metadata: dict[str, Any] = {}
    body = text
    if text.startswith("---\n"):
        lines = text.splitlines(keepends=True)
        closing = next(
            (i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None
        )
        if closing is None:
            raise ValidationError(f"Unclosed YAML frontmatter: {path}")
        raw = "".join(lines[1:closing])
        parsed = yaml.load(raw, Loader=_YAML_LOADER) or {}
        if not isinstance(parsed, dict):
            raise ValidationError(f"Frontmatter must be a mapping: {path}")
        metadata = parsed
        body = "".join(lines[closing + 1 :]).lstrip("\r\n")
    if relative_path is not None:
        relative = relative_path
    else:
        root = vault or path.parent
        _, relative = safe_relative(root, path, must_exist=True)
    return Page(path, relative, metadata, body)


def dump_markdown(metadata: dict[str, Any], body: str) -> str:
    yaml_text = yaml.dump(
        metadata, Dumper=_YAML_DUMPER, allow_unicode=True, sort_keys=False, width=1000
    ).strip()
    return f"---\n{yaml_text}\n---\n\n{normalize_newlines(body).rstrip()}\n"


def _anchor_slug(heading: str) -> str:
    slug = NON_SLUG_RE.sub("-", fold(heading)).strip("-")
    if not slug:
        return "intro"
    return slug[:48].strip("-") or "intro"


def extract_effective_date(metadata: dict[str, Any]) -> str:
    for key in ("effective_date", "date", "created", "updated"):
        val = metadata.get(key)
        if val:
            s = str(val).strip()
            m = ISO_DATE_RE.search(s)
            if m:
                return m.group(1)
            if len(s) >= 10:
                return s[:10]
    return ""


def split_sections(page: Page) -> list[Section]:
    """Split a Markdown page into stable, content-hashed sections preserving wording and tables."""
    doc_title = str(page.metadata.get("title") or page.path.stem)
    doc_date = extract_effective_date(page.metadata)
    doc_status = str(page.metadata.get("status") or page.metadata.get("lifecycle") or "")
    lines = page.body.split("\n")

    chunks: list[tuple[str, int, int, list[str]]] = []
    cur_heading = doc_title
    cur_level = 1
    cur_start = 1
    cur_lines: list[str] = []

    for i, line in enumerate(lines):
        m = HEADING_RE.match(line)
        if m:
            if cur_lines and "\n".join(cur_lines).strip():
                chunks.append((cur_heading, cur_level, cur_start, cur_lines))
            cur_heading = m.group(2).strip()
            cur_level = len(m.group(1))
            cur_start = i + 1
            cur_lines = [line]
        else:
            cur_lines.append(line)
    if cur_lines and "\n".join(cur_lines).strip():
        chunks.append((cur_heading, cur_level, cur_start, cur_lines))
    if not chunks:
        chunks = [(doc_title, 1, 1, [page.body])]

    used_anchors: dict[str, int] = {}
    stack = [""] * 7
    out: list[Section] = []
    for idx, (heading, level, line_start, sec_lines) in enumerate(chunks):
        lvl = max(1, min(6, level))
        stack[lvl] = heading
        for k in range(lvl + 1, 7):
            stack[k] = ""
        heading_path = " > ".join(part for part in stack[1 : lvl + 1] if part)
        slug = _anchor_slug(heading)
        used_anchors[slug] = used_anchors.get(slug, 0) + 1
        anchor = slug if used_anchors[slug] == 1 else f"{slug}-{used_anchors[slug]}"
        sec_body = "\n".join(sec_lines).strip()
        chash = hashlib.sha256(sec_body.encode("utf-8")).hexdigest()
        m_h = ISO_DATE_RE.search(heading)
        m_b = ISO_DATE_RE.search(sec_body)
        sec_date = m_h.group(1) if m_h else (m_b.group(1) if m_b else doc_date)
        fold_h = fold(heading + " " + doc_status)
        is_hist = any(
            kw in fold_h
            for kw in ("superseded", "historical", "historique", "obsolete", "archive", "previous", "prior")
        )
        freshness = page.metadata.get("freshness")
        if isinstance(freshness, dict) and str(freshness.get("volatility", "")).lower() == "historical":
            is_hist = True
        sec_id = f"{page.relative_path}#{anchor}"
        out.append(
            Section(
                section_id=sec_id,
                path=page.relative_path,
                section_index=idx,
                heading=heading,
                heading_path=heading_path,
                locator=sec_id,
                line_start=line_start,
                line_end=line_start + len(sec_lines) - 1,
                content_hash=chash,
                body=sec_body,
                effective_date=sec_date,
                is_historical=is_hist,
            )
        )
    return out


def page_links(page: Page) -> list[str]:
    links = WIKILINK_RE.findall(page.body)
    links.extend(MARKDOWN_LINK_RE.findall(page.body))
    relationships = page.metadata.get("relationships") or []
    if isinstance(relationships, list):
        for item in relationships:
            if isinstance(item, dict) and item.get("target"):
                target = str(item["target"])
                match = WIKILINK_RE.search(target)
                links.append(match.group(1) if match else target)
    return links


def typed_page_links(page: Page) -> list[tuple[str, str]]:
    """Return (raw_target, rel_type) pairs preserving explicit typed relationships."""
    out: list[tuple[str, str]] = []
    relationships = page.metadata.get("relationships") or []
    if isinstance(relationships, list):
        for item in relationships:
            if isinstance(item, dict) and item.get("target"):
                target = str(item["target"])
                match = WIKILINK_RE.search(target)
                raw = match.group(1) if match else target
                rel_type = str(item.get("type") or "related_to")
                out.append((raw, rel_type))
    for target in WIKILINK_RE.findall(page.body):
        out.append((target, "link"))
    for target in MARKDOWN_LINK_RE.findall(page.body):
        out.append((target, "link"))
    return out


def resolve_link(source: Page, link: str, known: dict[str, str]) -> str | None:
    normalized = link.replace("\\", "/").strip()
    if normalized.endswith(".md"):
        direct = PurePosixPath(source.relative_path).parent.joinpath(normalized)
        collapsed = str(PurePosixPath(direct)).replace("/./", "/")
        # Resolve '..' without touching the filesystem.
        parts: list[str] = []
        for part in PurePosixPath(collapsed).parts:
            if part == "..":
                if parts:
                    parts.pop()
            elif part != ".":
                parts.append(part)
        candidate = "/".join(parts)
        return (
            candidate
            if candidate in known.values()
            else known.get(normalized.removesuffix(".md").lower())
        )
    key = normalized.removesuffix(".md").lower()
    return known.get(key) or known.get(PurePosixPath(key).name)
