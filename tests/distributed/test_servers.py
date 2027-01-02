"""A command reaches a server only after the user has seen it and said yes, on every way in."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
from nano_servers.registry import Registry, Server, program
from ssh_server import local_server, local_system

from harness import free_port

pytestmark = pytest.mark.skipif(not program("ssh"), reason="no OpenSSH client")


@pytest.fixture
def stack(make_cluster, monkeypatch, tmp_path):
    monkeypatch.setenv("NANO_INTERNAL_TOKEN", "internal-test-token")
    monkeypatch.setenv("NANO_LLM_PROVIDER", "custom")
    monkeypatch.setenv("NANO_LLM_ADAPTER", "server_planner:ServerPlanner")
    server, registry = local_server(), Registry(tmp_path / "ssh")
    server.allow(registry.make_key())
    entry = Server("box", "127.0.0.1", "me", local_system(), server.port)
    registry.save({"box": entry})
    registry.trust(entry, [f"{entry.known_as} {server.key.get_name()} {server.key.get_base64()}"])
    c = make_cluster()
    (tmp_path / "ws").mkdir()
    c.add_daemon("servers", ["-m", "nano_servers"], env={"NANO_SERVERS_DIR": str(registry.folder)})
    c.add_daemon("shell", ["-m", "nano_shell"], env={
        "NANO_SPACE": str(tmp_path / "space"), "NANO_SHELL_WORKSPACE": str(tmp_path / "ws")})
    c.runtime_port = free_port()
    c.add_daemon("agents", ["-m", "nano_agents"], env={"NANO_AGENTS_RUNTIME_ADDR": f"127.0.0.1:{c.runtime_port}"})
    c.start_runtime()
    c.start_api()
    yield c, server
    server.close()


def post(c, path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{c.api.port}{path}", json.dumps(body).encode(),
                                 {"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def test_nothing_runs_on_a_server_without_a_yes(stack):
    c, server = stack
    history = []

    def say(text):
        history.append({"role": "user", "content": text})
        out = post(c, "/v1/chat", {"messages": history, "timeout_s": 100})
        history.append({"role": "assistant", "content": out["message"]["content"]})
        return out["message"]["content"]

    asked = say("restart it on box")
    assert "**box**:\n```\necho restarted\n```" in asked and "(confirm: run:" in asked
    assert server.commands == []
    assert "```\necho restarted\n```" in say("yes, but do it tomorrow"), "not a plain yes: asked again"
    assert server.commands == []
    say("yes")
    assert len(server.commands) == 1
    assert "(confirm: run:" in say("restart it on box"), "every time"
    assert "(confirm: run:" in say("restart it on box through the shell"), "the shell sends it here"
    say("no, have an agent do it")
    with pytest.raises(urllib.error.HTTPError) as e:
        post(c, "/v1/requests", {"request": "restart it on box"})
    assert e.value.code == 409
    assert len(server.commands) == 1
