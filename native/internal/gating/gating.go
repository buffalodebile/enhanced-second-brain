package gating

import (
	"math"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	DefaultAutoTokenCap = 300
	DefaultTurnTokenCap = 1200
)

var (
	identifierRe = regexp.MustCompile("(?:" +
		"`[^`]+`" +
		`|\b[A-Z]{2,}[_-][A-Z0-9_-]+\b` +
		`|\b[a-z]+_[a-z0-9_]+\b` +
		`|\b[a-z]+[A-Z][A-Za-z0-9]*\b` +
		`|\b\w+\.\w{1,5}\b` +
		`|[/\\][\w.-]+` +
		`|\bv?\d+\.\d+(?:\.\d+)?\b)`)

	dateHintRe = regexp.MustCompile(`(?i)\b(?:19|20)\d{2}\b|\b(?:jan(?:uary|vier)?|feb(?:ruary)?|f[eé]v(?:rier)?|mar(?:ch|s)?|apr(?:il)?|avr(?:il)?|may|mai|jun(?:e|in)?|juin|jul(?:y|illet)?|juil|aug(?:ust)?|ao[uû]t|sep(?:t(?:ember|embre))?|oct(?:ober|obre)?|nov(?:ember|embre)?|dec(?:ember|embre)?|d[eé]c)\b`)

	doNotRememberRe = regexp.MustCompile(`(?i)\b(?:do\s+not\s+remember|don'?t\s+remember|never\s+remember|don'?t\s+save|do\s+not\s+save|ne\s+retiens?\s+pas|n'?enregistre\s+pas|ne\s+m[eé]morise\s+pas|oublie\s+[cç]a|forget\s+this|off\s+the\s+record)\b`)
)

var phaticPhrases = map[string]struct{}{
	"thanks": {}, "thank you": {}, "thank you very much": {}, "thanks a lot": {},
	"many thanks": {}, "thx": {}, "ty": {}, "merci": {}, "merci beaucoup": {},
	"merci bien": {}, "un grand merci": {}, "ok": {}, "okay": {}, "okey": {},
	"k": {}, "kk": {}, "d accord": {}, "daccord": {}, "dak": {}, "entendu": {},
	"compris": {}, "c est compris": {}, "bien recu": {}, "bien note": {},
	"got it": {}, "understood": {}, "makes sense": {}, "sounds good": {},
	"looks good": {}, "lgtm": {}, "all good": {}, "c est bon": {}, "ca marche": {},
	"ca roule": {}, "parfait": {}, "super": {}, "genial": {}, "nickel": {},
	"top": {}, "cool": {}, "great": {}, "awesome": {}, "nice": {}, "perfect": {},
	"wonderful": {}, "bravo": {}, "yes": {}, "yep": {}, "yeah": {}, "yup": {},
	"no": {}, "nope": {}, "nah": {}, "oui": {}, "ouais": {}, "non": {},
	"exact": {}, "exactement": {}, "tout a fait": {}, "effectivement": {},
	"bonjour": {}, "bonsoir": {}, "salut": {}, "coucou": {}, "hello": {},
	"hi": {}, "hey": {}, "yo": {}, "bye": {}, "goodbye": {}, "see you": {},
	"au revoir": {}, "a plus": {}, "a bientot": {}, "bonne journee": {},
	"bonne soiree": {}, "cheers": {}, "np": {}, "no problem": {}, "de rien": {},
	"pas de souci": {}, "avec plaisir": {}, "vas y": {}, "go": {},
	"continue": {}, "suite": {}, "next": {},
}

var phaticWords = map[string]struct{}{
	"thanks": {}, "thank": {}, "you": {}, "thx": {}, "ty": {}, "merci": {},
	"beaucoup": {}, "ok": {}, "okay": {}, "k": {}, "oui": {}, "non": {},
	"yes": {}, "no": {}, "yep": {}, "nope": {}, "super": {}, "parfait": {},
	"cool": {}, "top": {}, "nickel": {}, "great": {}, "awesome": {}, "nice": {},
	"perfect": {}, "bonjour": {}, "salut": {}, "hello": {}, "hi": {}, "hey": {},
	"bye": {}, "cheers": {}, "bravo": {}, "genial": {}, "compris": {},
	"entendu": {}, "exact": {},
}

