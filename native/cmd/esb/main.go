package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/buffalodebile/enhanced-second-brain/native/internal/fallback"
	"github.com/buffalodebile/enhanced-second-brain/native/internal/gating"
	"github.com/buffalodebile/enhanced-second-brain/native/internal/hooks"
	"github.com/buffalodebile/enhanced-second-brain/native/internal/index"
)

const Version = "0.10.0"

func writeJSON(v any) {
	enc := json.NewEncoder(os.Stdout)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	_ = enc.Encode(v)
}

func resolveVault(explicit string) (string, bool) {
	raw := explicit
	if raw == "" {
		raw = os.Getenv("ESB_VAULT_PATH")
	}
	if raw == "" {
		return "", false
	}
	abs, err := filepath.Abs(raw)
	if err != nil {
		return "", false
	}
	info, err := os.Stat(abs)
	if err != nil || !info.IsDir() {
		return "", false
	}
	return abs, true
}

func handleHook(vault string, args []string) (int, bool) {
	if len(args) < 2 || args[0] != "run" {
		return 0, false
	}
	provider := ""
	for i := 1; i < len(args); i++ {
		if args[i] == "--provider" && i+1 < len(args) {
			provider = args[i+1]
			i++
		}
	}
	if provider != "codex" && provider != "claude" && provider != "generic" {
		return 0, false
	}
	raw, err := io.ReadAll(io.LimitReader(os.Stdin, 1_000_001))
	if err != nil {
		warn := "Enhanced Second Brain hook failed; inspect hooks status and recover unfinished checkpoints."
		if provider == "generic" {
			writeJSON(map[string]any{"action": "allow", "warning": warn})
		} else {
			writeJSON(map[string]any{"systemMessage": warn})
		}
		return 0, true
	}
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil || payload == nil {
		warn := "Enhanced Second Brain hook failed; inspect hooks status and recover unfinished checkpoints."
		if provider == "generic" {
			writeJSON(map[string]any{"action": "allow", "warning": warn})
		} else {
			writeJSON(map[string]any{"systemMessage": warn})
		}
		return 0, true
	}

	res, err := hooks.Run(vault, provider, payload)
	if errors.Is(err, hooks.ErrNeedsPythonMaintenance) {
		// Re-run via Python worker feeding the exact stdin bytes we already read!
		return runPythonWithStdin(os.Args[1:], raw), true
	}
	if err != nil {
		warn := "Enhanced Second Brain hook failed; inspect hooks status and recover unfinished checkpoints."
		if provider == "generic" {
			writeJSON(map[string]any{"action": "allow", "warning": warn})
		} else {
			writeJSON(map[string]any{"systemMessage": warn})
		}
		return 0, true
	}
	writeJSON(res)
	return 0, true
}

func runPythonWithStdin(args []string, stdinBytes []byte) int {
	// Write stdin to a pipe for the companion Python worker.
	worker, prefix, err := fallback.FindPythonWorker()
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 2
	}
	r, w, err := os.Pipe()
	if err != nil {
		return fallback.Run(args)
	}
	go func() {
		_, _ = w.Write(stdinBytes)
		_ = w.Close()
	}()
	origStdin := os.Stdin
	os.Stdin = r
	code := fallback.Run(args)
	os.Stdin = origStdin
	_ = r.Close()
	_ = worker
	_ = prefix
	return code
}

func handleSearch(vault string, args []string) (int, bool) {
	opts := index.SearchOptions{Limit: 5, MaxPerPage: 2, Include1Hop: true}
	var queryParts []string
	budgetCap := gating.DefaultTurnTokenCap
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--limit":
			if i+1 < len(args) {
				if v, err := strconv.Atoi(args[i+1]); err == nil && v > 0 {
					opts.Limit = v
				}
				i++
			}
		case "--project":
			if i+1 < len(args) {
				opts.Project = args[i+1]
				i++
			}
		case "--type":
			if i+1 < len(args) {
				opts.DocType = args[i+1]
				i++
			}
		case "--mode":
			if i+1 < len(args) {
				opts.Mode = args[i+1]
				i++
			}
		case "--cursor":
			if i+1 < len(args) {
				if v, err := strconv.Atoi(args[i+1]); err == nil && v >= 0 {
					opts.Cursor = v
				}
				i++
			}
		case "--budget":
			if i+1 < len(args) {
				if v, err := strconv.Atoi(args[i+1]); err == nil && v > 0 {
					budgetCap = v
				}
				i++
			}
		case "--semantic", "--session", "--reset-session":
			// Delegate semantic or stateful session flags to Python
			return 0, false
		default:
			if strings.HasPrefix(args[i], "-") {
				return 0, false
			}
			queryParts = append(queryParts, args[i])
		}
	}
	if len(queryParts) == 0 {
		return 0, false
	}
	db, err := index.Open(vault)
	if err != nil {
		return 0, false
	}
	defer db.Close()

	resp, err := index.Search(db, vault, strings.Join(queryParts, " "), opts)
	if err != nil {
		return 0, false
	}
	// Enforce ordinary-turn token budget cap unless mode == deep
	if opts.Mode != "deep" && budgetCap > 0 {
		used := 40
		var capped []index.PassageResult
		for _, r := range resp.Results {
			cost := gating.EstimateTokens(r.Locator + " " + r.Title + " " + r.Snippet)
			if used+cost > budgetCap && len(capped) > 0 {
				resp.Truncated = true
				resp.NextCursor = opts.Cursor + len(capped)
				break
			}
			used += cost
			capped = append(capped, r)
		}
		resp.Results = capped
	}
	writeJSON(resp)
	return 0, true
}

