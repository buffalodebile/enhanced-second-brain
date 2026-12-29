package hooks

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/buffalodebile/enhanced-second-brain/native/internal/gating"
	"github.com/buffalodebile/enhanced-second-brain/native/internal/index"
)

var ErrNeedsPythonMaintenance = errors.New("maintenance reconcile or archive due; delegate to python")

type MaintenanceState struct {
	Version             int    `json:"version"`
	TotalTurns          int    `json:"total_turns"`
	TurnsSinceReconcile int    `json:"turns_since_reconcile"`
	LastReconciledAt    string `json:"last_reconciled_at"`
	LastArchiveReviewAt string `json:"last_archive_review_at"`
	LastBackupAt        string `json:"last_backup_at"`
}

type SessionState struct {
	Current  string `json:"current,omitempty"`
	EventKey string `json:"event_key,omitempty"`
}

type TurnState struct {
	TurnID     string `json:"turn_id"`
	Status     string `json:"status"`
	Reminded   bool   `json:"reminded"`
	SessionKey string `json:"session_key"`
}

type SessionMem struct {
	SessionIDHash  string            `json:"session_id_hash"`
	TurnID         string            `json:"turn_id"`
	SeenPassages   map[string]string `json:"seen_passages"`
	SeenQueries    []string          `json:"seen_queries"`
	TurnTokensUsed int               `json:"turn_tokens_used"`
	TurnTokenCap   int               `json:"turn_token_cap"`
}

func shaHex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func newUUIDHex() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func writeJSONFast(path string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	data = append(data, '\n')
	if err := os.WriteFile(path, data, 0o644); err != nil {
		if mkErr := os.MkdirAll(filepath.Dir(path), 0o755); mkErr != nil {
			return mkErr
		}
		return os.WriteFile(path, data, 0o644)
	}
	return nil
}

func atomicWriteJSON(path string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp := path + ".tmp-" + newUUIDHex()[:8]
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		if mkErr := os.MkdirAll(filepath.Dir(path), 0o755); mkErr != nil {
			return mkErr
		}
		if err2 := os.WriteFile(tmp, data, 0o644); err2 != nil {
			return err2
		}
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}

func readJSON(path string, dst any) bool {
	data, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	return json.Unmarshal(data, dst) == nil
}

func cacheRoot(vault string) string {
	return filepath.Join(vault, "_meta", "cache", "hooks")
}

func turnPath(vault, turnID string) string {
	return filepath.Join(cacheRoot(vault), "turns", shaHex(turnID)+".json")
}

func sessionPath(vault, provider, sessionID string) string {
	return filepath.Join(cacheRoot(vault), "sessions", shaHex(provider+":"+sessionID)+".json")
}

func sessionMemPath(vault, sessionID string) string {
	return filepath.Join(cacheRoot(vault), "session_mem", shaHex(sessionID)+".json")
}

func addPending(vault, turnID, reason string) {
	p := filepath.Join(cacheRoot(vault), "pending.json")
	entries := map[string]string{}
	_ = readJSON(p, &entries)
	if reason == "" {
		delete(entries, turnID)
	} else {
		entries[turnID] = reason
	}
	_ = atomicWriteJSON(p, entries)
}

func readPending(vault string) map[string]string {
	p := filepath.Join(cacheRoot(vault), "pending.json")
	entries := map[string]string{}
	_ = readJSON(p, &entries)
	return entries
}

func advanceMaintenanceFast(vault string) (int, error) {
	p := filepath.Join(vault, "_meta", "maintenance.json")
	now := time.Now().UTC()
	nowStr := now.Format(time.RFC3339)
	st := MaintenanceState{
		Version:             1,
		LastReconciledAt:    nowStr,
		LastArchiveReviewAt: nowStr,
		LastBackupAt:        nowStr,
	}
	if !readJSON(p, &st) {
		st.TotalTurns = 1
		st.TurnsSinceReconcile = 1
		_ = writeJSONFast(p, st)
		return st.TotalTurns, nil
	}
	st.TotalTurns++
	st.TurnsSinceReconcile++
	// Check default cadence (24h / 50 turns, 30d archive). If due, let Python run full reconcile.
	lastRec, err1 := time.Parse(time.RFC3339, strings.ReplaceAll(st.LastReconciledAt, "Z", "+00:00"))
	lastArch, err2 := time.Parse(time.RFC3339, strings.ReplaceAll(st.LastArchiveReviewAt, "Z", "+00:00"))
	if st.TurnsSinceReconcile >= 50 || err1 != nil || now.Sub(lastRec) >= 24*time.Hour {
		return 0, ErrNeedsPythonMaintenance
	}
	if err2 != nil || now.Sub(lastArch) >= 30*24*time.Hour {
		return 0, ErrNeedsPythonMaintenance
	}
	_ = writeJSONFast(p, st)
	return st.TotalTurns, nil
}

