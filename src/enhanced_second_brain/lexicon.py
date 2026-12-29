"""Bilingual FR/EN query analysis, diacritic normalization, and alias expansion.

Distinct from vector/embedding semantic search: this module provides zero-dependency
lexical normalization, exact-identifier detection, temporal/historical intent detection,
soft project narrowing, and compact curated FR<->EN synonym expansion.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

FR_EN_STOPWORDS = {
    # French
    "le", "la", "les", "un", "une", "des", "du", "de", "d", "l", "et", "ou", "en",
    "dans", "sur", "sous", "pour", "par", "avec", "sans", "ce", "cet", "cette", "ces",
    "qui", "que", "quoi", "dont", "quand", "comment", "pourquoi", "quel", "quelle",
    "quels", "quelles", "est", "sont", "etait", "etaient", "etre", "avoir", "avait",
    "avaient", "avons", "avez", "ont", "a", "au", "aux", "on", "nous", "vous", "ils",
    "elles", "je", "tu", "il", "elle", "se", "sa", "son", "ses", "mon", "ma", "mes",
    "ton", "ta", "tes", "notre", "nos", "votre", "vos", "leur", "leurs", "ne", "pas",
    "plus", "moins", "tres", "tout", "tous", "toute", "toutes", "mais", "donc", "car",
    "si", "y", "ca", "cela", "ceci", "fait", "faire", "peut", "pouvait", "comme", "aussi",
    # English
    "the", "an", "and", "or", "in", "at", "to", "for", "of", "by", "with",
    "without", "from", "about", "as", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "we", "you", "they", "i", "he", "she", "it",
    "this", "that", "these", "those", "what", "which", "who", "whom", "where", "when",
    "why", "how", "can", "could", "would", "should", "will", "shall", "not", "no", "yes",
    "but", "if", "then", "so", "than", "too", "very", "just", "our", "my", "your", "their",
    "its", "me", "us", "them", "him", "her", "there", "here", "out", "up", "down", "into",
}

MONTH_MAP = {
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

# Symmetric bilingual concept pairs: (French terms, English terms).
# Expanding a French term prioritizes English equivalents first (and vice versa)
# so cross-lingual FR<->EN queries never get starved by same-language synonyms.
_BILINGUAL_PAIRS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("ecarte", "ecarter", "rejete", "rejeter", "abandonne", "abandonner", "elimine", "refuse"), ("reject", "rejected", "discard", "discarded", "drop", "dropped")),
    (("decision", "choix", "arbitrage"), ("decision", "choice", "decided")),
    (("raison", "motif", "justification"), ("rationale", "reason")),
    (("experience", "essai", "mesure"), ("experiment", "benchmark", "measured", "trial")),
    (("resultat", "resultats", "bilan"), ("result", "results", "outcome", "findings")),
    (("latence", "lenteur", "delai"), ("latency", "slow", "delay")),
    (("rapide", "vitesse", "acceleration"), ("fast", "speed", "faster")),
    (("reclassement", "reclasseur"), ("reranker", "rerank", "reranking", "ranking")),
    (("recherche", "requete", "rappel"), ("search", "query", "retrieval", "recall")),
    (("sauvegarde", "copie", "archive"), ("backup", "snapshot", "export", "archive")),
    (("restauration", "restaurer", "retour"), ("restore", "rollback", "undo", "revert")),
    (("fraicheur", "obsolete", "perime", "caduc"), ("freshness", "stale", "outdated", "superseded")),
    (("historique", "ancien", "precedent", "avant", "autrefois"), ("historical", "history", "previous", "prior", "earlier")),
    (("actuel", "courant", "maintenant"), ("current", "latest", "active", "now")),
    (("correction", "corrige", "corriger", "rectifie"), ("correction", "corrected", "fix", "fixed", "supersede")),
    (("conflit", "contradiction", "desaccord"), ("conflict", "contradiction", "discrepancy")),
    (("chronologie", "frise", "evolution"), ("timeline", "chronology", "events")),
    (("memoire", "souvenir", "fiche"), ("memory", "note", "page", "vault")),
    (("securite", "confidentiel", "prive", "cle", "jeton"), ("security", "confidential", "private", "credential", "secret", "token")),
    (("cout", "prix", "facturation"), ("cost", "price", "billing", "budget")),
    (("deploiement", "deployer", "livraison"), ("deploy", "deployment", "release", "rollout")),
    (("erreur", "panne", "defaut", "echec"), ("error", "failure", "incident", "bug", "crash")),
    (("verrou", "verrouillage", "concurrence"), ("lock", "locking", "concurrent", "concurrency")),
    (("indexation", "reindexer"), ("indexing", "reindex", "fts5", "sqlite")),
    (("fiabilite", "stabilite", "robuste"), ("reliability", "stability", "robust")),
    (("bascule", "transfert"), ("migration", "cutover", "migrate")),
    (("accueil", "vitrine"), ("landing", "homepage")),
    (("reglage", "parametre"), ("config", "configuration", "setting", "settings")),
    (("utilisateur", "preference", "preferences"), ("user", "preference", "preferences")),
    (("dependance", "dependances"), ("dependency", "dependencies")),
    (("poids", "taille", "disque", "stockage"), ("size", "disk", "storage", "ram")),
    (("modele", "plongement", "vecteur", "semantique"), ("model", "embedding", "embeddings", "vector", "semantic")),
    (("janvier",), ("january",)),
    (("fevrier",), ("february",)),
    (("mars",), ("march",)),
    (("avril",), ("april",)),
    (("mai",), ("may",)),
    (("juin",), ("june",)),
    (("juillet",), ("july",)),
    (("aout",), ("august",)),
    (("septembre",), ("september",)),
    (("octobre",), ("october",)),
    (("novembre",), ("november",)),
    (("decembre",), ("december",)),
)

BILINGUAL_MAP: dict[str, tuple[str, ...]] = {}
for _fr, _en in _BILINGUAL_PAIRS:
    for _t in _fr:
        cur = list(BILINGUAL_MAP.get(_t, ()))
        for _other in (*_en, *[x for x in _fr if x != _t]):
            if _other not in cur:
                cur.append(_other)
        BILINGUAL_MAP[_t] = tuple(cur)
    for _t in _en:
        cur = list(BILINGUAL_MAP.get(_t, ()))
        for _other in (*_fr, *[x for x in _en if x != _t]):
            if _other not in cur:
                cur.append(_other)
        BILINGUAL_MAP[_t] = tuple(cur)

_HISTORICAL_MARKERS = {
    "historical", "history", "historique", "previously", "prior", "earlier",
    "avant", "autrefois", "ancien", "ancienne", "anciennement", "precedent",
    "precedente", "thought", "pensions", "pensait", "initially", "initialement",
    "originally", "origine", "before", "obsolete", "superseded", "archived", "archive",
}
_TIMELINE_MARKERS = {
    "timeline", "chronologie", "chronology", "chronological", "chronologique",
    "history", "historique", "evolution", "sequence", "events", "evenements",
    "every", "tous", "all", "period", "periode", "between", "entre",
}
_REJECTED_MARKERS = {
    "reject", "rejected", "discard", "discarded", "drop", "dropped",
    "ecarte", "ecarter", "rejete", "rejeter", "abandonne", "abandonner",
    "avoid", "evite", "refuse", "elimine", "why", "pourquoi",
}

_BACKTICK_RE = re.compile(r"`([^`]+)`")
_EXACT_ID_RE = re.compile(
    r"(?:\b[A-Z]{2,}[_-][A-Z0-9_-]{2,}\b|\b[a-z]+_[a-z0-9_]{2,}\b|"
    r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]+\b|\bv?\d+\.\d+\.\d+\b|"
    r"\b[\w.-]+/[\w./-]+\b|\b[A-Za-z0-9_-]+\.(?:py|go|md|json|toml|ts|tsx|sql|exe|zip)\b|"
    r"\b[A-Z0-9]{3,}-[0-9]{2,}\b|\b0x[0-9a-fA-F]{4,}\b)"
)
_YEAR_MONTH_RE = re.compile(r"\b((?:19|20)\d{2})-(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01]))?\b")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def strip_diacritics(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def fold(text: str) -> str:
    return strip_diacritics(text).casefold()


def normalize_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(text)).strip("-")


@dataclass
class QueryAnalysis:
    raw: str
    content_terms: list[str]
    expanded_terms: list[str]
    exact_identifiers: list[str]
    mode: str  # "exact" | "timeline" | "historical" | "current"
    temporal_years: list[str] = field(default_factory=list)
    temporal_months: list[str] = field(default_factory=list)  # "MM" or "YYYY-MM"
    inferred_project: str | None = None
    wants_rejected: bool = False


def analyze_query(text: str, known_projects: set[str] | None = None) -> QueryAnalysis:
    raw = (text or "").strip()
    folded = fold(raw)
    raw_words = [fold(w) for w in _WORD_RE.findall(raw)]

    # Exact identifiers: backticks or strong code/id patterns.
    exact_ids: list[str] = []
    for m in _BACKTICK_RE.finditer(raw):
        val = m.group(1).strip()
        if val and val not in exact_ids:
            exact_ids.append(val)
    for m in _EXACT_ID_RE.finditer(raw):
        val = m.group(0).strip()
        if val and val not in exact_ids:
            exact_ids.append(val)

    # Temporal hints
    years: list[str] = []
    months: list[str] = []
    for m in _YEAR_MONTH_RE.finditer(raw):
        ym = f"{m.group(1)}-{m.group(2)}"
        if ym not in months:
            months.append(ym)
        if m.group(1) not in years:
            years.append(m.group(1))
    for m in _YEAR_RE.finditer(raw):
        if m.group(1) not in years:
            years.append(m.group(1))
    for w in raw_words:
        if w in MONTH_MAP:
            mm = MONTH_MAP[w]
            if years:
                ym = f"{years[0]}-{mm}"
                if ym not in months:
                    months.append(ym)
            if mm not in months:
                months.append(mm)

    # Content terms (remove stopwords unless all words are stopwords)
    content_terms: list[str] = []
    for w in raw_words:
        if len(w) <= 1 and not w.isdigit():
            continue
        if w in FR_EN_STOPWORDS:
            continue
        if w not in content_terms:
            content_terms.append(w)
    if not content_terms:
        content_terms = [w for w in raw_words if len(w) > 1][:6]

    # Bilingual synonym expansion (bounded per query term to prevent query explosion)
    expanded: list[str] = []
    seen_all = set(content_terms)
    for term in content_terms:
        candidates = BILINGUAL_MAP.get(term, ())
        # Also try simple FR/EN singular/past stem fallback (strip trailing s/es/ed)
        if not candidates and len(term) > 4:
            for suffix in ("s", "es", "ed", "er"):
                if term.endswith(suffix) and term[:-len(suffix)] in BILINGUAL_MAP:
                    candidates = BILINGUAL_MAP[term[:-len(suffix)]]
                    break
        added = 0
        for syn in candidates:
            if syn not in seen_all:
                seen_all.add(syn)
                expanded.append(syn)
                added += 1
                if added >= 4:
                    break

    # Intent mode
    word_set = set(raw_words)
    wants_rejected = bool(word_set & _REJECTED_MARKERS)
    if word_set & {"timeline", "chronologie", "chronology", "chronological", "chronologique"} or (word_set & _TIMELINE_MARKERS) and (len(years) >= 2 or "entre" in word_set or "between" in word_set):
        mode = "timeline"
    elif exact_ids and len(content_terms) <= 4:
        mode = "exact"
    elif (word_set & _HISTORICAL_MARKERS) or bool(months) or bool(years):
        # Historical/dated query: e.g., "What did we think in June?"
        if word_set & _HISTORICAL_MARKERS or months or (years and not (word_set & {"current", "actuel", "now", "latest"})):
            mode = "historical"
        else:
            mode = "current"
    else:
        mode = "current"

    # Soft project inference (matched against known vault project slugs)
    inferred_project: str | None = None
    if known_projects:
        query_slug = normalize_slug(raw)
        best_len = 0
        for proj in sorted(known_projects):
            if not proj:
                continue
            pslug = normalize_slug(proj)
            if not pslug:
                continue
            # Match either hyphenated slug or space-separated words in folded query
            spaced = pslug.replace("-", " ")
            if (
                f"-{pslug}-" in f"-{query_slug}-"
                or f" {spaced} " in f" {re.sub(r'[^a-z0-9]+', ' ', folded)} "
            ):
                if len(pslug) > best_len:
                    best_len = len(pslug)
                    inferred_project = proj

    return QueryAnalysis(
        raw=raw,
        content_terms=content_terms,
        expanded_terms=expanded,
        exact_identifiers=exact_ids,
        mode=mode,
        temporal_years=years,
        temporal_months=months,
        inferred_project=inferred_project,
        wants_rejected=wants_rejected,
    )