// EstimateTokens mirrors gating.py's conservative multilingual upper bound.
func EstimateTokens(text string) int {
	if text == "" {
		return 0
	}
	tokens := 0
	runes := []rune(text)
	n := len(runes)
	i := 0
	for i < n {
		r := runes[i]
		if r == '\n' {
			tokens++
			i++
			continue
		}
		if unicode.IsSpace(r) {
			i++
			continue
		}
		if r < 128 && unicode.IsLetter(r) {
			j := i + 1
			for j < n && runes[j] < 128 && unicode.IsLetter(runes[j]) {
				j++
			}
			tokens += 1 + (j-i-1)/4
			i = j
			continue
		}
		if r >= '0' && r <= '9' {
			j := i + 1
			for j < n && runes[j] >= '0' && runes[j] <= '9' {
				j++
			}
			tokens += 1 + (j-i-1)/2
			i = j
			continue
		}
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			j := i + 1
			for j < n && (unicode.IsLetter(runes[j]) || unicode.IsDigit(runes[j])) && !(runes[j] < 128 && (unicode.IsLetter(runes[j]) || (runes[j] >= '0' && runes[j] <= '9'))) {
				j++
			}
			tokens += 1 + (j-i-1)/2
			i = j
			continue
		}
		// Punctuation, path separator, symbol
		tokens++
		i++
	}
	byteBound := int(math.Ceil(float64(len(text)) / 3.2))
	if byteBound > tokens {
		return byteBound
	}
	return tokens
}

// TruncateToTokens trims text to fit strictly within maxTokens using binary search.
func TruncateToTokens(text string, maxTokens int) string {
	if maxTokens <= 0 || text == "" {
		return ""
	}
	if EstimateTokens(text) <= maxTokens {
		return text
	}
	runes := []rune(text)
	lo, hi := 0, len(runes)
	best := ""
	for lo <= hi {
		mid := (lo + hi) / 2
		cand := strings.TrimRightFunc(string(runes[:mid]), unicode.IsSpace)
		if cand != "" && mid < len(runes) {
			if ws := strings.LastIndex(cand, " "); ws > int(float64(len(cand))*0.7) {
				cand = strings.TrimRightFunc(cand[:ws], unicode.IsSpace)
			}
		}
		trial := ""
		if cand != "" {
			trial = cand + "…"
		}
		if EstimateTokens(trial) <= maxTokens {
			best = trial
			lo = mid + 1
		} else {
			hi = mid - 1
		}
	}
	if best == "" && maxTokens >= 1 && utf8.RuneCountInString("…") > 0 {
		return ""
	}
	return best
}

// FoldASCII lowercases and folds common Latin diacritics to ASCII.
func FoldASCII(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range strings.ToLower(s) {
		switch r {
		case 'à', 'á', 'â', 'ã', 'ä', 'å':
			b.WriteByte('a')
		case 'ç':
			b.WriteByte('c')
		case 'è', 'é', 'ê', 'ë':
			b.WriteByte('e')
		case 'ì', 'í', 'î', 'ï':
			b.WriteByte('i')
		case 'ñ':
			b.WriteByte('n')
		case 'ò', 'ó', 'ô', 'õ', 'ö':
			b.WriteByte('o')
		case 'ù', 'ú', 'û', 'ü':
			b.WriteByte('u')
		case 'ý', 'ÿ':
			b.WriteByte('y')
		case 'œ':
			b.WriteString("oe")
		case 'æ':
			b.WriteString("ae")
		default:
			b.WriteRune(r)
		}
	}
	return b.String()
}

type PromptDecision struct {
	Retrieve      bool
	Reason        string
	DoNotRemember bool
}

func ClassifyPrompt(prompt string) PromptDecision {
	raw := strings.TrimSpace(prompt)
	dnr := doNotRememberRe.MatchString(raw)
	if raw == "" {
		return PromptDecision{Retrieve: false, Reason: "empty", DoNotRemember: dnr}
	}
	if strings.Contains(raw, "?") || identifierRe.MatchString(raw) || dateHintRe.MatchString(raw) {
		return PromptDecision{Retrieve: true, Reason: "searchable", DoNotRemember: dnr}
	}
	folded := FoldASCII(raw)
	var words []string
	var cur strings.Builder
	for _, r := range folded {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			cur.WriteRune(r)
		} else if cur.Len() > 0 {
			words = append(words, cur.String())
			cur.Reset()
		}
	}
	if cur.Len() > 0 {
		words = append(words, cur.String())
	}
	if len(words) == 0 {
		return PromptDecision{Retrieve: false, Reason: "punctuation_only", DoNotRemember: dnr}
	}
	if len(words) <= 4 {
		joined := strings.Join(words, " ")
		if _, ok := phaticPhrases[joined]; ok {
			return PromptDecision{Retrieve: false, Reason: "phatic", DoNotRemember: dnr}
		}
		allPhatic := true
		for _, w := range words {
			if _, ok := phaticWords[w]; !ok {
				allPhatic = false
				break
			}
		}
		if allPhatic {
			return PromptDecision{Retrieve: false, Reason: "phatic", DoNotRemember: dnr}
		}
	}
	return PromptDecision{Retrieve: true, Reason: "searchable", DoNotRemember: dnr}
}
