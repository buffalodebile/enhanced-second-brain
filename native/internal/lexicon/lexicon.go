package lexicon

import (
	"regexp"
	"sort"
	"strings"
	"unicode"

	"github.com/buffalodebile/enhanced-second-brain/native/internal/gating"
)

var stopwords = map[string]struct{}{
	"le": {}, "la": {}, "les": {}, "un": {}, "une": {}, "des": {}, "du": {}, "de": {},
	"d": {}, "l": {}, "et": {}, "ou": {}, "en": {}, "dans": {}, "sur": {}, "sous": {},
	"pour": {}, "par": {}, "avec": {}, "sans": {}, "ce": {}, "cet": {}, "cette": {},
	"ces": {}, "qui": {}, "que": {}, "quoi": {}, "dont": {}, "quand": {}, "comment": {},
	"pourquoi": {}, "quel": {}, "quelle": {}, "quels": {}, "quelles": {}, "est": {},
	"sont": {}, "etait": {}, "etaient": {}, "etre": {}, "avoir": {}, "avait": {},
	"avaient": {}, "avons": {}, "avez": {}, "ont": {}, "a": {}, "au": {}, "aux": {},
	"on": {}, "nous": {}, "vous": {}, "ils": {}, "elles": {}, "je": {}, "tu": {},
	"il": {}, "elle": {}, "se": {}, "sa": {}, "son": {}, "ses": {}, "mon": {}, "ma": {},
	"mes": {}, "ton": {}, "ta": {}, "tes": {}, "notre": {}, "nos": {}, "votre": {},
	"vos": {}, "leur": {}, "leurs": {}, "ne": {}, "pas": {}, "plus": {}, "moins": {},
	"tres": {}, "tout": {}, "tous": {}, "toute": {}, "toutes": {}, "mais": {},
	"donc": {}, "car": {}, "si": {}, "y": {}, "ca": {}, "cela": {}, "ceci": {},
	"fait": {}, "faire": {}, "peut": {}, "pouvait": {}, "comme": {}, "aussi": {},
	"the": {}, "an": {}, "and": {}, "or": {}, "in": {}, "at": {}, "to": {}, "for": {},
	"of": {}, "by": {}, "with": {}, "without": {}, "from": {}, "about": {}, "as": {},
	"is": {}, "are": {}, "was": {}, "were": {}, "be": {}, "been": {}, "being": {},
	"have": {}, "has": {}, "had": {}, "do": {}, "does": {}, "did": {}, "we": {},
	"you": {}, "they": {}, "i": {}, "he": {}, "she": {}, "it": {}, "this": {},
	"that": {}, "these": {}, "those": {}, "what": {}, "which": {}, "who": {},
	"whom": {}, "where": {}, "when": {}, "why": {}, "how": {}, "can": {}, "could": {},
	"would": {}, "should": {}, "will": {}, "shall": {}, "not": {}, "no": {}, "yes": {},
	"but": {}, "if": {}, "then": {}, "so": {}, "than": {}, "too": {}, "very": {},
	"just": {}, "our": {}, "my": {}, "your": {}, "their": {}, "its": {}, "me": {},
	"us": {}, "them": {}, "him": {}, "her": {}, "there": {}, "here": {}, "out": {},
	"up": {}, "down": {}, "into": {},
}

var monthMap = map[string]string{
	"january": "01", "jan": "01", "janvier": "01", "janv": "01",
	"february": "02", "feb": "02", "fevrier": "02", "fev": "02",
	"march": "03", "mar": "03", "mars": "03",
	"april": "04", "apr": "04", "avril": "04", "avr": "04",
	"may": "05", "mai": "05",
	"june": "06", "jun": "06", "juin": "06",
	"july": "07", "jul": "07", "juillet": "07", "juil": "07",
	"august": "08", "aug": "08", "aout": "08",
	"september": "09", "sep": "09", "sept": "09", "septembre": "09",
	"october": "10", "oct": "10", "octobre": "10",
	"november": "11", "nov": "11", "novembre": "11",
	"december": "12", "dec": "12", "decembre": "12",
}

type bilingualPair struct {
	fr []string
	en []string
}

