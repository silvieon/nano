"""nano-api end to end: the HTTP surface a frontend uses.

runtime + probe daemon + nano-api run as separate headless processes, the
same topology as compose/Kubernetes. Requests go over real HTTP (stdlib
urllib), events over real Server-Sent Events.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

PROBE = ["tests/distributed/probe_daemon.py"]
PLANNER = {"NANO_LLM_PROVIDER": "custom", "NANO_LLM_ADAPTER": "probe_planner:ProbePlanner"}


class Http:
    def __init__(self, port: int, token: str | None = None) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.token = token

    def call(self, method: str, path: str, body=None, headers=None, timeout: float = 15):
        h = {"Content-Type": "application/json", **(headers or {})}
        if self.token:
            h.setdefault("Authorization", f"Bearer {self.token}")
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), json.loads(e.read() or b"null")

    def get(self, path, **kw):
        return self.call("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.call("POST", path, body if body is not None else {}, **kw)

    def sse(self, path: str, headers=None, timeout: float = 30) -> list[tuple[str | None, str, dict]]:
        """Read an SSE stream until ``event: end``; returns (id, event, data)."""
        h = {"Accept": "text/event-stream", **(headers or {})}
        if self.token:
            h.setdefault("Authorization", f"Bearer {self.token}")
        req = urllib.request.Request(self.base + path, headers=h)
        events: list[tuple[str | None, str, dict]] = []
        with urllib.request.urlopen(req, timeout=timeout) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            eid, kind, data = None, "message", []
            for raw in r:
                line = raw.decode().rstrip("\r\n")
                if not line:
                    if data:
                        events.append((eid, kind, json.loads("\n".join(data))))
                        if kind == "end":
                            return events
                    eid, kind, data = None, "message", []
                    continue
                if line.startswith(":"):
                    continue
                field, _, value = line.partition(":")
                value = value.removeprefix(" ")
                if field == "id":
                    eid = value
                elif field == "event":
                    kind = value
                elif field == "data":
                    data.append(value)
        return events


@pytest.fixture
def stack(make_cluster):
    def start(**api_env: str):
        c = make_cluster()
        c.add_daemon("probe", PROBE)
        c.start_runtime()
        c.start_api(**{**PLANNER, **api_env})
        return c, Http(c.api.port, api_env.get("NANO_API_TOKEN"))

    return start


def wait_terminal(http: Http, plan_id: str, timeout: float = 20) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, _, plan = http.get(f"/v1/plans/{plan_id}")
        if plan["state"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            return plan
        time.sleep(0.1)
    raise TimeoutError(plan_id)


def test_natural_language_request_to_streamed_result(stack):
    c, http = stack()

    status, _, services = http.get("/v1/services")
    assert status == 200
    probe = next(s for s in services["services"] if s["service"] == "probe")
    assert {"sleep", "whoami"} <= {op["name"] for op in probe["operations"]}

    started = time.monotonic()
    status, headers, body = http.post("/v1/requests", {"request": "sleep then whoami", "labels": {"ui": "test"}})
    elapsed = time.monotonic() - started
    assert status == 202, body
    plan_id = body["plan_id"]
    assert headers["location"].endswith(f"/v1/plans/{plan_id}")
    assert [t["id"] for t in body["plan"]["tasks"]] == ["first", "second"]
    assert elapsed < 5  # returns once recorded, not when finished

    events = http.sse(f"/v1/plans/{plan_id}/events")
    assert events[-1][1] == "end"
    seqs = [int(i) for i, _, _ in events if i]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)) and seqs
    final = [d for _, k, d in events if k == "plan_state"][-1]
    assert final["plan_state"]["state"] == "SUCCEEDED"

    _, _, plan = http.get(f"/v1/plans/{plan_id}")
    assert plan["state"] == "SUCCEEDED"
    assert plan["labels"]["ui"] == "test" and plan["labels"]["request"] == "sleep then whoami"
    tasks = {t["task_id"]: t for t in plan["tasks"]}
    assert tasks["first"]["output"]["echo"] == "hello"
    assert tasks["second"]["object_key"] == "k1"
    assert plan["last_sequence"] == seqs[-1]

    # Resume: ?after= and Last-Event-ID both replay only newer events.
    mid = seqs[len(seqs) // 2]
    replay = http.sse(f"/v1/plans/{plan_id}/events?follow=false&after={mid}")
    assert [int(i) for i, _, _ in replay if i] == [s for s in seqs if s > mid]
    replay = http.sse(f"/v1/plans/{plan_id}/events?follow=false", headers={"Last-Event-ID": str(mid)})
    assert [int(i) for i, _, _ in replay if i] == [s for s in seqs if s > mid]

    status, _, task = http.get(f"/v1/plans/{plan_id}/tasks/second")
    assert status == 200 and task["state"] == "SUCCEEDED"

    _, _, listing = http.get("/v1/plans?limit=5")
    assert plan_id in [p["plan_id"] for p in listing["plans"]]


def test_dry_run_and_planning_failure(stack):
    c, http = stack()
    status, _, body = http.post("/v1/requests", {"request": "sleep", "dry_run": True})
    assert status == 200 and body["plan_id"] is None
    assert body["graph"]["nodes"][0]["service"] == "probe"
    _, _, listing = http.get("/v1/plans")
    assert listing["plans"] == []

    status, _, body = http.post("/v1/requests", {"request": "bogus", "max_repairs": 1})
    assert status == 422
    assert body["error"]["code"] == "PLANNING_FAILED"
    assert any(f["code"] == "UNKNOWN_OPERATION" for f in body["failures"])


def test_submit_graph_or_plan_directly(stack):
    c, http = stack()
    graph = {"version": 1, "nodes": [
        {"id": "w", "service": "probe", "operation": "whoami", "arguments": {"key": "a"}},
    ]}
    status, _, body = http.post("/v1/plans", {"graph": graph, "plan_id": "fixed-id"})
    assert status == 202 and body["plan_id"] == "fixed-id"
    # Idempotent resubmission with the same plan_id.
    status, _, again = http.post("/v1/plans", {"graph": graph, "plan_id": "fixed-id"})
    assert status == 202 and again["plan_id"] == "fixed-id"
    assert wait_terminal(http, "fixed-id")["state"] == "SUCCEEDED"

    plan = {"tasks": [{"id": "s", "service": "probe", "operation": "whoami", "arguments": {}}]}
    status, _, body = http.post("/v1/plans", {"plan": plan})
    assert status == 202
    assert wait_terminal(http, body["plan_id"])["state"] == "SUCCEEDED"

    bad = {"version": 1, "nodes": [{"id": "x", "service": "nope", "operation": "y", "arguments": {}}]}
    status, _, body = http.post("/v1/plans", {"graph": bad})
    assert status == 422 and body["failures"][0]["code"] == "UNKNOWN_SERVICE"
    status, _, body = http.post("/v1/plans", {"plan": {"tasks": [
        {"id": "x", "service": "probe", "operation": "nope", "arguments": {}}]}})
    assert status == 422 and body["failures"][0]["code"] == "UNKNOWN_OPERATION"

    status, _, body = http.get("/v1/plans/does-not-exist")
    assert status == 404 and body["error"]["code"] == "NOT_FOUND"


def test_pause_resume_and_cancel_from_http(stack):
    c, http = stack()
    plan = {"tasks": [
        {"id": "long", "service": "probe", "operation": "sleep", "arguments": {"seconds": 3, "key": "p"}},
        {"id": "after", "service": "probe", "operation": "whoami", "arguments": {}, "depends_on": ["long"]},
    ]}
    _, _, body = http.post("/v1/plans", {"plan": plan})
    plan_id = body["plan_id"]

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        _, _, snap = http.get(f"/v1/plans/{plan_id}/tasks/long")
        if snap["state"] == "RUNNING":
            break
        time.sleep(0.05)
    status, _, r = http.post(f"/v1/plans/{plan_id}/tasks/long/pause")
    assert status == 200 and r["accepted"], r
    status, _, r = http.post(f"/v1/plans/{plan_id}/tasks/long/resume")
    assert status == 200 and r["accepted"], r

    status, _, r = http.post(f"/v1/plans/{plan_id}/cancel", {"reason": "user clicked stop"})
    assert status == 200 and r["accepted"]
    final = wait_terminal(http, plan_id)
    assert final["state"] == "CANCELLED"
    states = {t["task_id"]: t["state"] for t in final["tasks"]}
    assert states["long"] == "CANCELLED" and states["after"] in ("SKIPPED", "CANCELLED")


def test_token_auth_and_cors_over_the_wire(stack):
    c, http = stack(NANO_API_TOKEN="frontend-token", NANO_API_CORS_ORIGINS="http://localhost:5173")
    anon = Http(c.api.port)
    assert anon.get("/v1/services")[0] == 401
    assert anon.get("/healthz")[0] == 200
    assert http.get("/v1/services")[0] == 200

    _, _, body = http.post("/v1/plans", {"plan": {"tasks": [
        {"id": "w", "service": "probe", "operation": "whoami", "arguments": {}}]}})
    wait_terminal(http, body["plan_id"])
    # EventSource-style: token in the query string, no Authorization header.
    events = anon.sse(f"/v1/plans/{body['plan_id']}/events?follow=false&access_token=frontend-token")
    assert events[-1][1] == "end" and any(k == "plan_state" for _, k, _ in events)

    req = urllib.request.Request(
        f"{http.base}/v1/services",
        method="OPTIONS",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
                 "Access-Control-Request-Headers": "authorization"},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_api_survives_runtime_restart(stack):
    """The gateway is stateless: a runtime restart is invisible to the frontend."""
    c, http = stack()
    _, _, body = http.post("/v1/plans", {"plan": {"tasks": [
        {"id": "w", "service": "probe", "operation": "whoami", "arguments": {}}]}})
    wait_terminal(http, body["plan_id"])
    c.runtime.kill()
    status, _, _ = http.get("/readyz")
    assert status == 503
    c.runtime.start()
    deadline = time.monotonic() + 10
    while http.get("/readyz")[0] != 200 and time.monotonic() < deadline:
        time.sleep(0.1)
    _, _, plan = http.get(f"/v1/plans/{body['plan_id']}")
    assert plan["state"] == "SUCCEEDED"


# -- chat -----------------------------------------------------------------------


def test_chat_runs_tools_and_replies(stack):
    c, http = stack()
    status, _, body = http.post("/v1/chat", {"message": "sleep then whoami"})
    assert status == 200, body
    assert body["message"]["role"] == "assistant"
    assert body["message"]["content"] == "Plan SUCCEEDED: first=SUCCEEDED, second=SUCCEEDED."
    assert body["plan_state"] == "SUCCEEDED" and body["errors"] == []
    assert [t["task_id"] for t in body["tasks"]] == ["first", "second"]
    _, _, plan = http.get(f"/v1/plans/{body['plan_id']}")
    assert plan["labels"]["source"] == "chat" and plan["labels"]["request"] == "sleep then whoami"


def test_chat_conversational_turn_runs_no_tools(stack):
    c, http = stack()
    history = [
        {"role": "user", "content": "sleep then whoami"},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "hello again"},
    ]
    status, _, body = http.post("/v1/chat", {"messages": history})
    assert status == 200, body
    assert body["plan_id"] is None and body["tasks"] == []
    assert body["message"]["content"] == "Hi! You said: hello again"
    assert http.get("/v1/plans")[2]["plans"] == []


def test_chat_stream_event_order(stack):
    c, http = stack()
    req = urllib.request.Request(
        f"{http.base}/v1/chat", data=json.dumps({"message": "go", "stream": True}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    kinds, deltas, data = [], [], {}
    with urllib.request.urlopen(req, timeout=30) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        kind = None
        for raw in r:
            line = raw.decode().rstrip("\r\n")
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                payload = json.loads(line[6:])
                kinds.append(kind)
                data[kind] = payload
                if kind == "delta":
                    deltas.append(payload["content"])
    assert kinds[0] == "action", "what was decided comes before what it started"
    kinds = [k for k in kinds if k != "action"]
    assert kinds[0] == "plan" and kinds[-1] == "done" and kinds[-2] == "message"
    assert "task" in kinds and kinds.index("task") < kinds.index("delta")
    assert "".join(deltas) == data["message"]["content"]
    assert data["done"]["plan_state"] == "SUCCEEDED"


def test_chat_planning_failure_is_an_assistant_reply(stack):
    c, http = stack()
    status, _, body = http.post("/v1/chat", {"message": "bogus", "max_repairs": 0})
    assert status == 200
    assert body["plan_id"] is None
    assert body["errors"][0]["code"] == "PLANNING_FAILED"
    assert "couldn't turn that into a plan" in body["message"]["content"]


def test_chat_timeout_leaves_plan_running(stack):
    c, http = stack()
    status, _, body = http.post("/v1/chat", {"message": "slow", "timeout_s": 0.5})
    assert status == 200
    assert body["plan_state"] == "RUNNING"
    assert body["plan_id"] in body["message"]["content"]
    assert wait_terminal(http, body["plan_id"])["state"] == "SUCCEEDED"


def test_chat_without_llm_chat_capability_uses_summary(stack):
    c, http = stack(NANO_LLM_ADAPTER="probe_planner:ProbePlannerNoChat")
    _, _, body = http.post("/v1/chat", {"message": "go"})
    lines = body["message"]["content"].splitlines()
    assert lines[0] == f"Plan {body['plan_id']} succeeded."
    assert any(line.startswith("- second (probe.whoami): succeeded") for line in lines)


def test_openai_compatible_chat_completions(stack):
    c, http = stack(NANO_API_TOKEN="sk-nano")
    _, _, models = http.get("/v1/models")
    assert models["data"][0]["id"] == "nano"

    status, _, body = http.post("/v1/chat/completions", {
        "model": "nano", "temperature": 0.2,
        "messages": [{"role": "system", "content": "be brief"},
                     {"role": "user", "content": [{"type": "text", "text": "run it"}]}],
    })
    assert status == 200, body
    assert body["object"] == "chat.completion"
    choice = body["choices"][0]
    assert choice["finish_reason"] == "stop" and choice["message"]["role"] == "assistant"
    assert choice["message"]["content"].startswith("Plan SUCCEEDED")
    assert body["nano"]["plan_state"] == "SUCCEEDED"

    req = urllib.request.Request(
        f"{http.base}/v1/chat/completions",
        data=json.dumps({"model": "nano", "stream": True,
                         "messages": [{"role": "user", "content": "hello"}]}).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer sk-nano"}, method="POST",
    )
    chunks, done = [], False
    with urllib.request.urlopen(req, timeout=30) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data: "):
                continue
            if line == "data: [DONE]":
                done = True
                break
            chunks.append(json.loads(line[6:]))
    assert done and all(ch["object"] == "chat.completion.chunk" for ch in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(ch["choices"][0]["delta"].get("content", "") for ch in chunks)
    assert text == "Hi! You said: hello"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert Http(c.api.port).post("/v1/chat/completions", {"messages": []})[0] == 401
