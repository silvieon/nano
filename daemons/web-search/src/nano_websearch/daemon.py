"""Nano web-search daemon.

Operations
----------
``search``  fan out to the configured providers concurrently, merge results
            with reciprocal-rank fusion and classify them per
            docs/io-contracts.md as FOUND / NONE / AMBIGUOUS.
``fetch``   retrieve a URL and return readable text, title and links (or
            save the raw body as an artifact). Private/loopback addresses
            are refused unless explicitly allowed (SSRF guard).

Configuration (TOML ``NANO_WEB_SEARCH_CONFIG`` and/or environment)::

    [search]
    providers = ["duckduckgo", "searxng"]   # NANO_SEARCH_PROVIDERS
    cache_ttl_s = 900                        # NANO_SEARCH_CACHE_TTL
    [providers.searxng]
    base_url = "http://searxng:8080"         # NANO_SEARXNG_URL
    [providers.brave]
    api_key_env = "BRAVE_API_KEY"            # or NANO_BRAVE_API_KEY
    [providers.duckduckgo]
    min_interval_s = 1.0                     # politeness delay per request
    [fetch]
    max_bytes = 2097152                      # NANO_WEB_MAX_FETCH_BYTES
    allow_private = false                    # NANO_WEB_ALLOW_PRIVATE
    contact = ""                             # NANO_WEB_CONTACT: told to every site fetched
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import socket
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from nano_daemon import (
    InvalidInput,
    PermissionDenied,
    Result,
    TaskContext,
    ToolDaemon,
    Transient,
    Unavailable,
    load_config,
)
from nano_daemon.net import is_public

from .extract import extract
from .providers import PROVIDERS, USER_AGENT, Candidate, Provider

RRF_K = 60


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    def __init__(self, data: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> None:
        data = data or {}
        env = dict(os.environ if env is None else env)
        search = data.get("search", {})
        fetch = data.get("fetch", {})
        prov = {k: dict(v) for k, v in data.get("providers", {}).items()}

        names = env.get("NANO_SEARCH_PROVIDERS")
        self.providers: list[str] = (
            [n.strip() for n in names.split(",") if n.strip()]
            if names
            else list(search.get("providers", ["duckduckgo"]))
        )
        self.cache_ttl_s = float(env.get("NANO_SEARCH_CACHE_TTL") or search.get("cache_ttl_s", 900))
        self.max_fetch_bytes = int(env.get("NANO_WEB_MAX_FETCH_BYTES") or fetch.get("max_bytes", 2 << 20))
        self.allow_private = (
            _truthy(env["NANO_WEB_ALLOW_PRIVATE"]) if "NANO_WEB_ALLOW_PRIVATE" in env
            else bool(fetch.get("allow_private", False))
        )
        self.timeout_s = float(fetch.get("timeout_s", 20))
        contact = " ".join((env.get("NANO_WEB_CONTACT") or fetch.get("contact", "")).split())
        self.user_agent = USER_AGENT.replace(")", f"; {contact})") if contact else USER_AGENT

        if env.get("NANO_SEARXNG_URL"):
            prov.setdefault("searxng", {})["base_url"] = env["NANO_SEARXNG_URL"]
        if env.get("NANO_DDG_URL"):
            prov.setdefault("duckduckgo", {})["base_url"] = env["NANO_DDG_URL"]
        brave = prov.setdefault("brave", {})
        if env.get("NANO_BRAVE_API_KEY"):
            brave["api_key"] = env["NANO_BRAVE_API_KEY"]
        elif brave.get("api_key_env"):
            brave["api_key"] = env.get(brave["api_key_env"], "")
        prov.setdefault("duckduckgo", {}).setdefault("min_interval_s", 1.0)
        self.provider_settings = prov

        unknown = [p for p in self.providers if p not in PROVIDERS]
        if unknown:
            raise ValueError(f"unknown search providers {unknown}; available {sorted(PROVIDERS)}")


class _Throttle:
    """Per-provider politeness: at most one request per ``min_interval_s``."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.lock = asyncio.Lock()
        self.last = 0.0

    async def __aenter__(self):
        if self.interval <= 0:
            return
        await self.lock.acquire()
        wait = self.last + self.interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    async def __aexit__(self, *exc):
        if self.interval <= 0:
            return
        self.last = time.monotonic()
        self.lock.release()


