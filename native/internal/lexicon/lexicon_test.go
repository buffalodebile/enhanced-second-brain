package lexicon

import "testing"

func TestAnalyzeQueryFRtoEN(t *testing.T) {
	q := AnalyzeQuery("Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?", []string{"unicorn-screener", "finance-backtest"})
	if q.InferredProject != "unicorn-screener" {
		t.Fatalf("expected inferred project unicorn-screener, got %q", q.InferredProject)
	}
	if !q.WantsRejected {
		t.Fatalf("expected wants_rejected=true")
	}
	foundReject := false
	for _, s := range q.ExpandedTerms {
		if s == "reject" || s == "rejected" || s == "discard" {
			foundReject = true
		}
	}
	if !foundReject {
		t.Fatalf("expected bilingual reject/discard expansion, got %v", q.ExpandedTerms)
	}
}

func TestAnalyzeQueryHistoricalAndExact(t *testing.T) {
	h := AnalyzeQuery("What did we think in June?", nil)
	if h.Mode != "historical" {
		t.Fatalf("expected historical mode, got %q", h.Mode)
	}
	if len(h.TemporalMonths) == 0 || h.TemporalMonths[0] != "06" {
		t.Fatalf("expected month 06, got %v", h.TemporalMonths)
	}

	e := AnalyzeQuery("ERR_4091_TIMEOUT", nil)
	if e.Mode != "exact" || len(e.ExactIdentifiers) == 0 {
		t.Fatalf("expected exact mode with identifier, got %+v", e)
	}

	tl := AnalyzeQuery("Show full timeline of deployments", nil)
	if tl.Mode != "timeline" {
		t.Fatalf("expected timeline mode, got %q", tl.Mode)
	}
}
