package index

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/buffalodebile/enhanced-second-brain/native/internal/gating"
	"github.com/buffalodebile/enhanced-second-brain/native/internal/lexicon"
	_ "modernc.org/sqlite"
)

const (
	ExpectedContentVersion = "3"
	DefaultSyncFileBudget  = 24
	DefaultSyncDirBudget   = 16
	DefaultSyncTimeBudget  = 6 * time.Millisecond
)

var (
	ErrIndexNotReady = errors.New("sqlite v3 index not initialized")
	ErrIndexLocked   = errors.New("sqlite index busy or unavailable")
)

type SearchOptions struct {
	Limit          int
	Project        string
	DocType        string
	Mode           string // "", "current", "historical", "exact", "timeline", "deep"
	Cursor         int
	SkipSync       bool
	MaxPerPage     int
	Include1Hop    bool
	SeenPassages   map[string]string // section_id -> content_hash
}

type PassageResult struct {
	SectionID       string   `json:"section_id"`
	Path            string   `json:"path"`
	Locator         string   `json:"locator"`
	LineStart       int      `json:"line_start"`
	LineEnd         int      `json:"line_end"`
	Title           string   `json:"title"`
	HeadingPath     string   `json:"heading_path"`
	Snippet         string   `json:"snippet"`
	Score           float64  `json:"score"`
	ContentHash     string   `json:"content_hash"`
	Project         string   `json:"project,omitempty"`
	DocType         string   `json:"type,omitempty"`
	Status          string   `json:"status,omitempty"`
	EffectiveDate   string   `json:"effective_date,omitempty"`
	FreshnessStatus string   `json:"freshness_status"`
	IsHistorical    bool     `json:"is_historical,omitempty"`
	ExpandedVia     string   `json:"expanded_via,omitempty"`
	Sources         []string `json:"sources,omitempty"`
}

type SyncInfo struct {
	Complete       bool   `json:"complete"`
	LastFullSyncAt string `json:"last_full_sync_at,omitempty"`
	ScannedFiles   int    `json:"scanned_files"`
	RefreshedFiles int    `json:"refreshed_files"`
	MaxDelayNote   string `json:"max_delay_note"`
}

type SearchResponse struct {
	Query       string          `json:"query"`
	Mode        string          `json:"mode"`
	InferredPrj string          `json:"inferred_project,omitempty"`
	Results     []PassageResult `json:"results"`
	Truncated   bool            `json:"truncated"`
	NextCursor  int             `json:"next_cursor,omitempty"`
	Sync        SyncInfo        `json:"index_sync"`
}

type TimelineEvent struct {
	EventDate   string `json:"date"`
	Path        string `json:"path"`
	SectionID   string `json:"section_id"`
	Locator     string `json:"locator"`
	Project     string `json:"project,omitempty"`
	Summary     string `json:"summary"`
	Status      string `json:"status,omitempty"`
	Conflict    bool   `json:"conflict,omitempty"`
}

type TimelineResponse struct {
	Supported      bool            `json:"supported"`
	TotalMatched   int             `json:"total_matched"`
	Events         []TimelineEvent `json:"events"`
	MissingPeriods []string        `json:"missing_periods,omitempty"`
	Truncated      bool            `json:"truncated"`
	NextCursor     int             `json:"next_cursor,omitempty"`
	Sync           SyncInfo        `json:"index_sync"`
}

func DBPath(vault string) string {
	return filepath.Join(vault, "_meta", "cache", "esb-fts.sqlite3")
}

func Open(vault string) (*sql.DB, error) {
	p := DBPath(vault)
	if _, err := os.Stat(p); err != nil {
		return nil, ErrIndexNotReady
	}
	// Open read-only for the hot path so unchanged turns take zero WAL write locks
	// and zero WAL-checkpoint fsync on Close(). Write operations open a short RW handle on demand.
	dsn := fmt.Sprintf("file:%s?mode=ro&_pragma=busy_timeout(1500)", filepath.ToSlash(p))
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrIndexLocked, err)
	}
	db.SetMaxOpenConns(4)
	var ver string
	err = db.QueryRow("SELECT value FROM index_metadata WHERE key = 'content_version'").Scan(&ver)
	if err != nil || ver != ExpectedContentVersion {
		_ = db.Close()
		return nil, ErrIndexNotReady
	}
	return db, nil
}

func openRW(vault string) (*sql.DB, error) {
	p := DBPath(vault)
	dsn := fmt.Sprintf("file:%s?_pragma=busy_timeout(1500)&_pragma=synchronous(NORMAL)", filepath.ToSlash(p))
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(2)
	return db, nil
}

func getMeta(db *sql.DB, key string) string {
	var v string
	_ = db.QueryRow("SELECT value FROM index_metadata WHERE key = ?", key).Scan(&v)
	return v
}

func setMeta(db *sql.DB, key, val string) {
	_, _ = db.Exec("INSERT OR REPLACE INTO index_metadata(key, value) VALUES(?, ?)", key, val)
}

func fileSHA256(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:]), nil
}

func deleteDocument(db *sql.DB, rel string) {
	tx, err := db.Begin()
	if err != nil {
		return
	}
	_, _ = tx.Exec("DELETE FROM documents WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM sections WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM pages WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM sections_fts WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM links WHERE src_path = ?", rel)
	_, _ = tx.Exec("DELETE FROM timeline_events WHERE path = ?", rel)
	_ = tx.Commit()
}

// Fast single-file reindex in Go when an external edit is detected on a selected/swept file.
var (
	headingLineRe = regexp.MustCompile(`^(#{1,6})\s+(.+?)\s*$`)
	isoDateRe     = regexp.MustCompile(`\b((?:19|20)\d{2}-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?)\b`)
	wikiLinkRe    = regexp.MustCompile(`\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]`)
	mdLinkRe      = regexp.MustCompile(`\[[^\]]+\]\(([^)#]+\.md)(?:#[^)]+)?\)`)
	nonSlugRe     = regexp.MustCompile(`[^a-z0-9]+`)
)

