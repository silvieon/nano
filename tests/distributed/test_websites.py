"""Acting on a website end to end: a site is approved once, an order every time, and "yes" runs what was shown."""

from __future__ import annotations

import http.server
import json
import threading
import urllib.request

import pytest

from harness import Cluster

PAGE = b"""<title>Cakes</title><form method=post action=/order>
<label>Name <input name=who></label><button>Order</button></form>"""


@pytest.fixture
def shop():
    orders: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self._page(PAGE)

        def do_POST(self):  # noqa: N802
            orders.append(self.rfile.read(int(self.headers["content-length"])).decode())
            self._page(b"<title>Thanks</title>ordered")

        def _page(self, body: bytes) -> None:
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", orders
    server.shutdown()


@pytest.fixture
def stack(make_cluster, monkeypatch) -> Cluster:
    pytest.importorskip("playwright")
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NANO_LLM_PROVIDER", "custom")
    monkeypatch.setenv("NANO_LLM_ADAPTER", "web_planner:WebPlanner")
    c = make_cluster()
    c.add_daemon("browser", ["-m", "nano_browser"], env={"NANO_BROWSER_ALLOW_PRIVATE": "127.0.0.1/32"})
    c.add_daemon("memory", ["-m", "nano_memory"])
    c.start_runtime()
    c.start_api()
    return c


class Conversation:
    def __init__(self, cluster: Cluster) -> None:
        self.url, self.history = f"http://127.0.0.1:{cluster.api.port}/v1/chat", []

    def say(self, text: str) -> dict:
        self.history.append({"role": "user", "content": text})
        req = urllib.request.Request(self.url, json.dumps({"messages": self.history}).encode(),
                                     {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            out = json.load(r)
        self.history.append({"role": "assistant", "content": out["message"]["content"]})
        return out


def test_order_needs_two_approvals_then_one(stack, shop):
    url, orders = shop
    talk = Conversation(stack)
    asked = talk.say(f"order a cake for Ada at {url}")
    if "not installed" in json.dumps(asked):
        pytest.skip(f"no browser: {asked}")
    assert asked["kind"] == "confirm", asked
    assert url in asked["message"]["content"] and "Ada" in asked["message"]["content"]

    asked = talk.say("yes")
    assert asked["kind"] == "confirm" and "press **Order**" in asked["message"]["content"]
    assert orders == [], "filling in the form is not ordering"

    done = talk.say("yes please")
    assert done["kind"] == "reply" and orders == ["who=Ada"], done
    assert "(confirm:" not in done["message"]["content"], "a marker written by the model must not survive"
    talk.say("yes")
    assert orders == ["who=Ada"], "a second yes has nothing to confirm"

    # The site is known now, in a new conversation too; the order still needs a yes.
    again = Conversation(stack)
    asked = again.say(f"order a cake for Ada at {url}")
    assert asked["kind"] == "confirm" and "press **Order**" in asked["message"]["content"], asked
    again.history[-1]["content"] = again.history[-1]["content"].replace("(confirm: run:", "(confirm: run:x")
    assert again.say("yes")["kind"] != "confirm" and orders == ["who=Ada"], "a changed marker approves nothing"