def merge(results: dict[str, list[Candidate]], max_results: int) -> list[dict[str, Any]]:
    """Reciprocal-rank fusion across providers, de-duplicated by URL."""
    merged: dict[str, dict[str, Any]] = {}
    for provider, cands in results.items():
        for c in cands:
            key = _norm_url(c.url)
            entry = merged.get(key)
            if entry is None:
                entry = merged[key] = {
                    "title": c.title, "url": c.url, "snippet": c.snippet,
                    "sources": [], "score": 0.0,
                }
            entry["sources"].append({"provider": provider, "rank": c.rank})
            entry["score"] += 1.0 / (RRF_K + c.rank)
            if len(c.snippet) > len(entry["snippet"]):
                entry["snippet"] = c.snippet
    ranked = sorted(merged.values(), key=lambda e: (-e["score"], e["url"]))[:max_results]
    for i, e in enumerate(ranked, 1):
        e["rank"] = i
        e["score"] = round(e["score"], 6)
    return ranked


def classify(results: dict[str, list[Candidate]], merged: list[dict[str, Any]]) -> tuple[str, str]:
    if not merged:
        return "NONE", "no provider returned results"
    answering = {p: c for p, c in results.items() if c}
    if len(answering) >= 2:
        tops = {p: {_norm_url(x.url) for x in c[:3]} for p, c in answering.items()}
        firsts = {_norm_url(c[0].url) for c in answering.values()}
        shared = set.intersection(*tops.values()) if tops else set()
        if len(firsts) > 1 and not shared:
            return "AMBIGUOUS", "providers disagree on the best match"
    return "FOUND", ""


def _norm_url(url: str) -> str:
    p = urlparse(url)
    path = p.path.rstrip("/") or "/"
    host = p.netloc.lower().removeprefix("www.")
    return f"{host}{path}{'?' + p.query if p.query else ''}"


