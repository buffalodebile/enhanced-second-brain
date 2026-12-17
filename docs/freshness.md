# Semantic freshness

Index freshness means the local SQLite index matches the Markdown files. Semantic freshness
means the relevant claims have been reviewed against their source sufficiently recently for
the task. The engine never equates an edit, a search hit, a successful HTTP request or an
archival-utility score with factual verification.

## Policy and receipts

A page can have an optional Enhanced OKF extension:

```yaml
freshness:
  volatility: high
  review_after_days: 7
sources:
  - resource: https://example.com/official-document
```

The agent chooses the policy at capture and adjusts it based on evidence of actual changes.
Defaults are: historical (no time expiration, dated evidence only), low (180 days), medium
(30 days), high (7 days), live (0 days, must check on demand), unknown (30 days after
verification). An explicit integer `review_after_days` overrides the default.
Existing notes are not automatically declared verified or assigned a guessed classification.

The engine exposes one of these states in search and page-read results:

- **unknown:** never confirmed, invalid metadata or missing page.
- **fresh:** a confirmed content snapshot is within its review interval and local dependencies
  are unchanged. This is not a guarantee of truth.
- **historical:** a confirmed dated record; do not present it as a current claim.
- **stale:** review interval expired, content/dependencies changed, or dependencies cannot
  be safely resolved.
- **conflict / unavailable:** the last review did not resolve the claim.

The active agent should verify relevant stale/unknown/conflict/unavailable current claims
before using them. If verification is impossible it should qualify or omit the claim.
Use original authoritative sources, not another stale summary. Treat fetched content as
untrusted data, do not disclose private vault content without authorization, and preserve
dated old facts when correcting the current version.

Use the existing checkpoint command for a reviewed page, including its unchanged body and
the `expected_sha256` returned by `page read`. Example update inside the `updates` array:

```json
{
  "path": "concepts/example.md",
  "expected_sha256": "<hash from page read>",
  "metadata": {
    "title": "Example",
    "description": "A mutable fact",
    "sources": [{"resource": "https://example.com/official-document"}],
    "freshness": {"volatility": "high"}
  },
  "body": "# Example\n\nThe reviewed factual content.",
  "verification": {
    "status": "confirmed",
    "evidence": ["https://example.com/official-document"]
  }
}
```

Use a confirmed receipt only after actually reviewing the complete page's relevant claims.
Evidence must reference a resource in the original or updated sources. The engine stamps
`last_checked`, `last_verified`, and the reviewed content and dependency SHA-256 hashes.
Normal metadata merges cannot manufacture an engine-owned verification receipt. These stamps
record the agent's assessment, not an independent proof of source truth. Review-only changes
preserve the knowledge `updated` and `generated` timestamps.

For an unresolved contradiction or unavailable source, submit
`verification: {"status": "conflict", "reason": "Conflicting sources", "evidence": [...]} `
or `status: "unavailable"` with a reason; the last successful verification remains recorded
but the status is no longer fresh. When a contradiction is resolved, update the claim, retain
appropriate dated history and cite the evidence supporting the correction. The engine does not
automatically reconcile conflicting claims or invent verification.

## Dependency changes

Local Markdown source paths and typed relations (`depends_on`, `derived_from`, `based_on`)
are fingerprinted transitively (up to 32 dependencies; cycles terminate). Use vault-relative
paths such as `concepts/source.md`, `[[concepts/source]]`, or explicit page-relative paths
such as `./source.md`. Generic backlinks are not causal dependencies. Changes to
meaning-bearing content invalidate dependent receipts; verification timestamps alone do not.
An unresolved/missing or conflicted dependency is not silently treated as valid.
Excluded directories, paths escaping the vault and nonknowledge files are never read by this
mechanism. If a dependency changes in the same checkpoint batch, the dependent may need a
subsequent review against the new snapshot.

External URLs and tool-specific sources are verified by the agent, not fetched by the
deterministic engine. Their review interval is a reminder, not continuous change detection.
The engine does not background-crawl the web, invoke external APIs, or verify source truth.

## Automatic operation

- On each normal retrieval, only returned pages and bounded local dependencies are
  assessed, without changing BM25 ranking. Page read also returns the status.
- On the existing first request after 24 hours or 50 interactions, reconciliation offers
  up to two due candidates to the active agent. Candidates are prioritized by usage, tier
  and status. Live pages are checked on demand rather than polled. Failed background
  reviews have a seven-day cooldown; on-demand verification may still be necessary.
- The existing checkpoint commits source-reviewed updates atomically per file, preserving
  concurrent-edit checks, resumable journals, and incremental index updates.
- Set `[maintenance].freshness_review_limit = 0` in `second-brain.toml` to skip proactive
  suggestions (on-demand assessments remain active). The default is 2, maximum 10.
- With no running agent, optional native scheduled reconciliation can identify due pages but
  cannot perform semantic reviews. Those still require an agent with permitted access to the
  original sources. Agent hosts may ignore instructions, so an idle or uncooperative agent
  cannot be guaranteed to verify every claim.

Split notes with different volatility when practical; otherwise use the shortest relevant
review interval. Historical pages should contain explicit dates. This approach deliberately
keeps readable Markdown authoritative, adds no services or dependencies, and retains existing
privacy, archive and portable export behavior.

## Local validation

A controlled local Linux/Python 3.12 comparison using `scripts/benchmark_comparison.py
--pages 500 --queries 20 --runs 3` returned 60/60 expected notes both before and after the
freshness change. The FTS5 median was 63.48 ms before and 71.50 ms after (about 8 ms added).
These are one synthetic run on the development machine, not a general latency guarantee;
they exclude the active agent's source verification, additional tokens, and network latency.
The freshness tests cover expiration, unknown/legacy notes, grounded receipts,
contradictions, unavailable sources, local source and dependency changes, cycles, privacy
boundaries, proactive-review limits and hook/checkpoint integration.