func anchorSlug(heading string) string {
	s := strings.Trim(nonSlugRe.ReplaceAllString(gating.FoldASCII(heading), "-"), "-")
	if s == "" {
		return "intro"
	}
	if len(s) > 48 {
		s = strings.Trim(s[:48], "-")
	}
	return s
}

func extractSimpleFrontmatter(raw string) (map[string]string, string) {
	norm := strings.ReplaceAll(strings.ReplaceAll(raw, "\r\n", "\n"), "\r", "\n")
	norm = strings.TrimPrefix(norm, "\ufeff")
	meta := map[string]string{}
	if !strings.HasPrefix(norm, "---\n") {
		return meta, norm
	}
	lines := strings.Split(norm, "\n")
	closing := -1
	for i := 1; i < len(lines); i++ {
		if strings.TrimSpace(lines[i]) == "---" {
			closing = i
			break
		}
	}
	if closing == -1 {
		return meta, norm
	}
	var currentListKey string
	for _, line := range lines[1:closing] {
		trim := strings.TrimSpace(line)
		if trim == "" || strings.HasPrefix(trim, "#") {
			continue
		}
		if strings.HasPrefix(trim, "- ") && currentListKey != "" {
			v := strings.Trim(strings.TrimSpace(strings.TrimPrefix(trim, "- ")), `"'`)
			if meta[currentListKey] != "" {
				meta[currentListKey] += " " + v
			} else {
				meta[currentListKey] = v
			}
			continue
		}
		idx := strings.IndexByte(line, ':')
		if idx <= 0 || strings.HasPrefix(line, " ") {
			continue
		}
		key := strings.TrimSpace(line[:idx])
		val := strings.TrimSpace(line[idx+1:])
		if val == "" {
			currentListKey = key
			continue
		}
		currentListKey = ""
		val = strings.Trim(val, `"'[]`)
		meta[key] = val
	}
	body := strings.TrimLeft(strings.Join(lines[closing+1:], "\n"), "\n")
	return meta, body
}

type parsedSection struct {
	SectionID     string
	Index         int
	Heading       string
	HeadingPath   string
	Locator       string
	LineStart     int
	LineEnd       int
	ContentHash   string
	Body          string
	EffectiveDate string
	IsHistorical  int
}

func splitSections(rel, docTitle, docDate, docStatus, body string) []parsedSection {
	lines := strings.Split(body, "\n")
	type rawSec struct {
		heading   string
		level     int
		lineStart int
		lines     []string
	}
	var chunks []rawSec
	cur := rawSec{heading: docTitle, level: 1, lineStart: 1}
	for i, line := range lines {
		if m := headingLineRe.FindStringSubmatch(line); m != nil {
			if len(cur.lines) > 0 && strings.TrimSpace(strings.Join(cur.lines, "\n")) != "" {
				chunks = append(chunks, cur)
			}
			cur = rawSec{
				heading:   strings.TrimSpace(m[2]),
				level:     len(m[1]),
				lineStart: i + 1,
				lines:     []string{line},
			}
		} else {
			cur.lines = append(cur.lines, line)
		}
	}
	if len(cur.lines) > 0 && strings.TrimSpace(strings.Join(cur.lines, "\n")) != "" {
		chunks = append(chunks, cur)
	}
	if len(chunks) == 0 {
		chunks = []rawSec{{heading: docTitle, level: 1, lineStart: 1, lines: []string{body}}}
	}

	usedAnchors := map[string]int{}
	var out []parsedSection
	var stack [7]string
	for idx, ch := range chunks {
		lvl := ch.level
		if lvl < 1 {
			lvl = 1
		}
		if lvl > 6 {
			lvl = 6
		}
		stack[lvl] = ch.heading
		for k := lvl + 1; k <= 6; k++ {
			stack[k] = ""
		}
		var hparts []string
		for k := 1; k <= lvl; k++ {
			if stack[k] != "" {
				hparts = append(hparts, stack[k])
			}
		}
		hpath := strings.Join(hparts, " > ")
		slug := anchorSlug(ch.heading)
		usedAnchors[slug]++
		anchor := slug
		if usedAnchors[slug] > 1 {
			anchor = fmt.Sprintf("%s-%d", slug, usedAnchors[slug])
		}
		secBody := strings.TrimSpace(strings.Join(ch.lines, "\n"))
		sum := sha256.Sum256([]byte(secBody))
		secDate := docDate
		if m := isoDateRe.FindString(ch.heading); m != "" {
			secDate = m
		} else if m := isoDateRe.FindString(secBody); m != "" {
			secDate = m
		}
		foldH := gating.FoldASCII(ch.heading + " " + docStatus)
		hist := 0
		if strings.Contains(foldH, "superseded") || strings.Contains(foldH, "historical") ||
			strings.Contains(foldH, "historique") || strings.Contains(foldH, "obsolete") ||
			strings.Contains(foldH, "archive") || strings.Contains(foldH, "previous") ||
			strings.Contains(foldH, "prior") {
			hist = 1
		}
		out = append(out, parsedSection{
			SectionID:     rel + "#" + anchor,
			Index:         idx,
			Heading:       ch.heading,
			HeadingPath:   hpath,
			Locator:       rel + "#" + anchor,
			LineStart:     ch.lineStart,
			LineEnd:       ch.lineStart + len(ch.lines) - 1,
			ContentHash:   hex.EncodeToString(sum[:]),
			Body:          secBody,
			EffectiveDate: secDate,
			IsHistorical:  hist,
		})
	}
	return out
}

