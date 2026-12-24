# OpenRouter Client

Thin wrapper around the OpenRouter chat completions API (OpenAI-compatible). Provides timeout management, provider routing, usage tracking, and Perplexity citation handling.

## Quick start

```python
from pw_core.clients.openrouter import get_client

client = get_client()
content, usage = client.chat(
    messages=[{"role": "user", "content": "Hello"}],
    model="anthropic/claude-sonnet-4.6",
)
```

`get_client()` is a module-level singleton — reads env vars on first call, returns the cached instance after that. For a fresh, independently-configured instance (different timeout, retry, etc. in the same process), use `new_client()`, which has the same env-var resolution but no caching. `get_client()` is a caching wrapper over `new_client()`.

## Configuration

Set via environment variables or pass explicitly to `get_client()`:

| Env var | Default | Description |
|---------|---------|-------------|
| `OPENROUTER_API_KEY` | (required) | API key |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | API base URL |
| `APP_NAME` | `""` | Sent as `X-Title` header |
| `APP_URL` | `""` | Sent as `HTTP-Referer` header |
| `OPENROUTER_PROVIDER_IGNORE` | `""` | Comma-separated providers to exclude |
| `OPENROUTER_DATA_COLLECTION` | `""` | `allow` or `deny`: the provider [data policy](#data-policy). Environment only, no argument |
| `REQUEST_TIMEOUT` | `120` | Per-request socket timeout (seconds) |
| `OPENROUTER_CONNECT_TIMEOUT_S` | `10` | Seconds allowed to connect, within the request timeout; `0` or less = no separate bound |

Plus a constructor / `get_client()` kwarg:

| Kwarg | Default | Description |
|---|---|---|
| `retry` | `0` | Auto-retry count for transient failures (a failure to connect, a connect or pool timeout, 429, 500/502/503/504). `retry=0` raises on the first failure. `retry=1` makes up to 2 total attempts. 4xx other than 429 are caller errors and NOT retried. |

## chat()

```python
content, usage = client.chat(
    messages=[
        {"role": "system", "content": "You are a research assistant."},
        {"role": "user", "content": "Summarize this document."},
    ],
    model="anthropic/claude-sonnet-4.6",
    temperature=0.2,  # default 0.2
    max_tokens=4096,  # default 4096
    top_p=1.0,  # default 1.0
    response_format=None,  # optional structured output format
    timeout=None,  # override per-request timeout
)
```

### Return values

**content** (`str`): The assistant's response text, exactly as returned by the model — nothing is appended.

**usage** (`dict`): Token counts and cost. Carries the shared key set of [`AnthropicClient.chat`](anthropic.md) and [`ClaudeCodeClient.chat`](claude-code.md):

```python
{
    "prompt_tokens": 1200,  # uncached input — cache_read_tokens already subtracted
    "completion_tokens": 450,
    "cache_read_tokens": 0,  # from prompt_tokens_details.cached_tokens when present
    "cache_write_tokens": 0,
    "reasoning_tokens": 0,  # from completion_tokens_details.reasoning_tokens
    "cost_usd": 0.0023,  # from OpenRouter's reported `cost` field
    "duration_ms": 3400,
    "system_fingerprint": None,
    "finish_reason": "stop",  # None when the route omits it
}
```

`prompt_tokens` is the **uncached** input. OpenRouter reports it cache-inclusive (the OpenAI shape); the client subtracts `cache_read_tokens` so the key means the same thing here, in [`AnthropicClient`](anthropic.md) and in [`ClaudeCodeClient`](claude-code.md) — and so [`pw_core.pricing`](pricing.md) can bill the cache columns on top of it without double-charging. Total input the model saw is `prompt_tokens + cache_read_tokens + cache_write_tokens`. A route reporting more cached tokens than prompt tokens clamps to 0, never negative.

`cost_usd` is OpenRouter's own reported cost for the call (the `usage.cost` field). When a route does not surface one, the client falls back to a local [`pw_core.pricing`](pricing.md) estimate over the same token split it records — so treat the number as billing truth only when the route reports `cost`.

`finish_reason` is the first choice's finish reason as the route reported it (`None` when absent). **`"length"` means the model hit `max_tokens` and `content` is truncated mid-stream** — a short string that looks complete. Truncated content is still returned (so [`parse_llm_json(recover=True)`](llm-parse.md) can salvage it), and the client logs an `openrouter_truncated` warning; callers that need whole responses must check the key (or hand it to [`parse_llm_json(truncated=...)`](llm-parse.md#detecting-truncation-truncated-not-the-text)):

```python
content, usage = client.chat(messages, model=model, max_tokens=4096)
if usage.get("finish_reason") == "length":
    ...  # retry with a larger max_tokens, or continue the completion
```

A response with an empty or missing `choices` array raises `OpenRouterError` rather than an `IndexError`/`KeyError`.

For routes that return citations (e.g. Perplexity models), `usage` additionally carries a `citations` key — a plain list of URL strings. The key is present only when the response includes citations:

```python
usage["citations"]  # ["https://example.com/article1", "https://example.com/article2"]
```

## Provider routing

Exclude unreliable providers:

```bash
# In .env
OPENROUTER_PROVIDER_IGNORE=Together,DeepInfra
```

Or via code:

```python
client = OpenRouterClient(
    api_key="...",
    provider_ignore=["Together", "DeepInfra"],
)
```

The ignore list is merged with any per-request `provider` config passed in `**kwargs`.

### Data policy

```bash
# In .env
OPENROUTER_DATA_COLLECTION=deny
```

`deny` asks OpenRouter to route only to providers that do not collect request data; `allow` sends its default by name. Unset, nothing is sent. The value goes into every chat request as `provider.data_collection`, unless the call's own `provider` argument, or a `provider` in `model_router.yaml`, carries one:

```python
client.chat(messages, model, provider={"data_collection": "allow"})
```

- It is read when a client is built, one you construct yourself included. Any other value raises `ConfigurationError` there, before any request.
- With `deny`, OpenRouter refuses a model that no such provider serves, and `chat()` raises `OpenRouterError`. `preflight()` cannot tell beforehand.
- With `fallback: true` on an agent, the [model router](model-router.md) can send the messages to the next backend, where this setting does not apply: after a refusal in `call_with_fallback`, and whenever a bad value keeps the OpenRouter client from being built, which it logs as `router_backend_unavailable`.
- A reply already in the [response cache](llm-cache.md) is served whatever the policy is now.

## Preflight check

Before launching a long batch of calls, run `client.preflight()` to catch a missing API key or unreachable host in single-digit seconds — hits the cheap `GET /models` endpoint instead of burning an LLM call.

```python
from pw_core.clients.openrouter import get_client, OpenRouterError

client = get_client()
try:
    client.preflight()
except OpenRouterError as e:
    # Message names OPENROUTER_API_KEY for 401/403; carries
    # context["preflight"] = True so log filters can distinguish
    # preflight failures from per-call failures.
    print(f"Cannot start batch: {e}")
    sys.exit(1)
```

`preflight(timeout=N)` overrides the default 30-second timeout. Raises `OpenRouterError` on any failure — auth (401/403), unreachable host, network timeout, 5xx server error.

## Retry on transient failure

`retry=N` on the constructor / `get_client()` enables auto-retry on transient failures. Retried: a failure to connect (`httpx.ConnectError` — a refused connection or a DNS failure —, `httpx.ConnectTimeout`, `httpx.PoolTimeout`) and status 429, 500, 502, 503, 504. NOT retried:

- A read or write timeout, or a connection reset or cut mid-response. The request may have been sent, so the completion may already be generated and billed, and a retry would pay for the same prompt twice.
- Any other failure to send, such as a malformed URL or a proxy's refusal.
- Any other status: 4xx other than 429 (caller errors that won't get better on the next try) and other 5xx such as 501/505/507.

```python
client = get_client(retry=2)  # up to 3 total attempts
content, usage = client.chat(messages, model="...")
# Each retry logs warning event openrouter_retry_status / _retry_timeout / _retry_connect
# with attempt count, status, body head, and the delay it slept.
```

### Pacing

Every re-attempt sleeps first — an unpaced retry budget would burn all its attempts inside a millisecond, while the rate-limit window that rejected the first call is still saturated.

- **429 with a numeric `Retry-After`** — sleeps for that many seconds, clamped to 0–30. A malformed or absent header (an HTTP-date form, or a `NaN`) falls back to backoff; a negative value floors to no wait rather than reaching `time.sleep`, which rejects it.
- **Everything else** (500/502/503/504, a connect or pool timeout, 429 without the header) — `0.5 s × attempt number` (0.5 s, 1.0 s, 1.5 s …) plus up to 25% jitter, so parallel workers don't re-hit the same window in lockstep.
- **The final attempt never sleeps** — the error raises immediately once the budget is spent.

`Retry-After` is honoured on 429 only; on 5xx it is ignored, matching [`pw_core.fetch`](fetch.md).

## Timeout handling

`request_timeout` caps a request's read, write and pool waits; connecting gets at most `OPENROUTER_CONNECT_TIMEOUT_S` seconds of it (the table above), so an unreachable network fails fast instead of holding a worker for the whole request timeout. A timeout raises `OpenRouterError` with the model, the timeout that fired (the connect bound for a connect timeout), the attempt count and whether the request had been sent (`sent`) in `context`.

There is no separate wall-clock cap. Python threads can't be cancelled, so a sync wrapper around the call could only notify-early, not actually stop the request. If a true wall-clock deadline matters for your workload, run the call inside `asyncio.timeout(...)` against `httpx.AsyncClient`.

## Error handling

These raise `OpenRouterError` (a subclass of `ClientError` → `AppError`):

- A timeout or transport failure, such as a DNS failure or a refused or reset connection.
- A request that cannot be built or sent: a malformed base URL, a proxy's refusal, an API key that cannot go in a header, a `NaN` in the body, an unreadable CA file.
- A non-200 status, a 200 whose body is not JSON, an `error` body, and a response with no `choices`.

For the first two, and a body that is not JSON, the context carries `attempts` and `sent`, and the original error is the `__cause__`. `sent` is `False` for a failure known to precede sending and `True` otherwise, including when it cannot be told:

```python
from pw_core.clients.openrouter import OpenRouterError

try:
    content, usage = client.chat(messages, model=model)
except OpenRouterError as e:
    # e.context has {"model": "...", "status_code": 429, ...}
    log_exception(e)
```

`chat()` and `preflight()` refuse an API key that cannot go in a header, such as one with a trailing newline or a non-ASCII character, before connecting. The error says what is wrong with the key and does not quote it.

A failed call leaves the API key out of the traceback's locals, for a log that prints them: the `httpx` frames that held the key have theirs cleared.

## Multiple clients

For projects that need different configurations (e.g. two agents with different timeouts), use `new_client()` — it bypasses the singleton cache and reads any unset args from env:

```python
from pw_core.clients.openrouter import new_client

search_client = new_client(request_timeout=60)
summary_client = new_client(request_timeout=120)
```

Or construct `OpenRouterClient` directly when you want to pass every arg explicitly:

```python
from pw_core.clients.openrouter import OpenRouterClient

search_client = OpenRouterClient(
    api_key=cfg.OPENROUTER_API_KEY,
    request_timeout=60,
)
```

## Testing

### Reset the singleton

```python
from pw_core.clients.openrouter import reset_client

# Reset the singleton between tests
reset_client()
```

### Injecting a fake via the ChatClient protocol

For unit tests that shouldn't hit OpenRouter at all, type-annotate against `pw_core.clients.ChatClient` and inject a fake. No inheritance needed — any object with a matching `chat()` method satisfies the protocol.

```python
from pw_core.clients import ChatClient


class SummaryService:
    def __init__(self, llm: ChatClient) -> None:
        self._llm = llm

    def summarize(self, text: str) -> str:
        content, _usage = self._llm.chat(
            messages=[{"role": "user", "content": f"Summarize: {text}"}],
            model="anthropic/claude-sonnet-4.6",
        )
        return content
```

In production, pass the real client:

```python
from pw_core.clients.openrouter import get_client

service = SummaryService(llm=get_client())
```

In tests, pass a fake:

```python
class FakeChatClient:
    def chat(self, messages, model, **kwargs):
        return "fake summary", {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cost_usd": 0.0,
            "duration_ms": 1,
        }


def test_summarize():
    service = SummaryService(llm=FakeChatClient())
    assert service.summarize("hello") == "fake summary"
```

The `ChatClient` protocol is `@runtime_checkable`, so `isinstance(fake, ChatClient)` works if you need it — but prefer static type-checking over runtime checks.

## Other public names

From `pw_core.clients.openrouter`:

- `DEFAULT_PREFLIGHT_TIMEOUT_SECONDS` — `preflight()`'s default timeout.