var bilingualPairs = []bilingualPair{
	{[]string{"ecarte", "ecarter", "rejete", "rejeter", "abandonne", "abandonner", "elimine", "refuse"}, []string{"reject", "rejected", "discard", "discarded", "drop", "dropped"}},
	{[]string{"decision", "choix", "arbitrage"}, []string{"decision", "choice", "decided"}},
	{[]string{"raison", "motif", "justification"}, []string{"rationale", "reason"}},
	{[]string{"experience", "essai", "mesure"}, []string{"experiment", "benchmark", "measured", "trial"}},
	{[]string{"resultat", "resultats", "bilan"}, []string{"result", "results", "outcome", "findings"}},
	{[]string{"latence", "lenteur", "delai"}, []string{"latency", "slow", "delay"}},
	{[]string{"rapide", "vitesse", "acceleration"}, []string{"fast", "speed", "faster"}},
	{[]string{"reclassement", "reclasseur"}, []string{"reranker", "rerank", "reranking", "ranking"}},
	{[]string{"recherche", "requete", "rappel"}, []string{"search", "query", "retrieval", "recall"}},
	{[]string{"sauvegarde", "copie", "archive"}, []string{"backup", "snapshot", "export", "archive"}},
	{[]string{"restauration", "restaurer", "retour"}, []string{"restore", "rollback", "undo", "revert"}},
	{[]string{"fraicheur", "obsolete", "perime", "caduc"}, []string{"freshness", "stale", "outdated", "superseded"}},
	{[]string{"historique", "ancien", "precedent", "avant", "autrefois"}, []string{"historical", "history", "previous", "prior", "earlier"}},
	{[]string{"actuel", "courant", "maintenant"}, []string{"current", "latest", "active", "now"}},
	{[]string{"correction", "corrige", "corriger", "rectifie"}, []string{"correction", "corrected", "fix", "fixed", "supersede"}},
	{[]string{"conflit", "contradiction", "desaccord"}, []string{"conflict", "contradiction", "discrepancy"}},
	{[]string{"chronologie", "frise", "evolution"}, []string{"timeline", "chronology", "events"}},
	{[]string{"memoire", "souvenir", "fiche"}, []string{"memory", "note", "page", "vault"}},
	{[]string{"securite", "confidentiel", "prive", "cle", "jeton"}, []string{"security", "confidential", "private", "credential", "secret", "token"}},
	{[]string{"cout", "prix", "facturation"}, []string{"cost", "price", "billing", "budget"}},
	{[]string{"deploiement", "deployer", "livraison"}, []string{"deploy", "deployment", "release", "rollout"}},
	{[]string{"erreur", "panne", "defaut", "echec"}, []string{"error", "failure", "incident", "bug", "crash"}},
	{[]string{"verrou", "verrouillage", "concurrence"}, []string{"lock", "locking", "concurrent", "concurrency"}},
	{[]string{"indexation", "reindexer"}, []string{"indexing", "reindex", "fts5", "sqlite"}},
	{[]string{"fiabilite", "stabilite", "robuste"}, []string{"reliability", "stability", "robust"}},
	{[]string{"bascule", "transfert"}, []string{"migration", "cutover", "migrate"}},
	{[]string{"accueil", "vitrine"}, []string{"landing", "homepage"}},
	{[]string{"reglage", "parametre"}, []string{"config", "configuration", "setting", "settings"}},
	{[]string{"utilisateur", "preference", "preferences"}, []string{"user", "preference", "preferences"}},
	{[]string{"dependance", "dependances"}, []string{"dependency", "dependencies"}},
	{[]string{"poids", "taille", "disque", "stockage"}, []string{"size", "disk", "storage", "ram"}},
	{[]string{"modele", "plongement", "vecteur", "semantique"}, []string{"model", "embedding", "embeddings", "vector", "semantic"}},
	{[]string{"janvier"}, []string{"january"}},
	{[]string{"fevrier"}, []string{"february"}},
	{[]string{"mars"}, []string{"march"}},
	{[]string{"avril"}, []string{"april"}},
	{[]string{"mai"}, []string{"may"}},
	{[]string{"juin"}, []string{"june"}},
	{[]string{"juillet"}, []string{"july"}},
	{[]string{"aout"}, []string{"august"}},
	{[]string{"septembre"}, []string{"september"}},
	{[]string{"octobre"}, []string{"october"}},
	{[]string{"novembre"}, []string{"november"}},
	{[]string{"decembre"}, []string{"december"}},
}

var bilingualMap map[string][]string

