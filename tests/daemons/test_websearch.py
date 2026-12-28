from __future__ import annotations

import http.server
import json
import threading
from urllib.parse import parse_qs, quote, urlparse

import pytest

from nano_daemon.testing import running
from nano_websearch.daemon import Settings, build_daemon, classify, merge
from nano_websearch.extract import extract
from nano_websearch.providers import Candidate

DDG_HTML = """
<html><body>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg={u1}&rut=x">Prusa &amp; Printing</a>
<a class="result__snippet">Calibrate   the <b>first</b> layer.</a></div>
<div class="result"><a class="result__a" href="{u2}">Second result</a>
<div class="result__snippet">Another snippet</div></div>
<div class="result"><a class="result__a" href="javascript:void(0)">junk</a></div>
</body></html>
"""

PAGE = """<html><head><title> Test  Page </title><style>.x{}</style></head>
<body><nav>menu</nav><h1>Heading</h1><p>First paragraph.</p><script>evil()</script>
<ul><li>one</li><li>two</li></ul><a href="/other">Other page</a></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    hits: dict[str, int] = {}

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802 - DuckDuckGo HTML endpoint
        Handler.hits["ddg"] = Handler.hits.get("ddg", 0) + 1
        n = int(self.headers.get("Content-Length", 0))
        q = parse_qs(self.rfile.read(n).decode())["q"][0]
        if q == "nothing":
            return self._send(200, "<html></html>")
        base = f"http://{self.headers['Host']}"
        self._send(200, DDG_HTML.format(u1=quote(f"{base}/page.html"), u2=f"{base}/second"))

    def do_GET(self):  # noqa: N802
        p = urlparse(self.path)
        base = f"http://{self.headers['Host']}"
        if p.path == "/search":
            Handler.hits["searx"] = Handler.hits.get("searx", 0) + 1
            q = parse_qs(p.query)["q"][0]
            results = [] if q == "nothing" else [
                {"title": "Page", "url": f"{base}/page.html", "content": "the page"},
                {"title": "Third", "url": f"{base}/third", "content": "x"},
            ]
            if q == "disagree":
                results = [{"title": "Z", "url": f"{base}/z", "content": ""}]
            return self._send(200, json.dumps({"results": results}), "application/json")
        if p.path == "/page.html":
            return self._send(200, PAGE)
        if p.path == "/redirect":
            return self._send(302, "", headers={"Location": "/page.html"})
        if p.path == "/blob":
            return self._send(200, b"\x89PNG....", "image/png")
        if p.path == "/broken":
            return self._send(503, "down")
        if p.path == "/missing":
            return self._send(404, "nope")
        self._send(200, "<html><title>x</title></html>")

    def log_message(self, *a):
        pass


@pytest.fixture
def web():
    Handler.hits = {}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def settings(base, providers="duckduckgo,searxng", allow_private="1"):
    return Settings(
        {"providers": {"duckduckgo": {"min_interval_s": 0}}},
        env={
            "NANO_SEARCH_PROVIDERS": providers,
            "NANO_DDG_URL": f"{base}/html/",
            "NANO_SEARXNG_URL": base,
            "NANO_WEB_ALLOW_PRIVATE": allow_private,
        },
    )


async def test_search_merges_providers_with_rank_fusion(web, tmp_path):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        out = await c.ok("search", {"query": "first layer", "max_results": 5})
    assert out["status"] == "FOUND"
    urls = [x["url"] for x in out["candidates"]]
    # /page.html is returned by both providers, so it ranks first.
    assert urls[0].endswith("/page.html")
    top = out["candidates"][0]
    assert {s["provider"] for s in top["sources"]} == {"duckduckgo", "searxng"}
    assert top["title"] == "Prusa & Printing"
    assert "javascript" not in " ".join(urls)
    assert len(urls) == len(set(urls)) == 3


async def test_search_none_and_cache(web, tmp_path):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        none = await c.ok("search", {"query": "nothing"})
        first = await c.ok("search", {"query": "first layer"})
        second = await c.ok("search", {"query": "first layer"})
    assert none["status"] == "NONE" and none["candidates"] == []
    assert not first["cached"] and second["cached"]
    assert Handler.hits["ddg"] == 2  # "nothing" + one uncached "first layer"


async def test_search_ambiguous_when_providers_disagree(web, tmp_path):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        out = await c.ok("search", {"query": "disagree"})
    assert out["status"] == "AMBIGUOUS"


async def test_search_partial_provider_failure_still_answers(web, tmp_path):
    s = settings(web)
    s.provider_settings["searxng"]["base_url"] = "http://127.0.0.1:1"  # refused
    async with running(build_daemon(s, state_dir=tmp_path)) as c:
        out = await c.ok("search", {"query": "first layer"})
    assert out["status"] == "FOUND"
    assert out["providers"]["searxng"].startswith("error")


async def test_search_all_providers_down_is_retryable(tmp_path):
    s = settings("http://127.0.0.1:1", providers="searxng")
    async with running(build_daemon(s, state_dir=tmp_path)) as c:
        state, _, err, _ = await c.call("search", {"query": "x"})
    assert state == "FAILED" and err.retryable


async def test_fetch_extracts_text_follows_redirects_and_links(web, tmp_path):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        out = await c.ok("fetch", {"url": f"{web}/redirect", "include_links": True})
    assert out["final_url"].endswith("/page.html")
    assert out["title"] == "Test Page"
    assert "# Heading" in out["text"] and "First paragraph." in out["text"]
    assert "evil" not in out["text"] and "menu" not in out["text"]
    assert "- one" in out["text"]
    assert out["links"][0]["url"].endswith("/other")


async def test_fetch_accepts_resolved_search_candidate(web, tmp_path):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        out = await c.ok("fetch", {"url": {"url": f"{web}/page.html", "title": "x"}})
    assert out["title"] == "Test Page"


async def test_fetch_binary_saves_artifact(web, tmp_path):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        _, out, _, events = await c.call("fetch", {"url": f"{web}/blob", "save": True})
    assert out["text"] == "" and out["content_type"] == "image/png"
    artifacts = [a for e in events if e.WhichOneof("payload") == "output" for a in e.output.artifacts]
    assert artifacts and artifacts[0].mime_type == "image/png" and artifacts[0].size_bytes == 8


@pytest.mark.parametrize(("path", "retryable"), [("/broken", True), ("/missing", False)])
async def test_fetch_http_errors_are_classified(web, tmp_path, path, retryable):
    async with running(build_daemon(settings(web), state_dir=tmp_path)) as c:
        state, _, err, _ = await c.call("fetch", {"url": f"{web}{path}"})
    assert state == "FAILED" and err.retryable is retryable


async def test_ssrf_guard_blocks_private_addresses_by_default(web, tmp_path):
    async with running(build_daemon(settings(web, allow_private="0"), state_dir=tmp_path)) as c:
        state, _, err, _ = await c.call("fetch", {"url": f"{web}/page.html"})
        bad = await c.call("fetch", {"url": "file:///etc/passwd"})
        for host in ("100.64.0.1", "[::ffff:127.0.0.1]", "[64:ff9b::7f00:1]"):
            assert (await c.call("fetch", {"url": f"http://{host}/"}))[2].code == "BLOCKED_ADDRESS", host
    assert state == "FAILED" and err.code == "BLOCKED_ADDRESS"
    assert bad[0] == "FAILED" and bad[2].code == "INVALID_INPUT"


def test_merge_and_classify_units():
    r = {
        "a": [Candidate("A", "https://www.x.com/p/", "", "a", 1), Candidate("B", "https://y.com", "", "a", 2)],
        "b": [Candidate("A2", "https://x.com/p", "longer snippet", "b", 1)],
    }
    merged = merge(r, 10)
    assert merged[0]["url"] == "https://www.x.com/p/"
    assert merged[0]["snippet"] == "longer snippet"
    assert len(merged) == 2
    assert classify(r, merged) == ("FOUND", "")
    assert classify({}, []) [0] == "NONE"


def test_extract_handles_entities_and_whitespace():
    doc = extract("<title>A &amp; B</title><p>x&nbsp;&nbsp;y</p>", "https://h/")
    assert doc["title"] == "A & B"
    assert doc["text"] == "x y"


def test_settings_reject_unknown_provider():
    with pytest.raises(ValueError):
        Settings({}, env={"NANO_SEARCH_PROVIDERS": "altavista"})


def test_sites_are_told_the_contact():
    assert Settings({}, {}).user_agent == "Mozilla/5.0 (compatible; nano-websearch/0.2)"
    assert "; nano@example.org)" in Settings({}, {"NANO_WEB_CONTACT": "nano@example.org"}).user_agent
    assert "\n" not in Settings({}, {"NANO_WEB_CONTACT": "a\nX-Evil: 1"}).user_agent


def test_line_breaks_in_the_source_are_spaces_and_cells_stay_apart():
    doc = extract("<p>a class with a\n <code>get()</code> or\nkeys()\nmethod.</p><table><tr><td>Limit</td><td>5 min</td></tr>"
                  "</table><pre>one\n  two</pre>", "https://h/")
    assert doc["text"].splitlines() == ["a class with a get() or keys() method.", "Limit | 5 min", "one", "two"]