func recordUsageInjected(vault string, paths []string) {
	if len(paths) == 0 {
		return
	}
	ledger := filepath.Join(vault, "_meta", "usage.jsonl")
	_ = os.MkdirAll(filepath.Dir(ledger), 0o755)
	f, err := os.OpenFile(ledger, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	defer f.Close()
	stamp := time.Now().UTC().Format(time.RFC3339)
	for _, p := range paths {
		line, _ := json.Marshal(map[string]any{
			"at":     stamp,
			"event":  "injected",
			"path":   p,
			"weight": 0.25,
		})
		_, _ = f.Write(append(line, '\n'))
	}
}

func shortFreshness(status string) string {
	switch strings.ToLower(status) {
	case "fresh":
		return "fresh"
	case "historical":
		return "hist"
	case "stale":
		return "stale"
	case "conflict":
		return "conflict"
	case "unavailable":
		return "unavail"
	default:
		return "unk"
	}
}

// FormatCompactContext builds a <= 300 token hook payload, reserving protocol space first.
func FormatCompactContext(turnID string, pending map[string]string, passages []index.PassageResult, doNotRemember bool, unavailable bool) (string, []index.PassageResult) {
	var headerParts []string
	headerParts = append(headerParts, fmt.Sprintf("ESB capture turn: %s.", turnID))
	if doNotRemember {
		headerParts = append(headerParts, "User requested no memory capture (submit empty checkpoint).")
	}
	if len(pending) > 0 {
		keys := make([]string, 0, len(pending))
		for k := range pending {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		latest := keys[len(keys)-1]
		if len(keys) == 1 {
			headerParts = append(headerParts, fmt.Sprintf("Pending:1 (%s).", latest))
		} else {
			headerParts = append(headerParts, fmt.Sprintf("Pending:%d (latest %s).", len(keys), latest))
		}
	}
	if unavailable {
		headerParts = append(headerParts, "Index unavailable; proceed without memory.")
		return strings.Join(headerParts, " "), nil
	}

	needsVerify := false
	for _, p := range passages {
		sf := shortFreshness(p.FreshnessStatus)
		if sf == "unk" || sf == "stale" || sf == "conflict" || sf == "unavail" {
			needsVerify = true
			break
		}
	}
	if needsVerify && len(passages) > 0 {
		headerParts = append(headerParts, "Verify stale/unk claims before asserting.")
	}

	header := strings.Join(headerParts, " ")
	capTokens := gating.DefaultAutoTokenCap
	used := gating.EstimateTokens(header)
	if len(passages) == 0 || used >= capTokens-12 {
		return header, nil
	}

	var lines []string
	lines = append(lines, header)
	var included []index.PassageResult
	maxPassages := 3
	if len(passages) < maxPassages {
		maxPassages = len(passages)
	}

	for i := 0; i < maxPassages; i++ {
		p := passages[i]
		remaining := capTokens - used - 2
		if remaining < 18 {
			break
		}
		loc := fmt.Sprintf("[%d] %s (L%d-%d) [%s] %s: ", i+1, p.Locator, p.LineStart, p.LineEnd, shortFreshness(p.FreshnessStatus), p.Title)
		if p.ExpandedVia != "" {
			loc = fmt.Sprintf("[%d] %s (L%d-%d) [%s,linked] %s: ", i+1, p.Locator, p.LineStart, p.LineEnd, shortFreshness(p.FreshnessStatus), p.Title)
		}
		locTokens := gating.EstimateTokens(loc)
		if locTokens >= remaining-4 {
			// Compact locator if title/path is very long
			loc = fmt.Sprintf("[%d] %s [%s]: ", i+1, p.Path, shortFreshness(p.FreshnessStatus))
			locTokens = gating.EstimateTokens(loc)
			if locTokens >= remaining-4 {
				break
			}
		}
		snipBudget := remaining - locTokens
		// Give each passage a fair slice so up to 3 distinct hits can fit cleanly.
		slotsLeft := maxPassages - i
		if slotsLeft > 1 {
			fair := (remaining / slotsLeft) - locTokens
			if fair > 18 && fair < snipBudget {
				snipBudget = fair
			}
		}
		snip := gating.TruncateToTokens(p.Snippet, snipBudget)
		line := loc + snip
		lineTokens := gating.EstimateTokens("\n" + line)
		if used+lineTokens > capTokens {
			snip = gating.TruncateToTokens(p.Snippet, snipBudget-4)
			line = loc + snip
			lineTokens = gating.EstimateTokens("\n" + line)
			if used+lineTokens > capTokens {
				break
			}
		}
		lines = append(lines, line)
		used += lineTokens
		included = append(included, p)
	}
	return strings.Join(lines, "\n"), included
}

func nativeWrap(provider, event string, result map[string]any) map[string]any {
	if provider == "generic" {
		return result
	}
	out := map[string]any{}
	if w, ok := result["warning"].(string); ok && w != "" {
		out["systemMessage"] = w
	}
	if event == "begin" {
		out["hookSpecificOutput"] = map[string]any{
			"hookEventName":     "UserPromptSubmit",
			"additionalContext": result["context"],
		}
	}
	if act, _ := result["action"].(string); act == "continue" {
		out["decision"] = "block"
		out["reason"] = result["reason"]
	}
	return out
}

func Run(vault, provider string, payload map[string]any) (map[string]any, error) {
	sessionID, _ := payload["session_id"].(string)
	if sessionID == "" {
		return nil, errors.New("Hook event requires a nonempty session_id")
	}
	var event string
	if provider == "generic" {
		event, _ = payload["event"].(string)
	} else {
		hookName, _ := payload["hook_event_name"].(string)
		switch hookName {
		case "UserPromptSubmit":
			event = "begin"
		case "Stop":
			event = "end"
		case "SessionEnd":
			event = "session_end"
		}
	}
	if event != "begin" && event != "end" && event != "session_end" {
		return nil, errors.New("Unsupported hook event")
	}

	sPath := sessionPath(vault, provider, sessionID)
	var session SessionState
	_ = readJSON(sPath, &session)
	sessionKey := shaHex(provider + ":" + sessionID)
	current := session.Current

	if event == "begin" {
		prompt, _ := payload["prompt"].(string)
		technical := current != "" && strings.HasPrefix(prompt, fmt.Sprintf("ESB capture continuation %s:", current))
		eventID, _ := payload["event_id"].(string)
		if eventID == "" {
			eventID, _ = payload["turn_id"].(string)
		}
		if provider == "generic" && eventID == "" {
			return nil, errors.New("Generic begin requires event_id or turn_id")
		}
		if eventID == "" {
			transcript, _ := payload["transcript_path"].(string)
			pos := ""
			if transcript != "" {
				if st, err := os.Stat(transcript); err == nil {
					pos = fmt.Sprintf("%d:%d", st.Size(), st.ModTime().UnixNano())
				}
			}
			if pos != "" {
				eventID = shaHex(prompt + ":" + pos)
			} else {
				eventID = newUUIDHex()
			}
		}
		eventKey := shaHex(eventID)
		ePath := filepath.Join(cacheRoot(vault), "events", shaHex(sessionKey+eventKey)+".json")
		var seen map[string]string
		hasSeen := readJSON(ePath, &seen)

		var token string
		var passages []index.PassageResult
		var unavailable bool
		decision := gating.ClassifyPrompt(prompt)

		if technical || hasSeen {
			if technical {
				token = current
			} else {
				token = seen["turn_id"]
			}
		} else {
			if current != "" {
				var prevTurn TurnState
				if readJSON(turnPath(vault, current), &prevTurn) && prevTurn.Status != "complete" {
					addPending(vault, current, "Interrupted or unfinished capture")
				}
			}
			// Advance maintenance fast; if reconcile/archive due, delegate whole begin to Python cleanly!
			if _, err := advanceMaintenanceFast(vault); errors.Is(err, ErrNeedsPythonMaintenance) {
				return nil, ErrNeedsPythonMaintenance
			}

			token = newUUIDHex()
			session.Current = token
			session.EventKey = eventKey

			// Overlap independent hook-state file writes concurrently with SQLite retrieval
			// to minimize NTFS / antivirus latency on Windows.
			var wg sync.WaitGroup
			tState := TurnState{
				TurnID:     token,
				Status:     "open",
				Reminded:   false,
				SessionKey: sessionKey,
			}
			sCopy := session
			wg.Add(3)
			go func() { defer wg.Done(); _ = writeJSONFast(turnPath(vault, token), tState) }()
			go func() { defer wg.Done(); _ = writeJSONFast(sPath, sCopy) }()
			go func() { defer wg.Done(); _ = writeJSONFast(ePath, map[string]string{"turn_id": token}) }()

			if decision.Retrieve {
				var sm SessionMem
				smPath := sessionMemPath(vault, sessionID)
				if !readJSON(smPath, &sm) || sm.SeenPassages == nil {
					sm = SessionMem{
						SessionIDHash: shaHex(sessionID),
						SeenPassages:  map[string]string{},
						TurnTokenCap:  gating.DefaultTurnTokenCap,
					}
				}
				sm.TurnID = token
				sm.TurnTokensUsed = 0

				db, err := index.Open(vault)
				if errors.Is(err, index.ErrIndexNotReady) {
					unavailable = true
				} else if err != nil {
					unavailable = true
				} else {
					defer db.Close()
					resp, sErr := index.Search(db, vault, prompt, index.SearchOptions{
						Limit:        3,
						MaxPerPage:   1,
						Include1Hop:  true,
						SeenPassages: sm.SeenPassages,
					})
					if sErr != nil {
						unavailable = true
					} else {
						passages = resp.Results
					}
				}

				pending := readPending(vault)
				text, included := FormatCompactContext(token, pending, passages, decision.DoNotRemember, unavailable)
				if len(included) > 0 {
					var injectedPaths []string
					for _, p := range included {
						sm.SeenPassages[p.SectionID] = p.ContentHash
						injectedPaths = append(injectedPaths, p.Path)
					}
					sm.SeenQueries = append(sm.SeenQueries, shaHex(gating.FoldASCII(prompt)))
					if len(sm.SeenQueries) > 32 {
						sm.SeenQueries = sm.SeenQueries[len(sm.SeenQueries)-32:]
					}
					sm.TurnTokensUsed = gating.EstimateTokens(text)
					wg.Add(2)
					go func() { defer wg.Done(); _ = writeJSONFast(smPath, sm) }()
					go func() { defer wg.Done(); recordUsageInjected(vault, injectedPaths) }()
				}
				wg.Wait()
				return nativeWrap(provider, event, map[string]any{
					"action":  "allow",
					"turn_id": token,
					"context": text,
				}), nil
			}
			wg.Wait()
		}
		pending := readPending(vault)
		text, _ := FormatCompactContext(token, pending, nil, decision.DoNotRemember, false)
		return nativeWrap(provider, event, map[string]any{
			"action":  "allow",
			"turn_id": token,
			"context": text,
		}), nil
	}

	// end / session_end — pure O(1) JSON state check, zero SQLite/vault work!
	if provider == "generic" {
		if tid, ok := payload["turn_id"].(string); ok && tid != "" {
			current = tid
		}
	} else if provider == "codex" {
		if tid, ok := payload["turn_id"].(string); ok && tid != "" {
			ePath := filepath.Join(cacheRoot(vault), "events", shaHex(sessionKey+shaHex(tid))+".json")
			var seen map[string]string
			if readJSON(ePath, &seen) && seen["turn_id"] != "" {
				current = seen["turn_id"]
			}
		}
	}
	if current == "" {
		return nativeWrap(provider, event, map[string]any{"action": "allow"}), nil
	}
	tPath := turnPath(vault, current)
	var state TurnState
	if !readJSON(tPath, &state) || state.TurnID != current {
		return nil, errors.New("Unknown capture turn")
	}
	if state.SessionKey != sessionKey {
		return nil, errors.New("Capture turn does not belong to this session")
	}
	if state.Status == "complete" {
		return nativeWrap(provider, event, map[string]any{"action": "allow", "turn_id": current}), nil
	}
	stopActive, _ := payload["stop_hook_active"].(bool)
	if event == "end" && !state.Reminded && !stopActive {
		state.Reminded = true
		_ = atomicWriteJSON(tPath, state)
		reason := fmt.Sprintf("ESB capture continuation %s: submit checkpoint complete (empty updates valid). Only reminder.", current)
		return nativeWrap(provider, event, map[string]any{
			"action":  "continue",
			"turn_id": current,
			"reason":  reason,
		}), nil
	}
	addPending(vault, current, "Capture incomplete after reminder or session closure")
	return nativeWrap(provider, event, map[string]any{
		"action":  "allow",
		"turn_id": current,
		"warning": "Enhanced Second Brain: capture remains unfinished; it will be reported at the next prompt.",
	}), nil
}
