"""browser daemon over real gRPC, against a local web server (needs Chromium)."""

from __future__ import annotations

import http.server
import json
import os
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

FORM = b"""<title>Shop</title><form method="post" action="/order">
<label>Name <input name="who" placeholder="Jane Doe" value="old"></label><input type="checkbox" name="gift" aria-label="Gift">
<label for="z">Size</label><select id="z" name="size"><option value="s">Small</option><option value="l">Large</option></select>
<input type="password" name="pw" placeholder="Password">
<button>Continue</button></form>
<button id="d" aria-label="Delete all" onclick="document.title = confirm('Sure?') ? 'deleted' : 'kept'">x</button>
<button onclick="document.getElementById('more').hidden = false">Show more</button><p id="more" hidden>more text</p>
<a href="/second" target="_blank">Second</a>"""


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
            elif self.path == "/form":
                body, ctype = FORM, "text/html"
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

        def do_POST(self):  # noqa: N802
            hits.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>ordered</title>thank you")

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


async def test_click_fill_and_submit(browser, sites):
    client, url, tmp = browser
    hits = sites[0].hits
    await _chromium_or_skip(client, url + "/second")
    tab = (await client.ok("open", {"url": url + "/form"}))["tab"]
    snap = await client.ok("snapshot", {"tab": tab})
    ref = {e["label"]: e["ref"] for e in snap["elements"] + [
        {"label": link["text"], "ref": link["ref"]} for link in snap["links"]]}

    async def refused(op: str, **args) -> str:
        state, _, err, _ = await client.call(op, {"site": url, "tab": tab, **args})
        assert state == "FAILED", (op, args)
        return err.message

    out = await client.ok("click", {"site": url, "tab": tab, "element": ref["Show more"]})
    assert "more text" in out["text"] and out["untrusted_content"] is True
    ref = {e["label"]: e["ref"] for e in out["elements"]} | {link["text"]: link["ref"] for link in out["links"]}

    # What commits to something is not reachable through click or fill.
    assert "browser.submit" in await refused("click", element=ref["Continue"])     # posts a form
    assert "browser.submit" in await refused("click", element=ref["Delete all"])   # says so
    name = {"element": ref["Name"], "value": "Ada"}
    assert "browser.submit" in await refused("fill", fields=[name], enter=True)
    assert "passwords" in await refused("fill", fields=[name, {"element": ref["Password"], "value": "x"}])
    assert "not on https://bank.example" in await refused("click", element=ref["Second"], site="https://bank.example")
    assert "labelled 'Continue'" in await refused("submit", element=ref["Continue"], label="Next")
    assert "new snapshot" in await refused("click", element="e999")

    popup = await client.ok("click", {"site": url, "tab": tab, "element": ref["Second"]})
    assert popup["tab"] != tab and popup["title"] == "Two"

    out = await client.ok("submit", {"site": url, "tab": tab, "element": ref["Delete all"], "label": "Delete all"})
    assert out["title"] == "deleted" and out["dialog"] == {"text": "Sure?", "answered": "OK"}
    await client.ok("fill", {"site": url, "tab": tab, "fields": [
        name, {"element": ref["Gift"], "value": True}, {"element": ref["Size"], "value": "Large"}]})
    assert not any("who=" in h for h in hits)
    out = await client.ok("submit", {"site": url, "tab": tab, "element": ref["Continue"], "label": "continue"})
    assert out["title"] == "ordered" and hits[-1] == "who=Ada&gift=on&size=l&pw="


async def test_logins_left_by_nanoctl_are_imported_once(tmp_path, sites):
    main, _, base = sites
    logins = tmp_path / "logins.json"
    logins.write_text(json.dumps([{"name": "session", "value": "abc", "domain": f"{base}.2", "path": "/"}]))
    os.environ["NANO_BROWSER_LOGINS"] = str(logins)
    try:
        d = build_daemon(profile=tmp_path / "p", downloads=tmp_path / "dl", allow_private=f"{base}.2/32",
                         state_dir=tmp_path / "s")
    finally:
        del os.environ["NANO_BROWSER_LOGINS"]
    async with running(d) as client:
        url = f"http://{base}.2:{main.server_address[1]}"
        await _chromium_or_skip(client, url + "/second")
        assert (await client.ok("download", {"url": url + "/report.csv"}))["bytes"] == 8
    assert not logins.exists()


async def test_address_policy_unit():
    policy = AddressPolicy(_cidrs("192.168.1.0/24"))
    assert await policy.problem("https://93.184.215.14/") is None
    assert await policy.problem("http://192.168.1.1/") is None
    assert "private" in await policy.problem("http://192.168.2.1/")
    assert "private" in await policy.problem("http://[::1]:8080/")
    for disguised in ("[::ffff:127.0.0.1]", "[::ffff:192.168.2.1]", "[64:ff9b::7f00:1]", "100.64.0.1"):
        assert "private" in await policy.problem(f"http://{disguised}/"), disguised
    assert await policy.problem("http://[::ffff:192.168.1.1]/") is None  # allowed in its IPv4 form
    assert "scheme" in await policy.problem("ftp://example.com/")
    assert await policy.problem("data:text/html,hi") is None
