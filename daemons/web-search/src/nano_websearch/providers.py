"""Search providers.

Each provider turns a query into ranked ``Candidate`` objects. Providers are
deliberately thin: normalisation, merging and status classification happen
in the daemon so every backend produces the same contract.
"""

from __future__ import annotations

import html
import re
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from nano_daemon import InvalidInput, Permanent, Transient, Unavailable

USER_AGENT = "Mozilla/5.0 (compatible; nano-websearch/0.2)"


@dataclass
class Candidate:
    title: str
    url: str
    snippet: str
    source: str
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Provider:
    name = "base"

    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = settings or {}

    async def search(
        self, client: httpx.AsyncClient, query: str, max_results: int, **opts: Any
    ) -> list[Candidate]:
        raise NotImplementedError


def _check(r: httpx.Response, provider: str) -> None:
    if r.status_code == 429:
        raise Transient(f"{provider} rate limited the request", code="RATE_LIMITED")
    if r.status_code in (401, 403):
        raise Permanent(f"{provider} rejected credentials ({r.status_code})", code="PROVIDER_AUTH")
    if r.status_code >= 500:
        raise Transient(f"{provider} returned {r.status_code}", code=f"HTTP_{r.status_code}")
    if r.status_code >= 400:
        raise Permanent(f"{provider} returned {r.status_code}", code=f"HTTP_{r.status_code}")


class _DdgParser(HTMLParser):
    """Parse html.duckduckgo.com result markup (no JS, no API key)."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._field: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "a" and "result__a" in cls:
            self.results.append({"url": a.get("href") or "", "title": "", "snippet": ""})
            self._field, self._buf = "title", []
        elif tag in ("a", "div", "td") and "result__snippet" in cls and self.results:
            self._field, self._buf = "snippet", []

    def handle_endtag(self, tag: str) -> None:
        if self._field and tag in ("a", "div", "td"):
            self.results[-1][self._field] = " ".join("".join(self._buf).split())
            self._field = None

    def handle_data(self, data: str) -> None:
        if self._field:
            self._buf.append(data)


def _unwrap_ddg(url: str) -> str:
    # DuckDuckGo wraps results as //duckduckgo.com/l/?uddg=<encoded target>
    if "uddg=" in url:
        q = parse_qs(urlparse(url if "://" in url else "https:" + url).query)
        if q.get("uddg"):
            return unquote(q["uddg"][0])
    return url


class DuckDuckGo(Provider):
    name = "duckduckgo"

    async def search(self, client, query, max_results, **opts):
        base = self.settings.get("base_url", "https://html.duckduckgo.com/html/")
        data = {"q": query}
        if opts.get("region"):
            data["kl"] = opts["region"]
        try:
            r = await client.post(base, data=data, headers={"User-Agent": USER_AGENT})
        except httpx.TransportError as e:
            raise Unavailable(f"duckduckgo unreachable: {e}") from e
        _check(r, self.name)
        parser = _DdgParser()
        parser.feed(r.text)
        out = []
        for raw in parser.results:
            url = _unwrap_ddg(raw["url"])
            if not url.startswith(("http://", "https://")):
                continue
            out.append(Candidate(html.unescape(raw["title"]), url, html.unescape(raw["snippet"]), self.name, len(out) + 1))
            if len(out) >= max_results:
                break
        return out


class SearXNG(Provider):
    name = "searxng"

    async def search(self, client, query, max_results, **opts):
        base = self.settings.get("base_url")
        if not base:
            raise InvalidInput("searxng provider needs base_url (NANO_SEARXNG_URL)")
        params = {"q": query, "format": "json"}
        if opts.get("recency"):
            params["time_range"] = opts["recency"]
        try:
            r = await client.get(base.rstrip("/") + "/search", params=params)
        except httpx.TransportError as e:
            raise Unavailable(f"searxng unreachable: {e}") from e
        _check(r, self.name)
        items = r.json().get("results", [])
        return [
            Candidate(i.get("title", ""), i.get("url", ""), i.get("content", ""), self.name, n + 1)
            for n, i in enumerate(items[:max_results])
            if i.get("url")
        ]


class Brave(Provider):
    name = "brave"

    async def search(self, client, query, max_results, **opts):
        key = self.settings.get("api_key")
        if not key:
            raise InvalidInput("brave provider needs an API key (NANO_BRAVE_API_KEY)")
        params = {"q": query, "count": min(max_results, 20)}
        if opts.get("recency") in {"day", "week", "month", "year"}:
            params["freshness"] = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}[opts["recency"]]
        base = self.settings.get("base_url", "https://api.search.brave.com/res/v1/web/search")
        try:
            r = await client.get(
                base,
                params=params,
                headers={"X-Subscription-Token": key, "Accept": "application/json"},
            )
        except httpx.TransportError as e:
            raise Unavailable(f"brave unreachable: {e}") from e
        _check(r, self.name)
        items = r.json().get("web", {}).get("results", [])
        return [
            Candidate(i.get("title", ""), i.get("url", ""), _strip_tags(i.get("description", "")), self.name, n + 1)
            for n, i in enumerate(items[:max_results])
            if i.get("url")
        ]


_TAG = re.compile(r"<[^>]+>")


def _strip_tags(s: str) -> str:
    return html.unescape(_TAG.sub("", s))


PROVIDERS: dict[str, type[Provider]] = {
    p.name: p for p in (DuckDuckGo, SearXNG, Brave)
}
