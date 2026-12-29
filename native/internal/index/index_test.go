package index

import (
	"database/sql"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func setupTestVault(t *testing.T) (string, *sql.DB) {
	t.Helper()
	vault := t.TempDir()
	dbPath := DBPath(vault)
	if err := os.MkdirAll(filepath.Dir(dbPath), 0o755); err != nil {
		t.Fatal(err)
	}
	db, err := sql.Open("sqlite", "file:"+filepath.ToSlash(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	schema := `
	CREATE TABLE index_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
	CREATE TABLE documents (
		path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
		title TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '',
		category TEXT NOT NULL DEFAULT '', doc_type TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '',
		lifecycle TEXT NOT NULL DEFAULT '', tier TEXT NOT NULL DEFAULT 'supporting', aliases TEXT NOT NULL DEFAULT '',
		tags TEXT NOT NULL DEFAULT '', effective_date TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
		freshness_status TEXT NOT NULL DEFAULT 'unknown', freshness_volatility TEXT NOT NULL DEFAULT 'unknown',
		sources_json TEXT NOT NULL DEFAULT '[]'
	);
	CREATE TABLE sections (
		section_id TEXT PRIMARY KEY, path TEXT NOT NULL, section_index INTEGER NOT NULL,
		heading TEXT NOT NULL, heading_path TEXT NOT NULL, locator TEXT NOT NULL,
		line_start INTEGER NOT NULL, line_end INTEGER NOT NULL, content_hash TEXT NOT NULL,
		body TEXT NOT NULL, effective_date TEXT NOT NULL DEFAULT '', is_historical INTEGER NOT NULL DEFAULT 0
	);
	CREATE VIRTUAL TABLE pages USING fts5(path UNINDEXED, title, tags, description, headings, body, tokenize='unicode61 remove_diacritics 2');
	CREATE VIRTUAL TABLE sections_fts USING fts5(section_id UNINDEXED, path UNINDEXED, project, doc_type, aliases, heading_path, body, tokenize='unicode61 remove_diacritics 2');
	CREATE TABLE links (src_path TEXT NOT NULL, dst_path TEXT NOT NULL, rel_type TEXT NOT NULL, PRIMARY KEY (src_path, dst_path, rel_type));
	CREATE TABLE dir_state (dir_path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, checked_at TEXT NOT NULL);
	CREATE TABLE timeline_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, event_date TEXT NOT NULL, path TEXT NOT NULL, section_id TEXT NOT NULL, project TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL, status TEXT NOT NULL DEFAULT '');
	INSERT INTO index_metadata(key, value) VALUES('content_version', '3'), ('cursor_last_path', ''), ('cursor_coverage_complete', '1');
	`
	if _, err := db.Exec(schema); err != nil {
		t.Fatalf("schema failed (FTS5 check): %v", err)
	}

	// Write real markdown files and index via reindexSingleFile
	writeNote := func(rel, content string) {
		full := filepath.Join(vault, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := reindexSingleFile(db, vault, rel); err != nil {
			t.Fatalf("reindex %s: %v", rel, err)
		}
	}

	writeNote("projects/unicorn-screener/decisions/reranker.md", `---
type: Decision
title: Reject cross-encoder reranker for Unicorn Screener
description: Rejected due to 420ms CPU latency in June 2026.
tags: [unicorn-screener, reranker]
status: stable
effective_date: 2026-06-18
---

# Reject cross-encoder reranker for Unicorn Screener

We discarded the local cross-encoder reranker because it added 420ms p95 CPU latency.
`)
	writeNote("projects/unicorn-screener/references/exp.md", `---
type: Reference
title: Reranker benchmark experiment
description: Measured 420ms CPU latency.
tags: [unicorn-screener, benchmark]
status: stable
effective_date: 2026-06-17
---

# Experiment

Measured 420ms p95 latency on CPU.
`)
	_, _ = db.Exec("INSERT INTO links(src_path, dst_path, rel_type) VALUES(?,?,?)",
		"projects/unicorn-screener/decisions/reranker.md",
		"projects/unicorn-screener/references/exp.md",
		"based_on")

	return vault, db
}

func TestGoFTS5CompositeAndDiskVerify(t *testing.T) {
	vault, db := setupTestVault(t)
	defer db.Close()

	resp, err := Search(db, vault, "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?", SearchOptions{
		Limit:       3,
		MaxPerPage:  1,
		Include1Hop: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(resp.Results) < 2 {
		t.Fatalf("expected decision + 1-hop linked experiment, got %d results: %+v", len(resp.Results), resp.Results)
	}
	if resp.Results[0].Path != "projects/unicorn-screener/decisions/reranker.md" {
		t.Fatalf("expected reranker decision first, got %s", resp.Results[0].Path)
	}
	if resp.Results[1].Path != "projects/unicorn-screener/references/exp.md" {
		t.Fatalf("expected 1-hop experiment second, got %s", resp.Results[1].Path)
	}

	// Simulate external edit on disk -> selected passage disk verification must refresh immediately!
	full := filepath.Join(vault, "projects", "unicorn-screener", "decisions", "reranker.md")
	updated := strings.ReplaceAll(mustRead(t, full), "420ms p95 CPU latency", "515ms p95 CPU latency UPDATED")
	if err := os.WriteFile(full, []byte(updated), 0o644); err != nil {
		t.Fatal(err)
	}
	resp2, err := Search(db, vault, "reranker Unicorn Screener", SearchOptions{Limit: 3, SkipSync: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(resp2.Results) == 0 || !strings.Contains(resp2.Results[0].Snippet, "515ms") {
		t.Fatalf("expected disk verification to refresh snippet with 515ms, got %+v", resp2.Results)
	}
}

func mustRead(t *testing.T, p string) string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}
