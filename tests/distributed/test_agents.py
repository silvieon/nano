"""Nano learns to do something it has no tool for: chat -> sub-agent -> sandboxed shell -> memory.

Everything is real (runtime, daemons, sandbox, HTTP API) except the planner,
which is scripted (agent_planner.py). The internal token is on, as in
``nanoctl up``.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import threading
import time
import urllib.request

import grpc
import pytest

import nano_rpc
from harness import Cluster, free_port
from nano.runtime.v1 import runtime_pb2, runtime_pb2_grpc


@pytest.fixture
def stack(make_cluster, monkeypatch, tmp_path) -> Cluster:
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NANO_LLM_PROVIDER", "custom")
    monkeypatch.setenv("NANO_LLM_ADAPTER", "agent_planner:AgentPlanner")
    c = make_cluster()
    (tmp_path / "ws").mkdir()
    c.add_daemon("shell", ["-m", "nano_shell"], env={
        "NANO_SPACE": str(tmp_path / "space"), "NANO_SHELL_WORKSPACE": str(tmp_path / "ws")})
    c.add_daemon("memory", ["-m", "nano_memory"])
    c.runtime_port = free_port()
    c.add_daemon("agents", ["-m", "nano_agents"],
                 env={"NANO_AGENTS_RUNTIME_ADDR": f"127.0.0.1:{c.runtime_port}"})
    c.start_runtime()
    c.start_api()
    return c


def chat(c: Cluster, text: str) -> list[tuple[str, dict]]:
    req = urllib.request.Request(f"http://127.0.0.1:{c.api.port}/v1/chat", method="POST", data=json.dumps(
        {"messages": [{"role": "user", "content": text}], "stream": True, "timeout_s": 200}).encode(),
        headers={"content-type": "application/json"})
    events, kind = [], ""
    with urllib.request.urlopen(req, timeout=220) as r:
        for raw in r:
            line = raw.decode().rstrip()
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: ") and line != "data: [DONE]":
                events.append((kind, json.loads(line[6:])))
    return events


def get(c: Cluster, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{c.api.port}{path}", timeout=20) as r:
        return json.load(r)


def tools(events) -> list[str]:
    return [f"{t['service']}.{t['operation']}" for k, d in events if k == "plan" for t in d["tasks"]]


def test_learns_a_missing_tool_once(stack, tmp_path):
    first = chat(stack, "write a greeting with greeter")
    assert "agents.run" in tools(first), first
    greeting = tmp_path / "ws" / "greeting.txt"
    assert "hello from" in greeting.read_text(), first
    assert (tmp_path / "space" / "opt" / "greeter").is_dir()

    with stack.client() as client:
        from nano_orchestrator.models import RuntimePlan, RuntimeTask

        plan_id = client.submit(RuntimePlan(tasks=[
            RuntimeTask(id="s", service="agents", operation="status", arguments={"name": "greeter"}),
            RuntimeTask(id="m", service="memory", operation="recall", arguments={"category": "procedures"})]))
        out = client.outputs(client.wait(plan_id, timeout=20))
    assert out["s"]["status"] == "done" and out["s"]["verified"] is True
    assert len(out["s"]["commands"]) == 2, "the failed check must send it back to work"
    assert "greeter" in json.dumps(out["m"])

    greeting.unlink()
    second = chat(stack, "write a greeting with greeter again")
    assert "agents.run" not in tools(second) and "shell.run" in tools(second), second
    assert "hello from" in greeting.read_text()


def test_cancel_stops_the_sub_agents_command(stack):
    from nano_orchestrator.models import RuntimePlan, RuntimeTask

    with stack.client() as client:
        plan_id = client.submit(RuntimePlan(tasks=[RuntimeTask(
            id="a", service="agents", operation="run", timeout_ms=120_000,
            arguments={"name": "x", "goal": "sleep forever"})]))
        deadline = time.monotonic() + 40
        while len(client.list_plans(active_only=True)) < 2:
            assert time.monotonic() < deadline, stack.logs()
            time.sleep(0.2)
        time.sleep(1)
        assert client.cancel(plan_id, "test")
        while client.list_plans(active_only=True):
            assert time.monotonic() < deadline, stack.logs()
            time.sleep(0.2)


def test_the_token_is_required(stack):
    """What a sandboxed command would try: talk to the runtime or a daemon directly."""
    from nano.service.v1 import service_pb2, service_pb2_grpc

    for port, call in (
        (stack.runtime_port, lambda ch: runtime_pb2_grpc.RuntimeServiceStub(ch).ListServices(
            runtime_pb2.ListServicesRequest(), timeout=5)),
        (stack.daemons["shell"][0].port, lambda ch: service_pb2_grpc.ToolServiceStub(ch).Describe(
            service_pb2.DescribeRequest(), timeout=5)),
    ):
        with grpc.insecure_channel(f"127.0.0.1:{port}") as ch, pytest.raises(grpc.RpcError) as e:
            call(ch)
        assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED
        with nano_rpc.channel(f"127.0.0.1:{port}") as ch:
            call(ch)


def test_a_small_model_is_kept_on_track(make_cluster, monkeypatch, tmp_path):
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NANO_LLM_PROVIDER", "custom")
    monkeypatch.setenv("NANO_LLM_ADAPTER", "step_planner:StepPlanner")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "old.txt").write_text("about tea")
    c = make_cluster()
    c.add_daemon("shell", ["-m", "nano_shell"], env={
        "NANO_SPACE": str(tmp_path / "space"), "NANO_SHELL_WORKSPACE": str(ws)})
    c.add_daemon("filesystem", ["-m", "nano_fs"], env={"NANO_FS_ROOTS": f"workspace={ws}"})
    c.add_daemon("memory", ["-m", "nano_memory"])
    c.runtime_port = free_port()
    c.add_daemon("agents", ["-m", "nano_agents"],
                 env={"NANO_AGENTS_RUNTIME_ADDR": f"127.0.0.1:{c.runtime_port}"})
    c.start_runtime()
    c.start_api()
    events = chat(c, "make a note about otters")
    assert (ws / "note.txt").read_text() == "about otters", events
    assert tools(events) == ["agents.run"], "a job that was checked is not started again"
    assert [d["content"] for k, d in events if k == "message"] == ["Made and checked: note.txt."]
    with c.client() as client:
        from nano_orchestrator.models import RuntimePlan, RuntimeTask

        out = client.outputs(client.wait(client.submit(RuntimePlan(tasks=[
            RuntimeTask(id="m", service="memory", operation="recall", arguments={"category": "procedures"})])), timeout=20))
    assert "RESULT.txt" in json.dumps(out["m"]) and "note.txt" not in json.dumps(
        [e["data"]["commands"] for e in out["m"]["entries"]]), "file names of one job are not advice for the next"


SEARCH = '<html><body><div class="result"><a class="result__a" href="{0}/otters">Otters</a></div></body></html>'
PAGE = "<html><body>" + "".join(f"<p>{s}</p>" for s in (
    "Welcome to the pages of the otter society of this town.", "Sea otters can stay under water for five minutes at a time.",
    "Most otters live near clean rivers, lakes and coasts.")) + "</body></html>"


class Site(http.server.BaseHTTPRequestHandler):
    """A search engine with one result, and that page."""

    def _send(self, body: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers["Content-Length"]))
        self._send(SEARCH.format(f"http://{self.headers['Host']}"))

    def do_GET(self):  # noqa: N802
        self._send(PAGE)

    def log_message(self, *args) -> None:
        pass


@contextlib.contextmanager
def researched_stack(make_cluster, monkeypatch, tmp_path):
    """The layers with a scripted model and a small web: (cluster, workspace, address of the site)."""
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NANO_LLM_PROVIDER", "custom")
    monkeypatch.setenv("NANO_LLM_ADAPTER", "layered_planner:LayeredPlanner")
    ws = tmp_path / "ws"
    ws.mkdir()
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        threading.Thread(target=site.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{site.server_port}"
        c = make_cluster()
        c.add_daemon("filesystem", ["-m", "nano_fs"], env={"NANO_FS_ROOTS": f"workspace={ws}"})
        c.add_daemon("web-search", ["-m", "nano_websearch"], env={"NANO_DDG_URL": url, "NANO_WEB_ALLOW_PRIVATE": "1"})
        c.add_daemon("memory", ["-m", "nano_memory"])
        c.runtime_port = free_port()
        c.add_daemon("agents", ["-m", "nano_agents"], env={"NANO_AGENTS_RUNTIME_ADDR": f"127.0.0.1:{c.runtime_port}"})
        c.start_runtime()
        c.start_api()
        try:
            yield c, ws, url
        finally:
            site.shutdown()


def test_facts_come_from_pages_and_are_checked(make_cluster, monkeypatch, tmp_path):
    with researched_stack(make_cluster, monkeypatch, tmp_path) as (c, ws, url):
        events = chat(c, "please write a page about otters")
        runs = get(c, "/v1/activity")["runs"]
        seen = get(c, f"/v1/activity/{runs[0]['id']}")
    assert (ws / "otters.md").read_text() == (
        f"# Otters\n\n## Diving\n\nSea otters can dive for five minutes. ([1]({url}/otters))\n\n## Sources\n\n1. <{url}/otters>\n"
    ), (events, c.logs())
    assert [d["content"] for k, d in events if k == "message"] == [
        f"Made and checked: otters.md. Facts from: {url}/otters. Left out 2 sentences that did not match the source given for them."]

    # Every layer's typed output is on record, with what was refused and why.
    assert [r["state"] for r in runs] == ["SUCCEEDED"] and seen["run"]["refused"] == 2
    story = [(a["actor"], a["contract"], a["status"]) for a in seen["actions"]]
    assert story == [
        ("router", "Route", "accepted"), ("orchestrator", "TurnDecision", "accepted"), ("orchestrator", "RuntimePlan", "accepted"),
        ("agent", "Job", "accepted"), ("researcher", "ResearchOrder", "accepted"),
        ("researcher", "RuntimePlan", "accepted"), ("researcher", "RuntimePlan", "accepted"),
        ("researcher", "Selection", "accepted"), ("researcher", "Notes", "accepted"),
        ("writer", "CitedText", "accepted"), ("agent", "Cut", "refused"),
        ("writer", "CitedText", "accepted"), ("agent", "Cut", "refused"), ("writer", "Draft", "accepted"),
        ("agent", "TurnDecision", "accepted"), ("agent", "RuntimePlan", "accepted"),
        ("agent", "JobResult", "accepted"), ("orchestrator", "TurnResult", "accepted")], story
    started = [a for a in seen["actions"] if a["contract"] == "RuntimePlan"]
    assert all(seen["plans"][a["plan_id"]]["state"] == "SUCCEEDED" for a in started)
    assert [d["contract"] for k, d in events if k == "action"][:3] == ["Route", "TurnDecision", "RuntimePlan"]


def test_a_question_is_answered_from_a_page_or_not_at_all(make_cluster, monkeypatch, tmp_path):
    with researched_stack(make_cluster, monkeypatch, tmp_path) as (c, _ws, url):
        events = chat(c, "How long can sea otters dive?")
        run = get(c, "/v1/activity")["runs"][0]["id"]
        story = [(a["actor"], a["contract"]) for a in get(c, f"/v1/activity/{run}")["actions"]]
    assert [d["content"] for k, d in events if k == "message"] == [
        f"Sea otters can dive for five minutes. ([1]({url}/otters))"], (events, c.logs())
    assert [t["operation"] for k, d in events if k == "plan" for t in d["tasks"]] == ["search", "fetch"]
    assert story == [
        ("router", "Route"), ("researcher", "ResearchOrder"), ("researcher", "RuntimePlan"), ("researcher", "RuntimePlan"),
        ("researcher", "Selection"), ("researcher", "Notes"), ("writer", "CitedAnswer"), ("orchestrator", "Cut"),
        ("orchestrator", "TurnResult")]
