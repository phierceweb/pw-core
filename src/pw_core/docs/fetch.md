# Fetch

Polite, SSRF-guarded HTTP fetching over stdlib `urllib` — no extra required, ships in the base install. Not to be confused with [`urls`](urls.md) / [`article-fetch`](article-fetch.md), the httpx-based URL-*inspection* tier behind `[http]`/`[articles]` (liveness checks, Wayback probes, article extraction): use `pw_core.fetch` when your project **downloads content** and wants pacing, retries, and safety without adding httpx; use the `[http]` tier when you need its inspection helpers and already accept httpx.

---

## Table of Contents

- [Quick usage](#quick-usage)
- [Fetcher](#fetcher)
- [Retry contract](#retry-contract)
- [Safety: SSRF guard and redirects](#safety-ssrf-guard-and-redirects)
- [Conditional GETs](#conditional-gets)
- [Form POST](#form-post)
- [encode_host](#encode_host)
- [browser_headers](#browser_headers)
- [Relationship to other helpers](#relationship-to-other-helpers)

## Quick usage

```python
from pw_core.fetch import fetch_text, fetch_bytes, Fetcher
from pw_foundation.utils.throttle import Throttle

final_url, text = fetch_text("https://example.com/docs/index.html")
final_url, data = fetch_bytes("https://example.com/files/report.pdf")

# A configured client for a crawl: identifying UA, 1 req/s pacing, 25 MiB cap
fetcher = Fetcher(
    user_agent="mytool/1.0 (+https://example.com/mytool)",
    throttle=Throttle.per_second(1),
    max_bytes=25 * 1024 * 1024,
)
final_url, data = fetcher.get_bytes(url)
```

Module-level `fetch_text` / `fetch_body` / `fetch_bytes` / `fetch_bytes_meta` / `not_modified` / `post_form` build a default `Fetcher` per call — fine for one-off fetches. Construct a `Fetcher` when a crawl shares configuration across many requests.

The first tuple element is always the **final URL after redirects** — stamp it into provenance comments, derive filenames from it, and `urljoin` follow-up requests against it, never against the URL you requested.

## Fetcher

Constructor knobs (all keyword-only):

| Knob | Default | Meaning |
|---|---|---|
| `user_agent` | kwarg > `PW_FETCH_UA` env > identifying pw-core default | Sent on every request. Give crawls a real contact UA. |
| `headers` | `None` | Merged over the default UA/Accept/Accept-Language set. |
| `retries` | `2` | Re-attempts after the first try. Must be `>= 0`; a negative value raises `InvalidInputError` at construction. |
| `throttle` | `None` | A [`Throttle`](https://github.com/phierceweb/pw-foundation/blob/main/src/pw_foundation/docs/throttle.md); acquired before **every** request, including retries and redirect hops. |
| `max_bytes` | `None` | Size cap on the wire read **and** the decoded body; overrun raises `ClientError`. `None` leaves both unbounded. |
| `require_public` | `True` | SSRF guard — see below. |
| `max_redirects` | `5` | Hop budget for the manual redirect walk. |
| `verify_tls` | kwarg > `PW_VERIFY_TLS` env > legacy `URL_CHECK_VERIFY_TLS` > on | Frozen at construction — see below. |

`get_text` decodes with `encoding` kwarg > Content-Type charset > utf-8, always with replacement. A charset Python has no text codec for (`utf8mb4`, `binary`) decodes as utf-8; an unknown `encoding` kwarg raises `LookupError`, since that one is the caller's. `get_bytes` defaults to a longer timeout than `get_text` (binary payloads run large on slow CDNs); both take a per-call `timeout_s`. Responses with `Content-Encoding: gzip`/`deflate` are decoded transparently; the default request headers advertise no `Accept-Encoding`, so servers send identity unless you opt in via headers.

Connections race the host's resolved addresses (RFC 8305, Happy Eyeballs): address families alternate, a new attempt starts every 250 ms while earlier ones are pending or at once when one fails, and the first to connect wins while every other attempt is closed at once — so a broken IPv6 route costs a quarter second before IPv4 is tried, not the whole `timeout_s`, which bounds the race.

Decoding runs against `max_bytes`, not just the wire read — a cap that bounded only the compressed bytes would leave a compressed response free to exhaust memory as it inflated. A body that exceeds the budget while inflating raises `ClientError` mid-decode, and one that cannot be decoded at all (bad magic, corrupt payload, truncated stream) raises `ClientError` rather than escaping as `gzip.BadGzipFile` / `zlib.error` / `EOFError`. **Set `max_bytes` on any fetcher pointed at URLs you don't control** — the default is unlimited in both directions.

### `timeout_s` does not bound a request

`timeout_s` is the socket timeout and applies **per read**, not to the request as a whole. A server that dribbles a few bytes at a time resets it on every read, so the call never returns and no amount of lowering `timeout_s` ends it. There is currently **no total-request bound** — a hung fetch hangs until the peer gives up.

The stall can come before any body byte arrives, while the status line is read, so a limit on the body does not catch it. **A long crawl needs its own liveness check:** watch progress externally (pages fetched, bytes written) and abort on a flatline; do not assume a fetch call returns.

The `[http]` tier (`utils/urls.py`, `article_fetch`, `url_liveness`, the API clients) uses **httpx**, not this `Fetcher`, and has the same gap — httpx's `timeout=` is likewise per-operation with no whole-request bound.

### TLS verification

Certificates are verified by default. Resolution is `verify_tls=` kwarg > `PW_VERIFY_TLS` > legacy `URL_CHECK_VERIFY_TLS` > on. An unrecognized value falls back to on.

`PW_VERIFY_TLS=0` disables verification for **every** outbound path in the process — this `Fetcher` tier and the `[http]` tier both. It is not scoped to URL inspection despite the legacy name; pass `verify_tls=False` to one `Fetcher` instead of reaching for the env var when only one client needs it.

Unlike the `[http]` tier, which re-reads the setting per request, a `Fetcher` resolves it **once at construction** and freezes it into its opener — rebuild the `Fetcher` to change policy. The module-level `fetch_text` / `fetch_bytes` / `fetch_bytes_meta` / `not_modified` helpers build a fresh `Fetcher` per call, so they pick up env changes immediately.

## Retry contract

Callers rely on every clause:

- **Permanent client errors (4xx except 408) raise immediately, with zero sleeps.** Callers implement their own 403 cooldowns and 404 fallbacks — an internal retry would double-pace them.
- **429 honors `Retry-After`**, capped at 30 s so a server can't park a crawl; malformed values fall back to the standard backoff.
- **5xx / 408 / network errors** back off `0.5 * (attempt + 1)` between attempts.
- **Exhausted retries re-raise the last exception raw.** `pw_core.fetch` never wraps transport errors: you get real `urllib.error.HTTPError` (branch on `.code`) and `URLError`. The only exceptions it *originates* are `InvalidInputError` (SSRF block, or a URL or redirect `Location` with an unreadable host or port) and `ClientError` (size cap, undecodable `Content-Encoding`, truncated body). Body-level `ClientError`s are raised **outside** the retry loop and are not retried — a malformed encoding is a server defect, and re-pulling the body cannot fix it.

## Safety: SSRF guard and redirects

Redirects are walked manually: each 3xx hop's `Location` is resolved and — when `require_public` is on — re-validated with [`url_safety.assert_public_url`](urls.md) before it is followed, so a public URL cannot bounce the fetch onto localhost, a private range, carrier-grade-NAT shared space (`100.64.0.0/10`, i.e. cloud pod networks), or a cloud-metadata endpoint. Blocked targets raise `InvalidInputError`; unresolvable hosts fail closed. Exceeding `max_redirects` raises the last 3xx `HTTPError`. A hop to a URL that is not `http` or `https` (`file://`) raises `InvalidInputError`, with or without `require_public`. The guard resolves the host when it checks it and the connection resolves it again, so a host whose DNS answer changes between the two (rebinding) is not stopped: `Fetcher` does not pin the vetted address — see [DNS rebinding](urls.md#what-it-does-not-cover-dns-rebinding).

A URL — the one requested or a hop's `Location` — is trimmed of surrounding whitespace, its host is IDNA-encoded and lowercased as a browser sends it, and its spaces, control and non-ASCII characters after the host are percent-encoded as UTF-8 (a `Location` whose bytes are not UTF-8 keeps them, percent-encoded); existing `%` escapes are kept. The final URL returned is that encoded form, and the SSRF guard checks it. A host the standard codec would send somewhere a browser does not (`faß.de` to `fass.de`: a sharp s, a final sigma, a joiner, a Hangul or Khmer filler, a Mongolian soft hyphen, one of five CJK compatibility ideographs, a character newer than Unicode 3.2 that is not a letter, digit or symbol, a label that NFKC splits in two, or a host whose decoded form NFKC changes) is refused rather than guessed. A host that cannot be encoded or holds a `%`, a non-ASCII host that is not a DNS name once encoded (a compatibility character that becomes `/`, `@`, `:`, `?` or a space), an authority holding a space, control or non-ASCII character, a port that is not a number in range, or a character UTF-8 cannot encode raises `InvalidInputError` before any request — for a hop, naming the `Location`. `InvalidInputError` is also a `ValueError`.

`URL_FETCH_ALLOW_PRIVATE=1` opts out of the address check (dev, local mirrors); pass `require_public=False` when a specific client legitimately targets private hosts.

## Conditional GETs

`get_body` returns a `Body`: the final URL, the raw bytes, the Content-Type charset and the validators, with `Body.text()` decoding exactly as `get_text` does. Use it when the bytes decide whether you want text — a document served where a page was expected — so one request serves both. `get_bytes_meta` returns the response's cache validators (`Validators`: `etag`, `last_modified`) alongside the body, for callers that persist them. `not_modified(url, etag=..., last_modified=...)` performs one conditional GET and returns `True` **only on a definitive 304, or on a 200 carrying the strong ETag it was sent** — a server that ignores `If-None-Match` but still names the same bytes. Weak ETags (`W/`), a matching `Last-Modified`, and any other 2xx status never count. The 200 path trusts the ETag of a server that has already ignored the conditional header, so a server that sends one ETag for changing content reads as unchanged on every probe; pass `require_304=True` for a source like that, and only a 304 counts. Anything else (changed content, missing validators, any error) returns `False` so the caller can always fall back to a full fetch. It never raises, and sends no request when both validators are `None`.

## Form POST

`post_form(url, fields)` sends `fields` urlencoded as UTF-8 with `Content-Type: application/x-www-form-urlencoded; charset=UTF-8` and returns a `Body`, as `get_body` does:

```python
body = fetcher.post_form("https://example.com/search", {"q": "pumps", "page": "2"})
html = body.text()
```

It **never follows a redirect**: a 3xx raises its `HTTPError`, because following would re-send the form wherever `Location` points or quietly turn it into a GET. Everything else is the GET policy — user agent, headers, throttle, `max_bytes`, the SSRF guard on the URL, and the [retry contract](#retry-contract), so a 5xx re-sends the form. Post to an endpoint that is not idempotent from a `Fetcher(retries=0)`, or with the module-level `post_form(url, fields, retries=0)`.

## encode_host

`encode_host(host)` returns a host IDNA-encoded and lowercased, by the rule `Fetcher` applies to every URL and redirect hop ([Safety](#safety-ssrf-guard-and-redirects)). Use it when your own code builds or compares URLs that a `Fetcher` will later send, so both agree on the host:

```python
from pw_core.fetch import encode_host

encode_host("bücher.example")  # "xn--bcher-kva.example"
```

It takes the host alone — no scheme, userinfo, port or brackets — and raises `InvalidInputError` for a host that cannot be encoded, is not a DNS name once encoded, or that a browser might send elsewhere (the cases listed under Safety).

## browser_headers

`browser_headers()` returns a fresh copy of a full browser-fingerprint header set (real browser UA, `Accept`, `Accept-Language`, `Sec-Fetch-*`, `Accept-Encoding: gzip, deflate` — never brotli). Some sites 403 the lean default header set on their *public* pages; pass this when a legitimate fetch of public content hits bot blocking:

```python
fetcher = Fetcher(headers=browser_headers())
```

Prefer the identifying default UA everywhere it works — the fingerprint set is for sources that reject it, not a first resort.

## Relationship to other helpers

- [`throttle`](https://github.com/phierceweb/pw-foundation/blob/main/src/pw_foundation/docs/throttle.md) — the pacing primitive `Fetcher` composes; use it directly for non-HTTP rate limits.
- [`urls`](urls.md) — httpx URL-inspection tier (`check_url`, `fetch_url_content`) behind `[http]`; shares the SSRF guard.
- [`article-fetch`](article-fetch.md) — extraction-grade article fetching with Wayback fallback, behind `[articles]`.
- [`fetch-images`](fetch-images.md) — the markdown remote-image localizer built on this module.
