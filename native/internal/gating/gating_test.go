package gating

import "testing"

func TestClassifyPrompt(t *testing.T) {
	skip := []string{"thanks", "Merci beaucoup!", "ok", "parfait", "got it", "   ", "👍", "oui", "sounds good"}
	for _, p := range skip {
		dec := ClassifyPrompt(p)
		if dec.Retrieve {
			t.Errorf("expected skip for %q, got retrieve (%+v)", p, dec)
		}
	}
	keep := []string{
		"Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
		"What did we think in June?",
		"ERR_4091",
		"reranker",
		"src/enhanced_second_brain/index.py",
		"ok?",
		"thanks, can we check Unicorn Screener latency",
	}
	for _, p := range keep {
		dec := ClassifyPrompt(p)
		if !dec.Retrieve {
			t.Errorf("expected retrieve for %q, got skip (%+v)", p, dec)
		}
	}
	dnr := ClassifyPrompt("Do not remember this temporary token")
	if !dnr.DoNotRemember {
		t.Errorf("expected do_not_remember flag")
	}
}

func TestTokenBudgetAndTruncate(t *testing.T) {
	longText := "C:/Users/paul-/Coding/projects/unicorn-screener/decisions/reranker-evaluation-2026-06.md — Décision écartée à cause d'une latence CPU de 420ms en p95."
	est := EstimateTokens(longText)
	if est < 30 {
		t.Errorf("expected conservative estimate >= 30, got %d", est)
	}
	trimmed := TruncateToTokens(longText, 25)
	if got := EstimateTokens(trimmed); got > 25 {
		t.Errorf("truncated text exceeded cap: got %d > 25 (%q)", got, trimmed)
	}
}