func init() {
	bilingualMap = make(map[string][]string, 256)
	addList := func(term string, primary, secondary []string) {
		seen := make(map[string]struct{}, len(primary)+len(secondary))
		for _, ex := range bilingualMap[term] {
			seen[ex] = struct{}{}
		}
		for _, other := range primary {
			if other == term {
				continue
			}
			if _, ok := seen[other]; !ok {
				seen[other] = struct{}{}
				bilingualMap[term] = append(bilingualMap[term], other)
			}
		}
		for _, other := range secondary {
			if other == term {
				continue
			}
			if _, ok := seen[other]; !ok {
				seen[other] = struct{}{}
				bilingualMap[term] = append(bilingualMap[term], other)
			}
		}
	}
	for _, pair := range bilingualPairs {
		for _, t := range pair.fr {
			addList(t, pair.en, pair.fr)
		}
		for _, t := range pair.en {
			addList(t, pair.fr, pair.en)
		}
	}
}

var historicalMarkers = map[string]struct{}{
	"historical": {}, "history": {}, "historique": {}, "previously": {}, "prior": {},
	"earlier": {}, "avant": {}, "autrefois": {}, "ancien": {}, "ancienne": {},
	"anciennement": {}, "precedent": {}, "precedente": {}, "thought": {},
	"pensions": {}, "pensait": {}, "initially": {}, "initialement": {},
	"originally": {}, "origine": {}, "before": {}, "obsolete": {},
	"superseded": {}, "archived": {}, "archive": {},
}

var timelineMarkers = map[string]struct{}{
	"timeline": {}, "chronologie": {}, "chronology": {}, "chronological": {},
	"chronologique": {}, "history": {}, "historique": {}, "evolution": {},
	"sequence": {}, "events": {}, "evenements": {}, "every": {}, "tous": {},
	"all": {}, "period": {}, "periode": {}, "between": {}, "entre": {},
}

var rejectedMarkers = map[string]struct{}{
	"reject": {}, "rejected": {}, "discard": {}, "discarded": {}, "drop": {},
	"dropped": {}, "ecarte": {}, "ecarter": {}, "rejete": {}, "rejeter": {},
	"abandonne": {}, "abandonner": {}, "avoid": {}, "evite": {}, "refuse": {},
	"elimine": {}, "why": {}, "pourquoi": {},
}

var (
	backtickRe  = regexp.MustCompile("`([^`]+)`")
	exactIDRe   = regexp.MustCompile(`(?:\b[A-Z]{2,}[_-][A-Z0-9_-]{2,}\b|\b[a-z]+_[a-z0-9_]{2,}\b|\b[A-Z][a-z]+[A-Z][A-Za-z0-9]+\b|\bv?\d+\.\d+\.\d+\b|\b[\w.-]+/[\w./-]+\b|\b[A-Za-z0-9_-]+\.(?:py|go|md|json|toml|ts|tsx|sql|exe|zip)\b|\b[A-Z0-9]{3,}-[0-9]{2,}\b|\b0x[0-9a-fA-F]{4,}\b)`)
	yearMonthRe = regexp.MustCompile(`\b((?:19|20)\d{2})-(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01]))?\b`)
	yearRe      = regexp.MustCompile(`\b((?:19|20)\d{2})\b`)
	slugCleanRe = regexp.MustCompile(`[^a-z0-9]+`)
)

func NormalizeSlug(text string) string {
	return strings.Trim(slugCleanRe.ReplaceAllString(gating.FoldASCII(text), "-"), "-")
}

type QueryAnalysis struct {
	Raw              string
	ContentTerms     []string
	ExpandedTerms    []string
	ExactIdentifiers []string
	Mode             string
	TemporalYears    []string
	TemporalMonths   []string
	InferredProject  string
	WantsRejected    bool
}

func tokenizeWords(text string) []string {
	var out []string
	var cur strings.Builder
	for _, r := range gating.FoldASCII(text) {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			cur.WriteRune(r)
		} else if cur.Len() > 0 {
			out = append(out, cur.String())
			cur.Reset()
		}
	}
	if cur.Len() > 0 {
		out = append(out, cur.String())
	}
	return out
}

func appendUnique(slice []string, val string) []string {
	for _, item := range slice {
		if item == val {
			return slice
		}
	}
	return append(slice, val)
}

