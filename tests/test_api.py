"""nano-api unit tests: no runtime required.

Covers probes, auth, CORS, request validation and the JSON views of runtime
messages. End-to-end behaviour against a real runtime is in
``tests/distributed/test_api_gateway.py``.
"""

from __future__ import annotations

import asyncio
import re

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from google.protobuf import struct_pb2  # noqa: E402

from nano.common.v1 import common_pb2  # noqa: E402
from nano.runtime.v1 import runtime_pb2  # noqa: E402
from nano_orchestrator import api  # noqa: E402


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


DEAD_RUNTIME = f"127.0.0.1:{_free_port()}"  # nothing listens here


def client(**kw) -> TestClient:
    return TestClient(api.create_app(DEAD_RUNTIME, **kw))


def test_healthz_needs_no_runtime_and_no_auth():
    with client(token="s3cret") as c:
        assert c.get("/healthz").json() == {"status": "ok"}


def test_readyz_reports_unreachable_runtime():
    with client() as c:
        r = c.get("/readyz")
        assert r.status_code == 503
        assert r.json()["status"] == "runtime unavailable"


def test_bearer_token_required_when_configured():
    with client(token="s3cret") as c:
        assert c.get("/v1/plans").status_code == 401
        assert c.get("/v1/plans", headers={"Authorization": "Bearer wrong"}).status_code == 401
        # Correct token gets past auth; the dead runtime then maps to 503.
        r = c.get("/v1/plans", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "UNAVAILABLE"
        # EventSource cannot send headers: its endpoint, and only that one, takes the token from the URL.
        assert c.get("/v1/plans/p/events?access_token=s3cret").status_code == 503
        assert c.get("/v1/plans/p/events?access_token=wrong").status_code == 401
        assert c.get("/v1/plans?access_token=s3cret").status_code == 401


def test_no_token_means_open_api():
    with client(token="") as c:
        assert c.get("/v1/plans").status_code == 503  # auth passed, runtime down


@pytest.mark.parametrize(("host", "ok"), [
    ("127.0.0.1:8080", True), ("[::1]:8080", True), ("localhost:8080", True), ("nano.lan", True),
    ("evil.example.com", False), ("127.0.0.1.nip.io:8080", False)])
def test_open_api_rejects_foreign_host_names(host, ok):
    """DNS rebinding: a web page's own domain resolving to 127.0.0.1."""
    with client(token="") as c:
        assert (c.get("/v1/services", headers={"host": host}).status_code != 403) is ok
    with client(token="s3cret") as c:  # with a token the name does not matter
        assert c.get("/v1/services", headers={"host": host, "authorization": "Bearer s3cret"}).status_code != 403


def test_cors_preflight_for_configured_origin():
    with client(cors_origins=["http://localhost:5173"]) as c:
        r = c.options(
            "/v1/requests",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "http://localhost:5173"
        r = c.options(
            "/v1/requests",
            headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
        )
        assert "access-control-allow-origin" not in r.headers


def test_plan_submission_requires_exactly_one_of_graph_or_plan():
    with client() as c:
        assert c.post("/v1/plans", json={}).status_code == 422
        both = {"graph": {"version": 1, "nodes": []}, "plan": {"tasks": []}}
        assert c.post("/v1/plans", json=both).status_code == 422
        assert c.post("/v1/requests", json={"request": ""}).status_code == 422
        assert c.post("/v1/requests", json={"request": "x", "unknown": 1}).status_code == 422


def test_unknown_control_command_rejected():
    with client() as c:
        assert c.post("/v1/plans/p/tasks/t/explode").status_code == 422


def test_planner_misconfiguration_is_503(monkeypatch):
    def broken():
        raise RuntimeError("NANO_LLM_MODEL must be set")

    with TestClient(api.create_app(DEAD_RUNTIME, llm_factory=broken)) as c:
        r = c.post("/v1/requests", json={"request": "do something", "use_catalog": False})
        assert r.status_code == 503
        assert "planner not configured" in r.json()["detail"]


def test_openapi_schema_lists_frontend_routes():
    with client() as c:
        paths = c.get("/openapi.json").json()["paths"]
    for p in (
        "/v1/requests", "/v1/plans", "/v1/plans/{plan_id}", "/v1/plans/{plan_id}/events",
        "/v1/plans/{plan_id}/cancel", "/v1/plans/{plan_id}/tasks/{task_id}/{command}", "/v1/services",
        "/v1/agents", "/v1/activity", "/v1/activity/{run_id}", "/v1/usage", "/v1/schedules", "/v1/schedules/{name}", "/v1/schedules/{name}/{command}",
    ):
        assert p in paths, p


def test_json_views_strip_enum_prefixes_and_keep_ints():
    out = struct_pb2.Struct()
    out.update({"ok": True})
    snap = runtime_pb2.PlanSnapshot(
        plan_id="p1",
        state=runtime_pb2.PLAN_STATE_RUNNING,
        last_sequence=12,
        created_unix_ms=1_700_000_000_000,
        labels={"request": "hi"},
        tasks=[
            runtime_pb2.TaskSnapshot(
                task_id="a", service="s", operation="o",
                state=common_pb2.TASK_STATE_SUCCEEDED, attempt=1, output=out, depends_on=["z"],
            ),
            runtime_pb2.TaskSnapshot(
                task_id="b", service="s", operation="o", state=common_pb2.TASK_STATE_FAILED,
                error=common_pb2.ErrorStatus(code="BOOM", message="bad", retryable=True),
            ),
        ],
    )
    j = api.plan_json(snap)
    assert j["state"] == "RUNNING"
    assert j["last_sequence"] == 12 and isinstance(j["created_unix_ms"], int)
    a, b = j["tasks"]
    assert a["state"] == "SUCCEEDED" and a["output"] == {"ok": True} and a["error"] is None
    assert b["error"]["code"] == "BOOM" and b["error"]["retryable"] is True and b["output"] is None

    ev = runtime_pb2.RuntimeEvent(
        plan_id="p1", sequence=3, task_id="a",
        task_state=runtime_pb2.TaskStateEvent(state=common_pb2.TASK_STATE_RUNNING, attempt=1),
    )
    e = api.event_json(ev)
    assert e["type"] == "task_state" and e["task_state"]["state"] == "RUNNING" and e["sequence"] == 3


def test_checked_in_openapi_contract_is_current():
    """docs/openapi.json is the HTTP contract (like the .proto files); regenerate with
    `python tools/scripts/gen_openapi.py` after changing the API."""
    import importlib.util

    from support import ROOT

    spec = importlib.util.spec_from_file_location("gen_openapi", ROOT / "tools" / "scripts" / "gen_openapi.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert (ROOT / "docs" / "openapi.json").read_text(encoding="utf-8") == gen.render()


def test_web_console_served_without_auth_and_locked_down():
    with client(token="secret") as c:
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "ui/"
        page = c.get("/ui/")
        assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
        policy = page.headers["content-security-policy"]
        assert "default-src 'none'" in policy and "script-src 'self'" in policy and "unsafe" not in policy
        assert "frame-ancestors 'none'" in policy and "require-trusted-types-for 'script'" in policy
        # The policy blocks inline code, so there must be none.
        assert not re.search(r"<script(?![^>]*src=)|<style|\son\w+=|\sstyle=", page.text)
        script = c.get("/ui/app.js")
        assert script.headers["content-type"].startswith("text/javascript") and "v1/chat" in script.text
        assert "innerHTML" not in script.text.replace("no innerHTML", "")
        assert c.get("/ui/style.css").headers["content-type"].startswith("text/css")
        for other in ("index.html", "..%2fapi.py", "app.js.map"):
            assert c.get(f"/ui/{other}").status_code == 404, other
        assert c.get("/v1/services").status_code == 401  # the page is public, the API is not


def test_web_console_can_be_disabled():
    with client(ui=False) as c:
        assert c.get("/ui/").status_code == 404


def test_api_refuses_lan_bind_without_token(monkeypatch):
    monkeypatch.delenv("NANO_API_TOKEN", raising=False)
    monkeypatch.delenv("NANO_API_ALLOW_INSECURE", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    with pytest.raises(SystemExit) as e:
        api.main(["--listen", "0.0.0.0:0"])
    assert e.value.code == 2


def test_silent_streams_are_kept_alive_and_closed():
    closed = []

    async def slow():
        try:
            yield b"a"
            await asyncio.sleep(0.12)
            yield b"b"
            await asyncio.sleep(60)
        finally:
            closed.append(True)

    async def main():
        out = []
        stream = api._kept_alive(slow(), every_s=0.05)
        async for chunk in stream:
            out.append(chunk)
            if out.count(b": keep-alive\n\n") >= 4:
                break
        await stream.aclose()
        return out

    out = asyncio.run(main())
    assert [c for c in out if not c.startswith(b":")] == [b"a", b"b"] and closed == [True]
