# Internal engine reference

Most people never need this page. The installing agent connects its instruction mechanism so
maintenance advances naturally with agent requests.

The standalone application ships a fast native Go hot-path entrypoint (`enhanced-second-brain`)
paired with a companion Python worker (`esb-py`) for cold maintenance, validation, and archival
commands. Both share the same disposable SQLite v3 index (`_meta/cache/esb-fts.sqlite3`).

```text
enhanced-second-brain init | install | doctor
enhanced-second-brain context "<user request>"
enhanced-second-brain search "<query>" [--project P] [--type T] [--mode current|historical|exact|timeline|deep] [--limit N] [--cursor C] [--budget B] [--session S] [--reset-session] [--semantic]
enhanced-second-brain timeline [query] [--project P] [--from YYYY-MM] [--to YYYY-MM] [--limit N] [--cursor C]
enhanced-second-brain okf migrate|audit
enhanced-second-brain index update [--verify-hashes] | query | status | rebuild
enhanced-second-brain page read <path> [--section ANCHOR] [--lines START:END] [--links]
enhanced-second-brain page upsert <path> --title T --description D --body B
enhanced-second-brain hook run --provider codex|claude|generic
enhanced-second-brain hooks install|status|uninstall --provider auto|codex|claude
enhanced-second-brain checkpoint stage --turn-id ID --op-id KEY --input FILE
enhanced-second-brain checkpoint complete --turn-id ID --input FILE
enhanced-second-brain checkpoint status --turn-id ID
enhanced-second-brain history list [--path P] [--limit N]
enhanced-second-brain undo [--id HISTORY_ID] [--force]
enhanced-second-brain rollback <HISTORY_ID> [--force]
enhanced-second-brain semantic sync [--model M] [--local-only] | status
enhanced-second-brain usage record injected|opened|cited <path>
enhanced-second-brain score
enhanced-second-brain prune candidates|apply|restore
enhanced-second-brain reconcile
enhanced-second-brain maintenance run|status|review
enhanced-second-brain benchmark <dataset.json> [--top-k N] [--max-p95-ms MS]
enhanced-second-brain backup
enhanced-second-brain bundle export|restore
```

Every operation accepts a vault through `--vault`, `ESB_VAULT_PATH`, or the nearest
`second-brain.toml`. This is an implementation interface, not another dependency or service. The
application is invoked only when an agent request or optional scheduled maintenance needs it; it does not remain
running in the background.
