from __future__ import annotations

from typing import Any

from .config import Settings
from .index import search_composite
from .maintenance import run_turn


def prepare(
    settings: Settings,
    text: str,
    *,
    limit: int | None = None,
    seen_passages: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Prepare one provider-neutral agent turn.

    Advances bounded maintenance cadence, runs O(1) bounded index sync + composite
    retrieval, verifies selected passages against disk, and records injections.
    """
    maintenance = run_turn(settings)
    search_resp = search_composite(
        settings,
        text,
        limit=limit,
        max_per_page=1,
        include_1hop=True,
        seen_passages=seen_passages,
        assess_freshness=True,
        track=True,
    )
    return {
        "query": text,
        "context": search_resp["results"],
        "mode": search_resp["mode"],
        "index_sync": search_resp["index_sync"],
        "maintenance": maintenance,
    }
