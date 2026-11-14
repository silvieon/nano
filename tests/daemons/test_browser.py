"""browser daemon over real gRPC, against a local web server (needs Chromium)."""

from __future__ import annotations

import http.server
import random
import threading

import pytest

pytest.importorskip("playwright")
from nano_browser.daemon import AddressPolicy, _cidrs, build_daemon  # noqa: E402

from nano_daemon.testing import running  # noqa: E402

PAGE = b"""<!doctype html><html><head><title>Static title</title></head><body>
<h1>Hello</h1><div id="app">loading...</div>
<a href="/second">Second page</a> <button>Do something</button>
<input type="password" name="pw" value="hunter2">
<script>
  document.title = "Rendered by JS";
  document.getElementById("app").textContent = "content rendered by javascript";
  fetch("http://OTHER/leak").then(() => {}, () => {});
</script></body></html>"""


def _server(host: str, other: str) -> http.server.ThreadingHTTPServer:
    hits: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            if self.path == "/":
                body, ctype = PAGE.replace(b"OTHER", other.encode()), "text/html"
            elif self.path == "/second":
                body, ctype = b"<title>Two</title><p>second page text</p>", "text/html"
            elif self.path == "/report.csv":
                if "session=abc" not in (self.headers.get("Cookie") or ""):
                    self.send_response(403)
                    self.end_headers()
                    return
                body, ctype = b"a,b\n1,2\n", "text/csv"
            elif self.path == "/login":
                self.send_response(200)
                self.send_header("Set-Cookie", "session=abc; Path=/")
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<title>logged in</title>ok")
                return
            else:
                body, ctype = b"x", "text/plain"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer((host, 0), H)
    srv.hits = hits
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def sites():
    base = f"127.{random.randint(20, 250)}.{random.randint(1, 250)}"
    other = _server(f"{base}.3", "none")
    main = _server(f"{base}.2", f"{base}.3:{other.server_address[1]}")
    yield main, other, base
    main.shutdown()
    other.shutdown()


@pytest.fixture
async def browser(tmp_path, sites):
    main, _other, base = sites
    d = build_daemon(profile=tmp_path / "profile", downloads=tmp_path / "dl",
                     allow_private=f"{base}.2/32", state_dir=tmp_path / "state")
    async with running(d) as client:
        try:
            await client.ok("tabs")
        except Exception:  # noqa: BLE001
            pass
        yield client, f"http://{base}.2:{main.server_address[1]}", tmp_path


async def _chromium_or_skip(client, url):
    state, out, err, _ = await client.call("read", {"url": url})
    if state != "SUCCEEDED" and err is not None and "not installed" in err.message:
        pytest.skip(err.message)
    return state, out, err


async def test_read_renders_javascript_and_hides_values(browser):
    client, url, _ = browser
    state, out, err = await _chromium_or_skip(client, url + "/")
    assert state == "SUCCEEDED", err
    assert out["title"] == "Rendered by JS"
    assert out["headings"] == [{"level": 1, "text": "Hello"}]
    assert "content rendered by javascript" in out["text"]
    assert out["untrusted_content"] is True
    assert any(link["href"].endswith("/second") for link in out["links"])
    assert "hunter2" not in str(out)


async def test_subrequests_to_unlisted_private_hosts_are_blocked(browser, sites):
    client, url, _ = browser
    _main, other, _ = sites
    state, _out, err = await _chromium_or_skip(client, url + "/")
    assert state == "SUCCEEDED", err
    assert "/leak" not in other.hits  # the page's fetch() to another LAN host never left the browser


async def test_private_addresses_blocked_by_default(tmp_path, sites):
    main, _, base = sites
    d = build_daemon(profile=tmp_path / "p", allow_private="", state_dir=tmp_path / "s")
    async with running(d) as client:
        state, _out, err, _ = await client.call("read", {"url": f"http://{base}.2:{main.server_address[1]}/"})
        assert state == "FAILED"
        assert err.code == "PERMISSION_DENIED" or "PERMISSION" in str(err.code), err
        assert "NANO_BROWSER_ALLOW_PRIVATE" in err.message
        state, _out, err, _ = await client.call("read", {"url": "file:///etc/passwd"})
        assert state == "FAILED" and "scheme" in err.message


async def test_tabs_snapshot_screenshot_close(browser):
    client, url, _ = browser
    await _chromium_or_skip(client, url + "/second")
    opened = await client.ok("open", {"url": url + "/"})
    tab = opened["tab"]
    snap = await client.ok("snapshot", {"tab": tab})
    assert "content rendered by javascript" in snap["text"]
    kinds = {e["kind"] for e in snap["elements"]}
    assert "button" in kinds and "input:password" in kinds
    assert all(e["ref"].startswith("e") for e in snap["elements"] + snap["links"])
    again = await client.ok("open", {"url": url + "/second", "tab": tab})
    assert again["tab"] == tab and again["title"] == "Two"
    state, shot, err, events = await client.call("screenshot", {"tab": tab})
    assert state == "SUCCEEDED", err
    assert shot["bytes"] > 1000
    listed = await client.ok("tabs")
    assert [t["tab"] for t in listed["tabs"]] == [tab]
    assert (await client.ok("close", {"tab": tab}))["closed"] is True
    fresh = await client.ok("open", {"url": url + "/second", "tab": "made-up"})
    assert fresh["tab"] != "made-up" and "not open" in fresh["note"]
    await client.ok("close", {"tab": fresh["tab"]})
    state, _o, err, _ = await client.call("snapshot", {"tab": tab})
    assert state == "FAILED" and "not open" in err.message


async def test_download_uses_browser_cookies(browser):
    client, url, tmp = browser
    await _chromium_or_skip(client, url + "/login")  # sets the session cookie in the profile
    out = await client.ok("download", {"url": url + "/report.csv"})
    assert out["filename"] == "report.csv" and out["bytes"] == 8
    assert (tmp / "dl" / "report.csv").read_bytes() == b"a,b\n1,2\n"
    again = await client.ok("download", {"url": url + "/report.csv"})
    assert again["filename"] == "report (2).csv"


async def test_address_policy_unit():
    policy = AddressPolicy(_cidrs("192.168.1.0/24"))
    assert await policy.problem("https://93.184.215.14/") is None
    assert await policy.problem("http://192.168.1.1/") is None
    assert "private" in await policy.problem("http://192.168.2.1/")
    assert "private" in await policy.problem("http://[::1]:8080/")
    assert "scheme" in await policy.problem("ftp://example.com/")
    assert await policy.problem("data:text/html,hi") is None
