# Web-search daemon (`nano_websearch`)

| Operation | |
|---|---|
| `search` | `query`, `max_results`, `providers`, `site`, `recency`, `region`. Fans out to providers concurrently and merges by reciprocal-rank fusion, de-duplicated by URL. Returns `status` (FOUND / NONE / AMBIGUOUS) and `candidates` with per-provider ranks. Results are cached in durable object storage (`cache_ttl_s`). |
| `fetch` | `url` (string, or a search candidate via `{"ref": ...}`), `max_chars`, `include_links`, `save`. Follows redirects (re-checking each hop), extracts title/text/links from HTML, and saves binary bodies as artifacts. |

Providers:
- `duckduckgo`: HTML endpoint, no key, politely rate-limited.
- `searxng`: set `NANO_SEARXNG_URL`.
- `brave`: set `NANO_BRAVE_API_KEY`.

Select providers with `NANO_SEARCH_PROVIDERS=duckduckgo,searxng`.

**SSRF guard:** `fetch` refuses private, loopback, link-local and reserved
addresses unless `fetch.allow_private` / `NANO_WEB_ALLOW_PRIVATE=1`.

**Contact:** some sites, Wikipedia among them, answer 403 to programs that do not say
who runs them. `NANO_WEB_CONTACT` (an address or a page about your Nano) is then sent
to every site that is fetched, so choose something you do not mind being public.
Nano does not pretend to be a browser.

If one provider fails, the search still returns results from the others.
Only an all-provider failure is an error, and it is retryable when the cause is.
