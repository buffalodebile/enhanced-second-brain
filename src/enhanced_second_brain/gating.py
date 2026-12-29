"""Cheap local relevance gating, conservative multilingual token budgeting, and session state."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from .atomic import read_json, write_json
from .config import Settings

DEFAULT_AUTO_TOKEN_CAP = 300
DEFAULT_TURN_TOKEN_CAP = 1200

_TOKEN_RUN_RE = re.compile(r"[A-Za-z]+|[0-9]+|[^\W\d_A-Za-z]+|[^\w\s]|\n", re.UNICODE)
_IDENTIFIER_RE = re.compile(
    r"(?:`[^`]+`|\b[A-Z]{2,}[_-][A-Z0-9_-]+\b|\b[a-z]+_[a-z0-9_]+\b|"
    r"\b[a-z]+[A-Z][A-Za-z0-9]*\b|\b\w+\.\w{1,5}\b|[/\\][\w.-]+|\bv?\d+\.\d+(?:\.\d+)?\b)"
)
_DATE_HINT_RE = re.compile(
    r"\b(?:19|20)\d{2}\b|\b(?:jan(?:uary|vier)?|feb(?:ruary)?|f[eé]v(?:rier)?|"
    r"mar(?:ch|s)?|apr(?:il)?|avr(?:il)?|may|mai|jun(?:e|in)?|juin|jul(?:y|illet)?|juil|"
    r"aug(?:ust)?|ao[uû]t|sep(?:t(?:ember|embre))?|oct(?:ober|obre)?|"
    r"nov(?:ember|embre)?|dec(?:ember|embre)?|d[eé]c)\b",
    re.IGNORECASE,
)
_DO_NOT_REMEMBER_RE = re.compile(
    r"\b(?:do\s+not\s+remember|don'?t\s+remember|never\s+remember|don'?t\s+save|"
    r"do\s+not\s+save|ne\s+retiens?\s+pas|n'?enregistre\s+pas|ne\s+m[eé]morise\s+pas|"
    r"oublie\s+[cç]a|forget\s+this|off\s+the\s+record)\b",
    re.IGNORECASE,
)

# Exact normalized multi-word or single-word phatic/casual turns with zero memory need.
_PHATIC_PHRASES = {
    "thanks",
    "thank you",
    "thank you very much",
    "thanks a lot",
    "many thanks",
    "thx",
    "ty",
    "merci",
    "merci beaucoup",
    "merci bien",
    "un grand merci",
    "ok",
    "okay",
    "okey",
    "k",
    "kk",
    "d accord",
    "daccord",
    "dak",
    "entendu",
    "compris",
    "c est compris",
    "bien recu",
    "bien note",
    "got it",
    "understood",
    "makes sense",
    "sounds good",
    "looks good",
    "lgtm",
    "all good",
    "c est bon",
    "ca marche",
    "ca roule",
    "parfait",
    "super",
    "genial",
    "nickel",
    "top",
    "cool",
    "great",
    "awesome",
    "nice",
    "perfect",
    "wonderful",
    "bravo",
    "yes",
    "yep",
    "yeah",
    "yup",
    "no",
    "nope",
    "nah",
    "oui",
    "ouais",
    "non",
    "exact",
    "exactement",
    "tout a fait",
    "effectivement",
    "bonjour",
    "bonsoir",
    "salut",
    "coucou",
    "hello",
    "hi",
    "hey",
    "yo",
    "bye",
    "goodbye",
    "see you",
    "au revoir",
    "a plus",
    "a bientot",
    "bonne journee",
    "bonne soiree",
    "cheers",
    "np",
    "no problem",
    "de rien",
    "pas de souci",
    "avec plaisir",
    "vas y",
    "go",
    "continue",
    "suite",
    "next",
}
_PHATIC_WORDS = {
    "thanks",
    "thank",
    "you",
    "thx",
    "ty",
    "merci",
    "beaucoup",
    "ok",
    "okay",
    "k",
    "oui",
    "non",
    "yes",
    "no",
    "yep",
    "nope",
    "super",
    "parfait",
    "cool",
    "top",
    "nickel",
    "great",
    "awesome",
    "nice",
    "perfect",
    "bonjour",
    "salut",
    "hello",
    "hi",
    "hey",
    "bye",
    "cheers",
    "bravo",
    "genial",
    "compris",
    "entendu",
    "exact",
}

_TIKTOKEN_ENC: Any = None
_TIKTOKEN_CHECKED = False


def _get_tiktoken() -> Any:
    global _TIKTOKEN_ENC, _TIKTOKEN_CHECKED
    if not _TIKTOKEN_CHECKED:
        _TIKTOKEN_CHECKED = True
        try:
            import tiktoken

            _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TIKTOKEN_ENC = None
    return _TIKTOKEN_ENC


def estimate_tokens(text: str) -> int:
    """Zero-dependency conservative multilingual token upper bound (matches Go hot path).

    Tested against tiktoken cl100k_base on French/English prose, accented text,
    long file paths, and compact JSON to ensure it does not undercount.
    """
    if not text:
        return 0
    tokens = 0
    for match in _TOKEN_RUN_RE.finditer(text):
        run = match.group(0)
        if run == "\n":
            tokens += 1
            continue
        first = run[0]
        if first.isascii() and first.isalpha():
            tokens += 1 + (len(run) - 1) // 4
        elif first.isdigit():
            tokens += 1 + (len(run) - 1) // 2
        elif first.isalnum():
            # Non-ASCII / accented / multilingual letters split more aggressively in BPE.
            tokens += 1 + (len(run) - 1) // 2
        else:
            # Punctuation, path separators, JSON delimiters.
            tokens += 1
    byte_bound = math.ceil(len(text.encode("utf-8")) / 3.2)
    return max(tokens, byte_bound)


def exact_tokens(text: str) -> int | None:
    enc = _get_tiktoken()
    if enc is None:
        return None
    return len(enc.encode(text))


def budget_tokens(text: str) -> int:
    """Conservative token count used to enforce strict token caps."""
    est = estimate_tokens(text)
    actual = exact_tokens(text)
    return max(est, actual) if actual is not None else est


def truncate_to_tokens(text: str, max_tokens: int) -> str:
    """Trim text cleanly to fit strictly within max_tokens."""
    if max_tokens <= 0 or not text:
        return ""
    if budget_tokens(text) <= max_tokens:
        return text
    ellipsis = "…"
    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid].rstrip()
        if candidate and mid < len(text):
            # Prefer snapping to last whitespace if we don't lose too much.
            ws = candidate.rfind(" ")
            if ws > int(len(candidate) * 0.7):
                candidate = candidate[:ws].rstrip()
        trial = (candidate + ellipsis) if candidate else ""
        if budget_tokens(trial) <= max_tokens:
            best = trial
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ascii_ish.casefold()


def classify_prompt(prompt: str) -> dict[str, Any]:
    """Cheap local gating: skip clearly casual/unrelated turns; keep uncertain queries searchable."""
    raw = (prompt or "").strip()
    do_not_remember = bool(_DO_NOT_REMEMBER_RE.search(raw))
    if not raw:
        return {"retrieve": False, "reason": "empty", "do_not_remember": do_not_remember}
    # Questions, explicit identifiers/paths, or dates always stay searchable.
    if "?" in raw or _IDENTIFIER_RE.search(raw) or _DATE_HINT_RE.search(raw):
        return {"retrieve": True, "reason": "searchable", "do_not_remember": do_not_remember}
    folded = _fold(raw)
    cleaned = re.sub(r"[^\w\s]", " ", folded, flags=re.UNICODE)
    words = [w for w in cleaned.split() if w]
    if not words:
        return {"retrieve": False, "reason": "punctuation_only", "do_not_remember": do_not_remember}
    joined = " ".join(words)
    if len(words) <= 4 and (
        joined in _PHATIC_PHRASES or all(word in _PHATIC_WORDS for word in words)
    ):
        return {"retrieve": False, "reason": "phatic", "do_not_remember": do_not_remember}
    return {"retrieve": True, "reason": "searchable", "do_not_remember": do_not_remember}


@dataclass
class SessionMemoryState:
    session_id: str
    turn_id: str
    seen_passages: dict[str, str]
    seen_queries: list[str]
    turn_tokens_used: int
    turn_token_cap: int = DEFAULT_TURN_TOKEN_CAP


def _session_mem_path(settings: Settings, session_id: str) -> Path:
    key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return settings.vault / "_meta" / "cache" / "hooks" / "session_mem" / f"{key}.json"


def load_session_memory(
    settings: Settings,
    session_id: str,
    *,
    turn_id: str = "",
    reset: bool = False,
    turn_token_cap: int = DEFAULT_TURN_TOKEN_CAP,
) -> SessionMemoryState:
    path = _session_mem_path(settings, session_id)
    if reset or not path.exists():
        return SessionMemoryState(
            session_id=session_id,
            turn_id=turn_id,
            seen_passages={},
            seen_queries=[],
            turn_tokens_used=0,
            turn_token_cap=turn_token_cap,
        )
    data = read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    prev_turn = str(data.get("turn_id") or "")
    turn_tokens = int(data.get("turn_tokens_used") or 0) if (turn_id and prev_turn == turn_id) else 0
    return SessionMemoryState(
        session_id=session_id,
        turn_id=turn_id or prev_turn,
        seen_passages=dict(data.get("seen_passages") or {}),
        seen_queries=list(data.get("seen_queries") or [])[-32:],
        turn_tokens_used=turn_tokens,
        turn_token_cap=turn_token_cap,
    )


def save_session_memory(settings: Settings, state: SessionMemoryState) -> None:
    path = _session_mem_path(settings, state.session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=1):
        write_json(
            path,
            {
                "session_id_hash": hashlib.sha256(state.session_id.encode("utf-8")).hexdigest(),
                "turn_id": state.turn_id,
                "seen_passages": state.seen_passages,
                "seen_queries": state.seen_queries[-32:],
                "turn_tokens_used": state.turn_tokens_used,
                "turn_token_cap": state.turn_token_cap,
            },
        )


def reset_session_memory(settings: Settings, session_id: str) -> None:
    path = _session_mem_path(settings, session_id)
    path.unlink(missing_ok=True)