func handleTimeline(vault string, args []string) (int, bool) {
	project, fromDate, toDate := "", "", ""
	limit, cursor := 15, 0
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--project":
			if i+1 < len(args) {
				project = args[i+1]
				i++
			}
		case "--from":
			if i+1 < len(args) {
				fromDate = args[i+1]
				i++
			}
		case "--to":
			if i+1 < len(args) {
				toDate = args[i+1]
				i++
			}
		case "--limit":
			if i+1 < len(args) {
				if v, err := strconv.Atoi(args[i+1]); err == nil && v > 0 {
					limit = v
				}
				i++
			}
		case "--cursor":
			if i+1 < len(args) {
				if v, err := strconv.Atoi(args[i+1]); err == nil && v >= 0 {
					cursor = v
				}
				i++
			}
		default:
			if strings.HasPrefix(args[i], "-") {
				return 0, false
			}
		}
	}
	db, err := index.Open(vault)
	if err != nil {
		return 0, false
	}
	defer db.Close()
	resp, err := index.Timeline(db, vault, project, fromDate, toDate, limit, cursor)
	if err != nil {
		return 0, false
	}
	writeJSON(resp)
	return 0, true
}

func handleSectionRead(vault string, args []string) (int, bool) {
	if len(args) < 2 || args[0] != "read" {
		return 0, false
	}
	// Only intercept explicit --section or --lines compact reads in Go; full `page read`
	// needs full OKF metadata + transitive freshness assessment in Python.
	relPath := ""
	sectionAnchor := ""
	wantLinks := false
	for i := 1; i < len(args); i++ {
		switch args[i] {
		case "--section":
			if i+1 < len(args) {
				sectionAnchor = args[i+1]
				i++
			}
		case "--links":
			wantLinks = true
		default:
			if strings.HasPrefix(args[i], "-") {
				return 0, false
			}
			relPath = args[i]
		}
	}
	if relPath == "" || sectionAnchor == "" {
		return 0, false
	}
	db, err := index.Open(vault)
	if err != nil {
		return 0, false
	}
	defer db.Close()

	norm := strings.TrimPrefix(filepath.ToSlash(relPath), "./")
	secID := norm + "#" + strings.TrimPrefix(sectionAnchor, "#")
	var heading, locator, body, contentHash, effDate string
	var lStart, lEnd int
	err = db.QueryRow(`
		SELECT heading_path, locator, line_start, line_end, body, content_hash, effective_date
		FROM sections WHERE section_id = ? OR (path = ? AND lower(heading) = lower(?))
		LIMIT 1`, secID, norm, sectionAnchor).Scan(&heading, &locator, &lStart, &lEnd, &body, &contentHash, &effDate)
	if err != nil {
		return 0, false
	}
	full := filepath.Join(vault, filepath.FromSlash(norm))
	rawBytes, err := os.ReadFile(full)
	if err != nil {
		return 0, false
	}
	sum := sha256.Sum256(rawBytes)
	out := map[string]any{
		"path":           norm,
		"locator":        locator,
		"heading_path":   heading,
		"line_start":     lStart,
		"line_end":       lEnd,
		"body":           body,
		"section_sha256": contentHash,
		"sha256":         hex.EncodeToString(sum[:]),
		"effective_date": effDate,
	}
	if wantLinks {
		var links []map[string]string
		if rows, err := db.Query("SELECT dst_path, rel_type FROM links WHERE src_path = ? LIMIT 8", norm); err == nil {
			for rows.Next() {
				var dst, rt string
				if rows.Scan(&dst, &rt) == nil {
					links = append(links, map[string]string{"target": dst, "type": rt})
				}
			}
			_ = rows.Close()
		}
		out["links"] = links
	}
	writeJSON(out)
	return 0, true
}

func main() {
	args := os.Args[1:]
	if len(args) == 1 && args[0] == "--version" {
		fmt.Println(Version)
		os.Exit(0)
	}

	vaultArg := ""
	rest := make([]string, 0, len(args))
	for i := 0; i < len(args); i++ {
		if args[i] == "--vault" && i+1 < len(args) {
			vaultArg = args[i+1]
			i++
		} else if strings.HasPrefix(args[i], "--vault=") {
			vaultArg = strings.TrimPrefix(args[i], "--vault=")
		} else {
			rest = append(rest, args[i])
		}
	}

	if vault, ok := resolveVault(vaultArg); ok && len(rest) > 0 {
		switch rest[0] {
		case "hook":
			if code, handled := handleHook(vault, rest[1:]); handled {
				os.Exit(code)
			}
		case "search":
			if code, handled := handleSearch(vault, rest[1:]); handled {
				os.Exit(code)
			}
		case "timeline":
			if code, handled := handleTimeline(vault, rest[1:]); handled {
				os.Exit(code)
			}
		case "page":
			if code, handled := handleSectionRead(vault, rest[1:]); handled {
				os.Exit(code)
			}
		}
	}

	os.Exit(fallback.Run(args))
}