func reindexSingleFile(db *sql.DB, vault, rel string) error {
	full := filepath.Join(vault, filepath.FromSlash(rel))
	info, err := os.Stat(full)
	if err != nil {
		if os.IsNotExist(err) {
			deleteDocument(db, rel)
			return nil
		}
		return err
	}
	data, err := os.ReadFile(full)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(data)
	digest := hex.EncodeToString(sum[:])
	meta, body := extractSimpleFrontmatter(string(data))
	title := meta["title"]
	if title == "" {
		title = strings.TrimSuffix(filepath.Base(rel), filepath.Ext(rel))
	}
	desc := meta["description"]
	if desc == "" {
		desc = meta["summary"]
	}
	proj := meta["project"]
	if proj == "" && strings.HasPrefix(rel, "projects/") {
		parts := strings.Split(rel, "/")
		if len(parts) >= 2 {
			proj = parts[1]
		}
	}
	docType := meta["type"]
	status := meta["status"]
	if status == "" {
		status = meta["lifecycle"]
	}
	tier := meta["tier"]
	if tier == "" {
		tier = "supporting"
	}
	category := meta["category"]
	tags := strings.ReplaceAll(meta["tags"], ",", " ")
	aliases := strings.ReplaceAll(meta["aliases"], ",", " ")
	effDate := meta["effective_date"]
	if effDate == "" {
		effDate = meta["date"]
	}
	if effDate == "" {
		effDate = meta["created"]
	}
	if effDate == "" {
		effDate = meta["updated"]
	}
	if len(effDate) > 10 {
		effDate = effDate[:10]
	}
	updatedAt := meta["updated"]

	sections := splitSections(rel, title, effDate, status, body)
	var headingList []string
	if aliases != "" {
		headingList = append(headingList, aliases)
	}
	for _, s := range sections {
		headingList = append(headingList, s.Heading)
	}

	tx, err := db.Begin()
	if err != nil {
		return err
	}
	_, _ = tx.Exec("DELETE FROM documents WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM sections WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM pages WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM sections_fts WHERE path = ?", rel)
	_, _ = tx.Exec("DELETE FROM timeline_events WHERE path = ?", rel)

	_, err = tx.Exec(`
		INSERT INTO documents(path, content_hash, mtime_ns, size, title, description, project, category, doc_type, status, lifecycle, tier, aliases, tags, effective_date, updated_at, freshness_status, freshness_volatility, sources_json)
		VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
		rel, digest, info.ModTime().UnixNano(), info.Size(), title, desc, proj, category, docType, status, status, tier, aliases, tags, effDate, updatedAt, "stale", "unknown", "[]",
	)
	if err != nil {
		_ = tx.Rollback()
		return err
	}
	_, err = tx.Exec("INSERT INTO pages(path, title, tags, description, headings, body) VALUES(?,?,?,?,?,?)",
		rel, title, tags, desc, strings.Join(headingList, "\n"), body)
	if err != nil {
		_ = tx.Rollback()
		return err
	}
	for _, s := range sections {
		_, err = tx.Exec(`
			INSERT INTO sections(section_id, path, section_index, heading, heading_path, locator, line_start, line_end, content_hash, body, effective_date, is_historical)
			VALUES(?,?,?,?,?,?,?,?,?,?,?,?)`,
			s.SectionID, rel, s.Index, s.Heading, s.HeadingPath, s.Locator, s.LineStart, s.LineEnd, s.ContentHash, s.Body, s.EffectiveDate, s.IsHistorical,
		)
		if err != nil {
			_ = tx.Rollback()
			return err
		}
		_, err = tx.Exec(`
			INSERT INTO sections_fts(section_id, path, project, doc_type, aliases, heading_path, body)
			VALUES(?,?,?,?,?,?,?)`,
			s.SectionID, rel, proj, docType, aliases+" "+tags+" "+title, s.HeadingPath, s.Body,
		)
		if err != nil {
			_ = tx.Rollback()
			return err
		}
		if s.EffectiveDate != "" {
			summary := s.Heading
			if len(summary) > 140 {
				summary = summary[:140]
			}
			_, _ = tx.Exec(`INSERT INTO timeline_events(event_date, path, section_id, project, summary, status) VALUES(?,?,?,?,?,?)`,
				s.EffectiveDate, rel, s.SectionID, proj, summary, status)
		}
	}
	return tx.Commit()
}

// BoundedSync checks at most a small time/file-bounded slice of tracked documents & directories.
// Zero SQLite writes occur when no external files changed, keeping the hot path strictly read-only.
func BoundedSync(db *sql.DB, vault string) SyncInfo {
	start := time.Now()
	cursorFile := filepath.Join(vault, "_meta", "cache", "hooks", "sync_cursor.txt")
	cursor := ""
	if raw, err := os.ReadFile(cursorFile); err == nil {
		cursor = strings.TrimSpace(string(raw))
	} else {
		cursor = getMeta(db, "cursor_last_path")
	}
	lastFull := getMeta(db, "cursor_last_full_sync_at")
	complete := getMeta(db, "cursor_coverage_complete") == "1"

	var totalDocs int
	_ = db.QueryRow("SELECT COUNT(*) FROM documents").Scan(&totalDocs)

	scanned := 0
	refreshed := 0
	var rwDB *sql.DB
	getRW := func() *sql.DB {
		if rwDB != nil {
			return rwDB
		}
		// Check if caller's db is already writable (e.g. unit test); otherwise open RW handle.
		if _, err := db.Exec("CREATE TEMP TABLE IF NOT EXISTS _rw_probe(x INT)"); err == nil {
			rwDB = db
			return rwDB
		}
		if w, err := openRW(vault); err == nil {
			rwDB = w
		}
		return rwDB
	}
	defer func() {
		if rwDB != nil && rwDB != db {
			_ = rwDB.Close()
		}
	}()

	// 1. Check a bounded slice of tracked directories for new/deleted/renamed files.
	dirRows, err := db.Query("SELECT dir_path, mtime_ns FROM dir_state ORDER BY checked_at ASC LIMIT ?", DefaultSyncDirBudget)
	if err == nil {
		type dirRec struct {
			path    string
			mtimeNs int64
		}
		var dirs []dirRec
		for dirRows.Next() {
			var d dirRec
			if dirRows.Scan(&d.path, &d.mtimeNs) == nil {
				dirs = append(dirs, d)
			}
		}
		_ = dirRows.Close()
		nowStamp := time.Now().UTC().Format(time.RFC3339)
		for _, d := range dirs {
			if time.Since(start) > DefaultSyncTimeBudget {
				break
			}
			fullDir := vault
			if d.path != "" && d.path != "." {
				fullDir = filepath.Join(vault, filepath.FromSlash(d.path))
			}
			info, statErr := os.Stat(fullDir)
			if statErr != nil {
				continue
			}
			if info.ModTime().UnixNano() != d.mtimeNs {
				w := getRW()
				if w == nil {
					continue
				}
				entries, readErr := os.ReadDir(fullDir)
				if readErr == nil {
					for _, ent := range entries {
						if ent.IsDir() || !strings.HasSuffix(strings.ToLower(ent.Name()), ".md") {
							continue
						}
						lower := strings.ToLower(ent.Name())
						if lower == "index.md" || lower == "hot.md" || lower == "log.md" || lower == "agents.md" || lower == "claude.md" || strings.HasPrefix(lower, ".") {
							continue
						}
						rel := ent.Name()
						if d.path != "" && d.path != "." {
							rel = d.path + "/" + ent.Name()
						}
						var existingMtime, existingSize int64
						fi, fiErr := ent.Info()
						if fiErr != nil {
							continue
						}
						rowErr := db.QueryRow("SELECT mtime_ns, size FROM documents WHERE path = ?", rel).Scan(&existingMtime, &existingSize)
						if rowErr != nil || existingMtime != fi.ModTime().UnixNano() || existingSize != fi.Size() {
							if reindexSingleFile(w, vault, rel) == nil {
								refreshed++
							}
						}
					}
				}
				_, _ = w.Exec("UPDATE dir_state SET mtime_ns = ?, checked_at = ? WHERE dir_path = ?", info.ModTime().UnixNano(), nowStamp, d.path)
			}
		}
	}

	// 2. Advance persistent file cursor across documents (detects in-place edits & deletions).
	rows, err := db.Query("SELECT path, mtime_ns, size, content_hash FROM documents WHERE path > ? ORDER BY path ASC LIMIT ?", cursor, DefaultSyncFileBudget)
	if err == nil {
		type docCheck struct {
			path    string
			mtimeNs int64
			size    int64
			hash    string
		}
		var batch []docCheck
		for rows.Next() {
			var dc docCheck
			if rows.Scan(&dc.path, &dc.mtimeNs, &dc.size, &dc.hash) == nil {
				batch = append(batch, dc)
			}
		}
		_ = rows.Close()
		lastSeen := cursor
		for _, dc := range batch {
			if time.Since(start) > DefaultSyncTimeBudget {
				break
			}
			scanned++
			lastSeen = dc.path
			full := filepath.Join(vault, filepath.FromSlash(dc.path))
			info, statErr := os.Stat(full)
			if statErr != nil {
				if os.IsNotExist(statErr) {
					if w := getRW(); w != nil {
						deleteDocument(w, dc.path)
						refreshed++
					}
				}
				continue
			}
			if info.ModTime().UnixNano() != dc.mtimeNs || info.Size() != dc.size {
				if w := getRW(); w != nil && reindexSingleFile(w, vault, dc.path) == nil {
					refreshed++
				}
			}
		}
		nextCursor := lastSeen
		if len(batch) < DefaultSyncFileBudget {
			nextCursor = ""
			complete = true
		}
		if nextCursor != cursor {
			_ = os.MkdirAll(filepath.Dir(cursorFile), 0o755)
			_ = os.WriteFile(cursorFile, []byte(nextCursor), 0o644)
		}
	}

	turnsPerSweep := 1
	if totalDocs > DefaultSyncFileBudget {
		turnsPerSweep = int(math.Ceil(float64(totalDocs) / float64(DefaultSyncFileBudget)))
	}
	return SyncInfo{
		Complete:       complete,
		LastFullSyncAt: lastFull,
		ScannedFiles:   scanned,
		RefreshedFiles: refreshed,
		MaxDelayNote:   fmt.Sprintf("bounded cursor (~%d turns for full sweep of %d notes; selected hits verified on disk)", turnsPerSweep, totalDocs),
	}
}

func quoteFTS(term string) string {
	return `"` + strings.ReplaceAll(term, `"`, `""`) + `"`
}

func buildFTSExpr(terms []string, op string) string {
	if len(terms) == 0 {
		return ""
	}
	parts := make([]string, 0, len(terms))
	for _, t := range terms {
		t = strings.TrimSpace(t)
		if t == "" {
			continue
		}
		parts = append(parts, quoteFTS(t))
	}
	return strings.Join(parts, " "+op+" ")
}

func compactSnippet(body string, queryTerms []string, maxChars int) string {
	clean := strings.TrimSpace(body)
	// Skip leading markdown heading line if body has more lines
	lines := strings.Split(clean, "\n")
	if len(lines) > 1 && strings.HasPrefix(strings.TrimSpace(lines[0]), "#") {
		clean = strings.TrimSpace(strings.Join(lines[1:], " "))
	} else {
		clean = strings.Join(lines, " ")
	}
	clean = strings.Join(strings.Fields(clean), " ")
	if len(clean) <= maxChars {
		return clean
	}
	// Center around first matching term if found
	folded := gating.FoldASCII(clean)
	bestPos := -1
	for _, t := range queryTerms {
		if len(t) < 3 {
			continue
		}
		if idx := strings.Index(folded, t); idx >= 0 && (bestPos == -1 || idx < bestPos) {
			bestPos = idx
		}
	}
	if bestPos > 40 {
		start := bestPos - 30
		if start < 0 {
			start = 0
		}
		if start+maxChars < len(clean) {
			return "…" + strings.TrimSpace(clean[start:start+maxChars]) + "…"
		}
		return "…" + strings.TrimSpace(clean[start:])
	}
	return strings.TrimSpace(clean[:maxChars]) + "…"
}

func Search(db *sql.DB, vault, queryText string, opts SearchOptions) (*SearchResponse, error) {
	if opts.Limit <= 0 {
		opts.Limit = 5
	}
	if opts.MaxPerPage <= 0 {
		opts.MaxPerPage = 1
	}
	var syncInfo SyncInfo
	if !opts.SkipSync {
		syncInfo = BoundedSync(db, vault)
	} else {
		syncInfo = SyncInfo{
			Complete:       getMeta(db, "cursor_coverage_complete") == "1",
			LastFullSyncAt: getMeta(db, "cursor_last_full_sync_at"),
		}
	}

	// Known projects for soft narrowing
	var knownProjects []string
	if pRows, err := db.Query("SELECT DISTINCT project FROM documents WHERE project != ''"); err == nil {
		for pRows.Next() {
			var p string
			if pRows.Scan(&p) == nil && p != "" {
				knownProjects = append(knownProjects, p)
			}
		}
		_ = pRows.Close()
	}

	qa := lexicon.AnalyzeQuery(queryText, knownProjects)
	mode := opts.Mode
	if mode == "" {
		mode = qa.Mode
	}

	const rrfK = 40.0
	scores := map[string]float64{}
	matchedSignal := map[string]bool{}
	addRank := func(secID string, rank int, weight float64) {
		scores[secID] += weight / (rrfK + float64(rank+1))
		matchedSignal[secID] = true
	}

	// Optional hard filter SQL clause
	filterSQL := ""
	var filterArgs []any
	if opts.Project != "" {
		filterSQL += " AND d.project = ?"
		filterArgs = append(filterArgs, opts.Project)
	}
	if opts.DocType != "" {
		filterSQL += " AND lower(d.doc_type) = lower(?)"
		filterArgs = append(filterArgs, opts.DocType)
	}

	// List A: Exact identifiers
	for _, id := range qa.ExactIdentifiers {
		like := "%" + id + "%"
		args := append([]any{like, like, like}, filterArgs...)
		args = append(args, 20)
		q := `SELECT s.section_id FROM sections s JOIN documents d ON d.path = s.path
			  WHERE (s.body LIKE ? OR s.heading_path LIKE ? OR d.path LIKE ?)` + filterSQL + ` LIMIT ?`
		if rows, err := db.Query(q, args...); err == nil {
			rank := 0
			for rows.Next() {
				var sid string
				if rows.Scan(&sid) == nil {
					addRank(sid, rank, 3.2)
					rank++
				}
			}
			_ = rows.Close()
		}
	}

	// List B: Section FTS5 (AND first for precision, then OR for recall)
	if len(qa.ContentTerms) > 0 {
		if len(qa.ContentTerms) >= 2 && len(qa.ContentTerms) <= 6 {
			andExpr := buildFTSExpr(qa.ContentTerms, "AND")
			args := append([]any{andExpr}, filterArgs...)
			args = append(args, 30)
			q := `SELECT sf.section_id FROM sections_fts sf JOIN documents d ON d.path = sf.path
				  WHERE sections_fts MATCH ?` + filterSQL + `
				  ORDER BY bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0) LIMIT ?`
			if rows, err := db.Query(q, args...); err == nil {
				rank := 0
				for rows.Next() {
					var sid string
					if rows.Scan(&sid) == nil {
						addRank(sid, rank, 2.6)
						rank++
					}
				}
				_ = rows.Close()
			}
		}

		orExpr := buildFTSExpr(qa.ContentTerms, "OR")
		args := append([]any{orExpr}, filterArgs...)
		args = append(args, 40)
		q := `SELECT sf.section_id, -bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0) AS sc
			  FROM sections_fts sf JOIN documents d ON d.path = sf.path
			  WHERE sections_fts MATCH ?` + filterSQL + `
			  ORDER BY bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0) LIMIT ?`
		if rows, err := db.Query(q, args...); err == nil {
			rank := 0
			for rows.Next() {
				var sid string
				var sc float64
				if rows.Scan(&sid, &sc) == nil {
					addRank(sid, rank, 2.0)
					rank++
				}
			}
			_ = rows.Close()
		}

		// List C: Page FTS5 mapped to primary section (single JOIN, no nested cursor)
		pArgs := append([]any{orExpr}, filterArgs...)
		pArgs = append(pArgs, 25)
		pq := `SELECT s.section_id
			   FROM pages p
			   JOIN documents d ON d.path = p.path
			   JOIN sections s ON s.path = p.path AND s.section_index = 0
			   WHERE pages MATCH ?` + filterSQL + `
			   ORDER BY bm25(pages, 0.0, 8.0, 3.0, 5.0, 2.0, 1.0) LIMIT ?`
		if rows, err := db.Query(pq, pArgs...); err == nil {
			rank := 0
			for rows.Next() {
				var firstSec string
				if rows.Scan(&firstSec) == nil {
					addRank(firstSec, rank, 1.3)
					rank++
				}
			}
			_ = rows.Close()
		}
	}

	// List D: Bilingual FR<->EN synonym/alias expansion (explicitly lower weight than exact terms)
	if len(qa.ExpandedTerms) > 0 {
		combined := append(append([]string(nil), qa.ContentTerms...), qa.ExpandedTerms...)
		expExpr := buildFTSExpr(combined, "OR")
		args := append([]any{expExpr}, filterArgs...)
		args = append(args, 40)
		q := `SELECT sf.section_id FROM sections_fts sf JOIN documents d ON d.path = sf.path
			  WHERE sections_fts MATCH ?` + filterSQL + `
			  ORDER BY bm25(sections_fts, 0.0, 0.0, 2.5, 1.0, 4.0, 3.0, 1.0) LIMIT ?`
		if rows, err := db.Query(q, args...); err == nil {
			rank := 0
			for rows.Next() {
				var sid string
				if rows.Scan(&sid) == nil {
					addRank(sid, rank, 1.25)
					rank++
				}
			}
			_ = rows.Close()
		}
	}

	// List E: Temporal / Historical hints
	if len(qa.TemporalMonths) > 0 || len(qa.TemporalYears) > 0 {
		for _, tm := range qa.TemporalMonths {
			pattern := "%" + tm + "%"
			if len(tm) == 2 {
				pattern = "%-" + tm + "%"
			}
			args := append([]any{pattern}, filterArgs...)
			args = append(args, 30)
			q := `SELECT s.section_id FROM sections s JOIN documents d ON d.path = s.path
				  WHERE s.effective_date LIKE ?` + filterSQL + ` ORDER BY s.effective_date DESC LIMIT ?`
			if rows, err := db.Query(q, args...); err == nil {
				rank := 0
				for rows.Next() {
					var sid string
					if rows.Scan(&sid) == nil {
						w := 1.4
						if mode == "historical" {
							w = 2.1
						}
						addRank(sid, rank, w)
						rank++
					}
				}
				_ = rows.Close()
			}
		}
	}

	if len(scores) == 0 {
		return &SearchResponse{
			Query:       queryText,
			Mode:        mode,
			InferredPrj: qa.InferredProject,
			Results:     []PassageResult{},
			Sync:        syncInfo,
		}, nil
	}

	// Hydrate top candidate pool for soft re-ranking, disk verification, and dedup
	type scoredID struct {
		id    string
		score float64
	}
	pool := make([]scoredID, 0, len(scores))
	for id, sc := range scores {
		pool = append(pool, scoredID{id: id, score: sc})
	}
	sort.Slice(pool, func(i, j int) bool {
		if pool[i].score != pool[j].score {
			return pool[i].score > pool[j].score
		}
		return pool[i].id < pool[j].id
	})
	// Hydrate top candidate pool in ONE single batch SQL query instead of N round-trips
	if len(pool) > 30 {
		pool = pool[:30]
	}
	baseScoreByID := make(map[string]float64, len(pool))
	placeholders := make([]string, len(pool))
	idArgs := make([]any, len(pool))
	for i, item := range pool {
		baseScoreByID[item.id] = item.score
		placeholders[i] = "?"
		idArgs[i] = item.id
	}

	allQueryTerms := append(append([]string(nil), qa.ContentTerms...), qa.ExpandedTerms...)
	var hydrated []PassageResult
	hRows, hErr := db.Query(`
		SELECT s.section_id, s.path, s.locator, s.line_start, s.line_end,
		       d.title, d.description, d.aliases, d.tags, s.heading_path, s.body, s.content_hash,
		       d.project, d.doc_type, d.status, s.effective_date,
		       d.freshness_status, s.is_historical
		FROM sections s JOIN documents d ON d.path = s.path
		WHERE s.section_id IN (`+strings.Join(placeholders, ",")+`)`, idArgs...)
	if hErr == nil {
		for hRows.Next() {
			var r PassageResult
			var body, aliases, tags, desc string
			var isHistInt int
			if hRows.Scan(
				&r.SectionID, &r.Path, &r.Locator, &r.LineStart, &r.LineEnd,
				&r.Title, &desc, &aliases, &tags, &r.HeadingPath, &body, &r.ContentHash,
				&r.Project, &r.DocType, &r.Status, &r.EffectiveDate,
				&r.FreshnessStatus, &isHistInt,
			) != nil {
				continue
			}
			r.IsHistorical = isHistInt == 1
			sc := baseScoreByID[r.SectionID]

			// Soft project preference (never hides uncategorized or stronger other-project hits!)
			if qa.InferredProject != "" && opts.Project == "" {
				if r.Project == qa.InferredProject {
					sc *= 1.18
				}
			}

			// Term overlap boost across title + description + aliases + tags + heading + body
			foldedText := gating.FoldASCII(r.Title + " " + desc + " " + aliases + " " + tags + " " + r.HeadingPath + " " + body)
			directHits := 0
			for _, t := range qa.ContentTerms {
				if strings.Contains(foldedText, t) {
					directHits++
				}
			}
			expHits := 0
			for _, t := range qa.ExpandedTerms {
				if strings.Contains(foldedText, t) {
					expHits++
				}
			}
			if len(qa.ContentTerms) > 0 {
				coverage := float64(directHits) / float64(len(qa.ContentTerms))
				sc *= (0.75 + 0.55*coverage)
			}
			if expHits > 0 && directHits == 0 {
				sc *= 1.05
			}
			for _, eid := range qa.ExactIdentifiers {
				if strings.Contains(body, eid) || strings.Contains(r.HeadingPath, eid) || strings.Contains(r.Path, eid) {
					sc += 0.25
				}
			}

			lowerStatus := strings.ToLower(r.Status)
			if mode == "historical" {
				if r.IsHistorical || lowerStatus == "superseded" || lowerStatus == "historical" {
					sc *= 1.28
				}
				for _, tm := range qa.TemporalMonths {
					if (len(tm) == 2 && strings.Contains(r.EffectiveDate, "-"+tm)) || (len(tm) > 2 && strings.HasPrefix(r.EffectiveDate, tm)) {
						sc *= 1.35
					}
				}
			} else if mode == "current" {
				if r.IsHistorical || lowerStatus == "superseded" || lowerStatus == "obsolete" || lowerStatus == "archived" {
					sc *= 0.55
				} else if lowerStatus == "rejected" && !qa.WantsRejected {
					sc *= 0.85
				} else if lowerStatus == "stable" || lowerStatus == "active" {
					sc *= 1.06
				}
			}

			if directHits == 0 && expHits == 0 && len(qa.ExactIdentifiers) == 0 && len(qa.TemporalMonths) == 0 {
				continue
			}

			r.Score = math.Round(sc*10000) / 10000
			r.Snippet = compactSnippet(body, allQueryTerms, 240)
			hydrated = append(hydrated, r)
		}
		_ = hRows.Close()
	}

	sort.Slice(hydrated, func(i, j int) bool {
		if hydrated[i].Score != hydrated[j].Score {
			return hydrated[i].Score > hydrated[j].Score
		}
		return hydrated[i].SectionID < hydrated[j].SectionID
	})

	// Deduplicate per page, skip already-seen unchanged passages in session, and verify selected passages on disk!
	perPage := map[string]int{}
	var filtered []PassageResult
	for _, cand := range hydrated {
		if opts.SeenPassages != nil {
			if seenHash, ok := opts.SeenPassages[cand.SectionID]; ok && seenHash == cand.ContentHash {
				continue
			}
		}
		if perPage[cand.Path] >= opts.MaxPerPage {
			continue
		}
		// Verify selected passage against disk before returning!
		if !verifyCandidateOnDisk(db, vault, &cand, allQueryTerms) {
			continue
		}
		perPage[cand.Path]++
		filtered = append(filtered, cand)
		if len(filtered) >= opts.Cursor+opts.Limit+1 {
			break
		}
	}

	// Optional bounded 1-hop relationship expansion (at most 1 linked evidence passage)
	if opts.Include1Hop && len(filtered) > 0 && len(filtered) < opts.Cursor+opts.Limit {
		topPath := filtered[0].Path
		lRows, err := db.Query(`
			SELECT dst_path, rel_type FROM links
			WHERE src_path = ? AND dst_path != ?
			ORDER BY CASE rel_type WHEN 'based_on' THEN 1 WHEN 'derived_from' THEN 2 WHEN 'depends_on' THEN 3 WHEN 'supports' THEN 4 ELSE 5 END
			LIMIT 2`, topPath, topPath)
		if err == nil {
			type linkRec struct {
				dst     string
				relType string
			}
			var links []linkRec
			for lRows.Next() {
				var lr linkRec
				if lRows.Scan(&lr.dst, &lr.relType) == nil {
					links = append(links, lr)
				}
			}
			_ = lRows.Close()
			for _, lk := range links {
				dst, relType := lk.dst, lk.relType
				if perPage[dst] > 0 {
					continue
				}
				var lr PassageResult
				var lBody string
				var lHist int
				err := db.QueryRow(`
					SELECT s.section_id, s.path, s.locator, s.line_start, s.line_end,
					       d.title, s.heading_path, s.body, s.content_hash,
					       d.project, d.doc_type, d.status, s.effective_date,
					       d.freshness_status, s.is_historical
					FROM sections s JOIN documents d ON d.path = s.path
					WHERE s.path = ? ORDER BY s.section_index ASC LIMIT 1`, dst).Scan(
					&lr.SectionID, &lr.Path, &lr.Locator, &lr.LineStart, &lr.LineEnd,
					&lr.Title, &lr.HeadingPath, &lBody, &lr.ContentHash,
					&lr.Project, &lr.DocType, &lr.Status, &lr.EffectiveDate,
					&lr.FreshnessStatus, &lHist,
				)
				if err != nil {
					continue
				}
				if opts.SeenPassages != nil && opts.SeenPassages[lr.SectionID] == lr.ContentHash {
					continue
				}
				lr.IsHistorical = lHist == 1
				lr.Score = math.Round(filtered[0].Score*0.65*10000) / 10000
				lr.Snippet = compactSnippet(lBody, allQueryTerms, 200)
				lr.ExpandedVia = relType + ":" + topPath
				if verifyCandidateOnDisk(db, vault, &lr, allQueryTerms) {
					filtered = append(filtered, lr)
					perPage[dst]++
					break
				}
			}
		}
	}

	// Pagination
	startIdx := opts.Cursor
	if startIdx > len(filtered) {
		startIdx = len(filtered)
	}
	endIdx := startIdx + opts.Limit
	truncated := false
	nextCursor := 0
	if endIdx < len(filtered) {
		truncated = true
		nextCursor = endIdx
	} else {
		endIdx = len(filtered)
	}

	return &SearchResponse{
		Query:       queryText,
		Mode:        mode,
		InferredPrj: qa.InferredProject,
		Results:     filtered[startIdx:endIdx],
		Truncated:   truncated,
		NextCursor:  nextCursor,
		Sync:        syncInfo,
	}, nil
}

// verifyCandidateOnDisk checks disk stat against SQLite; if modified, reindexes immediately and refreshes snippet.
func verifyCandidateOnDisk(db *sql.DB, vault string, cand *PassageResult, terms []string) bool {
	full := filepath.Join(vault, filepath.FromSlash(cand.Path))
	info, err := os.Stat(full)
	if err != nil {
		if os.IsNotExist(err) {
			deleteDocument(db, cand.Path)
		}
		return false
	}
	var dbMtime, dbSize int64
	if err := db.QueryRow("SELECT mtime_ns, size FROM documents WHERE path = ?", cand.Path).Scan(&dbMtime, &dbSize); err != nil {
		return false
	}
	if info.ModTime().UnixNano() == dbMtime && info.Size() == dbSize {
		return true
	}
	// External modification detected on selected passage! Open RW handle and reindex immediately.
	w := db
	if _, probeErr := db.Exec("CREATE TEMP TABLE IF NOT EXISTS _rw_probe(x INT)"); probeErr != nil {
		rw, rwErr := openRW(vault)
		if rwErr != nil {
			return false
		}
		defer rw.Close()
		w = rw
	}
	if err := reindexSingleFile(w, vault, cand.Path); err != nil {
		return false
	}
	var body string
	err = w.QueryRow(`
		SELECT s.section_id, s.locator, s.line_start, s.line_end, d.title, s.heading_path, s.body, s.content_hash, d.freshness_status
		FROM sections s JOIN documents d ON d.path = s.path
		WHERE s.section_id = ?`, cand.SectionID).Scan(
		&cand.SectionID, &cand.Locator, &cand.LineStart, &cand.LineEnd,
		&cand.Title, &cand.HeadingPath, &body, &cand.ContentHash, &cand.FreshnessStatus,
	)
	if err != nil {
		// Section anchor changed; fall back to first section of refreshed file.
		err = w.QueryRow(`
			SELECT s.section_id, s.locator, s.line_start, s.line_end, d.title, s.heading_path, s.body, s.content_hash, d.freshness_status
			FROM sections s JOIN documents d ON d.path = s.path
			WHERE s.path = ? ORDER BY s.section_index ASC LIMIT 1`, cand.Path).Scan(
			&cand.SectionID, &cand.Locator, &cand.LineStart, &cand.LineEnd,
			&cand.Title, &cand.HeadingPath, &body, &cand.ContentHash, &cand.FreshnessStatus,
		)
		if err != nil {
			return false
		}
	}
	cand.Snippet = compactSnippet(body, terms, 240)
	return true
}

// Timeline enumerates indexed dated events in chronological order with pagination and gap detection.
func Timeline(db *sql.DB, vault, project, fromDate, toDate string, limit, cursor int) (*TimelineResponse, error) {
	if limit <= 0 {
		limit = 15
	}
	syncInfo := BoundedSync(db, vault)
	where := "WHERE 1=1"
	var args []any
	if project != "" {
		where += " AND t.project = ?"
		args = append(args, project)
	}
	if fromDate != "" {
		where += " AND t.event_date >= ?"
		args = append(args, fromDate)
	}
	if toDate != "" {
		where += " AND t.event_date <= ?"
		args = append(args, toDate)
	}

	var total int
	_ = db.QueryRow("SELECT COUNT(*) FROM timeline_events t "+where, args...).Scan(&total)
	if total == 0 {
		return &TimelineResponse{
			Supported:    false,
			TotalMatched: 0,
			Events:       []TimelineEvent{},
			Sync:         syncInfo,
		}, nil
	}

	// Collect distinct YYYY-MM to detect missing monthly gaps across the matched span.
	var months []string
	if mRows, err := db.Query("SELECT DISTINCT substr(t.event_date, 1, 7) AS ym FROM timeline_events t "+where+" ORDER BY ym ASC", args...); err == nil {
		for mRows.Next() {
			var ym string
			if mRows.Scan(&ym) == nil && len(ym) == 7 {
				months = append(months, ym)
			}
		}
		_ = mRows.Close()
	}
	missing := detectMonthGaps(months)

	qArgs := append(append([]any(nil), args...), limit+1, cursor)
	rows, err := db.Query(`
		SELECT t.event_date, t.path, t.section_id, COALESCE(s.locator, t.section_id), t.project, t.summary, t.status
		FROM timeline_events t
		LEFT JOIN sections s ON s.section_id = t.section_id
		`+where+`
		ORDER BY t.event_date ASC, t.path ASC
		LIMIT ? OFFSET ?`, qArgs...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var events []TimelineEvent
	for rows.Next() {
		var ev TimelineEvent
		if rows.Scan(&ev.EventDate, &ev.Path, &ev.SectionID, &ev.Locator, &ev.Project, &ev.Summary, &ev.Status) == nil {
			ev.Conflict = strings.EqualFold(ev.Status, "conflict")
			events = append(events, ev)
		}
	}
	truncated := false
	nextCursor := 0
	if len(events) > limit {
		truncated = true
		events = events[:limit]
		nextCursor = cursor + limit
	}
	return &TimelineResponse{
		Supported:      true,
		TotalMatched:   total,
		Events:         events,
		MissingPeriods: missing,
		Truncated:      truncated,
		NextCursor:     nextCursor,
		Sync:           syncInfo,
	}, nil
}

func detectMonthGaps(months []string) []string {
	if len(months) < 2 {
		return nil
	}
	parseYM := func(s string) (int, int, bool) {
		if len(s) != 7 || s[4] != '-' {
			return 0, 0, false
		}
		y, err1 := strconv.Atoi(s[:4])
		m, err2 := strconv.Atoi(s[5:7])
		if err1 != nil || err2 != nil || m < 1 || m > 12 {
			return 0, 0, false
		}
		return y, m, true
	}
	var gaps []string
	for i := 1; i < len(months); i++ {
		y1, m1, ok1 := parseYM(months[i-1])
		y2, m2, ok2 := parseYM(months[i])
		if !ok1 || !ok2 {
			continue
		}
		diff := (y2-y1)*12 + (m2 - m1)
		if diff > 1 && diff <= 24 {
			// Record gap range
			ny, nm := y1, m1+1
			if nm > 12 {
				nm = 1
				ny++
			}
			py, pm := y2, m2-1
			if pm < 1 {
				pm = 12
				py--
			}
			startStr := fmt.Sprintf("%04d-%02d", ny, nm)
			endStr := fmt.Sprintf("%04d-%02d", py, pm)
			if startStr == endStr {
				gaps = append(gaps, startStr)
			} else {
				gaps = append(gaps, startStr+".."+endStr)
			}
		}
	}
	return gaps
}