func AnalyzeQuery(text string, knownProjects []string) QueryAnalysis {
	raw := strings.TrimSpace(text)
	folded := gating.FoldASCII(raw)
	rawWords := tokenizeWords(raw)

	var exactIDs []string
	for _, m := range backtickRe.FindAllStringSubmatch(raw, -1) {
		if v := strings.TrimSpace(m[1]); v != "" {
			exactIDs = appendUnique(exactIDs, v)
		}
	}
	for _, m := range exactIDRe.FindAllString(raw, -1) {
		if v := strings.TrimSpace(m); v != "" {
			exactIDs = appendUnique(exactIDs, v)
		}
	}

	var years, months []string
	for _, m := range yearMonthRe.FindAllStringSubmatch(raw, -1) {
		months = appendUnique(months, m[1]+"-"+m[2])
		years = appendUnique(years, m[1])
	}
	for _, m := range yearRe.FindAllStringSubmatch(raw, -1) {
		years = appendUnique(years, m[1])
	}
	for _, w := range rawWords {
		if mm, ok := monthMap[w]; ok {
			if len(years) > 0 {
				months = appendUnique(months, years[0]+"-"+mm)
			}
			months = appendUnique(months, mm)
		}
	}

	var contentTerms []string
	for _, w := range rawWords {
		if len(w) <= 1 && (w < "0" || w > "9") {
			continue
		}
		if _, isStop := stopwords[w]; isStop {
			continue
		}
		contentTerms = appendUnique(contentTerms, w)
	}
	if len(contentTerms) == 0 {
		for _, w := range rawWords {
			if len(w) > 1 {
				contentTerms = appendUnique(contentTerms, w)
				if len(contentTerms) >= 6 {
					break
				}
			}
		}
	}

	seenAll := make(map[string]struct{}, len(contentTerms)+16)
	for _, t := range contentTerms {
		seenAll[t] = struct{}{}
	}
	var expanded []string
	for _, term := range contentTerms {
		cands := bilingualMap[term]
		if len(cands) == 0 && len(term) > 4 {
			for _, suf := range []string{"s", "es", "ed", "er"} {
				if strings.HasSuffix(term, suf) {
					if c, ok := bilingualMap[strings.TrimSuffix(term, suf)]; ok {
						cands = c
						break
					}
				}
			}
		}
		added := 0
		for _, syn := range cands {
			if _, ok := seenAll[syn]; !ok {
				seenAll[syn] = struct{}{}
				expanded = append(expanded, syn)
				added++
				if added >= 4 {
					break
				}
			}
		}
	}

	wordSet := make(map[string]struct{}, len(rawWords))
	for _, w := range rawWords {
		wordSet[w] = struct{}{}
	}
	hasAny := func(m map[string]struct{}) bool {
		for w := range wordSet {
			if _, ok := m[w]; ok {
				return true
			}
		}
		return false
	}
	wantsRejected := hasAny(rejectedMarkers)
	_, hasTimelineStrict := wordSet["timeline"]
	_, hasChronoFR := wordSet["chronologie"]
	_, hasChronoEN := wordSet["chronology"]
	_, hasChronoAdj := wordSet["chronological"]
	_, hasChronoFRAdj := wordSet["chronologique"]
	_, hasEntre := wordSet["entre"]
	_, hasBetween := wordSet["between"]
	_, hasCurrent := wordSet["current"]
	_, hasActuel := wordSet["actuel"]
	_, hasNow := wordSet["now"]
	_, hasLatest := wordSet["latest"]

	mode := "current"
	if hasTimelineStrict || hasChronoFR || hasChronoEN || hasChronoAdj || hasChronoFRAdj {
		mode = "timeline"
	} else if hasAny(timelineMarkers) && (len(years) >= 2 || hasEntre || hasBetween) {
		mode = "timeline"
	} else if len(exactIDs) > 0 && len(contentTerms) <= 4 {
		mode = "exact"
	} else if hasAny(historicalMarkers) || len(months) > 0 || (len(years) > 0 && !hasCurrent && !hasActuel && !hasNow && !hasLatest) {
		mode = "historical"
	}

	inferredProject := ""
	if len(knownProjects) > 0 {
		sorted := append([]string(nil), knownProjects...)
		sort.Strings(sorted)
		querySlug := "-" + NormalizeSlug(raw) + "-"
		spacedQuery := " " + slugCleanRe.ReplaceAllString(folded, " ") + " "
		bestLen := 0
		for _, proj := range sorted {
			pslug := NormalizeSlug(proj)
			if pslug == "" {
				continue
			}
			spacedProj := " " + strings.ReplaceAll(pslug, "-", " ") + " "
			if strings.Contains(querySlug, "-"+pslug+"-") || strings.Contains(spacedQuery, spacedProj) {
				if len(pslug) > bestLen {
					bestLen = len(pslug)
					inferredProject = proj
				}
			}
		}
	}

	return QueryAnalysis{
		Raw:              raw,
		ContentTerms:     contentTerms,
		ExpandedTerms:    expanded,
		ExactIdentifiers: exactIDs,
		Mode:             mode,
		TemporalYears:    years,
		TemporalMonths:   months,
		InferredProject:  inferredProject,
		WantsRejected:    wantsRejected,
	}
}