async def _guard(url: str, allow_private: bool) -> None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise InvalidInput(f"unsupported URL: {url!r}")
    if allow_private:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(p.hostname, p.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise Unavailable(f"cannot resolve {p.hostname}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not is_public(ip):
            raise PermissionDenied(
                f"refusing to fetch {p.hostname} ({ip}): private/internal address "
                "(set fetch.allow_private to permit)",
                code="BLOCKED_ADDRESS",
            )


def build_daemon(settings: Settings | None = None, **daemon_kwargs: Any) -> ToolDaemon:
    st = settings or Settings(load_config("web-search"))
    providers: dict[str, Provider] = {
        name: PROVIDERS[name](st.provider_settings.get(name, {})) for name in PROVIDERS
    }
    throttles = {
        name: _Throttle(float(st.provider_settings.get(name, {}).get("min_interval_s", 0)))
        for name in PROVIDERS
    }
    d = ToolDaemon("web-search", version="0.2.0", **daemon_kwargs)
    client_holder: dict[str, httpx.AsyncClient] = {}

    def client() -> httpx.AsyncClient:
        # One pooled client per daemon: keep-alive across searches/fetches.
        c = client_holder.get("c")
        if c is None or c.is_closed:
            c = client_holder["c"] = httpx.AsyncClient(
                timeout=httpx.Timeout(st.timeout_s),
                headers={"User-Agent": st.user_agent},
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
        return c

    @d.operation(
        "search",
        description="Web search across configured providers; returns ranked candidates with FOUND/NONE/AMBIGUOUS status.",
        input_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer"},
                "providers": {"type": "array"},
                "site": {"type": "string"},
                "recency": {"type": "string", "enum": ["day", "week", "month", "year"]},
                "region": {"type": "string"},
                "use_cache": {"type": "boolean"},
            },
        },
    )
    async def search(ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        query = args["query"].strip()
        if not query:
            raise InvalidInput("query must not be empty")
        if args.get("site"):
            query = f"{query} site:{args['site']}"
        max_results = max(1, min(int(args.get("max_results") or 8), 50))
        names = args.get("providers") or st.providers
        unknown = [n for n in names if n not in providers]
        if unknown:
            raise InvalidInput(f"unknown providers {unknown}; available {sorted(providers)}")
        opts = {k: args[k] for k in ("recency", "region") if args.get(k)}

        cache_key = "cache:" + hashlib.sha256(
            json.dumps([query, sorted(names), max_results, opts], sort_keys=True).encode()
        ).hexdigest()
        if args.get("use_cache", True) and st.cache_ttl_s > 0:
            hit = ctx.storage.get(cache_key)
            if hit and time.time() - hit["at"] < st.cache_ttl_s:
                return {**hit["result"], "cached": True}

        async def one(name: str):
            async with throttles[name]:
                return await providers[name].search(client(), query, max_results, **opts)

        outcomes = await asyncio.gather(*(one(n) for n in names), return_exceptions=True)
        results: dict[str, list[Candidate]] = {}
        provider_status: dict[str, str] = {}
        errors: list[BaseException] = []
        for name, outcome in zip(names, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                errors.append(outcome)
                provider_status[name] = f"error: {outcome}"
            else:
                results[name] = outcome
                provider_status[name] = f"ok ({len(outcome)})"

        if not results:
            # Every provider failed: surface the most retryable error.
            retryable = [e for e in errors if getattr(e, "retryable", False)]
            err = (retryable or errors)[0]
            if isinstance(err, Exception) and hasattr(err, "to_status"):
                raise err
            raise Transient(f"all providers failed: {provider_status}")

        merged = merge(results, max_results)
        status, reason = classify(results, merged)
        result = {
            "status": status,
            "reason": reason,
            "query": query,
            "candidates": merged,
            "untrusted_content": True,
            "providers": provider_status,
            "cached": False,
        }
        if st.cache_ttl_s > 0:
            ctx.storage.put(cache_key, {"at": time.time(), "result": result})
        return result

    @d.operation(
        "fetch",
        description="Fetch a web page and return readable text, title and links (or save the body as an artifact).",
        produces_artifacts=True,
        input_schema={
            "type": "object",
            "required": ["url"],
            "properties": {
                # A string, or a search candidate object passed via {"ref": ...}.
                "url": {"type": ["string", "object"]},
                "max_chars": {"type": "integer"},
                "include_links": {"type": "boolean"},
                "save": {"type": "boolean"},
            },
        },
    )
    async def fetch(ctx: TaskContext, args: dict[str, Any]):
        url = args["url"]
        if isinstance(url, dict):  # {"ref": search} resolved to a candidate
            url = url.get("url", "")
        max_chars = int(args.get("max_chars") or 20_000)
        hops = 0
        current = url
        c = client()
        while True:
            await _guard(current, st.allow_private)
            try:
                req = c.build_request("GET", current)
                r = await c.send(req, stream=True, follow_redirects=False)
            except httpx.TransportError as e:
                raise Unavailable(f"fetch {current} failed: {e}") from e
            if r.is_redirect and hops < 5:
                await r.aclose()
                current = urljoin(current, r.headers.get("location", ""))
                hops += 1
                continue
            break

        try:
            if r.status_code >= 400:
                if r.status_code in (408, 429) or r.status_code >= 500:
                    raise Transient(f"{current} returned {r.status_code}", code=f"HTTP_{r.status_code}")
                raise InvalidInput(f"{current} returned {r.status_code}", code=f"HTTP_{r.status_code}")
            body = bytearray()
            truncated = False
            async for chunk in r.aiter_bytes():
                body.extend(chunk)
                if len(body) > st.max_fetch_bytes:
                    truncated = True
                    del body[st.max_fetch_bytes:]
                    break
        finally:
            await r.aclose()

        ctype = r.headers.get("content-type", "")
        out: dict[str, Any] = {
            "url": url,
            "final_url": str(current),
            "status_code": r.status_code,
            "content_type": ctype,
            "bytes": len(body),
            "truncated": truncated,
        }
        artifacts = []
        if args.get("save"):
            name = hashlib.sha256(str(current).encode()).hexdigest()[:16]
            path = ctx.artifact_dir / name
            path.write_bytes(body)
            artifacts.append(await ctx.artifact(path, ctype.split(";")[0] or "application/octet-stream"))

        if "html" in ctype or "xml" in ctype or (not ctype and body[:200].lstrip().startswith(b"<")):
            charset = r.charset_encoding or "utf-8"
            doc = extract(body.decode(charset, errors="replace"), str(current))
            text = doc["text"]
            out.update(title=doc["title"], text=text[:max_chars], text_truncated=len(text) > max_chars)
            if args.get("include_links"):
                out["links"] = doc["links"][:200]
        elif ctype.startswith("text/") or "json" in ctype:
            text = body.decode(r.charset_encoding or "utf-8", errors="replace")
            out.update(title="", text=text[:max_chars], text_truncated=len(text) > max_chars)
        else:
            out.update(title="", text="", note="binary content; use save=true to keep it as an artifact")
        return Result(out, artifacts)

    return d


def main() -> None:
    build_daemon().main()


if __name__ == "__main__":
    main()
