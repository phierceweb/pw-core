# `pw_core.clients.brave`

HTTP client for the Brave Web Search API. A real search backend with a real index — useful as an alternative or fallback to LLM-with-search agents (Perplexity, etc.) which can hallucinate URLs from training data.

## Why use Brave (vs LLM search)

LLM-with-search hybrids (Perplexity Sonar, etc.) synthesize their output from retrieval signals. They can confidently emit URLs to articles that never existed, especially when retrieval came up empty and the model didn't want to return nothing. Bolt-on URL verifiers catch some fabrications post-hoc, but the better architecture constrains the *input*: real search API → real URLs → fetch → LLM extracts from the fetched content.

Brave is the cheapest reasonable option for that pattern:

- ~$0.005/call on the paid tier (vs ~$0.05–$0.15 for LLM search calls)
- Free tier: 2,000 calls/month, 1 query/second
- Structured JSON results — no source-block parser needed
- Explicit pricing — easy to budget against

The pattern: **`brave.search()` → list of real URLs → `article_fetch.fetch_article()` → article text → LLM extract**. URLs come from Brave's index; LLM never invents them.

## Installation

Brave API access requires a subscription token from [brave.com/search/api](https://brave.com/search/api/). Set:

```bash
BRAVE_API_KEY=<your-token>
```

Requires the `[llm]` extra (it ships the `httpx` transport this client uses): `pip install 'pw-core[llm]'`. Importing `pw_core.clients.brave` without it raises a friendly `ImportError` naming the extra.

## Usage

### One-shot

```python
from pw_core.clients.brave import get_client

client = get_client()  # reads BRAVE_API_KEY from env

results, usage = client.search("james webb telescope latest images", count=5)

for r in results:
    print(r["url"])
    print(r["title"])
    print(r["description"])
    print(r["page_age"])  # ISO date if Brave knows publish date
```

### `search()` parameters

| Parameter | Default | Meaning |
|---|---|---|
| `count` | `10` | Results to return, clamped to 1–20 |
| `freshness` | `None` | `"pd"` / `"pw"` / `"pm"` / `"py"` (past day, week, month, year) or `"YYYY-MM-DDtoYYYY-MM-DD"` |
| `country` | `"us"` | Two-letter country code for localization |
| `safesearch` | `"moderate"` | `"off"`, `"moderate"` or `"strict"` |
| `extra_params` | `None` | Raw query params merged onto the request |

### With recency filter

```python
results, _ = client.search(
    "new graphics card launch",
    freshness="pw",  # past week
    count=10,
)

# Or absolute range:
results, _ = client.search(
    "march madness bracket results",
    freshness="2025-03-01to2025-03-31",
)
```

### Forwarding usage into run tracking

The `usage` dict carries `cost_usd`, `duration_ms`, `prompt_tokens`, and `completion_tokens` (the token counts are always `0` — Brave bills per-call). Those are the keys `LlmRunRepo.record` reads from `usage`, so it forwards directly:

```python
from pw_core.llm.tracking import LlmRunRepo

results, usage = client.search(query)

LlmRunRepo().record(
    agent_type="web_searcher",
    model="brave-web-search-v1",
    usage=usage,  # prompt/completion tokens are always 0
    status="success",
)
```

### Custom cost rate

If your account is on a different pricing tier, set the rate in env or on the client:

```python
client = get_client(cost_per_call_usd=0.003)

# Or via env:
# BRAVE_COST_PER_CALL_USD=0.003
```

## Result shape

Each result dict has:

| Key | Type | Meaning |
|---|---|---|
| `url` | `str` | The result URL |
| `title` | `str` | Page title |
| `description` | `str` | Snippet (may contain HTML highlight tags `<strong>`) |
| `age` | `str \| None` | Human-readable, e.g. "2 days ago" |
| `page_age` | `str \| None` | ISO-8601 publish date if Brave knows it |

## Errors

Every failure raises `BraveSearchError` (subclass of `pw_foundation.exceptions.ClientError`):

- No API key at construction
- Empty query
- Network timeout (after `request_timeout` seconds, or `BRAVE_CONNECT_TIMEOUT_S` seconds to connect; no retry)
- Transport error (DNS, connection refused, etc.)
- HTTP 401/403 → "auth failed"
- HTTP 429 → "rate-limited"
- Other non-2xx → wrapped with status code
- Non-JSON response body
- An API key that cannot go in a header, such as one with a trailing newline or a non-ASCII character: refused before connecting, in an error that does not quote it

A failed call leaves the API key out of the traceback's locals, for a log that prints them: the `httpx` frames that held the key have theirs cleared.

Callers should catch and treat as a hard failure — the client doesn't retry automatically. If you need retries (transient 5xx, network flakes), wrap with `tenacity` at the call site:

```python
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)
from pw_core.clients.brave import get_client, BraveSearchError


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential_jitter(multiplier=2, max=30),  # on tenacity 9.1 the keyword is initial
    retry=retry_if_exception_type(BraveSearchError),
)
def search_with_retry(query):
    return get_client().search(query)
```

## Rate limiting

Brave free tier is **1 query per second**. The client never auto-sleeps — callers manage QPS. For batched workloads, either:

1. Pace the loop with [`Throttle`](https://github.com/phierceweb/pw-foundation/blob/main/src/pw_foundation/docs/throttle.md) — `Throttle.per_second(1)`, then `acquire()` before each `search()`. Thread-safe, so the cap holds even when the calls fan out through `pw_foundation.parallel.run_parallel`.
2. Use the paid tier (higher QPS).

## Env vars

| Var | Default | Purpose |
|---|---|---|
| `BRAVE_API_KEY` | — (required) | Subscription token |
| `BRAVE_BASE_URL` | `https://api.search.brave.com/res/v1` | API base URL |
| `BRAVE_REQUEST_TIMEOUT` | `30` | Per-request socket timeout (seconds) |
| `BRAVE_CONNECT_TIMEOUT_S` | `10` | Seconds allowed to connect, within the request timeout; `0` or less = no separate bound |
| `BRAVE_COST_PER_CALL_USD` | `0.005` | Logged cost per call |

Resolved through [`utils.env`](https://github.com/phierceweb/pw-foundation/blob/main/src/pw_foundation/docs/env.md): an explicit `get_client(...)` argument wins over the env var, which wins over the default. A malformed value warns and falls back to the default rather than raising.

## Other public names

From `pw_core.clients.brave`:

- `BraveSearchClient` — the client class `get_client()` returns.
- `BraveSearchError` — every failure above.
- `reset_client()` — drops the module-level singleton.

## See also

- `pw_core.utils.article_fetch` — the natural pairing: Brave gives you URLs, article_fetch turns them into structured content
- [`throttle`](https://github.com/phierceweb/pw-foundation/blob/main/src/pw_foundation/docs/throttle.md) — the pacing primitive for holding the free tier's 1 QPS cap
