# Enhanced Second Brain

[![CI](https://github.com/buffalodebile/enhanced-second-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/buffalodebile/enhanced-second-brain/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

### Give your AI a memory that grows with you.

New AI chats often start without the context from your previous conversations. You end up explaining your projects again, repeating your preferences, and losing track of decisions.

**Enhanced Second Brain gives your AI long-term memory.** It remembers useful information across conversations, finds what matters when you need it, and can keep your knowledge organized and up to date as you work.

Your second brain lives in a folder of plain Markdown files on your own computer. You can read, edit, move, back up, and use those files with compatible local AI agents, including Codex and Claude Code.

## Why use it?

- **Stop repeating yourself.** Carry your preferences, projects, research, and decisions from one chat to the next.
- **Let your AI maintain its own memory.** It can save useful discoveries, update existing notes, flag outdated information, and recover previous versions.
- **Keep your AI fast.** It retrieves small, relevant pieces of knowledge instead of loading your entire brain into every conversation.
- **Keep control of your data.** Your knowledge is stored locally in files you can open with any text editor or Obsidian. Relevant context is shared with the AI you use.
- **Keep your costs down.** The memory engine runs locally and requires no additional AI API, subscription, database server, or background service. Your AI provider's usual costs still apply.

## Get started

Copy the message below and send it to your local AI agent:

> Install Enhanced Second Brain from https://github.com/buffalodebile/enhanced-second-brain. Follow AGENT_INSTALL.md, use my existing notes folder if I provide one, and verify everything.

Your agent handles the installation and connects your knowledge folder. You can keep your existing notes or start fresh.

Available for **Windows, macOS (Intel and Apple Silicon), and Linux**. The standalone release needs no separate Python installation.

[Installation guide](AGENT_INSTALL.md) · [Download releases](https://github.com/buffalodebile/enhanced-second-brain/releases) · [Automatic memory and hooks](docs/hooks.md)

## What can you do with it?

| Ask your AI | What your second brain helps it do |
| --- | --- |
| "What did we decide about this project last month?" | Find the original decision and its supporting notes. |
| "Remember this preference for next time." | Save it so future conversations can use it. |
| "Is this information still current?" | Identify notes that need checking and review their sources. |
| "Update my notes with what we learned today." | Merge new knowledge into the existing files. |
| "Export my second brain." | Create a portable ZIP you can move to another machine. |

## How it works

1. **Find** — When you submit a relevant prompt, the agent receives a short selection of useful notes. It can search further whenever it needs more context.
2. **Work** — The agent uses that knowledge to answer your questions or work on your projects.
3. **Remember** — The agent can save lasting information, update notes, and correct outdated knowledge as you go.

Automatic retrieval is limited to 300 tokens by default. Simple replies like "thanks" skip retrieval altogether. Your notes remain the source of truth, and changes can be rolled back.

## Built to stay fast as your brain grows

The v0.10.0 benchmark on a Windows 11 laptop used synthetic knowledge bases from 500 to 50,000 notes.

| Measure | Result |
| --- | --- |
| 2,500 notes | 217 ms median memory hook time (38× faster than v0.9.0) |
| 10,000 notes | 255 ms median |
| 50,000 notes | 421 ms median, 499 ms p95 |
| Retrieval quality on the tested queries | All expected results found in the top five across the tested vault sizes |

These are controlled benchmark results. Real-world speeds and retrieval accuracy depend on your computer, notes, and queries. The optional local semantic search extension can help with queries that use different wording from the saved notes.

[Full benchmark and methodology](docs/scaling-benchmark-2026-12-29.md)

## Your memory goes wherever you go

You can export your knowledge as one verified ZIP, restore it on another computer, or use the same Markdown files with a different compatible agent. Search indexes can be rebuilt from your files. Local credentials and machine-specific caches are excluded from exports. Exports are not encrypted automatically.

[Portable export and privacy](docs/context-sovereignty.md)

## Learn more

- [Installation and supported agents](AGENT_INSTALL.md)
- [How automatic memory capture works](docs/hooks.md)
- [How information freshness is managed](docs/freshness.md)
- [Performance, retrieval, and scaling results](docs/scaling-benchmark-2026-12-29.md)
- [Contributing](CONTRIBUTING.md)

<details>
<summary>Technical details (v0.10.0)</summary>

The native Go engine handles fast search and automatic retrieval using SQLite FTS5. A companion Python worker handles maintenance, migration, checkpoints, and export. Notes use the OKF v0.2 Markdown format with metadata for sources, relationships, and freshness. Optional local multilingual embeddings are available with `pip install .[semantic]`.

The default lexical search supports French and English vocabulary expansion, exact identifiers, historical queries, and linked notes. Semantic search is optional and may improve matches where queries and notes share no words. External edits are verified when selected and picked up through bounded scans; run `index update` or `reconcile` before an exhaustive search.

A local agent needs file and command access to use the toolkit. Browser-only chats cannot directly access your local files. Remote backup is opt-in and should point to a private destination.

</details>

## License

[Apache License 2.0](LICENSE).
