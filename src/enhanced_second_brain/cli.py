from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import DEFAULT_TOML, Settings, ensure_vault, resolve_settings
from .errors import ESBError


def _json(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _settings(args: argparse.Namespace, *, require: bool = True) -> Settings:
    settings = resolve_settings(args.vault)
    if require:
        ensure_vault(settings)
    return settings


def _init(args: argparse.Namespace) -> dict[str, Any]:
    if not args.vault:
        raise ESBError("init requires --vault PATH")
    vault = Path(args.vault).expanduser().resolve()
    vault.mkdir(parents=True, exist_ok=True)
    for directory in (
        "concepts",
        "projects",
        "references",
        "_meta/cache",
        "_archives/pruned",
    ):
        (vault / directory).mkdir(parents=True, exist_ok=True)
    config = vault / "second-brain.toml"
    if not config.exists():
        config.write_text(DEFAULT_TOML, encoding="utf-8", newline="\n")
    ignore = vault / ".gitignore"
    additions = [
        "_meta/cache/",
        "_meta/usage.jsonl",
        "_meta/usage.jsonl.lock",
        "_meta/utility.json",
        "_meta/maintenance.json",
        "_meta/maintenance.json.lock",
    ]
    existing = (
        ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
    )
    merged = existing + [line for line in additions if line not in existing]
    ignore.write_text("\n".join(merged) + "\n", encoding="utf-8", newline="\n")
    return {"vault": str(vault), "config": str(config), "created": True}


def _doctor(settings: Settings) -> dict[str, Any]:
    from . import hook_installation
    from .index import status
    from .maintenance import status as maintenance_status
    from .okf import audit_vault
    from .semantic import semantic_status

    memory = sqlite3.connect(":memory:")
    try:
        memory.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(content)")
        has_fts5 = True
    except sqlite3.OperationalError:
        has_fts5 = False
    finally:
        memory.close()
    return {
        "version": __version__,
        "vault": str(settings.vault),
        "config": str(settings.config_file) if settings.config_file else None,
        "fts5": has_fts5,
        "okf": audit_vault(settings.vault, strict=True),
        "index": status(settings),
        "semantic": semantic_status(settings),
        "maintenance": maintenance_status(settings),
        "hooks": hook_installation.status(settings),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="esb", description="Enhanced Second Brain toolkit"
    )
    parser.add_argument(
        "--vault", help="Vault path (overrides ESB_VAULT_PATH and second-brain.toml)"
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    install = commands.add_parser("install")
    install.add_argument("--with-os-automation", action="store_true")
    install.add_argument("--no-hooks", action="store_true")
    install.add_argument("--no-automation", action="store_true", help=argparse.SUPPRESS)
    install.add_argument(
        "--dry-run-automation", action="store_true", help=argparse.SUPPRESS
    )
    commands.add_parser("doctor")

    hook = commands.add_parser("hook").add_subparsers(dest="hook_command", required=True)
    hook_run = hook.add_parser("run")
    hook_run.add_argument("--provider", required=True, choices=("codex", "claude", "generic"))
    hook_run.add_argument("--installation-id", help=argparse.SUPPRESS)

    checkpoint = commands.add_parser("checkpoint").add_subparsers(dest="checkpoint_command", required=True)
    checkpoint_complete = checkpoint.add_parser("complete")
    checkpoint_complete.add_argument("--turn-id", required=True)
    checkpoint_complete.add_argument("--input", type=Path, required=True)
    checkpoint_stage = checkpoint.add_parser("stage")
    checkpoint_stage.add_argument("--turn-id", required=True)
    checkpoint_stage.add_argument("--op-id", required=True)
    checkpoint_stage.add_argument("--input", type=Path, required=True)
    checkpoint_status = checkpoint.add_parser("status")
    checkpoint_status.add_argument("--turn-id", required=True)

    native = commands.add_parser("hooks").add_subparsers(dest="hooks_command", required=True)
    for name in ("install", "status", "uninstall"):
        native.add_parser(name).add_argument("--provider", default="auto", choices=("auto", "codex", "claude"))

    context = commands.add_parser(
        "context", help="Prepare one agent turn: maintenance, index, search, usage"
    )
    context.add_argument("query")
    context.add_argument("--limit", type=int)

    compact_search = commands.add_parser(
        "search", help="Compact token-budgeted composite search for active follow-ups"
    )
    compact_search.add_argument("query")
    compact_search.add_argument("--limit", type=int, default=5)
    compact_search.add_argument("--project")
    compact_search.add_argument("--type", dest="doc_type")
    compact_search.add_argument("--mode", choices=("current", "historical", "exact", "timeline", "deep"))
    compact_search.add_argument("--cursor", type=int, default=0)
    compact_search.add_argument("--budget", type=int)
    compact_search.add_argument("--session")
    compact_search.add_argument("--reset-session", action="store_true")
    compact_search.add_argument("--semantic", action="store_true")

    tl = commands.add_parser("timeline", help="Enumerate dated events with citations and gap detection")
    tl.add_argument("query", nargs="?")
    tl.add_argument("--project")
    tl.add_argument("--from", dest="from_date")
    tl.add_argument("--to", dest="to_date")
    tl.add_argument("--limit", type=int, default=15)
    tl.add_argument("--cursor", type=int, default=0)

    okf = commands.add_parser("okf").add_subparsers(dest="okf_command", required=True)
    migrate = okf.add_parser("migrate")
    migrate.add_argument("--write", action="store_true")
    audit = okf.add_parser("audit")
    audit.add_argument("--no-strict", action="store_true")

    index = commands.add_parser("index").add_subparsers(
        dest="index_command", required=True
    )
    update_parser = index.add_parser("update")
    update_parser.add_argument("--verify-hashes", action="store_true")
    search_p = index.add_parser("query")
    search_p.add_argument("query")
    search_p.add_argument("--limit", type=int)
    index.add_parser("status")
    index.add_parser("rebuild")

    page = commands.add_parser("page").add_subparsers(
        dest="page_command", required=True
    )
    read = page.add_parser("read")
    read.add_argument("path")
    read.add_argument("--section")
    read.add_argument("--lines")
    read.add_argument("--links", action="store_true")
    upsert = page.add_parser("upsert")
    upsert.add_argument("path")
    upsert.add_argument("--title", required=True)
    upsert.add_argument("--description", required=True)
    upsert.add_argument("--body", required=True)
    upsert.add_argument("--tag", action="append")
    upsert.add_argument("--source")

    hist = commands.add_parser("history").add_subparsers(dest="history_command", required=True)
    hlist = hist.add_parser("list")
    hlist.add_argument("--path")
    hlist.add_argument("--limit", type=int, default=20)

    undo_p = commands.add_parser("undo", help="Roll back the latest (or specified) local edit")
    undo_p.add_argument("--id", dest="history_id")
    undo_p.add_argument("--force", action="store_true")

    rb_p = commands.add_parser("rollback", help="Roll back a specific local snapshot id")
    rb_p.add_argument("history_id")
    rb_p.add_argument("--force", action="store_true")

    sem = commands.add_parser("semantic", help="Optional local multilingual embedding sidecar")
    sem_sub = sem.add_subparsers(dest="semantic_command", required=True)
    sem_sync = sem_sub.add_parser("sync")
    sem_sync.add_argument("--model")
    sem_sync.add_argument("--local-only", action="store_true")
    sem_sub.add_parser("status")

    usage = commands.add_parser("usage").add_subparsers(
        dest="usage_command", required=True
    )
    usage_record = usage.add_parser("record")
    usage_record.add_argument("event", choices=("injected", "opened", "cited"))
    usage_record.add_argument("path")
    commands.add_parser("score")

    prune = commands.add_parser("prune").add_subparsers(
        dest="prune_command", required=True
    )
    prune.add_parser("candidates")
    prune_apply = prune.add_parser("apply")
    prune_apply.add_argument("paths", nargs="*")
    prune_apply.add_argument("--all-candidates", action="store_true")
    prune_restore = prune.add_parser("restore")
    prune_restore.add_argument("path")

    commands.add_parser("reconcile")
    maintenance = commands.add_parser("maintenance").add_subparsers(
        dest="maintenance_command", required=True
    )
    maintenance.add_parser("run")
    maintenance.add_parser("status")
    maintenance_review = maintenance.add_parser("review")
    maintenance_review.add_argument("paths", nargs="*")

    benchmark = commands.add_parser("benchmark")
    benchmark.add_argument("dataset", type=Path)
    benchmark.add_argument("--top-k", type=int, default=5)
    benchmark.add_argument("--max-p95-ms", type=float)
    commands.add_parser("backup")

    bundle = commands.add_parser("bundle").add_subparsers(
        dest="bundle_command", required=True
    )
    bundle_export = bundle.add_parser("export")
    bundle_export.add_argument("destination", type=Path)
    bundle_restore = bundle.add_parser("restore")
    bundle_restore.add_argument("archive", type=Path)
    return parser


def dispatch(args: argparse.Namespace) -> Any:
    if args.command == "init":
        return _init(args)
    if args.command == "install":
        from .installer import install as install_toolkit

        if not args.vault:
            raise ESBError("install requires --vault PATH")
        if args.with_os_automation and args.no_automation:
            raise ESBError("Choose --with-os-automation or --no-automation, not both")
        return install_toolkit(
            Path(args.vault),
            automation=args.with_os_automation and not args.no_automation,
            dry_run_automation=args.dry_run_automation,
            hooks=not args.no_hooks,
        )
    if args.command == "bundle" and args.bundle_command == "restore":
        from .bundle import restore_bundle

        if not args.vault:
            raise ESBError("bundle restore requires --vault NEW_PATH")
        return restore_bundle(args.archive, args.vault)

    settings = _settings(args)
    if args.command == "hook":
        from . import hooks

        try:
            payload = json.loads(sys.stdin.read(1_000_001))
            return hooks.run(settings, args.provider, payload)
        except Exception:
            warning = "Enhanced Second Brain hook failed; inspect hooks status and recover unfinished checkpoints."
            return (
                {"action": "allow", "warning": warning}
                if args.provider == "generic"
                else {"systemMessage": warning}
            )
    if args.command == "checkpoint":
        from . import checkpoints

        if args.checkpoint_command == "status":
            return checkpoints.load_turn(settings, args.turn_id)
        data = json.loads(args.input.read_text(encoding="utf-8-sig"))
        if args.checkpoint_command == "stage":
            return checkpoints.stage(settings, args.turn_id, args.op_id, data)
        return checkpoints.complete(settings, args.turn_id, data)
    if args.command == "hooks":
        from . import hook_installation

        if args.hooks_command == "status":
            return hook_installation.status(settings, args.provider)
        return hook_installation.configure(
            settings, args.provider, uninstall=args.hooks_command == "uninstall"
        )
    if args.command == "doctor":
        return _doctor(settings)
    if args.command == "context":
        from .context import prepare as prepare_context

        return prepare_context(settings, args.query, limit=args.limit)
    if args.command == "search":
        from .service import search_compact

        return search_compact(
            settings,
            args.query,
            limit=args.limit,
            project=args.project,
            doc_type=args.doc_type,
            mode=args.mode,
            cursor=args.cursor,
            budget=args.budget,
            session_id=args.session,
            reset_session=args.reset_session,
            use_semantic=True if args.semantic else None,
        )
    if args.command == "timeline":
        from .index import timeline

        return timeline(
            settings,
            project=args.project,
            from_date=args.from_date,
            to_date=args.to_date,
            limit=args.limit,
            cursor=args.cursor,
        )
    if args.command == "okf":
        from .okf import audit_vault, migrate_vault

        if args.okf_command == "migrate":
            return migrate_vault(settings.vault, write=args.write)
        return audit_vault(settings.vault, strict=not args.no_strict)
    if args.command == "index":
        from .index import query, rebuild, results_as_dict, status, update

        if args.index_command == "update":
            return update(settings, verify_hashes=args.verify_hashes)
        if args.index_command == "query":
            return results_as_dict(query(settings, args.query, limit=args.limit))
        if args.index_command == "rebuild":
            return rebuild(settings)
        return status(settings)
    if args.command == "page":
        from .service import read_page, upsert_page

        if args.page_command == "read":
            return read_page(
                settings,
                args.path,
                section=args.section,
                lines=args.lines,
                include_links=args.links,
            )
        return upsert_page(
            settings,
            args.path,
            title=args.title,
            description=args.description,
            body=args.body,
            tags=args.tag,
            source=args.source,
        )
    if args.command == "history":
        from .history import list_history

        return list_history(settings, path=args.path, limit=args.limit)
    if args.command == "undo":
        from .history import rollback

        return rollback(settings, args.history_id, force=args.force)
    if args.command == "rollback":
        from .history import rollback

        return rollback(settings, args.history_id, force=args.force)
    if args.command == "semantic":
        from .semantic import semantic_status, sync_vectors

        if args.semantic_command == "sync":
            model = args.model or settings.retrieval.semantic_model
            return sync_vectors(settings, model_name=model, local_files_only=args.local_only)
        return semantic_status(settings)
    if args.command == "usage":
        from .usage import record

        return record(settings, args.event, args.path)
    if args.command == "score":
        from .utility import scores

        return scores(settings)
    if args.command == "prune":
        from .prune import apply as apply_prune
        from .prune import candidates, restore

        if args.prune_command == "candidates":
            return candidates(settings)
        if args.prune_command == "restore":
            return restore(settings, args.path)
        if args.all_candidates and args.paths:
            raise ESBError("Choose explicit paths or --all-candidates, not both")
        selected = (
            [row["path"] for row in candidates(settings)]
            if args.all_candidates
            else args.paths
        )
        if args.all_candidates and not selected:
            return {"moved": [], "count": 0}
        if not selected:
            raise ESBError("Provide page paths or --all-candidates")
        return apply_prune(settings, selected)
    if args.command == "reconcile":
        from .maintenance import reconcile

        return reconcile(settings)
    if args.command == "maintenance":
        from .maintenance import review_archive, run_turn
        from .maintenance import status as maintenance_status

        if args.maintenance_command == "run":
            return run_turn(settings)
        if args.maintenance_command == "review":
            return review_archive(settings, args.paths)
        return maintenance_status(settings)
    if args.command == "benchmark":
        from .benchmark import run as run_benchmark

        return run_benchmark(
            settings, args.dataset, top_k=args.top_k, max_p95_ms=args.max_p95_ms
        )
    if args.command == "backup":
        from .backup import backup

        return backup(settings)
    if args.command == "bundle":
        from .bundle import export_bundle

        return export_bundle(settings, args.destination)
    raise ESBError(f"Unsupported command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    from filelock import Timeout

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        result = dispatch(_parser().parse_args(argv))
        if result is not None:
            _json(result)
        if isinstance(result, dict) and result.get("valid") is False:
            return 1
        if isinstance(result, dict) and result.get("passed") is False:
            return 1
        return 0
    except (ESBError, ValueError, OSError, Timeout) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
